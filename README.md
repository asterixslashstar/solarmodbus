# solarmodbus

Modbus RTU solar device monitoring + relay control for Home Assistant.
**Device register maps are data, not code** — adding a device means adding a JSON
map, never editing the app.

One app covers all of the systems here (a 12 V Renogy Rover, a 48 V PowMr
inverter, and a MidNite Classic 150 — all Modbus RTU over RS232) because the
transport, MQTT contract, discovery, relays, polling policy and dashboard are
identical. Only the serial settings and the register map differ.

Shipped maps: `renogy_rover`, `powmr_hvm`, `midnite_classic`, and `pwm_adc` (a
*virtual* map — see [Cheap PWM controllers](#cheap-pwm-controllers)).

## Status

**Pre-hardware.** The register maps are transcribed from reference
implementations and are **not confirmed on this hardware**. The tool that
confirms them (`scan` / `read` / `raw`) is the point of the first bench session.
See [docs/CONFIRMED-MAP.md](docs/CONFIRMED-MAP.md).

## Quick start (no hardware needed)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'

# Virtual serial pair
./scripts/fake_serial.sh &                      # /tmp/ttyV0 <-> /tmp/ttyV1
python scripts/fake_rover.py --port /tmp/ttyV1 --driver renogy_rover --slave 255 &

solarmodbus scan --port /tmp/ttyV0 --driver renogy_rover --low 250 --high 255
solarmodbus read --port /tmp/ttyV0 --driver renogy_rover --slave 255
solarmodbus raw  --port /tmp/ttyV0 --driver renogy_rover --slave 255 --start 0x0100 --count 0x11
```

## Real hardware

```bash
# BEFORE plugging in the adapter:
sudo -A usermod -aG dialout $USER   # then a FULL re-login (not newgrp)

solarmodbus drivers
solarmodbus scan --port /dev/ttyUSB0 --driver renogy_rover   # scans 1-255
solarmodbus read --port /dev/ttyUSB0 --driver renogy_rover --slave <found>
solarmodbus raw  --port /dev/ttyUSB0 --driver renogy_rover --slave <found> --start 0x0100 --count 0x11

cp config.example.yaml config.yaml   # edit port + slave, then:
solarmodbus run --config config.yaml
```

**Use a multimeter before wiring.** Whether the Rover 20A port presents true
RS232 (±12 V) or TTL levels is unconfirmed. Never connect RS232 levels to an
ESP8266 pin.

## Commands

| Command | Purpose |
|---|---|
| `drivers` | list known drivers, their serial settings, and which registers are unverified |
| `scan` | find the slave address — **scans 1-255**, including 255 |
| `read` | one-shot decoded dump of the whole map, in one transaction |
| `raw` | raw register dump (hex/dec/signed/decoded) for map confirmation |
| `write` | write one register; requires `--yes`, never auto-retried |
| `rules` | print and validate the voltage rules a config defines |
| `run` | the long-lived poller + MQTT discovery publisher |

## Why not `renogymodbus`?

The upstream library (last push 2023-02-01) is unmaintained and its only test
fails with `ImportError: cannot import name 'extract_bits'` — the helper was
never committed. Three concrete problems this repo fixes:

1. **Slave scan is `range(0x01, 0xf8)`** = 1-247. Newer Rovers use **255**
   (upstream issue #5). `minimalmodbus` accepts 255 — its "1 to 247" docstring is
   documentation, not validation — so this repo scans 1-255.
2. **One transaction per getter.** A 14-value sweep is 14 round-trips. Rover 40A
   units are reported to **freeze under 3 s polling** (upstream issue #3). This
   repo reads the whole `0x0100+0x11` block in **one** transaction and defaults
   to a 10 s interval, enforced by the driver map.
3. **Battery current is missing** upstream. Candidate `0x0102`, marked
   `unverified` here until measured.

`minimalmodbus` is kept as the Modbus layer; `retrying` is not used — retry
policy is an explicit, testable `RetryPolicy`.

## MidNite Classic gotchas

The Classic map is the one most likely to trip you up, so the driver records the
reasoning in its `notes`:

- **Addresses are the documented register minus one.** The spec says the map
  "starts at register 4101 but the packet itself sends out address 4100". Every
  row in `midnite_classic.json` names the documented number it came from.
- **32-bit values put the low word at the lower address** — the spec writes them
  as `(([hi] << 16) + [lo])`, the opposite of the usual convention. The serial
  number at 28673/28674 is high-word-first and is deliberately not modelled.
- **A Classic also answers broadcast 255** as if it were its own address, so a
  scan sees the same device twice.
- **`(EE)` registers are not committed to EEPROM** until a Force-write-to-EEPROM
  command goes to 4160/4161, so a control write may not survive a reboot.
- **Battery current at 4116 is unsigned** in the spec and in all three reference
  implementations; the sign lives in a flag bit. Treat it as a magnitude until
  measured.

## Cheap PWM controllers

A cheap PWM charge controller has no serial port, so there is nothing to poll.
Rather than teach the app a second transport, the ADC bridge (ADS1115 or INA226
on a small MCU) presents its measurements as a **virtual register file** and
`pwm_adc` is that file's map: same `RegisterDef` rows, same discovery, same
voltage rules, no new code path. That is a deliberate one-off — analog sensing
has a datasheet, and the engineering effort here stays aimed at the serial
devices, where the real risk is a wrong scale factor or a bus that freezes under
polling.

What the bridge is expected to compute, since a controller this cheap will not:

- **Panel voltage on a common-positive controller** is `V_batt − V_PV-`. When the
  PWM MOSFET is off, `PV+` sits at `BATT+` while a 22 V Voc panel drives `PV-` to
  about −8.5 V relative to `BATT-`, so the divider bottom is biased to 3.3 V
  rather than ground and the subtraction happens in firmware. Channel scaling is
  `v = v_adc * ratio + bias` with `bias` applied **after** the ratio, in channel
  volts, so a divider bottom biased to `Vbias` at ratio `r` needs
  `bias = Vbias * (1 - r)`: a 3.3 V bias at ratio 5 is `bias: -13.2`, not `3.3`.
- **Charge stage is inferred, not read.** PWM chopping is ~25–100 Hz, so one
  instantaneous ADC sample bounces between 0 V and −(Voc − Vbatt). Sampling a
  50–100 ms burst gives a duty cycle, and duty infers the stage: 100 % bulk,
  pulsing absorption/float, 0 % night/idle. A controller holding a steady float
  without pulsing looks like bulk — that is the limit of the inference.
- **The ESP's own ADC is not used**: 1 V full-scale, 11-bit, non-linear near the
  rails and noisy.

The electrical guardrails (never RS232 ±12 V into an ESP pin, DC relay ratings,
never switching the battery line while the panels are pushing current) are in
[firmware/PLAN.md](firmware/PLAN.md).

## Firmware (ESP8266)

`firmware/` is a NodeMCU build that speaks the same MQTT contract as this
process, so HA entities, dashboards and automations do not change when the host
is removed. One build serves every device: the device type is
`data/config.json` on LittleFS, not a compile flag. Auto-detection covers the
I2C types only — a Modbus read that answers tells you *something* is there, not
*what*, and guessing a register map is how you end up writing a set point into
an inverter.

```bash
cd firmware
pio run              # build (RAM 48.7 %, Flash 34.2 % on nodemcuv2)
pio run -t upload    # flash over USB
pio run -t uploadfs  # push data/config.json to LittleFS
```

The JSON maps generate the firmware's C tables, so the two halves cannot
disagree about an address, a scale factor or a signedness flag:

```bash
python firmware/tools/gen_regmap.py          # regenerate
python firmware/tools/gen_regmap.py --check  # fail if stale (run by the tests)
./firmware/test/run_parity.sh                # rule engine + decoder parity
```

## Layout

```
src/solarmodbus/
  driver.py     RegisterDef / RegisterBlock / SerialSettings / ControlDef,
                DeviceDriver protocol, DriverRegistry, JSON map loading
  scaling.py    extract_bits / extract_signed / decode_word incl. 32-bit pairs
                (pure, tested)
  client.py     batched reads, bounded retries, slave scan 1-255
  poller.py     poll loop, availability, backoff, relay failsafe
  discovery.py  HA MQTT discovery payloads
  publisher.py  paho client, retained state, LWT
  relays.py     switch commands + comms-loss safe state
  rules.py      voltage rules: hysteresis, debounce, live set points
  config.py     YAML config; enforces the per-driver poll floor
  cli.py        drivers / scan / read / raw / write / rules / run
  registers/    the register maps (JSON)
  drivers/      thin per-driver loaders, separable into their own packages
scripts/
  fake_serial.sh  socat PTY pair
  fake_rover.py   pymodbus RTU slave seeded from a register map
tests/          unit + fake-instrument + real Modbus over a virtual serial pair
firmware/
  PLAN.md       scope, pin map, electrical constraints, order of work
  src/ include/ PlatformIO project (one build, every device type)
  data/         config.json pushed to LittleFS
  tools/        gen_regmap.py: JSON maps -> firmware C tables
  test/         host-compiled parity harnesses for rules + decoder
```

## MQTT contract

Discovery: `homeassistant/<component>/<device_id>/<object>/config` (retained)
State: `solar/<device_id>/state/<key>` (retained)
Availability: `solar/<device_id>/availability` — `online`/`offline`
Process availability: `solar/_process/availability` — carries the MQTT last will

Both are retained and published only on transitions: a poller or firmware that
is already online does not republish `online` on every reconnect. The firmware
publishes `online` on the process topic as soon as it connects, so a device
that boots while the host is down still shows as available.

Entities watch **both** topics with `availability_mode: "all"`. paho keeps one
will per connection, so a per-device will would leave every device but the last
without one; the process will covers a crashed poller (all devices offline at
once) while the device topic covers one dead instrument.

Discovery object ids may not contain dots, so a dotted register key is
flattened (`.` → `-`) in the discovery topic only; `unique_id`, `state_topic`
and `command_topic` keep the dotted key, which is what HA and any existing
automations address.

State and discovery are published at QoS 1 by the Python host. PubSubClient 2.8
has no QoS argument, so the firmware publishes QoS 0; retain flags and payloads
match.

Switches are `optimistic: false`: the bridge echoes the actual coil level, so HA
cannot drift from reality.

## Voltage rules

A rule turns a relay on or off from measured voltages, **locally** — not from a
Home Assistant automation. An automation cannot fire if this process or the
broker is down, and a battery that keeps feeding an inverter through an outage is
the failure this exists to prevent.

```yaml
relays:
  - key: inverter
    name: 120V inverter
    safe_state: false
rules:
  - key: inverter
    output: inverter
    debounce: 30            # seconds the condition must hold
    sources:
      - register: solar_voltage
        engage: 15.0        # on at or above
        release: 13.0       # off below
      - register: battery_voltage
        engage: 12.6
        release: 12.0
```

The inverter runs only while the array is producing **and** the bank is at or
above 12.6 V; it cuts out at 12.0 V and stays off until the bank is back to
12.6 V. **Different on and off values are the point** — that gap is what stops
the switching loop and gives the battery time to recharge.

| Behaviour | Why |
|---|---|
| `engage` / `release` per source | one threshold plus a voltage that sags under load is an oscillator |
| `debounce` seconds, measured on the clock | a 5 s dip must do nothing; a missed poll delays rather than skips |
| sources latch individually, then AND | each input releases at its own point |
| inverted pair rejected at load | that mistake is a relay oscillator, not a typo |
| unknown register / undeclared relay = startup error | a silently inert rule is the worst way for battery protection to fail |
| `on_stale: off` (default) | a rule that cannot see must not keep an inverter running on faith |
| `on_stale: hold` | also exempts the relay from the comms-loss failsafe |
| rule publishes a reason string | "why won't it turn on" is answerable from the dashboard |

Every threshold is **editable from Home Assistant** without restarting: each one
appears as a number entity in the device's *config* category, and each rule gets
an `enabled` switch. That switch is the supported override — a manual relay
command to a rule-owned output is refused with a message naming the rule, rather
than losing an argument every poll. `solarmodbus rules` prints what a config
defines; `run --dry-run` prints each verdict and its reason.

## Command authentication

`mqtt.command_token` moves every write topic to `solar/<device>/set/<token>/<key>`
and embeds the token in the discovery payloads, so HA keeps working and anything
that does not know it is ignored. **It is a gate, not authentication** — the
token is visible in the retained discovery payloads. The real boundary is broker
auth and ACLs: see [docs/MQTT-AUTH.md](docs/MQTT-AUTH.md).

## Adding a device

Drop a JSON map in a directory and point at it:

```bash
solarmodbus drivers --registers-dir ./registers
solarmodbus read --port /dev/ttyUSB0 --driver my_device
```

A map needs `id`, `serial`, `blocks`, and `registers`. Mark anything you have not
measured with `"unverified": true` — the CLI shows it, so a guessed scale factor
never looks authoritative.

## Development

```bash
pytest -q          # 194 tests; virtual-serial tests skip if socat is missing
ruff check . && ruff format --check .
mypy               # strict
```

## Deliberate constraints

- The poll interval is floored by the driver map. Config values below it are
  rejected at load time, not silently accepted.
- Writes are never auto-retried, and control writes are refused unless
  `publish_controls: true`.
- Availability starts `offline`. Announcing `online` before any successful read
  would present stale or absent data as fresh.
- Rules are evaluated before the comms-loss failsafe, and the failsafe gets the
  final word. A rule that wants to ride through a blind spell must say so with
  `on_stale: hold`.
- After repeated failures the poller backs off (capped at 5 min) instead of
  hammering a bus that has already shown it can freeze.
- The firmware reads **one transaction per block**, never one per register, and
  never retries a failed one. The reference library issues 14 round-trips per
  sweep and Rover 40A units are reported to freeze under sub-3 s polling; a retry
  loop on a bus that has already shown it can freeze turns one bad poll into a
  stall.
- The firmware's Modbus path is gated on a **confirmed** register map. Until a
  map is confirmed on hardware, reverse-engineering it over WiFi from a firmware
  image is the failure mode [firmware/PLAN.md](firmware/PLAN.md) is written to
  avoid.
