# Firmware implementation review

Review of the ESP8266 firmware on `main` (`0d2dfb8` + `9984883`) against
[PLAN.md](PLAN.md). Reviewed task by task, in the plan's order of work.

Verified in this environment:

| Check | Result |
|---|---|
| `pio run` (`PLATFORMIO_CORE_DIR=/tmp/pio-core`) | SUCCESS — RAM 48.1 % (39 396 / 81 920 B), Flash 34.0 % (355 067 / 1 044 464 B) |
| `./firmware/test/run_parity.sh` | rule engine parity OK, decoder OK |
| `pytest -q` | 202 passed |
| `ruff check firmware && ruff format --check firmware` | clean |
| `gen_regmap.py --check` (via `test_firmware_regmap.py`) | header is current |

The plan is implemented: all six steps exist, the register tables are generated,
the rule engine is parity-tested, and the build is reproducible. What follows is
what is wrong with it. Nothing here contradicts the plan's own gating — the
hardware validation steps are still outstanding and are not counted as defects.

---

## Remediation status

Phases A–F were implemented after this review. Re-verified afterwards:

| Check | Result |
|---|---|
| `pio run` (`PLATFORMIO_CORE_DIR=/tmp/pio-core`) | SUCCESS — RAM 48.7 % (39 916 / 81 920 B), Flash 34.2 % (356 923 / 1 044 464 B) |
| `./firmware/test/run_parity.sh` | rule engine parity OK on **levels and reason strings**, decoder OK |
| `pytest -q` | 219 passed |
| `ruff check firmware src tests` / `ruff format --check` | clean |
| `gen_regmap.py --check` (via `test_firmware_regmap.py`) | header is current |

| Finding | Status |
|---|---|
| F1 process availability never `online` | fixed — `ensureMqtt()` publishes `online` after connect, and availability is published on transitions only; `tests/test_firmware_mqtt.py::test_firmware_brings_both_availability_topics_online` pins the order |
| F2 dotted discovery object ids | fixed on both halves (`.` → `-` in the discovery topic only); `tests/test_discovery_relays.py::test_discovery_topics_are_legal_ha_topics` runs every topic through HA's real `TOPIC_MATCHER` |
| F3 `enabled` payload drift | fixed — host emits `"ON"`/`"OFF"` |
| F4 QoS / availability churn | transitions-only fixed; QoS documented (PubSubClient 2.8 `publish()` has no QoS argument, so the firmware is QoS 0) |
| F5 rule status `"-"` vs `""` | fixed — firmware publishes the reason verbatim |
| F6 set-point edit republishes all discovery | fixed — `Discovery::publishRules()` publishes only the rule entries |
| F7 `pwmBurst` ignores ratio/bias | fixed — takes `const AdcChannelConfig &`, counts excursions of the **scaled** channel voltage; counting extracted into `pwmVerdict()` and covered by `tests/test_firmware_pwm.py` via `test/pwm_main.cpp` |
| F8 bias convention | documented (`bias = Vbias * (1 - ratio)`), `data/config.json` corrected to `-13.2` |
| F9 I2C busy-spin | fixed — `delay(5)` on failure |
| F10 ADC offline rule, no backoff | fixed — ADC path uses the same 3-failure floor; poll interval backs off ×2 per failure to 300 s |
| F11 relay pins unvalidated | fixed — `Config::validate()` (duplicate pins, duplicate keys, illegal characters, bounds, unknown `on_stale`/comparator, negative debounce); host mirrors the character-set checks |
| F12 firmware validation gaps | fixed with F12's items folded into `Config::validate()` |
| F13 `ok = true` leftover, misplaced check | fixed — `load()` returns `validate()`, the unknown-output loop moved into `validate()` |
| F14 reason strings drift | fixed — C++ strings rewritten to match `rules.py`; parity harness now diffs them (`test/python_engine.py`) |
| F15 `on_stale: on` untested | fixed — two scenarios added, coverage assertion relaxed |
| F16 Modbus exception frames | fixed — `0x80`-flagged frames recognised, `lastException()`, logged separately from a timeout |
| F17 unused `SPI.h` include | fixed |
| F18 stale pins and sizes | fixed — `platform = espressif8266@4.2.1` pinned, PLAN.md/README.md corrected to framework 3.1.2 and the measured sizes |
| F19 orphans | fixed — stub deleted, `slave()`/`setSlave()`, `count()`, `MAX_REGISTER_BATCH` deleted; `usingDefaults` now used (a config that parsed but failed validation does not initialise relays at all) |
| F20 8 kB document on the stack | fixed — `DynamicJsonDocument(8192)` on the heap. A `static StaticJsonDocument<8192>` was tried and cost 8 kB of permanent RAM (48.1 % → 58.8 %), so heap-at-boot is the chosen fix |

