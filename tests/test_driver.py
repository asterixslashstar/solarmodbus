"""Driver contract: JSON maps, batching, and the unverified-flag discipline."""

from __future__ import annotations

import json

import pytest

from solarmodbus.driver import (
    DriverRegistry,
    RegisterBlock,
    RegisterDef,
    SerialSettings,
    default_registry,
    parse_address,
    spec_from_dict,
    spec_to_dict,
)
from solarmodbus.drivers import builtin_specs


def test_parse_address_accepts_hex_and_decimal():
    assert parse_address("0x0100") == 256
    assert parse_address(256) == 256
    assert parse_address("4501") == 4501
    assert parse_address("0x11") == 17


def test_renogy_map_is_one_batched_transaction():
    driver = next(s for s in builtin_specs() if s.driver_id == "renogy_rover")
    plan = driver.read_plan()
    assert len(plan) == 1
    assert plan[0] == RegisterBlock(start=0x0100, count=0x11, function=3)
    # 15 decoded values from a single transaction, not 14+ round-trips.
    assert len(driver.registers) == 15


def test_battery_current_is_flagged_unverified():
    driver = next(s for s in builtin_specs() if s.driver_id == "renogy_rover")
    assert driver.unverified_keys() == ["battery_current"]


def test_powmr_map_uses_two_blocks_slave_5_2400():
    driver = next(s for s in builtin_specs() if s.driver_id == "powmr_hvm")
    assert [(b.start, b.count) for b in driver.read_plan()] == [(4501, 45), (4546, 16)]
    assert driver.serial.slave == 5
    assert driver.serial.baudrate == 2400
    assert all(r.unverified for r in driver.registers)


def test_register_decode_uses_scale_and_signed():
    assert RegisterDef("v", 0x0101, scale=10).decode(126) == 12.6
    assert RegisterDef("i", 0x0102, scale=100, signed=True).decode(0xFE0C) == -5.0
    temp = RegisterDef("t", 0x0103, mask=0xFF, signed=True)
    assert temp.decode(0x00A2) == -34


def test_extra_registers_get_their_own_block():
    spec = spec_from_dict(
        {
            "id": "x",
            "model": "x",
            "blocks": [{"start": "0x0100", "count": "0x02"}],
            "registers": [{"key": "a", "address": "0x0100"}, {"key": "b", "address": "0x0200"}],
            "extra_registers": ["0x0200"],
        }
    )
    plan = spec.read_plan()
    assert [(b.start, b.count) for b in plan] == [(0x0100, 2), (0x0200, 1)]


def test_json_map_round_trips():
    for spec in builtin_specs():
        reloaded = spec_from_dict(json.loads(json.dumps(spec_to_dict(spec))))
        assert reloaded.driver_id == spec.driver_id
        assert reloaded.serial == spec.serial
        assert [
            (r.key, r.address, r.scale, r.signed, r.mask, r.shift) for r in reloaded.registers
        ] == [(r.key, r.address, r.scale, r.signed, r.mask, r.shift) for r in spec.registers]
        assert [c.key for c in reloaded.controls] == [c.key for c in spec.controls]


def test_registry_reports_unknown_driver_with_known_list():
    registry = default_registry()
    with pytest.raises(KeyError, match="renogy_rover"):
        registry.get("nope")


def test_user_registers_dir_overrides_builtin():
    registry = DriverRegistry()
    spec = spec_from_dict({"id": "renogy_rover", "model": "Custom", "registers": []})
    registry.register(spec)
    assert registry.get("renogy_rover").model == "Custom"


def test_serial_settings_replaced_keeps_other_fields():
    settings = SerialSettings(baudrate=9600, slave=1)
    assert settings.replaced(slave=255).slave == 255
    assert settings.replaced(slave=255).baudrate == 9600
    assert settings.replaced(slave=None).slave == 1


def test_shipped_maps_are_valid_json_files():
    registry = default_registry()
    assert {"renogy_rover", "powmr_hvm"} <= set(registry.ids())
