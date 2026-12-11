# Change Log

## 0.16.14

* Wait for acknowledged GATT writes before sending the next OTA fragment, while preserving ordinary polling and control behavior.
* Parse variable-length Modbus read replies with CRC validation so embedded data bytes cannot be mistaken for OTA acknowledgements.
* Save private per-attempt OTA reply traces and record transfer and installed-version verification errors separately.
* Keep Home Assistant progress aligned with the actual installation stage and acknowledged packet progress.
* Expose the firmware storage directory in the Home Assistant app configuration alongside the account credentials and original-serial setting.

## 0.16.13

* Correct the AC60 parser name for register 1510 to `inverter_phase_power`, retaining the old key as a deprecated compatibility alias. Preserve MQTT identities, battery calculations, polling and other models.

## 0.16.12

* Calculate AC60/B80 net battery flow from one complete polling round of the connected packs; cancel opposing pack flows instead of adding them to the previous aggregate measurement.
* Preserve charging/discharging MQTT identities and expose uncertainty for unsigned standby currents. Report unknown when direction is ambiguous or the pack round is incomplete or stale.
* Keep inherited model behavior, polling commands, firmware controls and existing energy counter history unchanged.

## 0.16.11

* Discover native MQTT firmware Update entities for AC60 ARM/DSP/internal BMS and both B80 packs; check at startup, daily and on demand.
* Install compatible unencrypted packages through the existing BLE connection with exclusive access, target/version/integrity checks, explicit acknowledgements, bounded NAK retries and fresh installed-version verification.
* Reject retained install commands, active outputs and insufficient charge; preserve interrupted-session diagnostics without automatically repeating a flash. No extra HA integration, notifications or rack dependencies.
* Preserve inherited model telemetry and controls.

## 0.16.10

* Query ARM/DSP/internal BMS firmware for AC60 and PACK_BMS firmware for each present, fresh B80 using its own identity and master model.
* Add firmware status and download actions per component, plus an explicit action to download all available compatible packages. Keep the existing DSP action and MQTT IDs.
* Match catalog responses by identity and validate unencrypted downloads against the reported component/version family, size and checksum. Encrypted packages remain explicitly unsupported; firmware installation is not provided.
* Add private diagnostic JSON exports with timestamped register/pack snapshots and the last catalog result, without account settings or session credentials.

## 0.16.9

* Fix valid account credentials being rejected by the Android-specific sign-in flow: use BLUETTI's official web multipart login at the secondary production gateway.
* Accept email addresses in the username field, omit the country from password sign-in, and remove the unused AES dependency.
* Preserve existing account settings, diagnostic entities, Bluetooth behavior and download-only firmware actions.
* Add optional `BLUETTI_FIRMWARE_ORIGINAL_SERIAL`; an empty value uses the station's reported serial for firmware queries.

## 0.16.8

* Expose AC60 and B80 firmware-reported state of health, average temperatures, BMS versions and raw diagnostic states using existing polling blocks.
* Add main ARM/DSP versions and a validated connected-pack presence map; include declared cell and temperature-probe counts as pack attributes.
* Add optional account settings and explicit firmware availability/download actions for AC60 DSP packages, with file size and checksum verification.
* Keep account sessions in memory, downloads separate from Bluetooth, and all existing model contracts intact. Firmware installation is not provided.

## 0.16.7

* Read the AC60 internal battery and connected B80 expansion packs using verified pack identifiers.
* Publish individual pack current, state, and estimated power magnitude while preserving existing MQTT identities and aggregate energy sources.
* Isolate AC60 pack polling behind a strategy without changing other models' polling or command behavior.

## 0.16.6

* Include BlueZ tools and run the Home Assistant bridge as an S6 service.
* Reuse scanned Bluetooth devices when connecting to avoid redundant discovery.

## 0.16.5

* Add AC60 battery flow status and charging and discharging power calculated from battery voltage and current.
* Provide a Home Assistant package for separate battery energy totals in the Energy dashboard.

## 0.16.4

* Documentation update for Home Assistant, including the Info page, logo, and configuration help.

## 0.16.3

* Provide the Bluetti to MQTT app for Home Assistant on AMD64 and ARM64, with support for the models listed in the README.
* Publish individual AC60 DC inputs and the voltage and state of charge from the mapped battery pack.
* Expose AC60 battery current, AC measurements, output runtime, and ECO settings.
* Correct AC60 input voltage scaling and use one register each for AC output power and switch state.
* Enable AC60 Grid Enhancement control and verify AC60 control writes by reading back the register.
* Expire stale AC60 measurements and preserve MQTT discovery identities across upgrades.
* Resolve compatible dependency versions at install time and support CLI startup on Python 3.14.
* Provide an optional Home Assistant package for per-input AC60 solar energy.

## 0.15.0

* Add additional battery pack details for AC200M, AC300, EP500(P), and AC500
* Add initial logging support for AC60 (and very basic polling)

## 0.14.0

* BREAKING: The internal API has changed to better reflect standard MODBUS terminology
* Out-of-range internal_current_three values are no longer reported for AC300
* No longer checks if it can connect to all listed devices when logging

## 0.13.0

* Add initial logging support for EP600 (and very basic polling)

## 0.12.0

* Add a bluetti-discovery command that can collect information from unsupported Bluetti devices
* Out-of-range DC input current values are no longer reported

## 0.11.1

* Fix bug where attempting to set numeric fields would cause a crash

## 0.11.0

* Re-write MQTT client to make Home Assistant config easier, and add most fields to Home Assistant config
* Add new command line flag to control what fields get configured in Home Assistant
* Add power_off control to AC200M (@slash5k1)

## 0.10.0

* Update AC500 support
* Add split phase parsing support
* Remove unsupported power_generation field from EB3A
* Improved error reporting

## 0.9.2

* Update EB3A support

## 0.9.1

* Fix decimal conversion factors for DC inputs on the AC200Max

## 0.9.0

* Add LED status and setting to homeassistant for EB3A (@ray0711)
* Fix crash with failed bluetooth connection
* Add beta support for AC500

## 0.8.3

* Fix a bug with `dc_input_power` reporting

## 0.8.2

* More bug fixes...

## 0.8.1

* Fix build issue

## 0.8.0

* Add support for reporting details for multiple battery packs
* Re-architect internals for a better logical separation into layers (core, bluetooth, and the polling + MQTT app)

## 0.7.1

* Fix crash with EB3A logging (@jretz)

## 0.7.0

* Add support for Home Assistant discovery (@lbossle)
* Re-architect parsing to support device-specific customization
* Add beta support for EB3A
* Fix bug with automatic bluetooth reconnect

## 0.6.3

* Fix bug with scanning unnamed devices for WinRT bluetooth backend
* Fix bug with converting commands to bytes for WinRT & macOS blueooth backend
* Fix issue with using an unsupported event loop on Windows for asyncio-mqtt

## 0.6.2

* Fix bug in logging multiple batteries where the last slot was skipped.
* Automatically reconnect to broker if disconnected

## 0.6.1

* Added support for paging through batteries in the logger to collect more information about how things work.

## 0.6.0

* Added support for configuring username / password / port for MQTT broker
* Added proper signal handling. It now correctly shuts down when sent SIGTERM or SIGINT.

## 0.5.1

* Added a `DEBUG` environment variable that turns on more logging

## 0.5.0

* Started parsing out more fields from the device
* Added support for handling invalid request errors

## 0.4.0

* Added an `--interval` command line flag to change the polling rate

## 0.3.0

* Added support for sending commands to the device over MQTT
