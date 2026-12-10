import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from paho.mqtt.client import MQTTMessage
from bluetti_mqtt.bus import EventBus, FirmwareCommandMessage, ParserMessage
from bluetti_mqtt.cloud import BluettiCloud, CloudError
from bluetti_mqtt.core import AC60
from bluetti_mqtt.firmware import FirmwareService
from bluetti_mqtt.mqtt_client import MQTTClient
from test_firmware import config, package


def targets():
    return [{'model': 'AC60', 'sn': 'AC601234567890', 'firmwareVers': [
                {'firmwareId': k, 'ver': v} for k, v in ((1, 207104), (2, 207003), (3, 103007))]},
            {'model': 'B80', 'sn': 'B801234567890', 'masterDeviceModel': 'AC60',
             'firmwareVers': [{'firmwareId': 7, 'ver': 103105}]}]


class ComponentCloudTests(TestCase):
    def test_batch_matches_by_identity_even_when_server_reorders_results(self):
        with tempfile.TemporaryDirectory() as folder:
            def request(method, url, headers, body=None, **kwargs):
                self.assertEqual(json.loads(body), targets())
                return json.dumps({'code': 0, 'data': [
                    {'model': t['model'], 'sn': t['sn'], 'versions': []} for t in reversed(targets())]}).encode(), {}
            cloud = BluettiCloud(config(folder), request)
            cloud._token = 'synthetic'
            result = cloud.check_targets(targets())
            self.assertEqual([r['sn'] for r in result], [r['sn'] for r in targets()])
            for data in ([{'model': 'B80', 'sn': 'B801234567890', 'versions': []}] * 2,
                         [{'model': t['model'], 'sn': 'AC609999999999', 'versions': []} for t in targets()]):
                cloud._request = lambda *a, **kw: (json.dumps({'code': 0, 'data': data}).encode(), {})
                with self.assertRaisesRegex(CloudError, 'identity_mismatch'):
                    cloud.check_targets(targets())
            bad = targets()
            bad[1].pop('masterDeviceModel')
            with self.assertRaisesRegex(CloudError, 'invalid_master_model'):
                cloud.check_targets(bad)
            cloud._request = lambda *a, **kw: (json.dumps({'code': 0, 'data': [
                {'model': t['model'], 'sn': t['sn'], 'versions': [{**package(), 'sn': 'AC609999999999'}]}
                for t in targets()]}).encode(), {})
            with self.assertRaisesRegex(CloudError, 'identity_mismatch'):
                cloud.check_targets(targets())

    def test_component_downloads_bind_model_serial_and_version_family(self):
        with tempfile.TemporaryDirectory() as folder:
            raw = b'component-fixture'
            cloud = BluettiCloud(config(folder), lambda *a, **kw: (raw, {}))
            for model, module, current, latest in (('AC60', 1, 207104, 207105),
                    ('AC60', 3, 103007, 103008), ('B80', 7, 103105, 103106)):
                p = {**package(raw), 'firmwareType': module, 'version': str(latest)}
                serial = model + '1234567890'
                manifest = cloud.download(p, model=model, serial=serial, current_version=current)
                self.assertEqual(manifest['target_serial'], serial)
                self.assertEqual(manifest['model'], model)
                self.assertEqual((Path(folder) / manifest['filename']).read_bytes(), raw)
                if os.name != 'nt':
                    self.assertEqual((Path(folder) / manifest['filename']).stat().st_mode & 0o777, 0o600)
                for change in ({'version': '999999'}, {'version': str(current)}, {'encrypted': True},
                               {'sn': 'B809999999999'}, {'model': 'AC300'}):
                    with self.assertRaises(CloudError):
                        cloud.download({**p, **change}, model=model, serial=serial, current_version=current)
            with self.assertRaises(CloudError):
                cloud.download({**package(raw), 'firmwareType': 7, 'version': '103106'},
                               model='B80', current_version=103105)


