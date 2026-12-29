#!/usr/bin/env bash
# Compile the firmware's pure logic for the host and check it against the Python
# implementation. The firmware itself is built with `pio run`; this covers the
# parts that must not drift: the rule state machine and the register decoder.
#
#   ./firmware/test/run_parity.sh
set -euo pipefail
cd "$(dirname "$0")"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "== rule engine =="
g++ -std=c++17 -Wall -I stubs -I ../include -o "$WORK/parity" parity_main.cpp ../src/rules.cpp
python3 scenarios_to_lines.py > "$WORK/scenarios.txt"
"$WORK/parity" < "$WORK/scenarios.txt" > "$WORK/actual.txt"
# The expected side is the Python engine itself, not the fixture's level column:
# the fixture's levels are asserted by pytest, so diffing engine against engine
# is what catches a semantic or wording drift between the two implementations.
PYTHONPATH=../../src python3 python_engine.py > "$WORK/expected.txt"
diff -u "$WORK/expected.txt" "$WORK/actual.txt"
echo "rule engine parity: OK (levels and reason strings)"

echo "== register decoder =="
g++ -std=c++17 -Wall -I stubs -I ../include -o "$WORK/decode" decode_main.cpp ../src/decode.cpp
# The cases live in tests/test_firmware_decode.py; pytest runs them against both
# decoders. This is the no-pytest fallback that at least proves the module links.
printf 'DECODE renogy_rover battery_voltage 0 126\n' | "$WORK/decode" | grep -q '^12.600000$'
echo "register decoder builds and decodes: OK (pytest covers the full table)"
