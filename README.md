# solarmodbus

Modbus RTU solar device monitoring + relay control for Home Assistant.
**Device register maps are data, not code** — adding a device means adding a JSON
map, never editing the app.

One app covers all of the systems here (a 12 V Renogy Rover, a 48 V PowMr
inverter, and a MidNite Classic 150 — all Modbus RTU over RS232) because the
transport, MQTT contract, discovery, relays, polling policy and dashboard are
identical. Only the serial settings and the register map differ.

Shipped maps: `renogy_rover`, `powmr_hvm`, `midnite_classic`.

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
  config.py     YAML config; enforces the per-driver poll floor
  cli.py        drivers / scan / read / raw / write / run
  registers/    the register maps (JSON)
  drivers/      thin per-driver loaders, separable into their own packages
scripts/
  fake_serial.sh  socat PTY pair
  fake_rover.py   pymodbus RTU slave seeded from a register map
tests/          unit + fake-instrument + real Modbus over a virtual serial pair
```

## MQTT contract

Discovery: `homeassistant/<component>/<device_id>/<object>/config` (retained)
State: `solar/<device_id>/state/<key>` (retained)
Availability: `solar/<device_id>/availability` — `online`/`offline`
Process availability: `solar/_process/availability` — carries the MQTT last will

Entities watch **both** topics with `availability_mode: "all"`. paho keeps one
will per connection, so a per-device will would leave every device but the last
without one; the process will covers a crashed poller (all devices offline at
once) while the device topic covers one dead instrument.

Switches are `optimistic: false`: the bridge echoes the actual coil level, so HA
cannot drift from reality.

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
pytest -q          # 69 tests; virtual-serial tests skip if socat is missing
ruff check src tests scripts && ruff format --check src tests scripts
mypy               # strict
```

## Deliberate constraints

- The poll interval is floored by the driver map. Config values below it are
  rejected at load time, not silently accepted.
- Writes are never auto-retried, and control writes are refused unless
  `publish_controls: true`.
- Availability starts `offline`. Announcing `online` before any successful read
  would present stale or absent data as fresh.
- After repeated failures the poller backs off (capped at 5 min) instead of
  hammering a bus that has already shown it can freeze.
