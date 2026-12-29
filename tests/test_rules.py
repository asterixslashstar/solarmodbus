"""The voltage rule state machine: hysteresis, debounce, and stale data.

These tests are the specification for the behaviour that motivated the feature:
an inverter that runs only when panel *and* battery are above a set point, does
not restart until the battery has recovered past a *different* set point, and
never oscillates. Each test names the failure it prevents.

Set-point convention, stated once because it is easy to invert: ``engage`` is
the value at which the rule turns its output ON, ``release`` the value at which
it turns OFF. For ``comparator: above`` that means engage > release (on at
12.6 V, off at 12.0 V). Engage is inclusive, release is exclusive.
"""

from __future__ import annotations

import pytest

from solarmodbus.rules import (
    ABOVE,
    RuleEngine,
    VoltageRule,
    parse_rule_path,
    rule_config_paths,
    rule_config_values,
    rule_from_dict,
    rule_path,
    rules_from_dicts,
)


class Clock:
    """Manually advanced clock so debounce is testable without sleeping."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Recorder:
    """Stands in for ``RelayController.set``; records what the rules commanded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, key: str, state: bool) -> bool:
        self.calls.append((key, state))
        return state


def inverter_rule(debounce: float = 10.0) -> VoltageRule:
    """The motivating case: a 120 V inverter fed only when panel AND battery are up.

    Battery on at 12.6 V, off at 12.0 V is the anti-chatter pair the request
    asked for: the inverter cuts out on the way down at 12.0 V and stays off
    until the battery has genuinely recovered to 12.6 V, which is what gives it
    time to recharge.
    """
    return rule_from_dict(
        {
            "key": "inverter",
            "output": "inverter",
            "debounce": debounce,
            "sources": [
                {"register": "solar_voltage", "engage": 15.0, "release": 13.0},
                {"register": "battery_voltage", "engage": 12.6, "release": 12.0},
            ],
        }
    )


def engine(rule: VoltageRule, clock: Clock | None = None) -> tuple[RuleEngine, Recorder, Clock]:
    clock = clock or Clock()
    recorder = Recorder()
    return RuleEngine([rule], recorder, clock=clock), recorder, clock


# --- parsing ------------------------------------------------------------------


def test_rule_needs_sources() -> None:
    with pytest.raises(ValueError, match="sources"):
        rule_from_dict({"key": "x", "output": "relay_1"})


def test_release_above_engage_is_rejected_as_chatter() -> None:
    """The likeliest config mistake: an inverted hysteresis pair."""
    with pytest.raises(ValueError, match="must be below engage"):
        rule_from_dict(
            {
                "key": "bad",
                "output": "relay_1",
                "sources": [{"register": "battery_voltage", "engage": 12.0, "release": 13.0}],
            }
        )


def test_below_comparator_rejects_the_mirrored_mistake() -> None:
    with pytest.raises(ValueError, match="must be above engage"):
        rule_from_dict(
            {
                "key": "booster",
                "output": "booster",
                "sources": [
                    {
                        "register": "battery_voltage",
                        "engage": 11.8,
                        "release": 11.5,
                        "comparator": "below",
                    }
                ],
            }
        )


def test_unknown_comparator_is_rejected() -> None:
    with pytest.raises(ValueError, match="comparator must be"):
        rule_from_dict(
            {
                "key": "x",
                "output": "relay_1",
                "sources": [{"register": "v", "engage": 1, "comparator": "sideways"}],
            }
        )


def test_missing_engage_names_the_rule_and_field() -> None:
    with pytest.raises(ValueError, match="rule 'x' source 'v': 'engage' is required"):
        rule_from_dict({"key": "x", "output": "r", "sources": [{"register": "v"}]})


def test_duplicate_rule_keys_are_rejected() -> None:
    one = {"key": "dup", "output": "a", "sources": [{"register": "v", "engage": 1}]}
    with pytest.raises(ValueError, match="duplicate rule key"):
        rules_from_dicts([one, one])


def test_rule_key_with_a_dot_is_rejected() -> None:
    """Rule keys become one MQTT topic segment; a dot would break the path."""
    with pytest.raises(ValueError, match="may only contain"):
        rules_from_dicts(
            [{"key": "a.b", "output": "a", "sources": [{"register": "v", "engage": 1}]}]
        )


def test_bad_bounds_are_rejected() -> None:
    """HA's number entity needs min < max or the slider is unusable."""
    with pytest.raises(ValueError, match="must be above minimum"):
        rule_from_dict(
            {
                "key": "x",
                "output": "r",
                "sources": [
                    {"register": "v", "engage": 5, "release": 4, "minimum": 20, "maximum": 10}
                ],
            }
        )


def test_default_hysteresis_band_is_applied_when_release_is_omitted() -> None:
    rule = rule_from_dict(
        {
            "key": "booster",
            "output": "booster",
            "sources": [{"register": "battery_voltage", "engage": 11.8, "comparator": "below"}],
        }
    )
    assert rule.sources[0].effective_release == pytest.approx(12.1)


