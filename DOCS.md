# Bluetti to MQTT

## AC60 and B80 diagnostics

The existing polling blocks also provide firmware-reported state of health (SOH),
average pack temperature, BMS versions and raw running/abnormal-status codes for
each battery. Main ARM/DSP versions, aggregate SOH and the validated connected-pack
map are exposed as diagnostic entities. Pack attributes include the reported cell
and NTC-probe counts. A reported count does not imply individual cell/NTC readings
are available. Zero-filled unsupported cell blocks are not published as measurements.
SOH is a firmware estimate, not independently measured usable capacity. Raw status
codes are not translated into unverified fault descriptions.

## Account-authenticated firmware downloads

Home Assistant app users can set `bluetti_username`, `bluetti_password`,
`bluetti_country`, `firmware_original_serial` and `firmware_download_directory`
in the app's **Configuration** tab. The password field is masked. The app reads
these saved options directly from `/data/options.json`; separate environment
variables are not required. Firmware storage defaults to persistent
`/data/firmware`, including download manifests and private OTA traces.

Optional settings **BLUETTI username or email** and **BLUETTI account password**
configure account sign-in. Email addresses are accepted in the username field.
Authentication follows BLUETTI's official web sign-in flow, using uppercase SHA256
and a two-field multipart request to the production secondary gateway. The optional
**BLUETTI account country** setting is retained for configuration compatibility;
it is not sent or required for password sign-in. Credentials are distinct from MQTT
credentials. The account session token is generated in memory, never published to
MQTT or saved with a firmware file. Home Assistant's password setting is masked;
the underlying options file and backups still require normal administrator care.

For an AC60 reporting an incorrect serial, set **Original AC60 serial number** to
the original full serial. The override is limited to one configured station and
changes only cloud lookup, not Bluetooth identity, MQTT IDs or the station's serial.
Docker also accepts `BLUETTI_FIRMWARE_ORIGINAL_SERIAL`. If present, it overrides
the JSON field. An empty value explicitly uses the serial reported by the station,
including when an older JSON file still contains an override. No original serial
is built into the image or supplied as a default.

**Check Firmware Availability** queries the AC60 ARM, DSP and internal BMS, and
each present B80's PACK_BMS using its own model, serial and AC60 master model.
Firmware versions and pack presence must be fresh; absent or stale packs are not
queried using old identities. The original-serial override applies only to AC60.
Each component has a **Firmware Status** entity with installed/available versions
and the last check or download result. `no_update_offered` means the server returned
no newer package; it does not prove that no other firmware exists.

The existing **Download DSP Firmware** button keeps its identity and DSP-only scope.
Additional buttons download **ARM**, **Internal BMS**, **Battery Pack 2 BMS**,
**Battery Pack 3 BMS**, or **All Available Firmware**. Actions run on demand, away
from Bluetooth polling; retained commands are ignored. Only newer, unencrypted
packages of the same component/version family are downloaded. Unsupported encrypted
packages and mismatched families receive an explicit status, never an inferred
compatible result. A failed download does not discard another component's result.
Firmware files are saved only after size and vendor
MD5 checks, with a SHA256 manifest. This verifies integrity, not a manufacturer
signature or physical installation compatibility.

## Firmware installation in Home Assistant

With account settings configured, the existing MQTT integration discovers five
native firmware **Update** entities: ARM, DSP, Internal BMS and the two B80 BMS
targets. They appear under **Settings → System → Updates**. Availability is checked
once fresh telemetry arrives after bridge startup, every 24 hours, and with the
existing **Check Firmware Availability** button. Checks do not download or install
anything automatically, and no separate notifications or integration are added.

Choose **Install** on the component to update. The bridge checks the offer again,
downloads and verifies the official file, and rechecks the actual target identity
and current version over Bluetooth. AC and DC outputs must already be off; station
and target battery charge must be at least 20%. The bridge never switches outputs
off or on for you. Keep the station powered throughout the operation. The installer
does not depend on an ATS, UPS, Energy dashboard or any server setup.

Installation temporarily owns the existing Bluetooth connection. Ordinary reads
and controls resume afterwards; controls received during installation are ignored,
not deferred. Progress reserves the final 10% for reconnecting and reading back the
installed version. A file transmission alone never counts as a successful install.
The Firmware Status entity reports errors. Private `ota_AC60_<serial>.json` records
the last installation; a restart never resumes or repeats a firmware write.

