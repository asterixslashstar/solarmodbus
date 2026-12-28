#!/usr/bin/env python3
"""Modbus RTU slave seeded from a register map, for hardware-free testing.

Pairs with a socat PTY pair::

    ./scripts/fake_serial.sh                       # /tmp/ttyV0 <-> /tmp/ttyV1
    python scripts/fake_rover.py --port /tmp/ttyV1 --driver renogy_rover --slave 255
    solarmodbus scan --port /tmp/ttyV0 --driver renogy_rover --low 250 --high 255
    solarmodbus read --port /tmp/ttyV0 --driver renogy_rover --slave 255

Values are derived from the driver's JSON map (scaled into raw register form),
so the fake and the real device are described by the same file. ``--jitter``
wobbles values per request, which is how staleness and availability behaviour
get exercised without hardware.
"""

from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pymodbus.simulator import DataType, SimData, SimDevice

from solarmodbus.driver import DriverSpec, default_registry

# Plausible bench readings keyed by register key. Deliberately recognisable on
# a dashboard so it is obvious when a value is fake rather than measured.
DEFAULTS: dict[str, float] = {
    "battery_soc": 87,
    "battery_voltage": 12.6,
    "battery_current": 5.0,
    "battery_temperature": 24,
    "controller_temperature": 41,
    "load_voltage": 12.1,
    "load_current": 0.83,
    "load_power": 10,
    "solar_voltage": 18.1,
    "solar_current": 5.55,
    "solar_power": 100,
    "min_battery_voltage_today": 11.8,
    "max_battery_voltage_today": 13.4,
    "max_solar_power_today": 240,
    "min_solar_power_today": 0,
    "ac_voltage": 231.0,
    "ac_frequency": 50.0,
    "pv_voltage": 340.0,
    "pv_power": 1200,
    "battery_charge_current": 22,
    "battery_discharge_current": 0,
    "load_frequency": 50.0,
    "load_percent": 35,
    "error_code": 0,
    "charger_status": 2,
}


def encode(value: float, scale: float, signed: bool) -> int:
    raw = round(value * scale)
    if signed and raw < 0:
        raw += 0x10000
    return raw & 0xFFFF


def pack_bit_field(value: float, mask: int, shift: int) -> int:
    """Encode sign-magnitude: top bit of the field is the sign."""
    magnitude = abs(round(value)) & (mask >> 1)
    sign = 1 if value < 0 else 0
    return ((sign << (mask.bit_length() - 1)) | magnitude) << shift


def build_register_table(spec: DriverSpec) -> dict[int, int]:
    """Absolute address -> raw register value, straight from the map."""
    registers: dict[int, int] = {}
    for definition in spec.registers:
        base = DEFAULTS.get(definition.key, 0)
        if definition.mask is not None:
            registers[definition.address] = registers.get(definition.address, 0) | pack_bit_field(
                base, definition.mask, definition.shift
            )
        else:
            registers[definition.address] = encode(base, definition.scale, definition.signed)
    for control in spec.controls:
        registers.setdefault(control.address, 0)
    return registers


def make_device(spec: DriverSpec, slave: int, jitter: bool) -> SimDevice:
    table = build_register_table(spec)
    rng = random.Random()
    # Registers holding packed bit fields must not be scaled: multiplying a
    # sign-magnitude pair by 1.03 scrambles both temperatures.
    bit_field_addresses = {r.address for r in spec.registers if r.mask is not None}

    blocks = [
        SimData(
            block.start,
            block.count,
            [table.get(block.start + i, 0) for i in range(block.count)],
            datatype=DataType.INT16,
        )
        for block in spec.read_plan()
    ]

    async def action(
        function_code: int,
        start_address: int,
        address: int,
        count: int,
        current_registers: list[int],
        set_values: list[int] | list[bool] | None,
    ) -> None:
        """Refresh the requested registers before the response is built."""
        if set_values is not None:
            return  # a write: keep whatever the client wrote
        for i in range(count):
            absolute = address + i
            index = absolute - start_address
            if not 0 <= index < len(current_registers):
                continue
            base = table.get(absolute, current_registers[index])
            if jitter and base and absolute not in bit_field_addresses:
                base = max(0, int(base * rng.uniform(0.97, 1.03)))
            current_registers[index] = base

    return SimDevice(slave, blocks, action=action)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", required=True, help="PTY end to bind, e.g. /tmp/ttyV1")
    parser.add_argument("--driver", default="renogy_rover")
    parser.add_argument("--slave", type=int, help="slave address; default from the map")
    parser.add_argument("--baudrate", type=int, help="override the map's baudrate")
    parser.add_argument("--jitter", action="store_true", help="wobble values on every read")
    parser.add_argument("--once", action="store_true", help="print the register table and exit")
    parser.add_argument(
        "--registers-dir", action="append", default=[], help="extra JSON map directory (repeatable)"
    )
    args = parser.parse_args()

    spec = default_registry(args.registers_dir).get(args.driver)
    slave = args.slave if args.slave is not None else spec.serial.slave
    baudrate = args.baudrate or spec.serial.baudrate

    if args.once:
        for address, value in sorted(build_register_table(spec).items()):
            print(f"{hex(address):<8} {value:>6}  0x{value:04X}")
        return 0

    from pymodbus.server import StartSerialServer

    print(
        f"fake {spec.manufacturer} {spec.model}: slave={slave}"
        f" {baudrate}{spec.serial.bytesize}{spec.serial.parity}{spec.serial.stopbits}"
        f" on {args.port} (jitter={args.jitter})",
        file=sys.stderr,
    )
    try:
        StartSerialServer(
            make_device(spec, slave, args.jitter),
            port=args.port,
            baudrate=baudrate,
            bytesize=spec.serial.bytesize,
            parity=spec.serial.parity,
            stopbits=spec.serial.stopbits,
            timeout=1.0,
        )
    except KeyboardInterrupt:
        pass
    except RuntimeError as exc:  # pragma: no cover - operator feedback
        print(
            f"could not start on {args.port}: {exc}\n"
            "Is the socat pair running, and is another simulator already bound?",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
