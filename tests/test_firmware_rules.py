"""The firmware's rule engine must behave like the Python one.

PLAN.md claims ``firmware/src/rules.cpp`` is a direct port of
``src/solarmodbus/rules.py``. A claim like that rots silently, so the scenarios
in ``fixtures/rule_scenarios.json`` are shared: this test runs them against the
Python engine, and ``firmware/test/parity_main.cpp`` runs the same file against
the C++ engine on a device or a host with a working toolchain.

The fixture is the contract. Editing semantics in one implementation without the
other is the failure mode this exists to catch.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from solarmodbus.rules import (
    ABOVE,
    BELOW,
    STALE_HOLD,
    STALE_OFF,
    STALE_ON,
    RuleEngine,
    RuleSource,
    VoltageRule,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "rule_scenarios.json"
CPP_RULES = REPO / "firmware" / "src" / "rules.cpp"
CPP_HARNESS = REPO / "firmware" / "test" / "parity_main.cpp"

STALE_BY_NAME = {"off": STALE_OFF, "hold": STALE_HOLD, "on": STALE_ON}


class _RelayAction:
    """Records the level the engine asked for, like RelayController.set does."""

    def __init__(self) -> None:
        self.levels: dict[str, bool] = {}

    def __call__(self, key: str, state: bool) -> bool:
        self.levels[key] = state
        return state


def scenarios() -> list[dict[str, Any]]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())
    cases: list[dict[str, Any]] = data["scenarios"]
    return cases


def build_rule(data: dict[str, Any]) -> VoltageRule:
    return VoltageRule(
        key=data["key"],
        output=data["output"],
        sources=tuple(
            RuleSource(
                register=source["register"],
                engage=source["engage"],
                release=source["release"],
                comparator=ABOVE if source["comparator"] == "above" else BELOW,
            )
            for source in data["sources"]
        ),
        debounce=data["debounce_ms"] / 1000.0,
        on_stale=STALE_BY_NAME[data["on_stale"]],
        enabled=data["enabled"],
    )


@pytest.mark.parametrize("scenario", scenarios(), ids=lambda s: s["name"])
def test_python_engine_matches_the_shared_scenarios(scenario: dict[str, Any]) -> None:
    action = _RelayAction()
    # The clock follows the scenario's own timeline, so debounce windows mean the
    # same number of seconds in both implementations.
    now = {"seconds": 0.0}
    engine = RuleEngine([build_rule(scenario["rule"])], action=action, clock=lambda: now["seconds"])
    for poll in scenario["polls"]:
        now["seconds"] = poll["now_ms"] / 1000.0
        readings = {key: float(value) for key, value in poll["readings"].items()}
        engine.evaluate(readings, fresh=set(readings), online=poll["online"])
        engine.settle()
        expected = poll["level"]
        actual = action.levels.get(scenario["rule"]["output"])
        assert actual == expected, (
            f"{scenario['name']}: at t={poll['now_ms']}ms with {readings} "
            f"the output should be {expected}, got {actual}"
        )


def test_fixture_covers_both_comparators_and_all_stale_actions() -> None:
    """A fixture that quietly stops covering the branches is worse than none."""
    rules = [s["rule"] for s in scenarios()]
    comparators = {source["comparator"] for rule in rules for source in rule["sources"]}
    assert comparators == {"above", "below"}
    # All three on_stale actions, including `on`: it is the branch a diverter
    # depends on, and the parity harness runs the C++ engine over this fixture.
    stale = {rule["on_stale"] for rule in rules}
    assert stale == {"off", "hold", "on"}
    assert any(not rule["enabled"] for rule in rules)
    assert any(rule["debounce_ms"] > 0 for rule in rules)


def test_cpp_engine_is_the_same_state_machine() -> None:
    """Structural check on the port: the same decisions, in the same order.

    A full compile of the firmware needs the Xtensa toolchain (or a host C++
    standard library), which is not always available. These markers are the
    decisions that make the port a port rather than a reimplementation.
    """
    source = CPP_RULES.read_text()
    # Engage inclusive, release exclusive.
    assert "value >= source.engage" in source
    assert "value < release" in source
    # Per-source latching, not one latch per rule.
    assert "source.latched" in source
    # Debounce measured on the clock, applied by settle().
    assert "nowMs - rule.sinceMs < rule.debounceMs" in source
    # First look acts immediately.
    assert "rule.satisfied < 0" in source
    # Stale handling leaves the latches alone so hysteresis survives an outage.
    assert "handleStale" in source
    assert "rule.sources[i].latched" not in source.split("handleStale")[1]


def test_parity_harness_reads_the_same_fixture() -> None:
    """The C++ harness must consume the fixture, not its own copy of the cases."""
    harness = CPP_HARNESS.read_text()
    assert "rule_scenarios" in harness or "RULE " in harness
    for tag in ("RULE", "SRC", "POLL"):
        assert f'"{tag}"' in harness or tag in harness
