"""Install one AC60/B80 component through the reader's existing BLE connection."""
import asyncio
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import time

from bluetti_mqtt.bus import ParserMessage
from bluetti_mqtt.bluetooth import BadConnectionError, ModbusError, ParseError
from bleak import BleakError
from bluetti_mqtt.cloud import CloudError
from bluetti_mqtt.core import ReadHoldingRegisters
from bluetti_mqtt.ota import OtaTrace, OtaTransfer, start_command
from bluetti_mqtt.reports import private_write


class AC60Installer:
    def __init__(self, handler, verification_timeout=180):
        self.handler = handler
        self.verification_timeout = verification_timeout

    async def __call__(self, device, record, package, manifest, folder, progress):
        if device.type != 'AC60':
            raise CloudError('unsupported_ota_target')
        address = device.address
        if address in self.handler.firmware_busy:
            raise CloudError('ota_busy')
        self.handler.firmware_busy.add(address)
        journal = Path(folder) / f'ota_{device.type}_{device.sn}.json'
        session = {k: record[k] for k in ('component', 'model', 'serial', 'module',
                                          'installed_version', 'available_version')}
        session['started_at'] = time.time()

        def stage(value):
            session.update(stage=value, updated_at=time.time())
            private_write(journal, json.dumps(session, indent=2).encode())
        try:
            async with self.handler.firmware_locks.setdefault(address, asyncio.Lock()):
                raw = self._file(folder, manifest, record, package)
                await self._preflight(device, record)
                slot = int(record['component'][-1]) - 1 if record['component'].startswith('pack') else 0
                start = start_command(record['module'], int(package['version']), len(raw), slot)
                client = self.handler.manager.clients[address]
                trace = OtaTrace()
                trace_path = Path(folder) / (
                    f'ota_trace_{device.type}_{device.sn}_{record["component"]}_{time.time_ns()}.json')
                session['trace_file'] = trace_path.name
                last_percentage = 0

                async def transfer_progress(state, percentage):
                    nonlocal last_percentage
                    last_percentage = percentage
                    await progress(state, percentage)

                async def transfer(write, notifications):
                    stage('transferring')
                    await transfer_progress('transferring', 0)
                    await asyncio.wait_for(OtaTransfer(write, notifications, transfer_progress,
                                                       trace=trace).send(start, raw), 600)
                transfer_error = None
                try:
                    await client.exclusive(transfer, trace=trace)
                except Exception as error:
                    # The final reply may be lost to an MCU reboot. Verify, never reflash.
                    transfer_error = error
                    session['transfer_error_code'] = str(error) if isinstance(
                        error, CloudError) else 'ota_transport_failed'
                    session['transfer_error_type'] = type(error).__name__
                    trace('transfer_error', code=session['transfer_error_code'], type=type(error).__name__)
                finally:
                    session['last_acknowledged_percentage'] = last_percentage
                    private_write(trace_path, json.dumps({
                        'component': record['component'], 'model': record['model'],
                        'serial': record['serial'], 'start_hex': start.hex(),
                        **trace.snapshot()}, indent=2).encode())
                stage('verifying')
                await progress('verifying', last_percentage)
                try:
                    await self._verify(device, record)
                except CloudError as error:
                    session['verification_error_code'] = str(error)
                    if isinstance(transfer_error, CloudError):
                        raise transfer_error
                    if transfer_error is not None:
                        raise CloudError('ota_transport_failed') from None
                    raise
                manifest.update(installation_validated=True, installed_at=time.time())
                private_write((Path(folder) / manifest['filename']).with_suffix('.json'),
                              json.dumps(manifest, indent=2).encode())
                stage('installed')
                self.handler.last_data_time[address] = time.monotonic()
        except CloudError as error:
            session['error_code'] = str(error)
            stage('failed')
            raise
        except asyncio.CancelledError:
            stage('interrupted')
            raise
        except Exception:
            session['error_code'] = 'ota_transport_failed'
            stage('failed')
            raise CloudError('ota_transport_failed') from None
        finally:
            self.handler.firmware_busy.discard(address)

    @staticmethod
    def _file(folder, manifest, record, package):
        name = manifest.get('filename', '')
        if (not name or Path(name).name != name or manifest.get('target_serial') != record['serial']
                or manifest.get('model') != record['model']
                or manifest.get('version') != record['available_version'] or package.get('encrypted')):
            raise CloudError('firmware_identity_mismatch')
        raw = (Path(folder) / name).read_bytes()
        if (len(raw) != manifest['bytes'] or len(raw) != int(package['fileSize'])
                or hashlib.sha256(raw).hexdigest() != manifest['sha256']
                or hashlib.md5(raw).hexdigest() != package['fileMd5'].lower()):
            raise CloudError('firmware_integrity_failed')
        return raw

    async def _read(self, device, address, count):
        command = ReadHoldingRegisters(address, count)
        response = await (await self.handler.manager.perform(device.address, command))
        if (len(response) != command.response_size() or response[:3] != bytes((1, 3, count * 2))
                or not command.is_valid_response(response)):
            raise CloudError('ota_readback_invalid')
        body = command.parse_response(response)
        await self.handler.bus.put(ParserMessage(device, device.parse(address, body)))
        return body

    async def _current(self, device, record, minimum_charge=None):
        if record['component'] in ('arm', 'dsp'):
            parsed = device.parse(1100, await self._read(device, 1100, 51))
            if parsed.get('device_type') != 'AC60' or str(parsed.get('serial_number')) != device.sn:
                raise CloudError('firmware_identity_mismatch')
            return str(parsed.get(record['component'] + '_firmware', ''))
        slot = int(record['component'][-1]) - 1 if record['component'].startswith('pack') else 0
        mask = device.parse(6000, await self._read(device, 6000, 31)).get('connected_pack_mask', 0)
        if not mask & (1 << slot):
            raise CloudError('ota_pack_not_present')
        poller = self.handler.pack_pollers[device.address]
        try:
            parsed = await poller._read_slot(slot)
            if slot and parsed.get('battery_type', '') + str(parsed.get('pack_serial_number')) != record['serial']:
                raise CloudError('firmware_identity_mismatch')
            if parsed.get('battery_type') != record['model']:
                raise CloudError('firmware_identity_mismatch')
            if minimum_charge is not None and parsed.get('pack_battery_percent', -1) < minimum_charge:
                raise CloudError('ota_battery_below_20_percent')
            await self.handler.bus.put(ParserMessage(device, parsed))
            return str(parsed.get('pack_bms_firmware', ''))
        finally:
            if slot:
                await poller.publish(await poller._read_slot(0))

    async def _preflight(self, device, record):
        if not self.handler.manager.is_ready(device.address):
            raise CloudError('ota_device_offline')
        protocol = int.from_bytes((await self._read(device, 1, 16))[-2:], 'big')
        if not 2000 <= protocol < 2020:
            raise CloudError('unsupported_ota_protocol')
        settings = await self._read(device, 2000, 67)
        # BoolField maps any non-1 word to False; OTA requires explicit zero words.
        if settings[22:26] != b'\0\0\0\0':
            raise CloudError('ota_turn_off_ac_and_dc_outputs')
        home = device.parse(100, await self._read(device, 100, 50))
        if not 20 <= home.get('total_battery_percent', -1) <= 100:
            raise CloudError('ota_battery_below_20_percent')
        current = await self._current(device, record, minimum_charge=20)
        if not current or Decimal(current) != Decimal(record['installed_version']):
            raise CloudError('update_offer_changed_check_again')

    async def _verify(self, device, record):
        try:
            await asyncio.wait_for(self._verify_loop(device, record), self.verification_timeout)
        except asyncio.TimeoutError:
            raise CloudError('ota_installed_version_not_confirmed') from None

    async def _verify_loop(self, device, record):
        while True:
            await asyncio.sleep(3)
            if not self.handler.manager.is_ready(device.address):
                continue
            try:
                current = await self._current(device, record)
            except (BadConnectionError, BleakError, ModbusError, ParseError):
                continue
            if current and Decimal(current) == Decimal(record['available_version']):
                return