Phase G is unchanged by this work: the hardware gates (live HA, measured divider
ratios and bias, GPIO0/GPIO2 boot levels, confirmed register map) are still
outstanding by design.

---

## Findings by plan task

### 1. MQTT contract + discovery + LWT — **has a blocking defect**

**F1 (blocker). The process availability topic is never published `online`.**
[`main.cpp`](./src/main.cpp) registers `<root>/_process/availability` as the LWT
and every discovery payload lists it in `availability` with
`availability_mode: "all"` ([`discovery.cpp`](./src/discovery.cpp)
`addAvailability`), but nothing ever publishes `online` there. The host does
(`poller.start` → `set_process_availability(True)`). Consequence: after the first
broker disconnect the retained `offline` stays in the broker forever, and *every*
entity of the device goes permanently unavailable even after the device
reconnects. On a fresh broker it works only because an empty availability topic
is treated as available.

**F2 (blocker). Dotted rule paths are illegal HA discovery object ids.**
Discovery topics are
`homeassistant/number/<device>/rule.<rule>.<register>.engage/config`. HA's
discovery topic matcher is
`(?P<component>\w+)/(?:(?P<node_id>[a-zA-Z0-9_-]+)/)?(?P<object_id>[a-zA-Z0-9_-]+)/config`
— `object_id` may not contain dots. HA logs *"Received message on illegal
discovery topic"* and ignores the config, so **no rule set-point entity is ever
created** on either half of the project. The state/command topics may keep the
dotted key (they are not matched by that regex); only the discovery *object id*
has to be sanitised. This is a host-side bug too — `discovery.py` emits the same
topics — and `test_rule_mqtt_paths_are_the_same_dotted_keys` only asserts the
absence of `/`, so it cannot catch it.

**F3 (contract drift). The `enabled` state payload differs between halves.**
The firmware publishes `"ON"`/`"OFF"`
(`main.cpp` `publishRuleValues`); the host publishes `1`/`0`
(`rules.rule_config_values` → `publish_rule_values`) to the same topic, against
a discovery payload declaring `state_on: "ON"`. The host's switch entity reads
wrong. Pick one (ON/OFF matches the discovery payload) and change the host.

**F4 (contract drift). QoS and retained-availability churn.**
The host publishes everything at QoS 1; PubSubClient publishes at QoS 0
(`mqtt.publish(topic, payload, retained)`), including the availability topics.
The firmware also republishes retained availability on every poll, where the host
publishes a transition exactly once (`Poller._set_online`). Harmless, but it is
a difference in the same contract, and it costs a publish per poll.

**F5 (minor). Rule status payload differs.** Firmware writes `"-"` when the
reason is empty; the host writes `""`.

**F6 (minor). Set-point change republishes all discovery.**
`applyRuleCommand` calls `Discovery().publish(...)`, i.e. every entity of the
device, on each threshold edit. The host republishes only the rule entries
(`publish_rule_config`). On a 32-register MidNite map that is ~40 retained
publishes per nudge of a slider.

### 2. ADS1115 read path — **one real bug, one unresolvable placeholder**

