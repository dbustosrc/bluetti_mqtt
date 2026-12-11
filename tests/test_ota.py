import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

import crcmod.predefined
from paho.mqtt.client import MQTTMessage
from bluetti_mqtt.bluetooth.client import BluetoothClient, ClientState
from bluetti_mqtt.bus import EventBus, FirmwareCommandMessage, ParserMessage
from bluetti_mqtt.cloud import CloudError
from bluetti_mqtt.core import AC60, ReadHoldingRegisters
from bluetti_mqtt.core.utils import modbus_crc
from bluetti_mqtt.device_handler import DeviceHandler
from bluetti_mqtt.firmware import FirmwareService
from bluetti_mqtt.mqtt_client import MQTTClient
from bluetti_mqtt.ota import OtaTrace, OtaTransfer, data_packet, start_command
from bluetti_mqtt.ota_installer import AC60Installer
from bluetti_mqtt.pack_polling import AC60PackPolling
from test_firmware import package
import test_firmware_components as components
from test_ac60 import registers, read_reply
from test_pack_polling import pack_body


class PacketTests(TestCase):
    def test_android_start_layout_and_xmodem_padding_crc_and_wrap(self):
        for module, slot, group in ((1, 0, 1), (2, 0, 1), (3, 0, 2), (7, 1, 2), (7, 2, 2)):
            frame = start_command(module, 207005, 46508, slot)
            self.assertEqual(frame[:7], bytes.fromhex('011002bc00060c'))
            # Android ProtocolParse.S: low word first, high word second, each BE.
            self.assertEqual(frame[7:-2], bytes.fromhex(
                '0001%04x%04x%04x002e%02x%02x' % (module, 207005 & 65535, 207005 >> 16, group, slot)))
            self.assertEqual(frame[-2:], modbus_crc(frame[:-2]).to_bytes(2, 'little'))
        raw = b'\x55' * (256 * 1024) + b'123456789'
        frame = data_packet(raw, 257)
        self.assertEqual(frame[:3], b'\x02\x01\xfe')
        self.assertEqual(frame[3:-2], b'123456789' + b'\x1a' * 1015)
        self.assertEqual(frame[-2:], crcmod.predefined.mkCrcFun('xmodem')(frame[3:-2]).to_bytes(2, 'big'))
        for module, slot in ((7, 0), (7, 3), (3, 1), (254, 0)):
            with self.assertRaises(CloudError):
                start_command(module, 103106, 100, slot)


