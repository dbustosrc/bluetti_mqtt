import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from bluetti_mqtt.bus import EventBus, ParserMessage
from bluetti_mqtt.core import AC60, AC300
from bluetti_mqtt.mqtt_client import MQTTClient
from test_pack_polling import block, pack_body


class AdditionalTelemetryTests(IsolatedAsyncioTestCase):
    async def test_real_register_layout_versions_health_and_presence(self):
        device = AC60('test', '66666666')
        base = device.parse(1100, block(1100, 51, {1112: 2, 1113: 1, 1114: 10496,
                                                  1115: 3, 1116: 2, 1117: 10395, 1118: 3}))
        self.assertEqual(base['arm_firmware'], '2071.04')
        self.assertEqual(base['dsp_firmware'], '2070.03')
        for count, mask in ((1, 1), (2, 3), (3, 7)):
            parsed = device.parse(6000, block(6000, 31, {6001: count, 6002: mask, 6006: 93}))
            self.assertEqual(parsed['total_battery_soh'], 93)
            self.assertEqual([parsed[f'pack_present{i}'] for i in (1, 2, 3)],
                             [bool(mask & (1 << i)) for i in range(3)])
        invalid = device.parse(6000, block(6000, 31, {6001: 3, 6002: 1}))
        self.assertNotIn('connected_pack_mask', invalid)
        self.assertFalse(any(k.startswith('pack_present') for k in invalid))
        broker = AsyncMock()
        mqtt = MQTTClient(EventBus(), 'broker', 'normal', poll_interval=15)
        for slot, soh, temp, version, module in ((0, 89, 74, 103007, 3),
                                                (1, 95, 63, 103106, 7),
                                                (2, 95, 63, 103105, 7)):
            data = pack_body(slot)
            for register, value in {6114: soh, 6115: temp, 6124: 34, 6126: 0,
                                    6152: 7, 6153: 4, 6174: module,
                                    6175: version & 65535, 6176: version >> 16}.items():
                data[(register-6100)*2:(register-6100)*2+2] = value.to_bytes(2, 'big')
            parsed = device.parse(6100, data)
            await mqtt._handle_message(broker, ParserMessage(device, parsed))
            payload = json.loads(broker.publish.await_args.kwargs['payload'])
            self.assertEqual(payload['soh'], soh)
            self.assertEqual(payload['temperature'], temp - 40)
            self.assertEqual(payload['bms_firmware'], f'{version // 100}.{version % 100:02}')
            self.assertEqual((payload['cell_count'], payload['ntc_count']), (7, 4))
            self.assertEqual(payload['running_status'], 34)
            self.assertEqual(payload['bms_abnormal_status'], 0)
            self.assertNotIn('voltages', payload)
            self.assertNotIn('ntc_temperatures', payload)

    async def test_new_discovery_is_diagnostic_without_changing_existing_ids(self):
        device = AC60('test', '66666666')
        broker = AsyncMock()
        await MQTTClient(EventBus(), 'broker', 'normal', poll_interval=15)._init_device(device, broker)
        configs = {args[0]: json.loads(kwargs['payload']) for args, kwargs in broker.publish.await_args_list}
        for pack in (1, 2, 3):
            for field in ('soh', 'temperature', 'bms_firmware', 'running_status', 'bms_abnormal_status'):
                value = configs[f'homeassistant/sensor/66666666_pack_{field}{pack}/config']
                self.assertEqual(value['entity_category'], 'diagnostic')
                self.assertEqual(value['expire_after'], 45)
                self.assertEqual(value['state_topic'], f'bluetti/state/AC60-66666666/pack_details{pack}')
                self.assertNotIn('command_topic', value)
            self.assertIn(f'homeassistant/binary_sensor/66666666_pack_present{pack}/config', configs)
            original = configs[f'homeassistant/sensor/66666666_pack_percent{pack}/config']
            self.assertEqual(original['unique_id'], f'66666666_pack_percent{pack}')
        self.assertFalse(any('firmware_download' in key for key in configs))
        broker.reset_mock()
        await MQTTClient(EventBus(), 'broker', 'normal', firmware_enabled=True)._init_device(AC300('x', '1'), broker)
        self.assertFalse(any('firmware_' in args[0] for args, _ in broker.publish.await_args_list))

    async def test_zero_temperature_and_wrong_bms_module_are_not_published(self):
        device = AC60('test', '1')
        data = pack_body(0)
        parsed = device.parse(6100, data)
        self.assertNotIn('pack_temperature', parsed)
        self.assertNotIn('pack_bms_firmware', parsed)
        self.assertNotIn('pack_cell_count', parsed)