**F7 (bug). `pwmBurst` ignores the channel's `ratio`/`bias`.**
[`sensors.cpp`](./src/sensors.cpp) `pwmBurst` builds a throwaway
`AdcChannelConfig` with `ratio = 1.0`, `bias = 0.0` and calls "low" anything below
−0.5 V. With the front end the plan actually specifies — divider bottom biased to
3.3 V — the MOSFET-off excursion sits around **+0.9 V**, not below zero. The burst
would report 100 % duty forever and `charge_stage` would read "bulk" in the dark.
It must read through the configured channel (or take an explicit threshold).

**F8 (documentation). The `bias` convention is not what the config implies.**
`v = v_adc * ratio + bias` applies `bias` *after* scaling, so the correct value for
a divider bottom biased to `Vbias` is `Vbias * (1 - ratio)` (−13.2 V for
`ratio = 5`), not `3.3`. `data/config.json` says `3.3`. The plan already marks
these as placeholders, so this is a documentation/API problem rather than a
measurement problem — but as written an operator who measures the bias with a
multimeter will still get the wrong number. Either document the formula or take
the bias in pre-scale volts.

**F9 (minor). `pwmBurst` busy-spins on I2C failure.** `if (!readAds1115(...))
continue;` inside `while (millis() - started < windowMs)` spins for the whole
window with no delay when the chip is absent.

**F10 (parity gap). No failure backoff on the ADC path, and the offline rule
differs from the Modbus path.** The Modbus path uses
`consecutiveSweepFailures >= 3`; the ADC path sets `deviceOnline = any` in one
step. The host backs off exponentially to 5 min (`backoff_interval`); the
firmware never does.

### 3. Relay outputs + safe state — **correct, one gap**

Boot levels are right: `RelayOutputs::begin` writes the level before anything can
command it, `activeLow` defaults true, so GPIO0/GPIO2 sit HIGH at boot as the pin
map requires. `applyFailsafe` respects both `hold_on_comms_loss` and the
`on_stale: hold` outputs, matching `relays.apply_failsafe`.

**F11 (gap). Nothing validates relay pins.** `config.h` defaults `pin = 0` for
every relay, so a config that declares two relays without `pin` puts both on
GPIO0 and they fight every poll. Duplicate keys have the same effect
(`RelayOutputs::indexOf` finds only the first). The host's config layer has no
equivalent check either, but on the device it is a hardware fault.

### 4. Rules port + set points over MQTT — **behaviourally faithful, validation is not**

The parity harness passes and the state machine matches `rules.py`: per-source
latches, engage inclusive / release exclusive, first-look acts at once, debounce
on the clock via `settle()`, stale path leaves the latches alone.

**F12 (parity gap). The firmware skips validations the host enforces.**
`parseRule` in [`config.cpp`](./src/config.cpp) accepts a comparator string it
does not recognise (documented, fine) but also accepts `on_stale` garbage,
`maximum <= minimum`, `step <= 0`, and rule keys/outputs containing characters
that are illegal in an MQTT topic segment (`rules_from_dicts` rejects all of
these). `mergeRuntimeState` re-validates the pair but not the bounds.

**F13 (dead code).** The rule-output-must-name-a-relay check inside
`Config::load` runs *before* `mergeRuntimeState`, and `Config::load` has a
`const bool ok = true;` that is returned unchanged — a leftover.

**F14 (minor). Reason strings drift from the host's.** Firmware:
`"device offline: on_stale=off"`; host: `"device offline: on_stale=off"` — but
for the hold case the firmware writes `"device offline: holding"` where the host
writes `"holding: device offline"`, and the not-engaged branch drops the host's
`still`. The parity fixture compares levels only, so this is invisible.

**F15 (minor). `on_stale: on` is never exercised against the C++ engine.**
`test_fixture_covers_both_comparators_and_all_stale_actions` asserts
`{off, hold}` and notes the gap in a comment. It is a real gap, not a benign one:
`STALE_ON` is the branch a diverter depends on.

### 5. Register-map generator — **clean**

`gen_regmap.py` reads the maps through `spec_from_dict`, the header is current,
and `test_firmware_regmap.py` covers staleness, row-by-row equality, block
indices, pair containment and the `config.h` enum ↔ profile set. No changes
needed. One note: the generated `state_class` is carried but only emitted when
`device_class` is set, which matches the host.

