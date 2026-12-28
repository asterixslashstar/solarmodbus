# Firmware (Phase 2, not started)

An ESP8266 MQTT↔Modbus bridge that implements the **same MQTT contract** as the
Python poller, so Home Assistant automations and the dashboard do not change when
the host is removed.

Before writing any firmware:

- The register map must be **confirmed on hardware** first
  ([`../docs/CONFIRMED-MAP.md`](../docs/CONFIRMED-MAP.md)). Reverse-engineering
  over WiFi from a 1200-line sketch is the failure mode this plan exists to avoid.
- The JSON maps in `src/solarmodbus/registers/` should generate a C header, so
  Python and firmware share one source of truth. That generator does not exist yet.

## Hardware constraints that are not negotiable

- **Never** connect RS232 ±12 V to an ESP8266 pin. Use a 3.3 V MAX3232/SP3232.
- **Avoid GPIO15 (D8) and GPIO2 as UART pins.** GPIO15 must be LOW at boot or the
  chip will not boot from flash, and an attached RS232 transceiver can hold it in
  the wrong state. The `powmr_comm` reference firmware uses D8/GPIO15 as Modbus
  TX — do not copy that. Choose D1/D2 or D5/D6 and document the choice.
- Relays need their own 5 V supply and opto-isolated drivers; ESP GPIOs cannot
  drive coils, and the 3.3 V rail cannot supply them.
- Keep the firmware failsafe to exactly one job: on broker loss > N seconds, force
  relays to the configured safe state. Setpoint logic lives in HA automations.

## Reference points

- `odya-kun/esphome-powmr-hybrid-inverter` (204★, MIT, 2024-11) — best PowMr base,
  has `docs/registers-map.md`.
- `syssi/esphome-smg-ii` — ISolar/EASUN SMG II.
- Neither supports a Renogy Rover, which is why this repo exists.
- `powmr_comm` is a 1221-line monolith using the pre-v7 ArduinoJson API
  (`DynamicJsonBuffer`) with `ArduinoJson` **unpinned**, so it likely will not
  build today. If revived, pin `ArduinoJson@^6.21.5` first.

PlatformIO Core 6.2.0 and the `espressif8266` platform are already downloaded in
`~/.platformio` (29 MB); only the `toolchain-xtensa` archive still needs fetching.
