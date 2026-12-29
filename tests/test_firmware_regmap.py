"""The firmware's register tables must be the JSON maps, not a transcription.

``firmware/tools/gen_regmap.py`` emits ``include/device_profile_gen.h`` from the
same maps the app loads. These tests fail when that header is stale, when a map
has no profile, and when a row disagrees with the map it came from - the drift
this generator exists to prevent.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from solarmodbus.driver import DriverSpec
from solarmodbus.drivers import builtin_specs
from solarmodbus.drivers._maps import ids

REPO = Path(__file__).resolve().parents[1]
GENERATOR = REPO / "firmware" / "tools" / "gen_regmap.py"
HEADER = REPO / "firmware" / "include" / "device_profile_gen.h"
CONFIG_HEADER = REPO / "firmware" / "include" / "config.h"

REG_ROW = re.compile(
    r'^\s*\{"(?P<key>\w+)", 0x(?P<address>[0-9A-Fa-f]{4}), (?P<scale>[\d.]+)f, '
    r"0x(?P<mask>[0-9A-Fa-f]{4}), (?P<shift>\d+), (?P<flags>\d+), (?P<block>\d+), "
    r'"(?P<unit>[^"]*)", "(?P<dclass>[^"]*)", "(?P<state_class>[^"]*)", '
    r"(?P<unverified>[01])\},$"
)
BLOCK_ROW = re.compile(r"^\s*\{0x(?P<start>[0-9A-Fa-f]{4}), (?P<count>\d+)\},$")
PROFILE_ROW = re.compile(
    r'^\s*\{"(?P<id>\w+)", "(?P<model>[^"]*)", "(?P<manufacturer>[^"]*)", '
    r"(?P<baud>\d+)UL, (?P<slave>\d+), (?P<blocks>\w+), (?P<block_count>\d+), "
    r"(?P<regs>\w+), (?P<reg_count>\d+), (?P<min_poll>\d+)\},$"
)


def header_text() -> str:
    return HEADER.read_text()


def section(name: str, text: str) -> list[str]:
    """Lines of one ``static const ... NAME[] = { ... };`` array."""
    match = re.search(rf"static const \w+ {re.escape(name)}\[\] = \{{\n(.*?)\n\}};", text, re.S)
    assert match is not None, f"{name} missing from the generated header"
    return match.group(1).split("\n")


def profiles() -> list[re.Match[str]]:
    return [
        m
        for m in (PROFILE_ROW.match(line) for line in section("MODBUS_PROFILES", header_text()))
        if m
    ]


def run_generator(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GENERATOR), *args], capture_output=True, text=True, check=False
    )


def spec_by_id(driver_id: str) -> DriverSpec:
    return next(spec for spec in builtin_specs() if spec.driver_id == driver_id)


def test_header_is_up_to_date() -> None:
    """Regenerate after editing a map; CI should not accept a stale header."""
    result = run_generator("--check")
    assert result.returncode == 0, result.stderr.strip()


def test_every_shipped_map_has_a_profile() -> None:
    assert sorted(m.group("id") for m in profiles()) == sorted(ids())


def test_register_rows_match_the_map_they_came_from() -> None:
    for profile in profiles():
        spec = spec_by_id(profile.group("id"))
        rows = [
            m
            for m in (REG_ROW.match(line) for line in section(profile.group("regs"), header_text()))
            if m
        ]
        assert len(rows) == len(spec.registers)
        for row, definition in zip(rows, spec.registers, strict=True):
            flags = int(row.group("flags"))
            assert row.group("key") == definition.key
            assert int(row.group("address"), 16) == definition.address
            assert float(row.group("scale")) == definition.scale
            assert int(row.group("mask"), 16) == (definition.mask or 0)
            assert int(row.group("shift")) == definition.shift
            assert bool(flags & 1) == definition.signed
            assert bool(flags & 2) == definition.pair
            assert row.group("unit") == definition.unit
            assert row.group("dclass") == (definition.device_class or "")
            assert row.group("state_class") == definition.state_class
            assert bool(int(row.group("unverified"))) == definition.unverified


def test_serial_defaults_match_the_map() -> None:
    for profile in profiles():
        spec = spec_by_id(profile.group("id"))
        assert int(profile.group("baud")) == spec.serial.baudrate
        assert int(profile.group("slave")) == spec.serial.slave
        assert int(profile.group("min_poll")) == int(spec.min_poll_interval * 1000)


def test_block_indices_are_valid_and_cover_each_register() -> None:
    """The firmware indexes a block by number; a bad index would read garbage."""
    for profile in profiles():
        text = header_text()
        blocks = [
            m
            for m in (BLOCK_ROW.match(line) for line in section(profile.group("blocks"), text))
            if m
        ]
        assert len(blocks) == int(profile.group("block_count"))
        rows = [
            m for m in (REG_ROW.match(line) for line in section(profile.group("regs"), text)) if m
        ]
        assert len(rows) == int(profile.group("reg_count"))
        for row in rows:
            index = int(row.group("block"))
            assert 0 <= index < len(blocks), f"{row.group('key')} has no block"
            start = int(blocks[index].group("start"), 16)
            count = int(blocks[index].group("count"))
            address = int(row.group("address"), 16)
            assert start <= address < start + count
            # A pair register's high word must be in the same block: the firmware
            # skips the register rather than reading past the buffer.
            if int(row.group("flags")) & 2:
                assert address + 1 < start + count, f"{row.group('key')} pair crosses its block"


def test_generated_blocks_match_the_read_plan() -> None:
    for profile in profiles():
        spec = spec_by_id(profile.group("id"))
        plan = spec.read_plan()
        rows = [
            m
            for m in (
                BLOCK_ROW.match(line) for line in section(profile.group("blocks"), header_text())
            )
            if m
        ]
        assert [(int(m.group("start"), 16), int(m.group("count"))) for m in rows] == [
            (block.start, block.count) for block in plan
        ]


def test_every_declared_device_type_resolves_to_a_profile() -> None:
    """config.h's enum and the generated profiles must not drift apart.

    main.cpp resolves a serial device type to a profile by name, so a type added
    to the enum without a matching map would build and then sit silent.
    """
    enum = re.search(r"enum DeviceType : uint8_t \{(.*?)\};", CONFIG_HEADER.read_text(), re.S)
    assert enum is not None
    names = set()
    for line in enum.group(1).split("\n"):
        match = re.search(r"\bDEV_(\w+)\b", line)
        if match:
            names.add(match.group(1).lower())
    serial_types = names - {"auto", "unknown", "ads1115", "ina226"}
    available = {m.group("id") for m in profiles()}
    missing = serial_types - available
    assert not missing, f"device types with no register map: {sorted(missing)}"


def test_adc_register_keys_are_shared_by_both_halves() -> None:
    """The ADC bridge publishes the same keys the pwm_adc map declares."""
    spec = spec_by_id("pwm_adc")
    keys = {r.key for r in spec.registers}
    for shared in ("battery_voltage", "panel_voltage", "pwm_duty", "charge_stage"):
        assert shared in keys
    regmap = (REPO / "firmware" / "include" / "regmap.h").read_text()
    for key in keys:
        assert f'"{key}"' in regmap, f"firmware has no KEY_ define for {key}"


@pytest.mark.parametrize("driver_id", sorted(ids()))
def test_maps_load_without_a_generator_error(driver_id: str) -> None:
    assert spec_by_id(driver_id).registers