class TransferTests(IsolatedAsyncioTestCase):
    async def test_fragmented_echo_nak_retry_eot_and_completion(self):
        queue, sent, progress = asyncio.Queue(), [], AsyncMock()
        start = start_command(2, 207005, 1100)
        echo = start[:6] + modbus_crc(start[:6]).to_bytes(2, 'little')
        retry = False
        async def write(raw):
            nonlocal retry
            sent.append(raw)
            if raw == start:
                for part in (echo[:1], echo[1:4], echo[4:] + b'C'):
                    queue.put_nowait(part)
            elif raw == b'\x04':
                queue.put_nowait(b'\x18\x18')
            elif not retry:
                retry = True
                queue.put_nowait(b'\x15')
            else:
                queue.put_nowait(b'\x06')
        await OtaTransfer(write, queue, progress, sleep=AsyncMock()).send(start, b'x' * 1100)
        self.assertEqual(sent[1], sent[2])
        self.assertEqual(sent[-1], b'\x04')
        self.assertEqual(len(sent), 5)
        self.assertEqual(progress.await_args.args, ('verifying', 90))

    async def test_reject_early_completion_and_bounded_naks_and_no_blind_timeout_retry(self):
        start = start_command(2, 207005, 4)
        for response, error, expected in ((b'\x18', 'unexpected_ota_reply', 2),
                                          (b'\x15', 'ota_packet_rejected', 11),
                                          (None, 'ota_reply_timeout', 1)):
            queue, sent = asyncio.Queue(), []
            async def write(raw):
                sent.append(raw)
                if response is not None:
                    queue.put_nowait(b'C' if raw == start else response)
            with self.assertRaisesRegex(CloudError, error):
                await OtaTransfer(write, queue, AsyncMock(), timeout=.01, sleep=AsyncMock()).send(start, b'test')
            self.assertEqual(len(sent), expected)
            self.assertNotIn(b'\x04', sent)

    async def test_bluetooth_operation_owns_queue_and_restores_legacy_notifications(self):
        char = SimpleNamespace(max_write_without_response_size=20, properties=['write'])
        backend = Mock(write_gatt_char=AsyncMock())
        backend.services.get_characteristic.return_value = char
        with patch('bluetti_mqtt.bluetooth.client.BleakClient', return_value=backend):
            client = BluetoothClient('test')
        client.state = ClientState.READY
        async def operation(write, queue):
            await write(b'x' * 47)
            client._notification_handler(0, b'C')
            self.assertEqual(await queue.get(), b'C')
            return 'done'
        trace = OtaTrace()
        request = asyncio.create_task(client.exclusive(operation, trace=trace))
        await asyncio.sleep(0)
        ordinary = ReadHoldingRegisters(100, 1)
        await client.perform_nowait(ordinary)
        await client._perform_command()
        self.assertEqual(await request, 'done')
        self.assertEqual([len(a.args[1]) for a in backend.write_gatt_char.await_args_list], [20, 20, 7])
        self.assertTrue(all(a.kwargs['response'] for a in backend.write_gatt_char.await_args_list))
        self.assertEqual([e['event'] for e in trace.events], ['gatt_write', 'gatt_ack'] * 3 + ['rx'])
        self.assertEqual(trace.events[-1]['hex'], '43')
        self.assertIs((await client.command_queue.get())[0], ordinary)
        self.assertIsNone(client.ota_notifications)
        self.assertIsNone(client.ota_trace)
        self.assertEqual(client.state, ClientState.DISCONNECTING)

    async def test_fragmented_variable_length_read_does_not_supply_an_embedded_ack(self):
        queue, sent = asyncio.Queue(), []
        start = start_command(2, 207005, 4)
        # Both ACK and C occur inside a late, valid Modbus read response.
        late = read_reply(b'\x06\x43' * 10)
        trace = OtaTrace()
        async def write(raw):
            sent.append(raw)
            if raw == start:
                for part in (late[:2], late[2:7], late[7:] + b'C'):
                    queue.put_nowait(part)
            else:
                queue.put_nowait(b'\x18' if raw == b'\x04' else b'\x06')
        await OtaTransfer(write, queue, AsyncMock(), sleep=AsyncMock(), trace=trace).send(start, b'test')
        self.assertEqual(len(sent), 3)
        self.assertEqual(next(e['hex'] for e in trace.events if e['event'] == 'prior_read'), late.hex())

    async def test_bad_crc_foreign_echo_and_unexpected_bytes_are_saved_and_rejected(self):
        start = start_command(2, 207005, 4)
        foreign = bytes.fromhex('011002bd0006')
        foreign += modbus_crc(foreign).to_bytes(2, 'little')
        for reply in (read_reply(b'\x00\x06')[:-1] + b'\xff', foreign, b'AT+NAME?\r'):
            with self.subTest(reply=reply.hex()):
                queue, trace, sent = asyncio.Queue(), OtaTrace(), []
                async def write(raw):
                    sent.append(raw)
                    queue.put_nowait(reply)
                with self.assertRaisesRegex(CloudError, 'unexpected_ota_reply'):
                    await OtaTransfer(write, queue, AsyncMock(), trace=trace).send(start, b'test')
                self.assertEqual(sent, [start])
                self.assertTrue(any(e['event'] == 'invalid_frame' for e in trace.events))

    async def test_partial_reply_timeout_preserves_bytes_without_retrying_start(self):
        queue, trace, sent = asyncio.Queue(), OtaTrace(), []
        async def write(raw):
            sent.append(raw)
            queue.put_nowait(b'\x01\x03\x04\x06')
        with self.assertRaisesRegex(CloudError, 'ota_reply_timeout'):
            await OtaTransfer(write, queue, AsyncMock(), timeout=.01, trace=trace).send(
                start_command(2, 207005, 4), b'test')
        self.assertEqual(len(sent), 1)
        self.assertEqual(trace.events[-1]['buffered_hex'], '01030406')

    async def test_gatt_fragments_wait_for_confirmation_before_next_write(self):
        gate, entered = asyncio.Event(), asyncio.Event()
        char = SimpleNamespace(max_write_without_response_size=20, properties=['write'])
        calls = []
        async def write_gatt(char, raw, response):
            self.assertTrue(response)
            calls.append(raw)
            if len(calls) == 1:
                entered.set()
                await gate.wait()
        backend = Mock(write_gatt_char=write_gatt)
        backend.services.get_characteristic.return_value = char
        with patch('bluetti_mqtt.bluetooth.client.BleakClient', return_value=backend):
            client = BluetoothClient('test')
        client.state = ClientState.READY
        async def operation(write, queue):
            await write(b'x' * 47)
        request = asyncio.create_task(client.exclusive(operation))
        await asyncio.sleep(0)
        worker = asyncio.create_task(client._perform_command())
        await entered.wait()
        self.assertEqual(len(calls), 1)
        gate.set()
        await worker
        await request
        self.assertEqual(list(map(len, calls)), [20, 20, 7])

    async def test_gatt_failure_records_unacknowledged_fragment_and_restores_queue(self):
        from bleak import BleakError
        char = SimpleNamespace(max_write_without_response_size=20, properties=['write'])
        backend = Mock(write_gatt_char=AsyncMock(side_effect=BleakError('fixture')))
        backend.services.get_characteristic.return_value = char
        with patch('bluetti_mqtt.bluetooth.client.BleakClient', return_value=backend):
            client = BluetoothClient('test')
        client.state = ClientState.READY
        trace = OtaTrace()
        async def operation(write, queue):
            client._notification_handler(0, b'\x01\x90\x02')
            client._notification_handler(0, b'\xcd\xc1')
            await write(b'x' * 47)
        request = asyncio.create_task(client.exclusive(operation, trace=trace))
        await asyncio.sleep(0)
        await client._perform_command()
        with self.assertRaises(BleakError):
            await request
        self.assertEqual([e['hex'] for e in trace.events if e['event'] == 'rx'], ['019002', 'cdc1'])
        self.assertEqual(trace.events[-1]['event'], 'gatt_write')
        self.assertIsNone(client.ota_trace)
        self.assertEqual(client.state, ClientState.DISCONNECTING)