class ComponentServiceTests(IsolatedAsyncioTestCase):
    async def populate(self, service, device):
        await service.observe(ParserMessage(device, {'arm_firmware': '2071.04', 'dsp_firmware': '2070.03'}))
        await service.observe(ParserMessage(device, {'connected_pack_mask': 7}))
        for slot, model, serial, version in ((1, 'AC60', 66666666, '1030.07'),
                (2, 'B80', 1234567890, '1031.06'), (3, 'B80', 9876543210, '1031.05')):
            await service.observe(ParserMessage(device, {'pack_num': slot, 'battery_type': model,
                'pack_serial_number': serial, 'pack_bms_firmware': version,
                'pack_soh': 95, 'pack_temperature': 22}))

    async def test_all_downloads_separate_b80_and_leave_current_pack_without_offer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'options.json'
            path.write_text(json.dumps({'bluetti_username': 'test@example.invalid', 'bluetti_password': 'fixture',
                                       'firmware_download_directory': folder}))
            seen, downloads = [], []
            class Client:
                def __init__(self, settings):
                    pass
                def check_targets(self, requests):
                    seen.extend(requests)
                    return [{'model': t['model'], 'sn': t['sn'], 'versions': (
                        [package()] if t['model'] == 'AC60' else
                        [{**package(), 'firmwareType': 7, 'version': '103106'}]
                        if t['sn'].endswith('9876543210') else [])} for t in requests]
                def download(self, item, **identity):
                    downloads.append(identity)
                    return {'filename': identity['model'] + '.bin', 'version': item['version']}
            service = FirmwareService(EventBus(), path, 1, Client)
            device = AC60('test', '66666666')
            await self.populate(service, device)
            await service._perform(FirmwareCommandMessage(device, 'firmware_download_all'))
            self.assertEqual(len(seen), 3)
            self.assertEqual(seen[1]['masterDeviceModel'], 'AC60')
            self.assertEqual([(d['model'], d['serial'], d['current_version']) for d in downloads],
                [('AC60', 'AC6066666666', 207003), ('B80', 'B809876543210', 103105)])
            states = {r['component']: r for r in service.catalog[device.address]}
            self.assertEqual(states['pack2']['status'], 'no_update_offered')
            self.assertEqual(states['pack3']['status'], 'downloaded')
            self.assertEqual(states['arm']['installed_version'], '2071.04')

    async def test_absent_and_stale_packs_are_not_queried_as_current(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'options.json'
            path.write_text('{}')
            service = FirmwareService(EventBus(), path, 1)
            device = AC60('test', '66666666')
            await self.populate(service, device)
            service.presence[device.address] = (3, time.monotonic())
            service.packs[device.address][2]['seen'] -= 46
            requests, records = service._targets(device, 'AC6066666666')
            self.assertEqual(len(requests), 1)
            states = {r['component']: r['status'] for r in records}
            self.assertEqual(states['pack2'], 'unavailable')
            self.assertEqual(states['pack3'], 'not_present')
            service.seen[device.address][1] -= 46
            with self.assertRaisesRegex(CloudError, 'waiting_for_firmware_versions'):
                service._targets(device, 'AC6066666666')

    async def test_partial_download_failure_preserves_other_component_success(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'options.json'
            path.write_text(json.dumps({'bluetti_username': 'test@example.invalid',
                'bluetti_password': 'fixture', 'firmware_download_directory': folder}))
            class Client:
                def __init__(self, settings):
                    pass
                def check_targets(self, requests):
                    return [{'model': t['model'], 'sn': t['sn'], 'versions': (
                        [package()] if t['model'] == 'AC60' else
                        [{**package(), 'firmwareType': 7, 'version': '103106'}])} for t in requests]
                def download(self, item, **identity):
                    if identity['model'] == 'B80':
                        raise CloudError('firmware_integrity_failed')
                    return {'filename': 'verified-dsp.bin', 'version': '2070.05'}
            service = FirmwareService(EventBus(), path, 1, Client)
            device = AC60('test', '66666666')
            await self.populate(service, device)
            await service._perform(FirmwareCommandMessage(device, 'firmware_download_all'))
            records = {r['component']: r for r in service.catalog[device.address]}
            self.assertEqual(records['dsp']['status'], 'downloaded')
            self.assertEqual(records['pack2']['status'], 'no_update_offered')
            self.assertEqual(records['pack3']['status'], 'error')
            messages = []
            while not service.bus.queue.empty():
                messages.append(await service.bus.queue.get())
            final = messages[-1].parsed
            self.assertEqual(final['firmware_download_status'], 'error')
            self.assertEqual(final['firmware_details']['downloads'][0]['filename'], 'verified-dsp.bin')

    async def test_export_is_private_offline_and_excludes_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'options.json'
            path.write_text(json.dumps({'firmware_download_directory': folder}))
            factory = AsyncMock()
            service = FirmwareService(EventBus(), path, 1, factory)
            device = AC60('test', '66666666')
            await self.populate(service, device)
            await service.observe(ParserMessage(device, {'pack_num': 2, 'pack_soh': 95,
                'password': 'never-export', 'token': 'never-export', 'pack_temperature': 22}))
            with patch('bluetti_mqtt.reports.version', return_value='test-version'):
                await service._perform(FirmwareCommandMessage(device, 'diagnostics_export'))
            factory.assert_not_called()
            files = list((Path(folder) / 'diagnostics').glob('*.json'))
            self.assertEqual(len(files), 1)
            raw = files[0].read_text()
            self.assertNotIn('never-export', raw)
            report = json.loads(raw)
            self.assertEqual(report['station']['reported_serial'], 'AC6066666666')
            self.assertGreaterEqual(len(report['samples']), 3)
            self.assertTrue(all('sampled_at' in s for s in report['samples']))
            self.assertNotIn('options', report)

    async def test_new_commands_use_firmware_bus_without_device_writes(self):
        device, bus, broker = AC60('test', '66666666'), EventBus(), AsyncMock()
        mqtt = MQTTClient(bus, 'broker', 'normal', firmware_enabled=True)
        mqtt.devices.append(device)
        await mqtt._init_device(device, broker)
        configs = {a[0]: json.loads(kw['payload']) for a, kw in broker.publish.await_args_list}
        for action in ('firmware_download_all', 'firmware_download_arm', 'firmware_download_bms',
                       'firmware_download_pack2', 'firmware_download_pack3', 'diagnostics_export'):
            self.assertIn(f'homeassistant/button/66666666_{action}/config', configs)
            message = MQTTMessage(topic=f'bluetti/command/AC60-66666666/{action}'.encode())
            message.payload, message.retain = b'PRESS', True
            await mqtt._handle_command(message)
            self.assertTrue(bus.queue is None or bus.queue.empty())
            message.retain = False
            await mqtt._handle_command(message)
            queued = await bus.queue.get()
            self.assertIsInstance(queued, FirmwareCommandMessage)
            self.assertEqual(queued.action, action)
        for key in ('arm', 'dsp', 'bms', 'pack2', 'pack3'):
            field = configs[f'homeassistant/sensor/66666666_firmware_status_{key}/config']
            self.assertNotIn('expire_after', field)
            self.assertEqual(field['json_attributes_topic'], f'bluetti/state/AC60-66666666/firmware_details_{key}')
