#!/usr/bin/env python3
"""Convert tests/fixtures/rule_scenarios.json into the harness's line format.

The fixture is the single source of truth for rule behaviour. This turns it into
the tiny text protocol parity_main.cpp reads, so the C++ engine is tested against
the same cases the Python engine is. The expected side of the diff comes from
``python_engine.py``, which runs the Python engine over the same fixture.

    python3 firmware/test/scenarios_to_lines.py
"""

from __future__ import annotations

import json
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "rule_scenarios.json"


def lines() -> list[str]:
    out: list[str] = []
    for scenario in json.loads(FIXTURE.read_text())["scenarios"]:
        rule = scenario["rule"]
        out.append(
            f"RULE {rule['output']} {rule['debounce_ms']} {rule['on_stale']} "
            f"{1 if rule['enabled'] else 0}"
        )
        for source in rule["sources"]:
            out.append(
                f"SRC {source['register']} {source['engage']} {source['release']} "
                f"{source['comparator']}"
            )
        for poll in scenario["polls"]:
            readings = " ".join(f"{key}={value}" for key, value in poll["readings"].items())
            out.append(f"POLL {poll['now_ms']} {1 if poll['online'] else 0} {readings}".rstrip())
        out.append("END")
    return out


def main() -> int:
    print("\n".join(lines()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