class TraceTests(TestCase):
    def test_bounded_trace_reports_dropped_events(self):
        trace = OtaTrace(limit=2)
        for value in ('43', '06', '18'):
            trace('rx', hex=value)
        self.assertEqual(trace.snapshot()['dropped_events'], 1)
        self.assertEqual([e['hex'] for e in trace.snapshot()['events']], ['06', '18'])


class UpdateTests(IsolatedAsyncioTestCase):
    async def test_native_update_discovery_install_commands_retention_and_state(self):
        bus, device, broker = EventBus(), AC60('test', '66666666'), AsyncMock()
        mqtt = MQTTClient(bus, 'broker', 'normal', firmware_enabled=True)
        mqtt.devices.append(device)
        await mqtt._init_device(device, broker)
        configs = {a[0]: json.loads(kw['payload']) for a, kw in broker.publish.await_args_list}
        for key in ('arm', 'dsp', 'bms', 'pack2', 'pack3'):
            cfg = configs[f'homeassistant/update/66666666_firmware_update_{key}/config']
            self.assertEqual(cfg['device_class'], 'firmware')
            self.assertEqual(cfg['entity_category'], 'config')
            self.assertNotIn('expire_after', cfg)
            self.assertEqual(len(cfg['availability']), 1)
            command = MQTTMessage(topic=cfg['command_topic'].encode())
            for retained, payload in ((True, b'INSTALL'), (False, b'PRESS'), (False, b'ON')):
                command.retain, command.payload = retained, payload
                await mqtt._handle_command(command)
                self.assertTrue(bus.queue is None or bus.queue.empty())
            command.retain, command.payload = False, b'INSTALL'
            await mqtt._handle_command(command)
            event = await bus.queue.get()
            self.assertIsInstance(event, FirmwareCommandMessage)
            self.assertEqual(event.action, 'firmware_install_' + key)
            status = configs[f'homeassistant/sensor/66666666_firmware_status_{key}/config']
            self.assertTrue({'preparing', 'transferring', 'verifying', 'installed'} <= set(status['options']))
        self.assertIn('installed', configs['homeassistant/sensor/66666666_firmware_download_status/config']['options'])
        broker.reset_mock()
        state = {'installed_version': '2070.03', 'latest_version': '2070.05', 'in_progress': True,
                 'update_percentage': 40}
        await mqtt._handle_message(broker, ParserMessage(device, {'firmware_update_dsp': state}))
        self.assertEqual(json.loads(broker.publish.await_args.kwargs['payload']), state)
        self.assertTrue(broker.publish.await_args.kwargs['retain'])

    async def test_startup_and_daily_check_coalesce_without_install_or_download(self):
        with tempfile.TemporaryDirectory() as folder:
            options = Path(folder) / 'options.json'
            options.write_text(json.dumps({'bluetti_username': 'a@example.invalid', 'bluetti_password': 'fixture'}))
            service, device = FirmwareService(EventBus(), options, 1), AC60('test', '66666666')
            helper = components.ComponentServiceTests()
            await helper.populate(service, device)
            self.assertEqual(service.queue.qsize(), 1)
            self.assertEqual((await service.queue.get()).action, 'firmware_check')
            await helper.populate(service, device)
            self.assertTrue(service.queue.empty())
            service.last_check[device.address] -= 86401
            await helper.populate(service, device)
            self.assertEqual(service.queue.qsize(), 1)
            self.assertEqual((await service.queue.get()).action, 'firmware_check')

    async def test_checked_offer_installs_only_requested_component_and_surfaces_preflight_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            options = Path(folder) / 'options.json'
            options.write_text(json.dumps({'bluetti_username': 'a@example.invalid', 'bluetti_password': 'fixture',
                                          'firmware_download_directory': folder}))
            class Cloud:
                def __init__(self, settings):
                    pass
                def check_targets(self, targets):
                    return [{**t, 'versions': [package()] if t['model'] == 'AC60' else []} for t in targets]
                def download(self, p, **kwargs):
                    return {'filename': 'fixture.bin'}
            installer = AsyncMock(side_effect=CloudError('ota_turn_off_ac_and_dc_outputs'))
            service = FirmwareService(EventBus(), options, 1, Cloud, installer=installer)
            device = AC60('test', '66666666')
            await components.ComponentServiceTests().populate(service, device)
            await service._perform(FirmwareCommandMessage(device, 'firmware_check'))
            await service._perform(FirmwareCommandMessage(device, 'firmware_install_dsp'))
            installer.assert_awaited_once()
            record = next(r for r in service.catalog[device.address] if r['component'] == 'dsp')
            self.assertEqual(record['installed_version'], '2070.03')
            self.assertFalse(record['in_progress'])
            self.assertEqual(record['error_code'], 'ota_turn_off_ac_and_dc_outputs')
            installer.side_effect = None
            await service._perform(FirmwareCommandMessage(device, 'firmware_install_dsp'))
            self.assertEqual(record['installed_version'], '2070.03')  # prior snapshot isn't mutated
            record = next(r for r in service.catalog[device.address] if r['component'] == 'dsp')
            self.assertEqual(record['installed_version'], '2070.05')
            self.assertEqual(record['status'], 'installed')


