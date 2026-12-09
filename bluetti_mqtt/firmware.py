"""On-demand firmware workflow, isolated from Bluetooth commands and polling."""
import asyncio
from datetime import datetime, timezone
import logging

from bluetti_mqtt.bus import ParserMessage
from bluetti_mqtt.cloud import BluettiCloud, CloudError, FirmwareConfig, display_version


class FirmwareService:
    def __init__(self, bus, config_path, address_count, client_factory=BluettiCloud):
        self.bus = bus
        self.config_path = config_path
        self.address_count = address_count
        self.client_factory = client_factory
        self.versions = {}
        self.queue = asyncio.Queue(maxsize=1)
        self._busy = False
        self._initialized = set()
        bus.add_parser_listener(self.observe)
        bus.add_firmware_listener(self.command)

    async def observe(self, message):
        if message.device.type != 'AC60':
            return
        versions = self.versions.setdefault(message.device.address, {})
        for key, module in (('arm_firmware', 1), ('dsp_firmware', 2)):
            if key in message.parsed:
                versions[module] = int(round(float(message.parsed[key]) * 100))
        if message.parsed.get('pack_num') == 1 and 'pack_bms_firmware' in message.parsed:
            versions[3] = int(round(float(message.parsed['pack_bms_firmware']) * 100))
        if message.device.address not in self._initialized:
            self._initialized.add(message.device.address)
            try:
                configured = FirmwareConfig.load(self.config_path).configured
            except CloudError:
                configured = False
            await self.publish(message.device, 'idle' if configured else 'not_configured')

    async def command(self, message):
        if message.device.type == 'AC60' and message.action in ('firmware_check', 'firmware_download'):
            if not self._busy and self.queue.empty():
                self.queue.put_nowait(message)

    async def publish(self, device, status, **details):
        await self.bus.put(ParserMessage(device, {
            'firmware_download_status': status,
            'firmware_details': {'status': status, **details},
        }))

    async def run(self):
        while True:
            message = await self.queue.get()
            self._busy = True
            try:
                await self._perform(message)
            except CloudError as error:
                logging.warning('Firmware action: %s', error)
                await self.publish(message.device, 'not_configured' if str(error) == 'not_configured'
                                   else 'error', error_code=str(error))
            except Exception:
                # Network libraries may put secrets in exception strings; never echo them.
                logging.warning('Firmware action failed')
                await self.publish(message.device, 'error', error_code='operation_failed')
            finally:
                self._busy = False
                self.queue.task_done()

    async def _perform(self, message):
        device = message.device
        settings = FirmwareConfig.load(self.config_path)
        if not settings.configured:
            raise CloudError('not_configured')
        if settings.original_serial and self.address_count != 1:
            raise CloudError('original_serial_requires_one_device')
        serial = settings.original_serial or device.type + str(device.sn)
        versions = dict(self.versions.get(device.address, {}))
        await self.publish(device, 'checking')
        cloud = self.client_factory(settings)
        loop = asyncio.get_running_loop()
        packages = await loop.run_in_executor(None, cloud.check, serial, versions)
        dsp = [p for p in packages if p.get('firmwareType') == 2]
        available = [p for p in dsp if str(p.get('version', '')).isdigit()
                     and int(p['version']) > versions[2]]
        checked = datetime.now(timezone.utc).isoformat()
        details = {'checked_at': checked, 'available_version': None,
                   'offered_components': sorted({p.get('firmwareType') for p in packages
                                                 if isinstance(p.get('firmwareType'), int)})}
        if not available:
            await self.publish(device, 'up_to_date', **details)
            return
        package = max(available, key=lambda p: int(p['version']))
        details['available_version'] = display_version(package['version'])
        if message.action == 'firmware_check':
            await self.publish(device, 'available', **details)
            return
        await self.publish(device, 'downloading', **details)
        downloaded = await loop.run_in_executor(None, cloud.download, package)
        await self.publish(device, 'downloaded', **details, **downloaded)
