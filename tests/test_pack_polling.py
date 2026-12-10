import asyncio
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, PropertyMock, patch

from bluetti_mqtt import core
from bluetti_mqtt.bluetooth import ParseError
from bluetti_mqtt.bus import EventBus, ParserMessage
from bluetti_mqtt.core import AC60, AC300, ReadHoldingRegisters
from bluetti_mqtt.core.devices.ac300 import BatteryState
from bluetti_mqtt.core.utils import modbus_crc
from bluetti_mqtt.device_handler import DeviceHandler
from bluetti_mqtt.mqtt_client import MQTTClient
from bluetti_mqtt.pack_polling import AC60PackPolling, create_pack_poller


def block(start, count, values):
    data = bytearray(count * 2)
    for address, value in values.items():
        offset = (address-start)*2
        data[offset:offset+2] = value.to_bytes(2, 'big')
    return data


def pack_body(slot, status=2, current=10):
    data = block(6100, 104, {6100: slot, 6107: 111+slot, 6111: 2300,
                           6112: current, 6113: 60-slot, 6125: status})
    model = ('AC60' if slot == 0 else 'B80').encode().ljust(12, b'\0')
    data[2:14] = b''.join(model[i:i+2][::-1] for i in range(0, 12, 2))
    return data


def reply(body):
    data = bytes((1, 3, len(body)))+body
    return data+modbus_crc(data).to_bytes(2, 'little')