class InstallerTests(IsolatedAsyncioTestCase):
    async def test_five_components_full_transfer_and_real_register_version_readback(self):
        for key, module, slot, current, latest in (('arm', 1, 0, 207104, 207105),
                ('dsp', 2, 0, 207003, 207005), ('bms', 3, 0, 103007, 103008),
                ('pack2', 7, 1, 103105, 103106), ('pack3', 7, 2, 103105, 103106)):
            with self.subTest(component=key), tempfile.TemporaryDirectory() as folder:
                device = AC60('test', '123')
                handler = DeviceHandler(['test'], 15, EventBus())
                selected, version, wire = 0, current, []
                async def perform(address, cmd):
                    nonlocal selected
                    future = asyncio.get_running_loop().create_future()
                    if hasattr(cmd, 'address'):
                        self.assertEqual(cmd.address, 7000)
                        selected = cmd.value
                        response = bytes(cmd)
                    else:
                        start, count = cmd.starting_address, cmd.quantity
                        if start == 1:
                            body = registers(1, count, {16: 2002})
                        elif start == 2000:
                            body = registers(2000, count, {})
                        elif start == 100:
                            body = registers(100, count, {100: 2300, 102: 80})
                        elif start == 6000:
                            body = registers(6000, count, {6001: 3, 6002: 7})
                        elif start == 1100:
                            body = bytearray(registers(1100, count, {1107: 123, 1112: 2,
                                1113: 1, 1114: (version if module == 1 else 207104) & 65535,
                                1115: (version if module == 1 else 207104) >> 16,
                                1116: 2, 1117: (version if module == 2 else 207003) & 65535,
                                1118: (version if module == 2 else 207003) >> 16}))
                            body[2:14] = pack_body(0)[2:14]
                        else:
                            self.assertEqual(start, 6100)
                            body = pack_body(selected)[:count * 2]
                            value = version if selected == slot else 103007
                            body[148:154] = registers(6174, 3, {6174: 3 if selected == 0 else 7,
                                6175: value & 65535, 6176: value >> 16})
                        response = read_reply(bytes(body))
                    future.set_result(response)
                    return future
                async def exclusive(operation, trace=None):
                    nonlocal version
                    queue = asyncio.Queue()
                    async def write(raw):
                        nonlocal version
                        wire.append(raw)
                        if raw[:2] == b'\x01\x10':
                            queue.put_nowait(b'C')
                        elif raw == b'\x04':
                            version = latest
                            queue.put_nowait(b'\x18')
                        else:
                            queue.put_nowait(b'\x06')
                    await operation(write, queue)
                handler.manager = SimpleNamespace(is_ready=lambda a: True, perform=perform,
                    clients={'test': SimpleNamespace(exclusive=exclusive)})
                handler.pack_pollers['test'] = AC60PackPolling(device,
                    lambda c: self.exchange(perform, c), AsyncMock(), sleep=AsyncMock())
                record = {'component': key, 'module': module, 'model': 'B80' if slot else 'AC60',
                    'serial': 'B80' + str(111 + slot) if slot else 'AC60123',
                    'installed_version': f'{current // 100}.{current % 100:02}',
                    'available_version': f'{latest // 100}.{latest % 100:02}'}
                raw = b'fixture' * 200
                p = {**package(raw), 'version': str(latest), 'firmwareType': module}
                manifest = {'filename': 'fixture.bin', 'target_serial': record['serial'],
                    'model': record['model'], 'version': record['available_version'],
                    'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
                Path(folder, 'fixture.bin').write_bytes(raw)
                with patch('bluetti_mqtt.ota_installer.asyncio.sleep', new=AsyncMock()):
                    await AC60Installer(handler)(device, record, p, manifest, Path(folder), AsyncMock())
                self.assertEqual(wire[0], start_command(module, latest, len(raw), slot))
                self.assertEqual(wire[-1], b'\x04')
                self.assertFalse(handler.firmware_busy)
                self.assertEqual(selected, 0)
                self.assertTrue(json.loads(Path(folder, 'fixture.json').read_text())['installation_validated'])
                self.assertEqual(json.loads(Path(folder, 'ota_AC60_123.json').read_text())['stage'], 'installed')
                journal = json.loads(Path(folder, 'ota_AC60_123.json').read_text())
                trace = json.loads(Path(folder, journal['trace_file']).read_text())
                self.assertEqual(trace['component'], key)
                self.assertEqual(trace['start_hex'], wire[0].hex())
                self.assertTrue(any(e['event'] == 'reply' for e in trace['events']))
                self.assertEqual(journal['last_acknowledged_percentage'], 90)

    async def exchange(self, perform, command):
        return await (await perform('test', command))

    def fixture(self):
        device = AC60('test', '66666666')
        handler = SimpleNamespace(firmware_busy=set(), firmware_locks={}, last_data_time={}, bus=EventBus())
        handler.manager = SimpleNamespace(is_ready=lambda a: True, clients={})
        return device, handler, AC60Installer(handler, verification_timeout=.01)

    async def test_preflight_never_toggles_outputs_and_blocks_active_or_low_charge(self):
        device, handler, installer = self.fixture()
        protocol, outputs, home = (2002).to_bytes(2, 'big') * 16, bytearray(134), bytearray(100)
        home[4:6] = (80).to_bytes(2, 'big')
        outputs[22:24] = b'\x00\x01'
        installer._read = AsyncMock(side_effect=lambda d, a, n: {1: protocol, 2000: bytes(outputs), 100: bytes(home)}[a])
        installer._current = AsyncMock(return_value='2070.03')
        record = {'component': 'dsp', 'installed_version': '2070.03'}
        with self.assertRaisesRegex(CloudError, 'turn_off'):
            await installer._preflight(device, record)
        installer._current.assert_not_awaited()
        outputs[22:24] = b'\xff\xff'
        with self.assertRaisesRegex(CloudError, 'turn_off'):
            await installer._preflight(device, record)
        outputs[22:24] = b'\x00\x00'
        home[4:6] = (19).to_bytes(2, 'big')
        with self.assertRaisesRegex(CloudError, 'below_20'):
            await installer._preflight(device, record)
        home[4:6] = (80).to_bytes(2, 'big')
        await installer._preflight(device, record)
        installer._current.assert_awaited_once()

    async def test_file_tamper_cannot_reach_ble_and_failure_releases_polling_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            device, handler, installer = self.fixture()
            Path(folder, 'fixture.bin').write_bytes(b'tampered')
            record = {'component': 'dsp', 'model': 'AC60', 'serial': 'AC6066666666', 'module': 2,
                      'installed_version': '2070.03', 'available_version': '2070.05'}
            manifest = {'filename': 'fixture.bin', 'target_serial': record['serial'], 'model': 'AC60',
                        'version': '2070.05', 'bytes': 4, 'sha256': hashlib.sha256(b'test').hexdigest()}
            installer._preflight = AsyncMock()
            with self.assertRaisesRegex(CloudError, 'integrity'):
                await installer(device, record, package(b'test'), manifest, Path(folder), AsyncMock())
            installer._preflight.assert_not_awaited()
            self.assertFalse(handler.firmware_busy)
            self.assertFalse(handler.firmware_locks['test'].locked())
            self.assertEqual(json.loads(Path(folder, 'ota_AC60_66666666.json').read_text())['stage'], 'failed')

    async def test_transfer_progress_does_not_substitute_for_fresh_installed_version(self):
        device, handler, installer = self.fixture()
        installer._current = AsyncMock(return_value='2070.03')
        with patch('bluetti_mqtt.ota_installer.asyncio.sleep', new=AsyncMock()):
            # Yield explicitly so the short verification deadline can fire.
            async def old_version(*args):
                await asyncio.get_running_loop().run_in_executor(None, lambda: None)
                return '2070.03'
            installer._current.side_effect = old_version
            with self.assertRaisesRegex(CloudError, 'not_confirmed'):
                await installer._verify(device, {'available_version': '2070.05'})
            installer._current.side_effect = None
            installer._current.return_value = '2070.05'
            await installer._verify(device, {'available_version': '2070.05'})

    async def test_failed_transfer_keeps_exact_trace_and_both_error_causes(self):
        with tempfile.TemporaryDirectory() as folder:
            device, handler, installer = self.fixture()
            record = {'component': 'pack3', 'module': 7, 'model': 'B80', 'serial': 'B80123',
                      'installed_version': '1031.05', 'available_version': '1031.06'}
            installer._file = Mock(return_value=b'fixture')
            installer._preflight = AsyncMock()
            installer._verify = AsyncMock(side_effect=CloudError('ota_installed_version_not_confirmed'))
            async def exclusive(operation, trace=None):
                queue = asyncio.Queue()
                async def write(raw):
                    trace('rx', hex='019002')
                    queue.put_nowait(b'\x01\x90\x02')
                    trace('rx', hex='cdc1')
                    # Complete a Modbus exception across notification boundaries.
                    queue.put_nowait(b'\xcd\xc1')
                await operation(write, queue)
            handler.manager.clients['test'] = SimpleNamespace(exclusive=exclusive)
            progress = AsyncMock()
            with self.assertRaisesRegex(CloudError, 'ota_device_rejected'):
                await installer(device, record, {'version': '103106'}, {}, Path(folder), progress)
            journal = json.loads(Path(folder, 'ota_AC60_66666666.json').read_text())
            self.assertEqual(journal['stage'], 'failed')
            self.assertEqual(journal['transfer_error_code'], 'ota_device_rejected')
            self.assertEqual(journal['verification_error_code'], 'ota_installed_version_not_confirmed')
            trace = json.loads(Path(folder, journal['trace_file']).read_text())
            self.assertEqual([e['hex'] for e in trace['events'] if e['event'] == 'rx'], ['019002', 'cdc1'])
            self.assertIn((('verifying', 0),), [(a.args,) for a in progress.await_args_list])
            self.assertFalse(handler.firmware_busy)

    async def test_control_commands_do_not_wait_on_busy_ota_or_reach_device(self):
        handler = DeviceHandler(['test'], 15, EventBus())
        handler.firmware_busy.add('test')
        handler._handle_command = AsyncMock()
        with self.assertLogs(level='WARNING'):
            await handler.handle_command(SimpleNamespace(device=AC60('test', '66666666')))
        handler._handle_command.assert_not_awaited()
