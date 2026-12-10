from decimal import Decimal
import json
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from bluetti_mqtt.battery_flow import calculate_battery_flow
from bluetti_mqtt.bus import EventBus, ParserMessage
from bluetti_mqtt.core import AC60, ReadHoldingRegisters
from bluetti_mqtt.mqtt_client import MQTTClient
from bluetti_mqtt.pack_polling import AC60PackPolling
from test_pack_polling import block, pack_body, reply


def pack(slot, status, current, voltage=2300):
    body = pack_body(slot, status=status, current=current)
    body[22:24] = voltage.to_bytes(2, 'big')
    return AC60('test', '123').parse(6100, body)


class BatteryFlowTests(TestCase):
    def test_all_charge_discharge_and_internal_transfers_are_netted_once(self):
        for states, charge, discharge in (
            ([(1, 10)] * 3, 69, 0), ([(2, 10)] * 3, 0, 69),
            ([(1, 10), (1, 10), (2, 10)], 23, 0),
            ([(1, 20), (2, 10), (2, 10)], 0, 0),
            ([(2, 10)], 0, 23), ([(1, 10), (2, 20)], 0, 23),
            ([(0, 0)] * 3, 0, 0),
        ):
            with self.subTest(states=states):
                result = calculate_battery_flow([pack(i, *s) for i, s in enumerate(states)])
                self.assertEqual(result['battery_charging_power'], charge)
                self.assertEqual(result['battery_discharging_power'], discharge)
                self.assertEqual(result['battery_flow_details']['quality'], 'reported')

    def test_standby_unsigned_current_is_an_explicit_uncertainty(self):
        result = calculate_battery_flow([pack(0, 0, 3), pack(1, 1, 7), pack(2, 1, 7)])
        self.assertEqual(result['battery_charging_power'], Decimal('32.2'))
        self.assertEqual(result['battery_discharging_power'], 0)
        details = result['battery_flow_details']
        self.assertEqual(details['quality'], 'estimated')
        self.assertEqual(details['uncertainty_w'], 6.9)
        self.assertEqual(details['net_power_min_w'], 25.3)
        self.assertEqual(details['net_power_max_w'], 39.1)

    def test_ambiguous_direction_is_unknown_not_zero_or_previous_value(self):
        for states in ([(0, 3)] * 3, [(1, 1), (2, 1), (0, 1)],
                       [(1, 1), (0, 1)], [(7, 2)]):
            result = calculate_battery_flow([pack(i, *s) for i, s in enumerate(states)])
            self.assertIsNone(result['battery_charging_power'])
            self.assertIsNone(result['battery_discharging_power'])
            self.assertEqual(result['battery_flow_details']['quality'], 'direction_ambiguous')


class BatteryFlowPollingTests(IsolatedAsyncioTestCase):
    async def test_stale_round_and_partial_failure_clear_both_powers(self):
        slot = 0
        async def exchange(command):
            nonlocal slot
            if not isinstance(command, ReadHoldingRegisters):
                slot = command.value
                return bytes(command)
            return reply(block(6000, 31, {6001: 1, 6002: 1}) if command.starting_address == 6000
                         else pack_body(slot)[:200])
        publish = AsyncMock()
        strategy = AC60PackPolling(AC60('test', '123'), exchange, publish, sleep=AsyncMock())
        with patch('bluetti_mqtt.pack_polling.time.monotonic', side_effect=[0, 46]):
            await strategy.poll()
        result = publish.await_args_list[-1].args[0]
        self.assertIsNone(result['battery_charging_power'])
        self.assertIsNone(result['battery_discharging_power'])
        self.assertEqual(result['battery_flow_details']['quality'], 'stale')
        strategy.exchange = AsyncMock(side_effect=RuntimeError('read failed'))
        with self.assertRaises(RuntimeError):
            await strategy.poll()
        self.assertEqual(publish.await_args_list[-1].args[0]['battery_flow_details']['quality'], 'incomplete')

    async def test_powers_and_quality_use_existing_mqtt_ids_including_unknown(self):
        broker = AsyncMock()
        mqtt = MQTTClient(EventBus(), 'test', 'normal')
        device = AC60('test', '123')
        for packs, expected in (([pack(0, 1, 10)], b'23'), ([pack(0, 0, 10)], b'None')):
            broker.reset_mock()
            result = calculate_battery_flow(packs)
            await mqtt._handle_message(broker, ParserMessage(device, result))
            messages = {args[0].rsplit('/', 1)[-1]: kwargs['payload']
                        for args, kwargs in broker.publish.await_args_list}
            self.assertEqual(set(messages), {'battery_charging_power', 'battery_discharging_power', 'battery_flow_details'})
            self.assertEqual(messages['battery_charging_power'], expected)
            self.assertEqual(json.loads(messages['battery_flow_details']), result['battery_flow_details'])
