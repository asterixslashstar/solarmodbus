# ESP8266 firmware plan

Target board: **NodeMCU v1.0/v2 (ESP8266, 4 MB flash)**. One firmware build for
every supported solar device; the device type is configuration, not a compile
flag.

The firmware speaks the **same MQTT contract** as the Python poller, so Home
Assistant automations, the dashboard, and the rule set points do not change when
the host is removed. It also runs the **voltage rules locally**, which is the
whole reason the rules live in the app rather than in HA automations: a broker or
host outage must not leave an inverter running on a flat battery.

## What is in scope

| In | Out (for now) |
|---|---|
| Modbus RTU master over RS232 (Renogy / PowMr / MidNite) | a web UI on the device |
| ADS1115 / INA226 ADC front end for a generic PWM controller | auto-detection of Modbus device types |
| Relay outputs with safe state | multi-drop RS485 addressing beyond one slave |
| Local voltage rules (hysteresis + debounce) | OTA (stubbed, not enabled) |
| MQTT discovery, retained state, LWT | more than two relay outputs |
| Set points writable over MQTT, token-gated | ESP32 |

## One build, configured per device

`config.json` on LittleFS names the device type. Auto-detection is used only
where it is genuinely cheap and cannot be wrong:

| Device type | Detection | Why |
|---|---|---|
| `ads1115` | **automatic** — probe I2C `0x48`–`0x4B`, confirm by reading the config register back as `0x8583` | an I2C probe is one transaction and the reset value is unambiguous |
| `ina226` | **automatic** — probe `0x40`–`0x4F`, confirm manufacturer ID `0x5449` at `0xFE` and die ID `0x2260`/`0x2261` at `0xFF` | TI publishes those IDs; a false positive is essentially impossible |
| `renogy_rover`, `powmr_hvm`, `midnite_classic` | **explicit flag only** | a Modbus read that answers tells you *something* is there, not *what*. Guessing a register map is how you end up writing a set point into an inverter |
| `pwm_adc` | **explicit flag only** | an ADC bridge that publishes its measurements as a Modbus register file (`../src/solarmodbus/registers/pwm_adc.json`). It is read exactly like a real instrument, so there is nothing to detect and nothing to guess |

So: ADC-based types auto-detect, serial types must be declared. The firmware
says so on the console and publishes `unknown_device_type` rather than guessing.

## Pin map (NodeMCU)

The boot-mode pins are not free. Getting this wrong produces a board that does
not boot, which reads as a dead device.

| Function | NodeMCU pin | GPIO | Constraint |
|---|---|---|---|
| I2C SDA (ADS1115 / INA226) | D2 | 4 | free |
| I2C SCL | D1 | 5 | free |
| Modbus TX → MAX3232 T1IN | D7 | 13 | free |
| Modbus RX ← MAX3232 R1OUT | D5 | 14 | free |
| Relay 1 (active-low module) | D3 | 0 | **must be HIGH at boot** — a pull-up plus an active-low input means HIGH = relay OFF, so this pin is *correct* for a relay, not a hazard |
| Relay 2 (active-low module) | D4 | 2 | **must be HIGH at boot** — same reasoning |
| Status LED | built-in | 2 | shared with relay 2; use the relay's own LED when D4 is a relay |

**Never used:** GPIO15/D8 (must be LOW at boot; an attached RS232 transceiver
holds it wrong — `powmr_comm` uses D8 as Modbus TX and must not be copied),
GPIO12/D6 (must be LOW at boot; an idle-high RS232 line breaks it), GPIO16/D0
(no pull-up, no pin interrupt), GPIO1/GPIO3 (the flashing/logging UART).

Modbus runs on `SoftwareSerial`. The ESP8266 has one usable hardware UART and it
is the one USB flashing goes through; taking it for Modbus means no console and a
flashing ritual. At 9600 baud the software UART is adequate, and the batched
single-transaction read policy keeps bus time small.

**Caveat, untested:** `SoftwareSerial` bit-banging degrades above roughly 19200
baud, and the MidNite Classic map is 19200. A Classic on this board is at the
edge of what the bit-bang can do and has never been measured. If it proves
unreliable, the options are a hardware-UART shield with a level shifter and no
USB console, or leaving the Classic on the host poller, which is the honest
answer until someone tries it.

## Electrical constraints that are not negotiable

- **Never** put RS232 ±12 V on an ESP8266 pin. Use a 3.3 V MAX3232/SP3232.
- The ESP8266 ADC is 1 V full-scale, 11-bit, non-linear near the rails. **Not
  used.** Battery and panel voltage come from an external ADS1115 (16-bit).
- Reading **PV− on a common-positive controller**: when the PWM MOSFET is off,
  PV+ sits at BATT+ while a 22 V Voc panel drives PV− to about −8.5 V relative
  to BATT− (13.5 V battery). The divider bottom is biased to 3.3 V instead of
  ground so the ADC pin stays in range, and firmware computes
  `V_panel = V_batt − V_PV-`. Scaling is `v = v_adc * ratio + bias` with `bias`
  applied after the ratio, so a 3.3 V bias at ratio 5 is configured as
  `bias: -13.2`. The burst duty count compares the *scaled* channel voltage
  against zero, which is what makes a dark window read 0 % duty.