class PackTests(IsolatedAsyncioTestCase):
    async def test_discovery_ids_and_payloads_for_three_packs(self):
        device = AC60('test', '123')
        mqtt = MQTTClient(EventBus(), 'test', 'normal', poll_interval=15)
        broker = AsyncMock()
        await mqtt._init_device(device, broker)
        configs = {args[0]: json.loads(kwargs['payload']) for args, kwargs in broker.publish.await_args_list}
        for slot in range(3):
            for metric in ('percent', 'voltage', 'status', 'current', 'power_magnitude'):
                key = f'123_pack_{metric}{slot+1}'
                config = configs[f'homeassistant/sensor/{key}/config']
                self.assertEqual(config['unique_id'], key)
                self.assertEqual(config['state_topic'], f'bluetti/state/AC60-123/pack_details{slot+1}')
                self.assertEqual(config['expire_after'], 45)
                self.assertNotIn('command_topic', config)
                self.assertNotEqual(config.get('device_class'), 'energy')
            broker.reset_mock()
            parsed = device.parse(6100, pack_body(slot))
            await mqtt._handle_message(broker, ParserMessage(device, parsed))
            messages = {args[0]: json.loads(kwargs['payload']) for args, kwargs in broker.publish.await_args_list}
            self.assertEqual(set(messages), {f'bluetti/state/AC60-123/pack_details{slot+1}'})
            value = next(iter(messages.values()))
            self.assertEqual(value['model'], 'AC60' if slot == 0 else 'B80')
            self.assertEqual(value['serial_number'], str(111+slot))
            self.assertEqual(value['power_magnitude'], 23.0)

    async def test_standby_nonzero_current_is_a_magnitude_not_a_net_zero(self):
        device = AC60('test', '123')
        parsed = device.parse(6100, pack_body(1, status=0, current=8))
        details = MQTTClient(EventBus(), 'test', 'normal')._build_pack_details(parsed)
        self.assertEqual(details['status'], 'STANDBY')
        self.assertEqual(details['current'], .8)
        self.assertEqual(details['power_magnitude'], 18.4)
        self.assertNotIn('battery_charging_power', parsed)
        self.assertNotIn('battery_discharging_power', parsed)
        self.assertNotIn('power', details)
        invalid = pack_body(2)
        invalid[2:14] = pack_body(0)[2:14]
        self.assertEqual(device.parse(6100, invalid), {})
        self.assertEqual(device.parse(6100, pack_body(0)[:40]), {})
        unknown = device.parse(6100, pack_body(0, status=7))
        self.assertEqual(unknown['pack_status'].name, 'UNKNOWN')
        flags = device.parse(6100, pack_body(0, status=258))
        self.assertEqual(flags['pack_status'].name, 'DISCHARGING')

    async def test_factory_and_legacy_pack_contract_unchanged(self):
        for name in ('AC70', 'AC180', 'AC200M', 'AC200L', 'AC300', 'AC500', 'EB3A', 'EP500', 'EP500P', 'EP600'):
            device = getattr(core, name)('test', '123')
            self.assertIsNone(create_pack_poller(device, AsyncMock(), AsyncMock()))
        details = MQTTClient(EventBus(), 'test', 'normal')._build_pack_details({
            'pack_status': BatteryState.DISCHARGE, 'pack_battery_percent': 45,
            'pack_voltage': 50, 'cell_voltages': [3.2, 3.3]})
        self.assertEqual(details, {'status': 'DISCHARGE', 'percent': 45,
                                   'voltage': 50.0, 'voltages': [3.2, 3.3]})
        ac300 = AC300('test', '123')
        self.assertIsInstance(ac300.build_setter_command('pack_num', 2).address, int)
        self.assertFalse(AC60('test', '123').has_field_setter('pack_selector'))

    async def test_present_slots_round_trip_and_restore_on_wrong_pack(self):
        for mask, wrong, expected in ((1, False, [1]), (3, False, [2, 1]),
                                      (7, False, [2, 3, 1]), (7, True, [1])):
            with self.subTest(mask=mask, wrong=wrong):
                slot = 0
                commands = []
                async def exchange(command):
                    nonlocal slot
                    commands.append(command)
                    if not isinstance(command, ReadHoldingRegisters):
                        self.assertEqual(command.address, 7000)
                        slot = command.value
                        return bytes(command)
                    if command.starting_address == 6000:
                        return reply(block(6000, 31, {6001: bin(mask).count('1'), 6002: mask}))
                    return reply(pack_body(2 if wrong and slot == 1 else slot)[:200])
                publish = AsyncMock()
                strategy = AC60PackPolling(AC60('test', '123'), exchange, publish, sleep=AsyncMock())
                if wrong:
                    with self.assertRaises(ParseError):
                        await strategy.poll()
                else:
                    await strategy.poll()
                self.assertEqual([c.args[0]['pack_num'] for c in publish.await_args_list if 'pack_num' in c.args[0]], expected)
                result = publish.await_args_list[-1].args[0]
                self.assertEqual(result['battery_charging_power'], None if wrong else 0)
                self.assertEqual(result['battery_discharging_power'], None if wrong else 23 * len(expected))
                self.assertEqual(slot, 0)
                writes = [c.value for c in commands if not isinstance(c, ReadHoldingRegisters)]
                self.assertEqual(writes[-3:], [0, 0, 0])

    async def test_bad_selector_echo_restores_zero_and_never_publishes_wrong_pack(self):
        async def exchange(command):
            if isinstance(command, ReadHoldingRegisters):
                return reply(block(6000, 31, {6001: 3, 6002: 7})) if command.starting_address == 6000 else reply(pack_body(0)[:200])
            return bytes(command) if command.value == 0 else b'wrong'
        publish = AsyncMock()
        strategy = AC60PackPolling(AC60('test', '123'), exchange, publish, sleep=AsyncMock())
        with self.assertRaises(ParseError):
            await strategy.poll()
        self.assertEqual([c.args[0]['pack_num'] for c in publish.await_args_list if 'pack_num' in c.args[0]], [1])
        self.assertIsNone(publish.await_args_list[-1].args[0]['battery_charging_power'])

    async def test_invalid_presence_does_not_write_any_selector(self):
        for count, mask in ((0, 0), (2, 7), (1, 2), (4, 15)):
            exchange = AsyncMock(return_value=reply(block(6000, 31, {6001: count, 6002: mask})))
            strategy = AC60PackPolling(AC60('test', '123'), exchange, AsyncMock(), sleep=AsyncMock())
            with self.assertRaises(ParseError):
                await strategy.poll()
            exchange.assert_awaited_once()

    async def test_strategy_excludes_legacy_pack_loop(self):
        handler = DeviceHandler(['test'], 15, EventBus())
        handler.manager.get_name = lambda _: 'AC60123'
        handler.manager.is_ready = lambda _: True
        handler.manager.perform = AsyncMock()
        with patch.object(AC60, 'pack_logging_commands', new_callable=PropertyMock,
                          return_value=[ReadHoldingRegisters(6100, 100)]):
            await handler._pack_poll('test')
        handler.manager.perform.assert_not_awaited()

    async def test_normal_cycle_publishes_each_pack_using_existing_transport(self):
        bus = EventBus()
        handler = DeviceHandler(['test'], 15, bus)
        handler.manager.get_name = lambda _: 'AC60123'
        handler.manager.is_ready = lambda _: True
        device = handler._get_device('test')
        handler.pack_pollers['test'].sleep = AsyncMock()
        handler._poll_with_command = AsyncMock()
        slot = 0
        async def exchange(_address, command):
            nonlocal slot
            future = asyncio.get_running_loop().create_future()
            if isinstance(command, ReadHoldingRegisters):
                body = block(6000, 31, {6001: 3, 6002: 7}) if command.starting_address == 6000 else pack_body(slot)[:200]
                future.set_result(reply(body))
            else:
                slot = command.value
                future.set_result(bytes(command))
            return future
        handler.manager.perform = AsyncMock(side_effect=exchange)
        async def end_cycle(_delay):
            raise asyncio.CancelledError
        with patch('bluetti_mqtt.device_handler.asyncio.sleep', side_effect=end_cycle):
            with self.assertRaises(asyncio.CancelledError):
                await handler._poll('test')
        packets = [await bus.queue.get() for _ in range(bus.queue.qsize())]
        packets = [message for message in packets if isinstance(message, ParserMessage)]
        self.assertEqual([m.parsed['pack_num'] for m in packets if 'pack_num' in m.parsed], [2, 3, 1])
        self.assertEqual(packets[-1].parsed['battery_discharging_power'], 69)
        self.assertTrue(all(m.device is device for m in packets))
        self.assertEqual(slot, 0)
