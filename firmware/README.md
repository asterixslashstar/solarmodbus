# Firmware (ESP8266 / NodeMCU)

One build for every supported device. The device type is runtime configuration
(`data/config.json` on LittleFS), not a compile flag, and the MQTT contract is
the one the Python poller uses — so Home Assistant entities, dashboards and
automations do not change when the host is removed.

Plan, pin map and the electrical constraints: [PLAN.md](PLAN.md).

## Build and flash

```bash
pip install platformio
cd firmware
pio run                    # build
pio run -t upload          # flash over USB
pio run -t uploadfs        # push data/config.json to LittleFS
pio device monitor         # console, 115200
```

Current size on `nodemcuv2`: **RAM 48.5 %, Flash 34 %**. The headroom matters —
the ESP8266 has ~40 kB of free heap once WiFi and MQTT are up, which is why the
discovery payloads are built into one reused `StaticJsonDocument` instead of one
per entity.

`data/config.json` is a template with `CHANGE-ME` in every secret. Copy it, fill
it in, then `pio run -t uploadfs`. Set points changed over MQTT are written to
`/state.json`, never back into `config.json`: the config file is the operator's,
and rewriting a parsed struct would silently drop anything this build does not
understand.

## What is implemented

| Area | State |
|---|---|
| MQTT connect, LWT, availability, command intake | done |
| HA discovery (sensors, switches, rule numbers/switches, diagnostics) | done |
| Rules: hysteresis, debounce, `on_stale`, live set points | done, parity-tested |
| Relay outputs + comms-loss safe state | done |
| ADS1115 / INA226 read path, auto-detected | done, **not tested on hardware** |
| Modbus RTU master, one batched block read per poll | done, **not tested on hardware** |
| Register tables generated from the JSON maps | done |
| Web UI, OTA, RS485 multi-drop | not started |

## Regenerating the register tables

The JSON maps in `../src/solarmodbus/registers/` are the source of truth. The
C tables are generated from them through the app's own loader, so a scale factor
cannot drift apart in two languages:

```bash
python tools/gen_regmap.py           # writes include/device_profile_gen.h
python tools/gen_regmap.py --check   # fails if the header is stale
```

`../tests/test_firmware_regmap.py` runs `--check` and compares every generated
row against the map it came from, so a stale header fails the test suite.

## Parity with the Python implementation

Two modules must behave identically to their Python counterparts, and both are
compiled for the host and checked against shared fixtures:

```bash
./test/run_parity.sh
```

- `src/rules.cpp` ↔ `../src/solarmodbus/rules.py`, over
  `../tests/fixtures/rule_scenarios.json`.
- `src/decode.cpp` ↔ `../src/solarmodbus/scaling.py`, over the case table in
  `../tests/test_firmware_decode.py`.

`test/stubs/Arduino.h` declares the handful of C functions those modules use
rather than including the system headers, which is what lets them compile
anywhere with a C++ compiler and no Arduino install.

## Hardware constraints that are not negotiable

Repeated here because they are the ones that destroy hardware:

- **Never** connect RS232 ±12 V to an ESP8266 pin. Use a 3.3 V MAX3232/SP3232.
- **Never** use GPIO15/D8 as a serial pin. It must be LOW at boot or the chip
  will not boot from flash, and an attached RS232 transceiver holds it in the
  wrong state. The `powmr_comm` reference firmware uses D8 as Modbus TX — do not
  copy that. This build uses D7 (GPIO13) TX / D5 (GPIO14) RX.
- Relays need their own 5 V supply and opto drivers; ESP GPIOs cannot drive
  coils and the 3.3 V rail cannot supply them. A 10 A/250 VAC relay arcs and
  welds under DC — above ~5–10 A at 12/24 V use a logic-level N-channel MOSFET
  board, a DC-rated SSR, or an automotive relay.
- Never switch the battery line while the panels are pushing current. Relays go
  on the load side, or PV is disconnected first.

## Reference points

- `odya-kun/esphome-powmr-hybrid-inverter` (204★, MIT, 2024-11) — best PowMr
  base, has `docs/registers-map.md`.
- `syssi/esphome-smg-ii` — ISolar/EASUN SMG II.
- Neither supports a Renogy Rover, which is why this repo exists.
- `powmr_comm` is a 1221-line monolith on the pre-v7 ArduinoJson API with
  `ArduinoJson` **unpinned**, so it likely will not build today. This project
  pins `ArduinoJson@^6.21.5` for exactly that reason.
