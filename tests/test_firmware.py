import asyncio
import hashlib
import json
from pathlib import Path
from email.parser import BytesParser
from email.policy import default
import tempfile
import threading
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from paho.mqtt.client import MQTTMessage
from bluetti_mqtt.bus import EventBus, FirmwareCommandMessage, ParserMessage
from bluetti_mqtt.cloud import BluettiCloud, CloudError, FirmwareConfig, LOGIN, login_form
from bluetti_mqtt.core import AC60
from bluetti_mqtt.firmware import FirmwareService
from bluetti_mqtt.mqtt_client import MQTTClient


def config(directory, **extra):
    return FirmwareConfig({'bluetti_username': 'test@example.invalid', 'bluetti_password': 'synthetic-test-only-ñ',
                           'bluetti_country': 'EC', 'firmware_download_directory': str(directory), **extra})


def package(data=b'synthetic-firmware-fixture'):
    return {'firmwareType': 2, 'firmwareId': 'fixture', 'version': '207005',
            'fileSize': str(len(data)), 'fileMd5': hashlib.md5(data).hexdigest(),
            'encrypted': False, 'downloadUrl': 'https://oss.bluettipower.com/fixture.bin'}


def parse_form(body, content_type):
    message = BytesParser(policy=default).parsebytes(
        ('Content-Type: ' + content_type + '\r\n\r\n').encode() + body)
    return {part.get_param('name', header='content-disposition'): part.get_content()
            for part in message.iter_parts()}


