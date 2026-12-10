"""AC60 system flow from one complete set of individual pack measurements."""
from decimal import Decimal

from bluetti_mqtt.core.devices.ac60 import PackChargingStatus


def unavailable_battery_flow(reason):
    return {'battery_charging_power': None, 'battery_discharging_power': None,
            'battery_flow_details': {'source': 'individual_packs', 'quality': reason,
                                     'uncertainty_w': None, 'net_power_min_w': None,
                                     'net_power_max_w': None}}


def calculate_battery_flow(packs):
    net = Decimal(0)
    uncertainty = Decimal(0)
    for pack in packs:
        power = pack['pack_power_magnitude']
        status = pack['pack_status']
        if status == PackChargingStatus.CHARGING:
            net += power
        elif status == PackChargingStatus.DISCHARGING:
            net -= power
        else:
            # A nonzero unsigned current in standby has no confirmed direction.
            uncertainty += power

    minimum, maximum = net - uncertainty, net + uncertainty
    ambiguous = uncertainty > 0 and minimum <= 0 <= maximum
    return {
        'battery_charging_power': None if ambiguous else max(net, Decimal(0)),
        'battery_discharging_power': None if ambiguous else max(-net, Decimal(0)),
        'battery_flow_details': {
            'source': 'individual_packs',
            'quality': ('direction_ambiguous' if ambiguous else
                        'estimated' if uncertainty else 'reported'),
            'uncertainty_w': float(uncertainty),
            'net_power_min_w': float(minimum), 'net_power_max_w': float(maximum),
            'sampled_packs': len(packs),
        },
    }