def test_rules_round_trip_through_dicts() -> None:
    rule = inverter_rule()
    assert rule_from_dict(rule.to_dict()) == rule


# --- hysteresis ---------------------------------------------------------------


def test_first_poll_asserts_the_output_instead_of_waiting_for_a_crossing() -> None:
    """Without this the relay would sit in its initial state until a threshold
    was crossed, which for an inverter can mean it never turns on at all."""
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
    assert recorder.calls == [("inverter", False)]


def test_both_sources_must_be_satisfied_before_the_output_turns_on() -> None:
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
    assert recorder.calls == [("inverter", False)], "panel alone must not start the inverter"
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls == [("inverter", False), ("inverter", True)]


def test_off_at_the_off_point_and_back_on_only_at_the_on_point() -> None:
    """The core of the request: cut out at 12.0 V, stay off until 12.6 V."""
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", True)

    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.9})
    assert recorder.calls[-1] == ("inverter", False), "must cut out below the release point"

    # Recovering past the *off* point must not restart it: the battery has to
    # reach the on point, which is the recharge time the request asked for.
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 12.3})
    assert recorder.calls[-1] == ("inverter", False), "must wait for the engage point"

    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 12.6})
    assert recorder.calls[-1] == ("inverter", True), "engage is inclusive at exactly 12.6 V"


def test_a_sag_between_the_two_points_never_causes_chatter() -> None:
    """Twenty polls oscillating between 12.1 and 12.5 V must change nothing."""
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    before = list(recorder.calls)
    for i in range(20):
        volts = 12.1 if i % 2 else 12.5
        eng.evaluate({"solar_voltage": 20.0, "battery_voltage": volts})
    assert recorder.calls == before, "the hysteresis band must absorb the sag"


def test_each_source_latches_at_its_own_points() -> None:
    """Two sources in one rule must not share one latch."""
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", True)

    # Panel below its release point: output off.
    eng.evaluate({"solar_voltage": 12.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", False)

    # Panel between its release and engage points must not re-arm it.
    eng.evaluate({"solar_voltage": 13.5, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", False), "13.5 V is between release and engage"

    eng.evaluate({"solar_voltage": 15.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", True)


def test_below_comparator_latches_the_other_way() -> None:
    """A "turn on when low" rule: on at or below 11.8 V, off again above 12.6 V."""
    rule = rule_from_dict(
        {
            "key": "booster",
            "output": "booster",
            "debounce": 0,
            "sources": [
                {
                    "register": "battery_voltage",
                    "engage": 11.8,
                    "release": 12.6,
                    "comparator": "below",
                }
            ],
        }
    )
    eng, recorder, _clock = engine(rule)
    eng.evaluate({"battery_voltage": 12.9})
    assert recorder.calls == [("booster", False)]
    eng.evaluate({"battery_voltage": 11.8})
    assert recorder.calls[-1] == ("booster", True), "engage is inclusive at 11.8 V"
    eng.evaluate({"battery_voltage": 12.0})
    assert recorder.calls[-1] == ("booster", True), "still inside the band"
    eng.evaluate({"battery_voltage": 12.7})
    assert recorder.calls[-1] == ("booster", False)


# --- debounce -----------------------------------------------------------------


def test_debounce_delays_the_change_but_does_not_skip_it() -> None:
    eng, recorder, clock = engine(inverter_rule(debounce=30))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls == [("inverter", True)]

    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
    eng.settle()
    assert recorder.calls[-1] == ("inverter", True), "not yet 30 s"

    clock.advance(29)
    eng.settle()
    assert recorder.calls[-1] == ("inverter", True), "29 s is not 30 s"

    clock.advance(2)
    eng.settle()
    assert recorder.calls[-1] == ("inverter", False)


def test_a_condition_that_flips_back_inside_the_window_is_ignored() -> None:
    """A 5 s voltage dip must not stop the inverter at all."""
    eng, recorder, clock = engine(inverter_rule(debounce=30))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
    clock.advance(5)
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.2})
    clock.advance(60)
    eng.settle()
    assert recorder.calls == [("inverter", True)], "the dip never took effect"


def test_debounce_is_measured_on_the_clock_not_in_polls() -> None:
    """Many fast polls must not satisfy a slow debounce window."""
    eng, recorder, _clock = engine(inverter_rule(debounce=60))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    for _ in range(50):
        eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
        eng.settle()
    assert recorder.calls == [("inverter", True)]


# --- stale data, comms loss, enable ------------------------------------------


def test_missing_reading_forces_the_output_off_by_default() -> None:
    """A rule that cannot see must not keep an inverter running on faith."""
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    eng.evaluate({"solar_voltage": 20.0})
    assert recorder.calls[-1] == ("inverter", False)


def test_a_rule_recovers_after_going_stale() -> None:
    """After a blind spell the rule must re-assert, not stay stuck off.

    The source latches still say "satisfied", so unless the rule's own verdict
    is cleared on stale data, the next good poll sees no change and leaves the
    relay off forever.
    """
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    eng.evaluate({"solar_voltage": 20.0})  # the battery read failed
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", True)


def test_on_stale_hold_keeps_the_last_level() -> None:
    rule = rule_from_dict(
        {
            "key": "pump",
            "output": "pump",
            "debounce": 0,
            "on_stale": "hold",
            "sources": [{"register": "battery_voltage", "engage": 12.0}],
        }
    )
    eng, recorder, _clock = engine(rule)
    eng.evaluate({"battery_voltage": 13.0})
    eng.evaluate({})
    assert recorder.calls == [("pump", True)], "hold must not add a change"


def test_offline_device_forces_the_output_off() -> None:
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0}, online=False)
    assert recorder.calls[-1] == ("inverter", False)


def test_stale_register_names_appear_in_the_reason() -> None:
    eng, _recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0}, fresh={"solar_voltage"})
    assert "battery_voltage" in eng.status()["inverter"]["reason"]


