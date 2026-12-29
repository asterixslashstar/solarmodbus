#!/usr/bin/env python3
"""Runs the Python rule engine over the shared fixture in the parity harness's format.

Prints one line per poll, ``<level>\\t<reason>``, matching what
``parity_main.cpp`` prints, so ``run_parity.sh`` can diff the two engines on the
reason string as well as the output level. The reason is published verbatim to an
HA diagnostic sensor by both implementations, so it is part of the contract.

Numbers are normalised to two decimals because the firmware formats volts as
integer + hundredths (no float printf in the ESP8266 build) while Python writes
the repr: ``13.0`` here becomes ``13.00`` there.

    PYTHONPATH=src python3 firmware/test/python_engine.py
"""

from __future__ import annotations

import json
import re
from pathlib import Path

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

FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "rule_scenarios.json"

STALE_BY_NAME = {"off": STALE_OFF, "hold": STALE_HOLD, "on": STALE_ON}
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def normalise(text: str) -> str:
    """Every number in a reason string to two decimals, as the firmware writes it."""
    return _NUMBER.sub(lambda m: f"{float(m.group(0)):.2f}", text)


class _Clock:
    """A clock the scenario can advance between polls."""

    def __init__(self) -> None:
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds


class _Action:
    def __init__(self) -> None:
        self.levels: dict[str, bool] = {}

    def __call__(self, key: str, state: bool) -> bool:
        self.levels[key] = state
        return state


def build_rule(data: dict) -> VoltageRule:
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


def main() -> int:
    for scenario in json.loads(FIXTURE.read_text())["scenarios"]:
        rule = scenario["rule"]
        action = _Action()
        clock = _Clock()
        engine = RuleEngine([build_rule(rule)], action=action, clock=clock)
        for poll in scenario["polls"]:
            clock.seconds = poll["now_ms"] / 1000.0
            readings = {key: float(value) for key, value in poll["readings"].items()}
            engine.evaluate(readings, fresh=set(readings), online=poll["online"])
            engine.settle()
            level = action.levels.get(rule["output"])
            reason = engine.status()[rule["key"]]["reason"]
            print(f"{'-' if level is None else ('1' if level else '0')}\t{normalise(reason)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