### 6. Modbus RTU master — **correct for the policy, two gaps**

One transaction per block, no retries, stale-byte flush, CRC verified, exception
responses fall through to "no readings", pair registers skipped rather than read
past the buffer. Matches the plan.

**F16 (parity gap). Modbus exception responses are not distinguished from a
timeout.** A `0x83` exception frame is shorter than `expected`, so it fails the
length check and looks identical to a dead bus. Worth a log line: "slave exists
and refuses this register" and "slave is not answering" are different diagnoses,
and the difference matters exactly when confirming a map.

**F17 (minor). `#include <SPI.h>` in `main.cpp` is unused** and pulls the SPI
library into the LDF graph (visible in the build's dependency tree).

### Cross-cutting

**F18 (docs). The build pins in the plan do not match the build.** PLAN.md and
README.md claim PlatformIO Core 6.2.0 / `espressif8266` 4.2.1 / Arduino
framework 2.7.4 and "RAM 48.5 % (39 752 B)". The build here resolves
`framework-arduinoespressif8266 @ 3.30102.0 (3.1.2)` and reports 48.1 %
(39 396 B). `platformio.ini` pins the *libraries* but not the platform, so the
"pinned" claim is only half true and the size figures are stale.

**F19 (orphaned code).**
- `firmware/test/stubs/SoftwareSerial.h` is never used: the harness compiles
  `rules.cpp` and `decode.cpp`, and `decode.cpp` does not include
  `SoftwareSerial.h`. Its header comment ("links modbus.cpp for its decoder") is
  also wrong — the decoder lives in `decode.cpp`.
- `ModbusRtu::slave()` / `setSlave()` — no callers.
- `RelayOutputs::count()` — no callers.
- `Config::usingDefaults` — written in four places, never read.
- `MAX_REGISTER_BATCH = 60` in host `discovery.py` — no callers.

**F20 (stack headroom).** `Config::load` puts a `StaticJsonDocument<8192>` on the
stack (≈8.2 kB) on a core whose Arduino loop stack is 4 kB by default; the
`Reading readings[40]` (320 B) and `holdKeys[4]` in `loop()` are fine. The build
succeeds and the plan's RAM figure is a static-data figure, so this is not proven
to fail — but it is the one place the firmware's own "the ESP8266 stack is small"
comment is contradicted by the code.

---

## Development plan

Ordered so that each phase ends with something testable. Phases A and B are the
ones that make step 1 of the plan ("confirm entities appear in HA") worth doing
at all.

### Phase A — make the MQTT contract actually work (F1, F2, F3)

1. Publish `<root>/_process/availability` = `online` immediately after a
   successful `mqtt.connect()` in `ensureMqtt()`, and re-publish it on every
   reconnect. Add a test asserting the firmware's connect path writes both
   availability topics.
2. Sanitise the discovery **object id** only: map `.` to `-` (or `_`) when
   building `topicConfig(...)` for the rule number/switch/sensor entries, on both
   the firmware (`discovery.cpp`) and the host (`discovery.py`). Keep
   `unique_id` and the state/command topics as they are so existing HA entities
   and automations are unaffected where they already work.
3. Add a Python test that runs every discovery topic from `build_discovery` and
   `rule_entries` through HA's `TOPIC_MATCHER` regex. This is the test that was
   missing; without it the same class of bug returns.
4. Change the host's `rule_config_values` to emit `"ON"`/`"OFF"` for the
   `enabled` path (or make both sides emit `1`/`0` and fix the discovery
   payload's `state_on`/`state_off`). Update `test_publisher.py` and
   `test_firmware_mqtt.py` to pin the chosen form.

**Done when:** a retained-availability reconnect leaves the entities available,
and the topic-matcher test passes for every entity the firmware publishes.

### Phase B — fix the ADC path (F7, F8, F9)

5. Give `pwmBurst` the channel config (or an explicit `lowThreshold`), and derive
   the threshold from `ratio`/`bias` rather than a hardcoded −0.5 V.
6. Document the bias formula in `config.h` and in `data/config.json`, or change
   the model to `v = (v_adc + bias) * ratio` and update the placeholder values.
7. Add a short delay (or a sample cap) to the I2C-failure branch of `pwmBurst`.

**Done when:** a host-side unit test over `pwmBurst`'s counting logic (extract
the counting from the I/O loop so it is testable) shows that a biased channel
with a 50 % duty input reports ~50 %, not 100 %.

### Phase C — config validation parity (F11, F12, F13)

8. Add `Config::validate(config, error, size)` to the firmware covering: rule
   key/output character set, rule output names a declared relay,
   `maximum > minimum`, `step > 0`, duplicate relay pins, duplicate relay keys.
   Call it from `setup()` after `Config::load` and after `mergeRuntimeState`.
9. Remove the `const bool ok = true;` leftover and move the existing
   unknown-output loop into `validate()`.
10. Mirror the duplicate-pin and illegal-character checks in the host's
    `config.py` so a YAML config fails the same way.

**Done when:** `tests/test_config.py` gains cases for duplicate pins and illegal
rule characters, and a firmware config with those defects reports the error on
the console instead of driving two relays from one GPIO.

### Phase D — contract details and parity coverage (F4, F5, F10, F14, F15)

11. Publish availability only on transition (track the last published value, as
    `DeviceRuntime.published_availability` does).
12. Align the reason strings with `rules.py` — and then extend the parity
    harness to compare the reason string, not just the level. This is the change
    that makes "direct port" mean what it says.
13. Add `on_stale: on` scenarios to `tests/fixtures/rule_scenarios.json` and
    relax the coverage assertion in `test_firmware_rules.py`.
14. Decide on QoS: either document "firmware publishes QoS 0, host QoS 1" in the
    MQTT contract doc, or use `mqtt.publish(topic, payload, length, retained, 1)`
    for availability and state.
15. Add the host's exponential backoff to the firmware's poll scheduling, or
    record in PLAN.md that the firmware deliberately does not back off.

**Done when:** `run_parity.sh` diffs reason strings as well as levels, and the
fixture covers all three `on_stale` actions.

### Phase E — Modbus diagnostics (F16)

16. Recognise a Modbus exception frame (`func | 0x80`) in
    `ModbusRtu::readRegisters` and log the exception code separately from a
    timeout. Cheap, and it is the difference between "the map is wrong" and "the
    device is not there" when someone is filling in
    [`../docs/CONFIRMED-MAP.md`](../docs/CONFIRMED-MAP.md).

### Phase F — housekeeping (F17, F18, F19, F20)

17. Delete `#include <SPI.h>` from `main.cpp`.
18. Delete or use the orphans: `SoftwareSerial.h` stub (or fix its comment and
    keep it for a future `modbus.cpp` host test), `slave()`/`setSlave()`,
    `RelayOutputs::count()`, `Config::usingDefaults` (or surface it: a
    `config_defaults` diagnostic entity would make "the device is running on
    defaults" visible in HA, which is what the field was meant for),
    `MAX_REGISTER_BATCH` in `discovery.py`.
19. Pin the platform in `platformio.ini` (`platform = espressif8266@4.2.1`) or
    correct PLAN.md/README.md to the versions actually resolved, and refresh the
    RAM/Flash figures.
20. Move the `StaticJsonDocument<8192>` in `Config::load` to a static or
    `yield`-friendly allocation, or add `-DARDUINO_LOOP_STACK_SIZE=8192` with a
    comment explaining the trade.

### Phase G — the plan's own outstanding gates (unchanged)

These are the plan's steps 1–3 and 6, restated because Phase A is what makes
step 1 meaningful:

- Confirm entities appear in a live HA (after Phase A).
- Measure the divider ratios and bias with a multimeter (after Phase B, which
  defines what to measure).
- Verify the boot level of GPIO0/GPIO2 with a meter before connecting a relay
  module.
- Keep the Modbus path gated on a confirmed register map.
