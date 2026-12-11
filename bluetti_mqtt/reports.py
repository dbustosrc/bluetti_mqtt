"""Private diagnostic snapshots built only from device telemetry, never settings."""
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from importlib.metadata import version
import json
import os
from pathlib import Path
import tempfile
import time


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def private_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def json_value(value):
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError('Unsupported device value')


class DiagnosticReport:
    def __init__(self):
        self.samples = {}

    def observe(self, device, parsed):
        allowed = {field.name for field in device.struct.fields} | {
            'pack_num', 'pack_status', 'pack_power_magnitude', 'pack_temperature',
            'pack_bms_firmware', 'arm_firmware', 'dsp_firmware', 'pack_present1',
            'pack_present2', 'pack_present3', 'battery_charging_power', 'battery_discharging_power'}
        parsed = {key: value for key, value in parsed.items() if key in allowed}
        if not parsed:
            return
        if 'pack_num' in parsed:
            key = f'pack_{parsed["pack_num"]}'
        else:
            key = 'registers_' + '_'.join(sorted(parsed))
        self.samples.setdefault(device.address, {})[key] = {
            'sampled_at': utc_now(), 'data': json.loads(json.dumps(parsed, default=json_value)),
        }

    def export(self, device, directory, lookup_serial, catalog):
        at = utc_now()
        report = {'schema_version': 1, 'created_at': at,
                  'bridge_version': version('bluetti_mqtt'),
                  'station': {'model': device.type, 'reported_serial': device.type + str(device.sn),
                              'firmware_lookup_serial': lookup_serial},
                  'samples': list(self.samples.get(device.address, {}).values()),
                  'firmware_catalog': catalog,
                  'limitations': ['Samples are sequential, not simultaneous.',
                                  'SOH and power magnitude are firmware estimates or derived values.',
                                  'Individual cell/NTC readings and native energy counters are not validated.',
                                  'Raw diagnostic codes are not a complete interpreted fault report.',
                                  'Downloaded firmware is not proof of installation compatibility.']}
        raw = json.dumps(report, indent=2, allow_nan=False).encode('utf-8')
        filename = f'{device.type}_{device.sn}_diagnostics_{time.time_ns()}.json'
        private_write(Path(directory) / 'diagnostics' / filename, raw)
        return {'filename': 'diagnostics/' + filename, 'created_at': at,
                'bytes': len(raw), 'sample_count': len(report['samples'])}