def test_disabled_rule_releases_the_output_and_re_enabling_restores_it() -> None:
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", True)

    eng.set_enabled("inverter", False)
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", False)
    assert eng.status()["inverter"]["reason"] == "disabled: on_stale=off"

    eng.set_enabled("inverter", True)
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 13.0})
    assert recorder.calls[-1] == ("inverter", True)


# --- runtime set points -------------------------------------------------------


def test_set_points_change_the_next_poll() -> None:
    eng, recorder, _clock = engine(inverter_rule(debounce=0))
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
    assert recorder.calls == [("inverter", False)]

    eng.set_point("inverter", "battery_voltage", engage=11.0, release=10.5)
    eng.evaluate({"solar_voltage": 20.0, "battery_voltage": 11.0})
    assert recorder.calls[-1] == ("inverter", True)


def test_an_impossible_set_point_pair_is_rejected_and_rolled_back() -> None:
    """A typo typed into a dashboard must not create a relay oscillator."""
    eng, _recorder, _clock = engine(inverter_rule())
    with pytest.raises(ValueError, match="must be below engage"):
        eng.set_point("inverter", "battery_voltage", engage=13.0, release=13.5)
    rule = eng.rule("inverter")
    source = rule.source("battery_voltage") if rule else None
    assert source is not None
    assert (source.engage, source.release) == (12.6, 12.0), "rejected edit must not stick"


def test_engage_only_edit_is_validated_against_the_existing_release() -> None:
    """Lowering engage under an existing release is as bad as raising release."""
    eng, _recorder, _clock = engine(inverter_rule())
    with pytest.raises(ValueError, match="must be below engage"):
        eng.set_point("inverter", "battery_voltage", engage=11.0)


def test_unknown_rule_or_register_raises_key_error() -> None:
    eng, _recorder, _clock = engine(inverter_rule())
    with pytest.raises(KeyError, match="unknown rule"):
        eng.set_point("nope", "battery_voltage", engage=1)
    with pytest.raises(KeyError, match="does not watch"):
        eng.set_point("inverter", "ac_voltage", engage=1)


# --- MQTT path mapping --------------------------------------------------------


def test_rule_paths_round_trip() -> None:
    path = rule_path("inverter", "battery_voltage", "engage")
    assert path == "rule.inverter.battery_voltage.engage"
    assert parse_rule_path(path) == ("inverter", "battery_voltage", "engage")


def test_non_rule_keys_are_not_mistaken_for_rule_paths() -> None:
    assert parse_rule_path("relay_1") is None
    assert parse_rule_path("rule.inverter.battery_voltage.bogus") is None
    assert parse_rule_path("rule.inverter.battery") is None


def test_config_paths_cover_every_threshold_and_the_enabled_flag() -> None:
    paths = rule_config_paths([inverter_rule()])
    assert set(paths) == {
        "rule.inverter.solar_voltage.engage",
        "rule.inverter.solar_voltage.release",
        "rule.inverter.battery_voltage.engage",
        "rule.inverter.battery_voltage.release",
        "rule.inverter.inverter.enabled",
    }


def test_published_set_points_show_the_effective_release() -> None:
    """A rule using the default band must still show a real number in HA."""
    rule = rule_from_dict(
        {
            "key": "booster",
            "output": "booster",
            "sources": [{"register": "battery_voltage", "engage": 11.8, "comparator": "below"}],
        }
    )
    eng, _recorder, _clock = engine(rule)
    values = rule_config_values(eng)
    assert values["rule.booster.battery_voltage.engage"] == 11.8
    assert values["rule.booster.battery_voltage.release"] == pytest.approx(12.1)
    assert values["rule.booster.booster.enabled"] == "ON"


def test_engine_reports_what_it_watches() -> None:
    eng, _recorder, _clock = engine(inverter_rule())
    assert eng.outputs() == {"inverter"}
    assert eng.registers() == {"solar_voltage", "battery_voltage"}


def test_above_is_the_default_comparator() -> None:
    rule = rule_from_dict(
        {"key": "k", "output": "o", "sources": [{"register": "v", "engage": 5.0}]}
    )
    assert rule.sources[0].comparator == ABOVE
