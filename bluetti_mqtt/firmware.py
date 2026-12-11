"""Account catalog scheduling and firmware actions, with an injected BLE installer."""
import asyncio
from decimal import Decimal
from datetime import datetime, timezone
from functools import partial
import logging
import json
import time

from bluetti_mqtt.bus import FirmwareCommandMessage, ParserMessage
from bluetti_mqtt.cloud import BluettiCloud, CloudError, FirmwareConfig, display_version
from bluetti_mqtt.reports import DiagnosticReport

COMPONENTS = ('arm', 'dsp', 'bms', 'pack2', 'pack3')
FIRMWARE_ACTIONS = {'firmware_check', 'firmware_download', 'firmware_download_all',
                    'diagnostics_export', *('firmware_download_' + key for key in COMPONENTS),
                    *('firmware_install_' + key for key in COMPONENTS)}


class FirmwareService:
    def __init__(self, bus, config_path, address_count, client_factory=BluettiCloud, freshness_seconds=45,
                 installer=None):
        self.bus = bus
        self.config_path = config_path
        self.address_count = address_count
        self.client_factory = client_factory
        self.versions = {}
        self.packs = {}
        self.seen = {}
        self.presence = {}
        self.catalog = {}
        self.reports = DiagnosticReport()
        self.freshness_seconds = freshness_seconds
        self.queue = asyncio.Queue(maxsize=1)
        self._busy = False
        self._initialized = set()
        self.installer = installer
        self.last_check = {}
        bus.add_parser_listener(self.observe)
        bus.add_firmware_listener(self.command)

    async def observe(self, message):
        if message.device.type != 'AC60':
            return
        self.reports.observe(message.device, message.parsed)
        address, now = message.device.address, time.monotonic()
        seen = self.seen.setdefault(address, {})
        versions = self.versions.setdefault(message.device.address, {})
        for key, module in (('arm_firmware', 1), ('dsp_firmware', 2)):
            if key in message.parsed:
                versions[module] = int(Decimal(str(message.parsed[key])) * 100)
                seen[module] = now
        if message.parsed.get('pack_num') == 1 and 'pack_bms_firmware' in message.parsed:
            versions[3] = int(Decimal(str(message.parsed['pack_bms_firmware'])) * 100)
            seen[3] = now
        if 'pack_num' in message.parsed and 'pack_bms_firmware' in message.parsed:
            p = message.parsed
            if p.get('battery_type') in ('AC60', 'B80') and p.get('pack_serial_number'):
                self.packs.setdefault(address, {})[p['pack_num']] = {
                    'model': p['battery_type'], 'sn': p['battery_type'] + str(p['pack_serial_number']),
                    'version': int(Decimal(str(p['pack_bms_firmware'])) * 100), 'seen': now}
        if 'connected_pack_mask' in message.parsed:
            self.presence[address] = (message.parsed['connected_pack_mask'], now)
        if message.device.address not in self._initialized:
            self._initialized.add(message.device.address)
            try:
                configured = FirmwareConfig.load(self.config_path).configured
            except CloudError:
                configured = False
            await self.publish(message.device, 'idle' if configured else 'not_configured')
            await self.bus.put(ParserMessage(message.device, {'diagnostic_report_status': 'idle'}))
            # Clear retained progress after a bridge restart. Never replay an install.
            await self.bus.put(ParserMessage(message.device, {
                'firmware_update_' + key: {'installed_version': '', 'latest_version': '',
                                           'in_progress': False, 'update_percentage': None}
                for key in COMPONENTS}))
        # Existing telemetry drives the startup/daily catalog check; no extra BLE reads.
        if now - self.last_check.get(address, -86400) >= 86400 and not self._busy and self.queue.empty():
            try:
                settings = FirmwareConfig.load(self.config_path)
            except CloudError:
                return
            if settings.configured:
                try:
                    _, records = self._targets(message.device, self._lookup_serial(message.device, settings))
                except CloudError:
                    return
                if not any(r['status'] == 'unavailable' for r in records):
                    self.last_check[address] = now
                    self.queue.put_nowait(FirmwareCommandMessage(message.device, 'firmware_check'))

    async def command(self, message):
        if message.device.type == 'AC60' and message.action in FIRMWARE_ACTIONS:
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
                if message.action == 'diagnostics_export':
                    await self.bus.put(ParserMessage(message.device, {
                        'diagnostic_report_status': 'error',
                        'diagnostic_report_details': {'error_code': str(error)}}))
                else:
                    await self.publish(message.device, 'not_configured' if str(error) == 'not_configured'
                                       else 'error', error_code=str(error))
            except Exception:
                # Network libraries may put secrets in exception strings; never echo them.
                logging.warning('Firmware action failed')
                if message.action == 'diagnostics_export':
                    await self.bus.put(ParserMessage(message.device, {
                        'diagnostic_report_status': 'error',
                        'diagnostic_report_details': {'error_code': 'operation_failed'}}))
                else:
                    await self.publish(message.device, 'error', error_code='operation_failed')
            finally:
                self._busy = False
                self.queue.task_done()

    def _lookup_serial(self, device, settings):
        if settings.original_serial and self.address_count != 1:
            raise CloudError('original_serial_requires_one_device')
        return settings.original_serial or device.type + str(device.sn)

    def _targets(self, device, serial):
        now = time.monotonic()
        versions = dict(self.versions.get(device.address, {}))
        seen = self.seen.get(device.address, {})
        if set(versions) != {1, 2, 3} or any(now - seen.get(key, 0) > self.freshness_seconds for key in versions):
            raise CloudError('waiting_for_firmware_versions')
        requests = [{'sn': serial, 'model': 'AC60', 'firmwareVers': [
            {'firmwareId': key, 'ver': value} for key, value in sorted(versions.items())]}]
        records = [{'component': key, 'model': 'AC60', 'serial': serial, 'module': module,
                    'current': versions[module], 'status': 'checking'}
                   for key, module in (('arm', 1), ('dsp', 2), ('bms', 3))]
        mask, at = self.presence.get(device.address, (0, 0))
        for slot in (2, 3):
            record = {'component': f'pack{slot}', 'model': 'B80', 'module': 7}
            pack = self.packs.get(device.address, {}).get(slot)
            if now - at > self.freshness_seconds:
                record['status'] = 'unavailable'
            elif not mask & (1 << (slot - 1)):
                record['status'] = 'not_present'
            elif not pack or now - pack['seen'] > self.freshness_seconds or pack['model'] != 'B80':
                record['status'] = 'unavailable'
            else:
                record.update(serial=pack['sn'], current=pack['version'], status='checking')
                requests.append({'sn': pack['sn'], 'model': 'B80', 'masterDeviceModel': 'AC60',
                                 'firmwareVers': [{'firmwareId': 7, 'ver': pack['version']}]})
            records.append(record)
        return requests, records

    async def _publish_components(self, device, records):
        self.catalog[device.address] = records
        for record in records:
            key = record['component']
            await self.bus.put(ParserMessage(device, {
                f'firmware_status_{key}': record['status'], f'firmware_details_{key}': record}))
            known = record.get('installed_version') or ''
            latest = record.get('available_version') or (known if record['status'] == 'no_update_offered' else '')
            await self.bus.put(ParserMessage(device, {f'firmware_update_{key}': {
                'installed_version': known, 'latest_version': latest,
                'in_progress': record.get('in_progress', False),
                'update_percentage': record.get('update_percentage'),
                'title': f"{record['model']} {key.upper()} Firmware",
                'release_summary': 'Turn off AC and DC outputs before installing. Keep the station powered '
                                   'with at least 20% battery and Bluetooth connected until the installed '
                                   'version is verified.',
            }}))

    async def _perform(self, message):
        device = message.device
        settings = FirmwareConfig.load(self.config_path)
        serial = self._lookup_serial(device, settings)
        loop = asyncio.get_running_loop()
        if message.action == 'diagnostics_export':
            exported = await loop.run_in_executor(
                None, self.reports.export, device,
                settings.directory, serial, list(self.catalog.get(device.address, [])))
            await self.bus.put(ParserMessage(device, {'diagnostic_report_status': 'exported',
                                                      'diagnostic_report_details': exported}))
            return
        if not settings.configured:
            raise CloudError('not_configured')
        expected = next((dict(r) for r in self.catalog.get(device.address, [])
                         if message.action == 'firmware_install_' + r['component']), None)
        self.last_check[device.address] = time.monotonic()
        requests, records = self._targets(device, serial)
        journal = settings.directory / f'ota_{device.type}_{device.sn}.json'
        if journal.is_file() and journal.stat().st_size <= 16384:
            try:
                previous = {key: value for key, value in json.loads(journal.read_bytes()).items()
                            if key in ('component', 'model', 'serial', 'module', 'installed_version',
                                       'available_version', 'started_at', 'updated_at', 'stage', 'error_code')}
                if previous.get('stage') in ('transferring', 'verifying'):
                    previous['stage'] = 'interrupted'
                for record in records:
                    if (record['component'] == previous.get('component')
                            and record.get('serial') == previous.get('serial')):
                        record['last_installation'] = previous
            except (ValueError, OSError):
                pass
        await self.publish(device, 'checking')
        await self._publish_components(device, records)
        cloud = self.client_factory(settings)
        try:
            catalog = await loop.run_in_executor(None, cloud.check_targets, requests)
        except CloudError as error:
            for record in records:
                if record['status'] == 'checking':
                    record.update(status='error', error_code=str(error))
            await self._publish_components(device, records)
            raise
        packages = {(item['model'], item['sn']): item['versions'] for item in catalog}
        available = []
        for record in records:
            if record['status'] != 'checking':
                continue
            record['installed_version'] = display_version(record.pop('current'))
            current = int(Decimal(record['installed_version']) * 100)
            offered = [p for p in packages[(record['model'], record['serial'])]
                       if p.get('firmwareType') == record['module'] and str(p.get('version', '')).isdigit()
                       and int(p['version']) > current and p.get('hasNewVersion') is not False]
            record.update(status='no_update_offered', available_version=None)
            if not offered:
                continue
            package = max(offered, key=lambda p: int(p['version']))
            record.update(available_version=display_version(package['version']),
                          encrypted=bool(package.get('encrypted')), firmware_id=package.get('firmwareId'))
            if len(str(package['version'])) != 6 or int(package['version']) // 100 != current // 100:
                record.update(status='unsupported', error_code='firmware_family_mismatch')
            elif package.get('encrypted'):
                record.update(status='unsupported', error_code='encrypted_package_not_supported')
            else:
                record['status'] = 'available'
                available.append((record, package, current))
        checked = datetime.now(timezone.utc).isoformat()
        for record in records:
            record['checked_at'] = checked
        await self._publish_components(device, records)
        details = {'checked_at': checked,
                   'available_version': next(r.get('available_version') for r in records if r['component'] == 'dsp'),
                   'targets': records, 'offered_components': sorted({
                       p.get('firmwareType') for group in packages.values() for p in group
                       if type(p.get('firmwareType')) is int})}
        if message.action == 'firmware_check':
            status = 'available' if available else 'up_to_date'
            if not available and any(r['status'] in ('unavailable', 'unsupported') for r in records):
                status = 'error'
            await self.publish(device, status, **details)
            return
        installing = message.action.startswith('firmware_install_')
        selected = ('dsp' if message.action == 'firmware_download' else
                    message.action[len('firmware_install_' if installing else 'firmware_download_'):])
        selected = None if selected == 'all' else selected
        available = [entry for entry in available if selected is None or entry[0]['component'] == selected]
        if not available:
            record = next((r for r in records if r['component'] == selected), None)
            status = 'error' if record and record['status'] in (
                'unavailable', 'unsupported', 'not_present') else 'up_to_date'
            await self.publish(device, status, **details)
            return
        await self.publish(device, 'downloading', **details)
        downloads, failures = [], []
        for record, package, current in available:
            record['status'] = 'downloading'
            await self._publish_components(device, records)
            try:
                downloaded = await loop.run_in_executor(None, partial(
                    cloud.download, package, model=record['model'], serial=record['serial'],
                    current_version=current))
                downloads.append(downloaded)
                record.update(status='downloaded', download=downloaded)
                if installing:
                    if (not self.installer or not expected or
                            expected.get('serial') != record['serial'] or
                            expected.get('available_version') != record['available_version']):
                        raise CloudError('update_offer_changed_check_again')

                    async def progress(status, percentage=None):
                        record.update(status=status, in_progress=True, update_percentage=percentage)
                        await self._publish_components(device, records)
                    await progress('preparing')
                    await self.installer(device, record, package, downloaded, settings.directory, progress)
                    record.update(status='installed', in_progress=False, update_percentage=100,
                                  installed_version=record['available_version'])
            except CloudError as error:
                failures.append(str(error))
                record.update(status='error', error_code=str(error), in_progress=False, update_percentage=None)
            except Exception:
                failures.append('operation_failed')
                record.update(status='error', error_code='operation_failed', in_progress=False,
                              update_percentage=None)
            await self._publish_components(device, records)
        if len(downloads) == 1:
            details.update(downloads[0])
        await self.publish(device, 'error' if failures else 'installed' if installing else 'downloaded', **details,
                           downloads=downloads, errors=failures)