OTA fragments use acknowledged GATT writes, waiting for each write response
before sending the next fragment. This transport acknowledgement is separate
from the firmware packet ACK. Modbus read replies are length- and CRC-checked;
a delayed read at the initial handshake is not mistaken for a packet ACK.
Each attempt that reaches the transport also saves a private
`ota_trace_<model>_<serial>_<component>_<timestamp>.json` alongside the journal.
It records exact received notification bytes and boundaries, parsed replies,
GATT write acknowledgements, packet numbers and partial data at a timeout.
The bounded trace reports any dropped events. It contains neither credentials
nor outgoing firmware contents, is not published to MQTT, and is referenced by
`trace_file` in the journal. Transfer and version-verification failures are
recorded separately. No start or timed-out packet is automatically replayed.

The [Voltkeeper firmware reference](https://mikemccllstr.github.io/voltkeeper/protocol/firmware-updates.html)
corroborates the V2 register-700 handshake and packet responses. Its shorthand
"little-endian" version field must be read with care: Android 3.2.1's
`ProtocolParse.S` places the low 16-bit word first, each word big-endian.
The bridge retains that exact app encoding rather than reversing all four bytes.

This release supports the AC60 V2 protocol (2000–2019) and the compatible,
unencrypted ARM/DSP/internal BMS/B80 packages validated by the catalog. Encrypted
packages and bootloader updates remain explicitly unsupported. Other models retain
their existing telemetry and controls; this does not claim OTA support for them.
Transport and failure paths are tested with simulated Bluetooth. A physical flash
must still be validated on the selected component; deploying the bridge does not
perform that test.

## Exportable diagnostics

**Export Diagnostic Report** writes a private JSON snapshot under
`/data/firmware/diagnostics/`, with a distinct filename for each export. The
**Diagnostic Report Status** entity provides its relative filename and creation
time. Docker installations find these files in the mounted firmware directory;
they can be copied through the host's authenticated administration tools.
No additional Bluetooth reads or account login are required for export.

Reports contain station/pack identities, available register readings with sample
timestamps, bridge version, the last component catalog and measurement limitations.
Samples are sequential, not simultaneous. Unsupported cell/NTC measurements are
not invented. Account configuration, passwords, tokens and authenticated URLs are
excluded. Raw diagnostic codes remain uninterpreted where their meaning has not
been verified for AC60/B80.

## Docker configuration

For standalone Docker, mount a private JSON file and a writable download directory:

```yaml
volumes:
  - ./firmware-options.json:/data/options.json:ro
  - ./firmware:/data/firmware
environment:
  BLUETTI_FIRMWARE_CONFIG: /data/options.json
  BLUETTI_CLOUD_USERNAME: ""
  BLUETTI_CLOUD_PASSWORD: ""
  BLUETTI_CLOUD_COUNTRY: ""
  BLUETTI_FIRMWARE_ORIGINAL_SERIAL: ""
```

Use [examples/firmware-options.json](examples/firmware-options.json) and restrict
the settings file to its owner (0600). Nonempty `BLUETTI_CLOUD_USERNAME`,
`BLUETTI_CLOUD_PASSWORD` and `BLUETTI_CLOUD_COUNTRY` values override the file; these
may be configured in the container manager. Do not put credentials on command lines,
in source control or MQTT messages. The CLI also accepts `--firmware-config PATH`.
Changes to the JSON file are read on the next action. Environment changes require
recreating the container. With no firmware configuration, inherited CLI behavior
and discovery are retained. The cloud service remains AC60-specific.

## Setup

1. Set up the [MQTT integration](https://www.home-assistant.io/integrations/mqtt/) in Home Assistant with the broker the app will use.
2. Enter your Bluetti Bluetooth MAC address under **Address(es)**. If you need to find it, enable **Scan**, start the app, and copy the address from the **Log** tab. Then turn off **Scan** and save.
3. Stop any other Bluetooth bridge connected to the same station. Start **Bluetti to MQTT** and check the **Log** tab for Bluetooth and MQTT connections.

## Configuration

| Field | Setting | Description |
| --- | --- | --- |
| MQTT username | `mqtt_username` | Username for a broker you configure manually. |
| MQTT password | `mqtt_password` | Password for a broker you configure manually. |
| MQTT host | `mqtt_host` | Broker hostname or IP address. Leave blank to use the MQTT service provided by Supervisor, such as the Mosquitto app. |
| MQTT port | `mqtt_port` | Optional override for the broker port. A manually configured broker defaults to `1883`. |
| HA Config Level | `ha_config` | `normal` discovers the standard entities, `none` disables Home Assistant MQTT discovery, and `advanced` also discovers supported internal measurements. |
| Address(es) | `bt_mac` | Bluetooth MAC addresses of the stations. Separate multiple addresses with one space. |
| Poll Interval | `poll_sec` | Time between polling cycles in seconds. The default is `15`. |
| Scan | `scan` | Run a one-time Bluetooth scan and list devices in **Log**. Turn it off for regular polling. |
| Debug Mode | `debug` | Include detailed diagnostic messages in **Log**. |

## AC60 telemetry

The AC60 exposes three DC inputs, battery state of charge, AC measurements, and supported controls. Use either the station's total solar energy or the individual channel counters in the Energy dashboard to avoid counting the same production twice. For battery energy, Home Assistant requires separate energy measurements for charging and discharging.

Register 1510 is named `inverter_phase_power` in the AC60 parser, matching the official app's inverter-phase information. It is not battery charging/discharging power or a measured conversion-loss sensor. The old `battery_inputoutput_power` key remains a deprecated parser alias for compatibility. Neither key is added to the battery-flow calculation; this naming correction creates no MQTT entities or energy counters.

Battery Charging Power and Battery Discharging Power use the net sum of the individual connected packs from one complete polling round. Each pack's voltage times current is positive when charging and negative when discharging. Opposing pack flows cancel before the result is split into charging or discharging, so internal transfers are not counted twice. These values replace the previous aggregate power calculation; they are never added to it. Battery Status continues to expose the station's original `idle`, `charging`, or `discharging` report, which can differ from the calculated pack flow.

The AC60 also reports each connected battery separately: pack 1 is its internal battery, and packs 2 and 3 are B80 expansion batteries. Pack telemetry includes percentage, voltage, current, status, model, serial number, and **Power Magnitude (Estimated)**, calculated from that pack's voltage and current. Magnitude does not indicate direction: use the reported status, and do not interpret `standby` with nonzero current as proof of zero flow. Individual packs are sampled sequentially, not simultaneously. Missing or invalid pack measurements expire rather than being replaced with zero.

The existing charging/discharging sensors include diagnostic attributes: `source`, `quality`, `uncertainty_w`, signed `net_power_min_w`/`net_power_max_w` (positive means charging), `sampled_packs`, and `sample_window_seconds`. A nonzero magnitude with standby/unknown status has unconfirmed direction. Its magnitude forms an uncertainty range around the signed sum of the other packs. If that range has a definite direction, the signed sum is published as an estimate; if it reaches or crosses zero, both power sensors report unknown rather than inventing a direction or a confirmed zero. Incomplete or stale rounds also report unknown. Pack samples are sequential firmware estimates, not independent calibrated measurements.

Do not configure the individual pack magnitudes as additional Energy dashboard batteries for the same system. Existing entity IDs and kWh histories are preserved; the corrected power calculation applies going forward, without rewriting past totals or changing Integral settings. Other station models retain their previous behavior.

The [battery energy package](https://github.com/dbustosrc/bluetti_mqtt/blob/main/examples/home_assistant/ac60_battery_energy.yaml) integrates those power sensors into separate kWh totals using Home Assistant's Integral integration, which restores its totals after restarts. Adjust the source entity IDs if Home Assistant assigned different names. In the Energy dashboard battery settings, select **AC60 Battery Charging Energy** for energy going into the battery, **AC60 Battery Discharging Energy** for energy coming out, and the station's **Total Battery Percent** for state of charge. Accumulation starts when the energy sensors are created.

The [project README](https://github.com/dbustosrc/bluetti_mqtt/blob/main/README.rst) covers the CLI tools, including `bluetti-discovery` and `bluetti-logger`, and links to the source and license.