- PWM chopping is ~25–100 Hz, so one instantaneous read bounces between 0 V and
  −(Voc − Vbatt). A 50–100 ms burst gives a duty cycle; duty infers the charge
  stage (100 % bulk, pulsing absorption/float, 0 % night/idle).
- **DC relays:** a 10 A/250 VAC relay arcs and welds under DC. For more than
  ~5–10 A at 12/24 V use a logic-level N-channel MOSFET board (dual AOD4184), a
  DC-rated SSR, or an automotive 30–40 A relay driven through an optocoupler.
- **Never switch the battery line while the panels are pushing current.** Relays
  go on the load side, or PV is disconnected first.
- Relays need their own 5 V supply and opto drivers; ESP GPIOs cannot drive
  coils and the 3.3 V rail cannot supply them.

## Rules on the device

`rules.cpp` is a direct port of `src/solarmodbus/rules.py`: per-source
engage/release latches, ANDed, debounce measured on the clock, `on_stale`
handling, and the same validation (an inverted pair is rejected at config load,
not run into the ground). Keeping the two implementations behaviourally identical
is what lets a rule be tuned on the host and then run on the device with no
surprise.

Set points arrive over MQTT on the same topics the Python poller uses, are
validated before being accepted, and are persisted to LittleFS so a reboot cannot
silently revert a threshold someone tuned last week.

**Broker loss is not the same as instrument loss.** The failsafe fires when the
instrument stops answering, always. Losing the broker does not force anything by
default, because the rules still have fresh local readings and keep deciding — a
WiFi outage cutting a dump load that is protecting the battery from overcharge
would be its own failure. `mqtt.failsafe_after` opts into failing safe on broker
loss; it is correct for an inverter whose safe state is OFF and wrong for a
diverter whose safe state is ON. The host poller behaves the same way.

## Auth

`command_token` mirrors the host: write commands must arrive on
`<root>/<device>/set/<token>/<key>`. As on the host this is a gate, not
authentication — broker auth plus TLS is the boundary. See
[`../docs/MQTT-AUTH.md`](../docs/MQTT-AUTH.md).

## Register maps: one source of truth

The JSON maps in `src/solarmodbus/registers/` generate the firmware's Modbus
tables: `tools/gen_regmap.py` reads them through the app's own loader
(`spec_from_dict`) and emits `include/device_profile_gen.h`. A scale factor,
address or signedness flag therefore cannot disagree between the two languages.

`../tests/test_firmware_regmap.py` runs the generator with `--check` and then
compares every generated row against the map it came from, so a stale header
fails the Python test suite rather than shipping.

What is still hand-written: the ADS1115/INA226 register layout in
`include/regmap.h`. That is acceptable — those are datasheet constants for two
specific chips, not a map someone in the community would contribute.

## Build and flash

```bash
pip install platformio
cd firmware
pio run                    # build
pio run -t upload          # flash over USB
pio device monitor         # console
pio run -t uploadfs        # push data/config.json to LittleFS
```

Verified building in this repo's environment: PlatformIO Core 6.2.0 with the
`espressif8266` platform pinned at 4.2.1 in `platformio.ini`, which resolves
Arduino framework 3.30102.0 (Arduino core 3.1.2, not the 2.7.4 this plan first
recorded). Size after the review fixes: **RAM 48.7 % (39 916 / 81 920 B), Flash
34.2 % (356 923 / 1 044 464 B)**.

PlatformIO wants to write `~/.platformio`. If that directory exists but is not
writable from the current context, point it elsewhere:

```bash
PLATFORMIO_CORE_DIR=/tmp/pio-core pio run
```

## Order of work

Steps 1-6 are written and the project builds; what has *not* happened is any of
the hardware validation. The remaining order is:

1. ~~MQTT contract + discovery + LWT.~~ Written. **Confirm entities appear in
   HA** — the discovery payloads mirror the Python publisher's, and the Python
   ones were themselves never checked against a live HA either.
2. ~~ADS1115 read path.~~ Written. **Measure the divider ratios with a
   multimeter** before trusting a single number; `ratio` and `bias` in
   `data/config.json` are placeholders.
3. ~~Relay outputs + safe state.~~ Written. **Verify the boot level of GPIO0 and
   GPIO2 with a meter** before connecting a relay module.
4. ~~Rules port + set points over MQTT.~~ Written and parity-tested against
   `rules.py` (`test/run_parity.sh`).
5. ~~Register-map → C header generator.~~ Written; the hand-duplication debt is
   gone.
6. ~~Modbus RTU master.~~ Written, one batched block read per poll, no retries.
   **Still gated on a confirmed register map**
   ([`../docs/CONFIRMED-MAP.md`](../docs/CONFIRMED-MAP.md)) — do not put it on a
   bus until `solarmodbus scan`/`read`/`raw` on the host has confirmed the map.

The gating reason is unchanged: the register maps are still unconfirmed
hypotheses, and reverse-engineering a map over WiFi from a firmware image is the
failure mode this plan exists to avoid. The host CLI exists precisely so that
work happens over a wire with a console attached.
