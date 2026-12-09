from decimal import Decimal
from enum import Enum, unique
from typing import List
from ..commands import ReadHoldingRegisters
from .bluetti_device import BluettiDevice
from .struct import DeviceStruct


@unique
class LedMode(Enum):
    OFF = 0
    LOW = 1
    HIGH = 2
    SOS = 3


class ChargingMode(Enum):
    STANDARD = 0
    SILENT = 1
    TURBO = 2


class PackChargingStatus(Enum):
    STANDBY = 0
    CHARGING = 1
    DISCHARGING = 2
    UNKNOWN = 65535


class AC60(BluettiDevice):
    @staticmethod
    def telemetry_timeout(poll_interval: int) -> int:
        return max(30, 3 * poll_interval)

    def __init__(self, address: str, sn: str):
        self.struct = DeviceStruct()

        # Core (100)
        self.struct.add_decimal_field('battery_current', 101, 1, signed=True)
        self.struct.add_uint_field('total_battery_percent', 102, (0, 100))
        self.struct.add_uint_field('battery_status', 103, (0, 2))
        self.struct.add_uint_field('estimated_time_min', 104)
        self.struct.add_swap_string_field('device_type', 110, 6)
        self.struct.add_sn_field('serial_number', 116)
        self.struct.add_uint_field('dc_output_power', 140)
        self.struct.add_uint_field('ac_output_power', 142)
        self.struct.add_uint_field('dc_input_power', 144)
        self.struct.add_uint_field('ac_input_power', 146)

        # Input Details (1100 - 1300)
        self.struct.add_swap_string_field('device_type', 1101, 6)
        self.struct.add_sn_field('serial_number', 1107)
        self.struct.add_uint_field('num_packs_connected', 1209)
        self.struct.add_bool_field('charging_from_internal_dc', 1210)
        self.struct.add_uint_field('internal_dc_input_power', 1212)
        self.struct.add_decimal_field('internal_dc_input_voltage', 1213, 1)
        self.struct.add_decimal_field('internal_dc_input_current', 1214, 1)
        self.struct.add_bool_field('charging_from_pack_dc', 1218)
        self.struct.add_uint_field('pack_dc_input_power', 1220)
        self.struct.add_decimal_field('pack_dc_input_voltage', 1221, 1)
        self.struct.add_decimal_field('pack_dc_input_current', 1222, 1)
        self.struct.add_bool_field('charging_from_pack2_dc', 1226)
        self.struct.add_uint_field('pack2_dc_input_power', 1228)
        self.struct.add_decimal_field('pack2_dc_input_voltage', 1229, 1)
        self.struct.add_decimal_field('pack2_dc_input_current', 1230, 1)
        self.struct.add_decimal_field('ac_input_frequency', 1300, 1)
        self.struct.add_uint_field('internal_ac_input_power', 1313)
        self.struct.add_uint_field('ac_input_voltage', 1314)
        self.struct.add_decimal_field('ac_input_current', 1315, 1)

        # Output Details (1400 - 1500)
        self.struct.add_uint_field('total_dc_output_power', 1400)
        self.struct.add_uint_field('dc_usb_output_power', 1404)
        self.struct.add_uint_field('dc_12v_output_power', 1406)
        self.struct.add_uint_field('dc_output_uptime_minutes', 1410)
        self.struct.add_uint_field('ac_output_uptime_minutes', 1424)
        self.struct.add_decimal_field('ac_output_frequency', 1500, 1)
        self.struct.add_uint_field('battery_inputoutput_power', 1510)
        self.struct.add_decimal_field('ac_output_voltage', 1511, 1)
        self.struct.add_decimal_field('ac_output_amps', 1512, 1)

        # Controls (2000)
        self.struct.add_enum_field('led_mode', 2007, LedMode)
        self.struct.add_bool_field('ac_output_on', 2011)
        self.struct.add_bool_field('dc_output_on', 2012)
        self.struct.add_bool_field('dc_eco_on', 2014)
        self.struct.add_uint_field('dc_eco_hours', 2015)
        self.struct.add_uint_field('dc_eco_watts', 2016)
        self.struct.add_bool_field('ac_eco_on', 2017)
        self.struct.add_uint_field('ac_eco_hours', 2018)
        self.struct.add_uint_field('ac_eco_watts', 2019)
        self.struct.add_enum_field('charging_mode', 2020, ChargingMode)
        self.struct.add_bool_field('power_lifting_on', 2021)

        # More Controls (2200)
        self.struct.add_bool_field('grid_enhancement_mode_on', 2225)

        # Battery Data Register (6000)
        self.struct.add_decimal_field('total_battery_voltage', 6003, 2)
        self.struct.add_uint_field('connected_pack_mask', 6002, (0, 7))
        self.struct.add_uint_field('total_battery_soh', 6006, (1, 100))

        # Battery Data Register (6100)
        self.struct.add_uint_field('pack_selector', 6100, (0, 2))
        self.struct.add_swap_string_field('battery_type', 6101, 6)
        self.struct.add_sn_field('pack_serial_number', 6107)
        self.struct.add_decimal_field('pack_voltage', 6111, 2, (10, 40))
        self.struct.add_decimal_field('pack_current', 6112, 1, (0, 100))
        self.struct.add_uint_field('pack_battery_percent', 6113, (0, 100))
        self.struct.add_uint_field('pack_soh', 6114, (1, 100))
        self.struct.add_uint_field('pack_temperature_raw', 6115, (1, 140))
        self.struct.add_uint_field('pack_running_status', 6124)
        self.struct.add_uint_field('pack_charging_status', 6125)
        self.struct.add_uint_field('pack_bms_abnormal_status', 6126)
        self.struct.add_uint_field('pack_cell_count', 6152, (1, 64))
        self.struct.add_uint_field('pack_ntc_count', 6153, (1, 64))
        self.struct.add_uint_field('pack_firmware_module', 6174)
        self.struct.add_version_field('bcu_version', 6175)

        # Battery Data Register (6300)

        super().__init__(address, 'AC60', sn)

    def parse(self, address: int, data: bytes) -> dict:
        parsed = super().parse(address, data)
        if address == 1100 and len(data) >= 40:
            # Firmware module list: count1112, then type + little-word-order u32.
            count = int.from_bytes(data[24:26], 'big')
            for index in range(min(count, 6)):
                offset = 26 + index * 6
                if offset + 6 > len(data):
                    break
                module = int.from_bytes(data[offset:offset+2], 'big')
                version = (int.from_bytes(data[offset+2:offset+4], 'big')
                           + (int.from_bytes(data[offset+4:offset+6], 'big') << 16))
                name = {1: 'arm_firmware', 2: 'dsp_firmware'}.get(module)
                if name and version:
                    parsed[name] = f'{version // 100}.{version % 100:02}'
        if 'connected_pack_mask' in parsed:
            mask = parsed['connected_pack_mask']
            offset = (6001 - address) * 2
            count = int.from_bytes(data[offset:offset+2], 'big') if offset >= 0 else 0
            if 1 <= count <= 3 and mask & 1 and bin(mask).count('1') == count:
                for slot in range(3):
                    parsed[f'pack_present{slot+1}'] = bool(mask & (1 << slot))
            else:
                parsed.pop('connected_pack_mask')
        if address == 100 and 'battery_status' in parsed:
            # Use voltage, current and direction from the same home-page sample.
            voltage = Decimal(int.from_bytes(data[:2], 'big')) / 100
            if 10 <= voltage <= 40:
                power = voltage * abs(parsed['battery_current'])
                status = parsed['battery_status']
                parsed['battery_charging_power'] = power if status == 1 else Decimal(0)
                parsed['battery_discharging_power'] = power if status == 2 else Decimal(0)
        if address == 6100:
            slot = parsed.get('pack_selector')
            expected_model = 'AC60' if slot == 0 else 'B80'
            required = ('pack_voltage', 'pack_current', 'pack_battery_percent', 'pack_charging_status')
            if slot is None or parsed.get('battery_type') != expected_model or not all(k in parsed for k in required):
                return {}
            parsed['pack_num'] = slot + 1
            try:
                parsed['pack_status'] = PackChargingStatus(parsed['pack_charging_status'] & 0xff)
            except ValueError:
                parsed['pack_status'] = PackChargingStatus.UNKNOWN
            parsed['pack_power_magnitude'] = parsed['pack_voltage'] * parsed['pack_current']
            if 'pack_temperature_raw' in parsed:
                parsed['pack_temperature'] = parsed.pop('pack_temperature_raw') - 40
            if (parsed.get('pack_firmware_module') == (3 if slot == 0 else 7)
                    and parsed.get('bcu_version', 0) > 0):
                parsed['pack_bms_firmware'] = str(parsed['bcu_version'])
        return parsed

    def has_field(self, field: str):
        return field in ('battery_charging_power', 'battery_discharging_power',
                         'pack_status', 'pack_power_magnitude', 'pack_temperature',
                         'pack_bms_firmware', 'arm_firmware', 'dsp_firmware',
                         'pack_present1', 'pack_present2', 'pack_present3') or super().has_field(field)

    @property
    def pack_num_max(self):
        return 3

    @property
    def polling_commands(self) -> List[ReadHoldingRegisters]:
        return [
            ReadHoldingRegisters(100, 50),
            ReadHoldingRegisters(1100, 51),
            ReadHoldingRegisters(1200, 90),
            ReadHoldingRegisters(1300, 31),
            ReadHoldingRegisters(1400, 48),
            ReadHoldingRegisters(1500, 30),
            ReadHoldingRegisters(2000, 67),
            ReadHoldingRegisters(2200, 29),
            ReadHoldingRegisters(6000, 31),
            ReadHoldingRegisters(6300, 52),
        ]

    @property
    def logging_commands(self) -> List[ReadHoldingRegisters]:
        commands = self.polling_commands
        commands.insert(-1, ReadHoldingRegisters(6100, 100))
        return commands

    @property
    def writable_ranges(self) -> List[range]:
        return [range(2007, 2008), range(2011, 2013), range(2014, 2015),
                range(2017, 2018), range(2020, 2022), range(2225, 2226)]
