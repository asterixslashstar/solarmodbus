#!/usr/bin/env bash
# Virtual serial pair for hardware-free Modbus testing.
#
#   ./scripts/fake_serial.sh              # leaves /tmp/ttyV0 and /tmp/ttyV1 behind
#   python scripts/fake_rover.py --port /tmp/ttyV1 --driver renogy_rover --slave 255
#   solarmodbus scan --port /tmp/ttyV0 --driver renogy_rover --low 250 --high 255
#
# Ctrl-C kills socat and removes the links.
set -euo pipefail

LINK_A=${LINK_A:-/tmp/ttyV0}
LINK_B=${LINK_B:-/tmp/ttyV1}

command -v socat >/dev/null || { echo "socat not installed (sudo -A apt-get install -y socat)" >&2; exit 1; }

cleanup() {
  rm -f "$LINK_A" "$LINK_B"
}
trap cleanup EXIT INT TERM

echo "virtual serial pair: $LINK_A <-> $LINK_B (Ctrl-C to stop)"
exec socat -d -d "pty,raw,echo=0,link=$LINK_A" "pty,raw,echo=0,link=$LINK_B"