class CloudTests(TestCase):
    def test_web_form_preserves_password_and_normalizes_email(self):
        body, content_type = login_form('Test@Example.invalid', 'synthetic-test-only-ñ')
        fields = parse_form(body, content_type)
        self.assertEqual(fields, {'username': 'test@example.invalid',
            'password': '7793B2AA74CB17C49D84B47B6086C389A8C9C4C92BD11BEFAE3687D51EB12016'})
        self.assertNotIn('synthetic-test-only', body.decode())
        with self.assertRaisesRegex(CloudError, 'invalid_username'):
            login_form('test\r\ninjection', 'synthetic')

    def test_login_catalog_token_refresh_and_no_secret_download_headers(self):
        with tempfile.TemporaryDirectory() as folder:
            data = b'synthetic-firmware-fixture'
            calls = []
            def request(method, url, headers, body=None, limit=None):
                calls.append((method, url, dict(headers), body))
                if url == LOGIN:
                    form = parse_form(body, headers['Content-Type'])
                    self.assertNotIn('synthetic-test-only-ñ', body.decode())
                    self.assertEqual(form['username'], 'test@example.invalid')
                    self.assertEqual(set(form), {'username', 'password'})
                    self.assertEqual(headers['x-os-ver'], '3131')
                    self.assertEqual(url, 'https://gwpry.bluettipower.com/accessToken')
                    self.assertNotIn('Authorization', headers)
                    return json.dumps({'code': 0, 'data': {'token': 'test-session-token'}}).encode(), {}
                if method == 'GET':
                    self.assertEqual(headers, {'Accept': 'application/octet-stream'})
                    return data, {}
                self.assertEqual(headers['Authorization'], 'test-session-token')
                self.assertEqual(json.loads(body)[0]['sn'], 'AC602316000856998')
                if len([v for v in calls if v[0] == 'POST' and v[1] != LOGIN]) == 1:
                    return b'{"code":801,"data":null}', {}
                return json.dumps({'code': 0, 'data': [{'sn': 'AC602316000856998',
                    'model': 'AC60', 'versions': [package(data)]}]}).encode(), {}
            client = BluettiCloud(config(folder), request)
            offered = client.check('AC602316000856998', {1: 207104, 2: 207003, 3: 103007})
            manifest = client.download(offered[0])
            self.assertEqual(manifest['version'], '2070.05')
            self.assertEqual((Path(folder) / manifest['filename']).read_bytes(), data)
            metadata = (Path(folder) / manifest['filename']).with_suffix('.json').read_text()
            self.assertNotIn('session-token', metadata)
            self.assertNotIn('example.invalid', metadata)
            self.assertFalse(manifest['installation_validated'])
            self.assertEqual(sum(v[1] == LOGIN for v in calls), 2)

    def test_bad_authentication_is_one_attempt_and_error_is_redacted(self):
        calls = []
        def request(*args):
            calls.append(args)
            return b'{"code":999,"message":"do-not-reflect-secret","data":null}', {}
        with tempfile.TemporaryDirectory() as folder:
            client = BluettiCloud(config(folder), request)
            with self.assertRaisesRegex(CloudError, '^authentication_failed$'):
                client.check('AC6066666666', {1: 207104, 2: 207003, 3: 103007})
            self.assertEqual(len(calls), 1)

    def test_wrong_identity_missing_versions_and_untrusted_packages(self):
        with tempfile.TemporaryDirectory() as folder:
            request = lambda *a, **kw: (b'{"code":0,"data":[{"sn":"other","model":"AC60","versions":[]}]}', {})
            client = BluettiCloud(config(folder), request)
            client._token = 'test-token'
            with self.assertRaisesRegex(CloudError, 'identity_mismatch'):
                client.check('AC6066666666', {1: 207104, 2: 207003, 3: 103007})
            with self.assertRaisesRegex(CloudError, 'waiting_for_firmware_versions'):
                client.check('AC6066666666', {2: 207003})
            for change in ({'firmwareType': 1}, {'encrypted': True}, {'version': '900100'},
                           {'downloadUrl': 'http://oss.bluettipower.com/f'},
                           {'downloadUrl': 'https://localhost/f'}, {'fileSize': 0}):
                with self.assertRaises(CloudError):
                    client.download({**package(), **change})
            client._request = lambda *a, **kw: (b'wrong-file', {})
            with self.assertRaisesRegex(CloudError, 'integrity_failed'):
                client.download(package())
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_settings_environment_and_no_credentials_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'options.json'
            path.write_text('{}')
            self.assertFalse(FirmwareConfig.load(path).configured)
            with patch.dict('os.environ', {'BLUETTI_CLOUD_USERNAME': 'test@example.invalid',
                                          'BLUETTI_CLOUD_PASSWORD': 'test-password'}):
                self.assertTrue(FirmwareConfig.load(path).configured)
            with self.assertRaises(CloudError):
                FirmwareConfig({'firmware_original_serial': 'AC30012345'})
            path.write_text(json.dumps({'firmware_original_serial': 'AC602316000856998'}))
            with patch.dict('os.environ', {'BLUETTI_FIRMWARE_ORIGINAL_SERIAL': 'AC601234567890'}):
                self.assertEqual(FirmwareConfig.load(path).original_serial, 'AC601234567890')
            with patch.dict('os.environ', {'BLUETTI_FIRMWARE_ORIGINAL_SERIAL': ''}):
                self.assertEqual(FirmwareConfig.load(path).original_serial, '')

    def test_home_assistant_options_file_supplies_all_firmware_settings_without_environment(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict('os.environ', {}, clear=True):
            path = Path(folder) / 'options.json'
            values = {'bluetti_username': 'test@example.invalid', 'bluetti_password': 'fixture with spaces',
                      'bluetti_country': 'EC', 'firmware_original_serial': 'AC601234567890',
                      'firmware_download_directory': str(Path(folder).resolve() / 'firmware'),
                      'mqtt_host': 'broker', 'poll_sec': 15}
            path.write_text(json.dumps(values))
            settings = FirmwareConfig.load(path)
            self.assertTrue(settings.configured)
            self.assertEqual(settings.username, values['bluetti_username'])
            self.assertEqual(settings.password, values['bluetti_password'])
            self.assertEqual(settings.country, 'EC')
            self.assertEqual(settings.original_serial, values['firmware_original_serial'])
            self.assertEqual(settings.directory, Path(values['firmware_download_directory']))


class FirmwareServiceTests(IsolatedAsyncioTestCase):
    async def test_buttons_route_only_to_firmware_bus_and_retain_is_ignored(self):
        bus = EventBus()
        device = AC60('test', '66666666')
        mqtt = MQTTClient(bus, 'broker', 'normal', firmware_enabled=True)
        mqtt.devices.append(device)
        broker = AsyncMock()
        await mqtt._init_device(device, broker)
        configs = {a[0]: json.loads(kw['payload']) for a, kw in broker.publish.await_args_list}
        for action in ('firmware_check', 'firmware_download'):
            value = configs[f'homeassistant/button/66666666_{action}/config']
            self.assertEqual(value['payload_press'], 'PRESS')
            self.assertNotIn('state_topic', value)
            msg = MQTTMessage(topic=f'bluetti/command/AC60-66666666/{action}'.encode())
            for retain, payload in ((True, b'PRESS'), (False, b'ON')):
                msg.retain, msg.payload = retain, payload
                await mqtt._handle_command(msg)
                self.assertTrue(bus.queue is None or bus.queue.empty())
            msg.retain, msg.payload = False, b'PRESS'
            await mqtt._handle_command(msg)
            event = await bus.queue.get()
            self.assertIsInstance(event, FirmwareCommandMessage)
            self.assertEqual(event.action, action)
        state = configs['homeassistant/sensor/66666666_firmware_download_status/config']
        self.assertNotIn('expire_after', state)
        self.assertEqual(len(state['availability']), 1)
        broker.reset_mock()
        await mqtt._handle_message(broker, ParserMessage(device, {
            'firmware_download_status': 'not_configured',
            'firmware_details': {'status': 'not_configured'},
        }))
        self.assertEqual(broker.publish.await_count, 2)
        self.assertTrue(all(kw.get('retain') for _, kw in broker.publish.await_args_list))

    async def test_download_runs_off_event_loop_and_uses_original_serial(self):
        with tempfile.TemporaryDirectory() as folder:
            options = Path(folder) / 'options.json'
            options.write_text(json.dumps({'bluetti_username': 'test@example.invalid', 'bluetti_password': 'test',
                'firmware_original_serial': 'AC602316000856998', 'firmware_download_directory': folder}))
            entered, release = threading.Event(), threading.Event()
            seen = []
            class Client:
                def __init__(self, settings):
                    pass
                def check_targets(self, targets):
                    seen.append((targets[0]['sn'], {v['firmwareId']: v['ver'] for v in targets[0]['firmwareVers']}))
                    entered.set()
                    release.wait(2)
                    return [{'sn': t['sn'], 'model': t['model'], 'versions': [package()]} for t in targets]
                def download(self, item, **target):
                    return {'filename': 'fixture.bin', 'version': '2070.05', 'sha256': 'fixture'}
            bus = EventBus()
            service = FirmwareService(bus, options, 1, Client)
            device = AC60('test', '66666666')
            await service.observe(ParserMessage(device, {'arm_firmware': '2071.04', 'dsp_firmware': '2070.03'}))
            await service.observe(ParserMessage(device, {'pack_num': 1, 'pack_bms_firmware': '1030.07'}))
            task = asyncio.create_task(service._perform(FirmwareCommandMessage(device, 'firmware_download')))
            try:
                for _ in range(100):
                    if entered.is_set():
                        break
                    await asyncio.sleep(.001)
                self.assertTrue(entered.is_set())
                # Other parser work remains runnable during the blocked cloud request.
                await asyncio.wait_for(service.observe(ParserMessage(device, {'total_battery_percent': 50})), .1)
            finally:
                release.set()
            await task
            self.assertEqual(seen, [('AC602316000856998', {1: 207104, 2: 207003, 3: 103007})])
            messages = []
            while not bus.queue.empty():
                messages.append(await bus.queue.get())
            self.assertEqual(messages[-1].parsed['firmware_download_status'], 'downloaded')
            service.address_count = 2
            with self.assertRaisesRegex(CloudError, 'requires_one_device'):
                await service._perform(FirmwareCommandMessage(device, 'firmware_check'))
            with patch.dict('os.environ', {'BLUETTI_FIRMWARE_ORIGINAL_SERIAL': ''}):
                await service._perform(FirmwareCommandMessage(device, 'firmware_check'))
                self.assertEqual(seen[-1][0], 'AC6066666666')

    async def test_empty_credentials_do_not_call_cloud_and_busy_commands_coalesce(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'options.json'
            path.write_text('{}')
            factory = AsyncMock()
            service = FirmwareService(EventBus(), path, 1, factory)
            command = FirmwareCommandMessage(AC60('test', '66666666'), 'firmware_check')
            with self.assertRaisesRegex(CloudError, 'not_configured'):
                await service._perform(command)
            factory.assert_not_called()
            for _ in range(10):
                await service.command(command)
            self.assertEqual(service.queue.qsize(), 1)
