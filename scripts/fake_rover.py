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
}

# Same key, different plausible value per device: a Rover runs 12 V PV while a
# Classic 150 runs 120 V PV and a PowMr runs 340 V, so the shared table above is
# overridden per driver id rather than compromised to one number.
PER_DRIVER_DEFAULTS: dict[str, dict[str, float]] = {
    "powmr_hvm": {
        "ac_voltage": 231.0,
        "ac_frequency": 50.0,
        "pv_voltage": 340.0,
        "pv_power": 1200,
        "battery_voltage": 48.0,
        "battery_charge_current": 22,
        "battery_discharge_current": 0,
        "load_frequency": 50.0,
        "load_percent": 35,
        "error_code": 0,
        "charger_status": 2,
    },
    "midnite_classic": {
        # unit_type 150 is the point: it is what proves the map is talking to a
        # Classic 150 rather than a 200/250.
        "unit_type": 150,
        "pcb_revision": 10,
        "battery_current": 41.2,
        "pv_voltage": 120.1,
        "energy_today": 3.4,
        "battery_power": 480,
        "charge_stage": 4,
        "operating_state": 3,
        "pv_current": 42.1,
        "pv_voc": 121.5,
        "daily_amp_hours": 118,
        "lifetime_energy": 673,
        "lifetime_amp_hours": 1183023,
        "info_flags": 0x2000,
        "fet_temperature": 30.5,
        "pcb_temperature": 29.1,
        "minutes_no_power": 0,
        "float_time_today": 0,
        "absorb_time_remaining": 0,
        "pwm_duty": 812,
        "reason_for_reset": 1,
        "equalize_time_remaining": 0,
        "battery_current_limit": 100,
        "sliding_current_limit": 94,
        "battery_current_unfiltered": 41.5,
        "modbus_address": 10,
        "whizbang_current": 0,
        "state_of_charge": 0,
        "app_version": 0x1310,
        "net_version": 0x1220,
    },
}


def defaults_for(spec: DriverSpec) -> dict[str, float]:
    return {**DEFAULTS, **PER_DRIVER_DEFAULTS.get(spec.driver_id, {})}


def encode(value: float, scale: float, signed: bool) -> int:
    raw = round(value * scale)
    if signed and raw < 0:
        raw += 0x10000
    return raw & 0xFFFF


def pack_bit_field(value: float, mask: int, shift: int, *, signed: bool) -> int:
    """Encode a bit field. With ``signed`` the field is sign-magnitude: the top
    bit of the field is the sign (the Renogy temperature convention)."""
    field = round(value)
    if signed:
        magnitude = abs(field) & (mask >> 1)
        sign = 1 if field < 0 else 0
        field = (sign << (mask.bit_length() - 1)) | magnitude
    else:
        field &= mask
    return field << shift


def build_register_table(spec: DriverSpec) -> dict[int, int]:
    """Absolute address -> raw register value, straight from the map."""
    registers: dict[int, int] = {}
    defaults = defaults_for(spec)
    for definition in spec.registers:
        base = defaults.get(definition.key, 0)
        if definition.mask is not None:
            registers[definition.address] = registers.get(definition.address, 0) | pack_bit_field(
                base, definition.mask, definition.shift, signed=definition.signed
            )
        elif definition.pair:
            # Low word at the lower address, the MidNite Classic convention.
            # encode() is 16-bit only, so scale the 32-bit value directly.
            combined = round(base * definition.scale)
            if definition.signed and combined < 0:
                combined += 1 << 32
            combined &= 0xFFFFFFFF
            registers[definition.address] = combined & 0xFFFF
            registers[definition.address + 1] = combined >> 16
        else:
            registers[definition.address] = encode(base, definition.scale, definition.signed)
    for control in spec.controls:
        registers.setdefault(control.address, 0)
    return registers


def make_device(spec: DriverSpec, slave: int, jitter: bool) -> SimDevice:
    table = build_register_table(spec)
    rng = random.Random()
    # Packed bit fields and 32-bit pairs must not be scaled: multiplying a
    # sign-magnitude pair by 1.03 scrambles both temperatures, and wobbling only
    # the low word of a pair corrupts the combined value.
    protected = {r.address for r in spec.registers if r.mask is not None}
    protected |= {a for r in spec.registers if r.pair for a in (r.address, r.address + 1)}

    # pymodbus requires ascending, non-overlapping blocks; read_plan() appends
    # out-of-block registers after the main blocks, so sort here.
    #
    # count must stay 1: SimData multiplies count by len(values), so passing the
    # block length as well would make a 52-register block occupy 2704 registers
    # and collide with the next one.
    blocks = [
        SimData(
            address=block.start,
            values=[table.get(block.start + i, 0) for i in range(block.count)],
            datatype=DataType.INT16,
        )
        for block in sorted(spec.read_plan(), key=lambda b: b.start)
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
            if jitter and base and absolute not in protected:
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
