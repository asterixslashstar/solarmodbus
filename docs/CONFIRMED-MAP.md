# Confirmed register map — worksheet

**Nothing in this file is confirmed yet.** Every row below is transcribed from a
reference implementation and is a hypothesis until measured on *this* unit.

Why this matters: `renogymodbus` was tested on a **Rover Elite**, not a
**Rover 20A**. Register layouts and scale factors differ between Renogy
families, so the shipped map is a starting guess, not a specification.

## How to fill this in

```bash
solarmodbus scan --port /dev/ttyUSB0 --driver renogy_rover      # note the slave
solarmodbus raw  --port /dev/ttyUSB0 --driver renogy_rover --slave <N> \
                 --start 0x0100 --count 0x11
```

Then compare each raw value against what the device's own LCD shows. A scale
factor is confirmed when `raw / scale` matches the LCD within rounding.

Cross-check by changing a known quantity: cover the PV array and confirm
`solar_power` drops; switch the load off and confirm `load_current` goes to 0.
That is how you confirm sign conventions, which a single reading cannot.

## Rover 20A — charge controller (9600 8N1)

Slave address found by scan: `______` (write it here; 255 is a real possibility)

| Register | Key | Scale | Expected from LCD | Confirmed? | Notes |
|---|---|---|---|---|---|
| `0x0100` | battery_soc | 1 | ___ % | ☐ | |
| `0x0101` | battery_voltage | ÷10 | ___ V | ☐ | |
| `0x0102` | battery_current | ÷100 | ___ A | ☐ | **UNVERIFIED** — missing upstream. Confirm sign for discharge vs charge |
| `0x0103` | battery_temperature | bits 0-6, sign bit 7 | ___ °C | ☐ | |
| `0x0103` | controller_temperature | bits 8-14, sign bit 15 | ___ °C | ☐ | |
| `0x0104` | load_voltage | ÷10 | ___ V | ☐ | |
| `0x0105` | load_current | ÷100 | ___ A | ☐ | |
| `0x0106` | load_power | 1 | ___ W | ☐ | |
| `0x0107` | solar_voltage | ÷10 | ___ V | ☐ | |
| `0x0108` | solar_current | ÷100 | ___ A | ☐ | |
| `0x0109` | solar_power | 1 | ___ W | ☐ | |
| `0x010B` | min_battery_voltage_today | ÷10 | ___ V | ☐ | |
| `0x010C` | max_battery_voltage_today | ÷10 | ___ V | ☐ | |
| `0x010F` | max_solar_power_today | 1 | ___ W | ☐ | |
| `0x0110` | min_solar_power_today | 1 | ___ W | ☐ | |

Registers that exist but are undocumented in the reference map — sweep the
neighbouring space and record anything that changes with a physical event:

```bash
solarmodbus raw --port /dev/ttyUSB0 --driver renogy_rover --slave <N> --start 0x0111 --count 0x20
solarmodbus raw --port /dev/ttyUSB0 --driver renogy_rover --slave <N> --start 0x1402 --count 0x08
```

## MidNite Classic 150 — charge controller (19200 8N1, slave 10)

Addresses below are **wire addresses**, i.e. the number in MidNite's document
minus one (the spec: the map "starts at register 4101 but the packet itself
sends out address 4100"). The doc number is in each note.

Slave address found by scan: `______` (default 10; a Classic also answers 255,
so expect the same device to appear twice)

```bash
solarmodbus scan --port /dev/ttyUSB0 --driver midnite_classic
solarmodbus raw  --port /dev/ttyUSB0 --driver midnite_classic --slave 10 --start 4100 --count 52
```

| Wire addr | Doc | Key | Scale | Expected from LCD | Confirmed? | Notes |
|---|---|---|---|---|---|---|
| `4100` | 4101 | unit_type | byte | **must read 150** | ☐ | The decisive check: 150 proves the map matches the hardware. 200/250/251 mean a different Classic |
| `4114` | 4115 | battery_voltage | ÷10 | ___ V | ☐ | |
| `4115` | 4116 | pv_voltage | ÷10 | ___ V | ☐ | Spec's own worked example: 1201 → 120.1 V |
| `4116` | 4117 | battery_current | ÷10 | ___ A | ☐ | **Unsigned in the spec.** With the PV covered, does it read 0 or a huge number? That settles the sign convention |
| `4118` | 4119 | battery_power | 1 | ___ W | ☐ | Should ≈ 4114 × 4116 |
| `4119` | 4120 | charge_stage / operating_state | high byte / low byte | stage name | ☐ | 4 = bulk MPPT, 5 = float, 3 = absorb |
| `4125`+`4126` | 4126/4127 | lifetime_energy | **1 or ÷10?** | ___ kWh | ☐ | **Unresolved disagreement.** The spec gives no scale; ClassicMQTT divides by 10. Compare against the LCD's lifetime yield |
| `4127`+`4128` | 4128/4129 | lifetime_amp_hours | 1 | ___ Ah | ☐ | Confirms pair word order: low word at the lower address |
| `4131` | 4132 | battery_temperature | ÷10 | ___ °C | ☐ | Reads 25 °C with no external sensor fitted — that itself is a useful confirmation |
| `4132` | 4133 | fet_temperature | ÷10 | ___ °C | ☐ | Signed per ClassicMQTT; spec is silent |
| `4325` | 4326 | modbus_address | 1 | should read 10 | ☐ | Read it back after any address change |

Pair word order is confirmed if `lifetime_amp_hours` is a plausible number rather
than something ~65536× too large or scrambled.

## When confirmed

Copy the built-in map (`src/solarmodbus/registers/<driver>.json`) to the repo-root
`registers/<driver>.json`, delete the `"unverified": true` flags for rows you
confirmed, correct any scale factors, and run with
`--registers-dir ./registers`. Root maps override built-ins, so the confirmed map
wins without touching package data.

## Wiring checks (before powering anything)

| Check | Result |
|---|---|
| Rover port type (RJ12 / RJ45 / other) | ______ |
| Port is true RS232 levels or TTL | ______ |
| Adapter chip (FT232? Prolific?) | ______ |
| Continuity pin-to-pin with the cable built | ______ |
| Common ground established | ______ |
| `ls -l /dev/ttyUSB*` after plug-in | ______ |
| `groups \| grep dialout` | ______ |

**Never** put RS232 ±12 V on an ESP8266 pin. If the port is TTL, a MAX3232 is
still the right choice for the eventual ESP build, but a direct TTL link is
possible for the host-adapter phase.

## Polling safety

Rover 40A units are reported to **freeze** under 3 s polling, recoverable only by
power-cycling both solar and battery. The 10 s floor in the driver map is not
conservatism for its own sake — do not lower it during bring-up. If a freeze is
observed, stop, note the interval, and record it here.

Freeze observed at ___ s interval: ☐ yes ☐ no

The Classic has no documented maximum poll rate in Rev C.4, so the 10 s floor on
`midnite_classic` is an assumption carried over from the Rover, not a quoted
limit. If the Classic's RS-232 port stops answering or the unit misbehaves at a
shorter interval, record it here and raise the floor in the map.
