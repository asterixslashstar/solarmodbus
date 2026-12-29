"""Driver contract: JSON maps, batching, and the unverified-flag discipline."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from solarmodbus.driver import (
    DriverRegistry,
    DriverSpec,
    RegisterBlock,
    RegisterDef,
    SerialSettings,
    default_registry,
    parse_address,
    spec_from_dict,
    spec_to_dict,
)
from solarmodbus.drivers import builtin_specs, pwm_adc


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


def test_midnite_map_uses_packet_addresses_not_documented_registers():
    """The spec's register numbers are one higher than the wire addresses."""
    driver = next(s for s in builtin_specs() if s.driver_id == "midnite_classic")
    assert driver.serial.baudrate == 19200
    assert driver.serial.slave == 10
    # Documented register 4115 dispavgVbatt is read from packet address 4114.
    assert driver.register_map["battery_voltage"].address == 4114
    assert all(r.unverified for r in driver.registers)
    # Batching matters here too: the main block is one transaction, not dozens.
    assert RegisterBlock(start=4100, count=52, function=3) in driver.read_plan()


def test_midnite_pair_registers_put_the_low_word_at_the_lower_address():
    driver = next(s for s in builtin_specs() if s.driver_id == "midnite_classic")
    definition = driver.register_map["lifetime_amp_hours"]
    assert definition.pair
    # Spec formula: (([4129] << 16) + [4128]) with no scale factor.
    assert definition.decode(0x0D2F, 0x0012) == 1183023
    energy = driver.register_map["lifetime_energy"]
    assert energy.pair and energy.scale == 1


def test_midnite_high_byte_fields_use_field_relative_masks():
    """Masks are relative to the field after shifting, not to the register."""
    driver = next(s for s in builtin_specs() if s.driver_id == "midnite_classic")
    stage = driver.register_map["charge_stage"]
    state = driver.register_map["operating_state"]
    combo = (4 << 8) | 3  # bulk MPPT, regulating
    assert stage.decode(combo) == 4
    assert state.decode(combo) == 3


def test_register_decode_uses_scale_and_signed():
    assert RegisterDef("v", 0x0101, scale=10).decode(126) == 12.6
    assert RegisterDef("i", 0x0102, scale=100, signed=True).decode(0xFE0C) == -5.0
    temp = RegisterDef("t", 0x0103, mask=0xFF, signed=True)
    assert temp.decode(0x00A2) == -34


def test_cumulative_device_class_requires_a_cumulative_state_class():
    """HA accepts only total/total_increasing for device_class: energy."""
    with pytest.raises(ValueError, match="total"):
        spec_from_dict(
            {
                "id": "e",
                "model": "e",
                "registers": [
                    {"key": "kwh", "address": "1", "device_class": "energy", "unit": "kWh"}
                ],
            }
        )

    ok = spec_from_dict(
        {
            "id": "e",
            "model": "e",
            "registers": [
                {
                    "key": "kwh",
                    "address": "1",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                    "unit": "kWh",
                }
            ],
        }
    )
    assert ok.registers[0].state_class == "total_increasing"


def test_midnite_energy_registers_declare_cumulative_state_classes():
    driver = next(s for s in builtin_specs() if s.driver_id == "midnite_classic")
    assert driver.register_map["energy_today"].state_class == "total"
    assert driver.register_map["lifetime_energy"].state_class == "total_increasing"


def test_pair_decode_spans_32_bits():
    assert RegisterDef("e", 4125, pair=True).decode(0x0001, 0x0002) == 131073
    assert RegisterDef("e", 4125, pair=True, signed=True).decode(0xFFFF, 0xFFFF) == -1
    # A pair must not be truncated to 16 bits.
    assert RegisterDef("e", 4125, pair=True).decode(0xFFFF, 0xFFFF) == 0xFFFFFFFF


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
        assert _register_tuples(reloaded) == _register_tuples(spec)
        assert [c.key for c in reloaded.controls] == [c.key for c in spec.controls]


def _register_tuples(spec: DriverSpec) -> list[tuple[object, ...]]:
    return [
        (r.key, r.address, r.scale, r.signed, r.mask, r.shift, r.pair, r.state_class)
        for r in spec.registers
    ]


def _covered_addresses(plan: Sequence[RegisterBlock]) -> set[int]:
    return {address for block in plan for address in range(block.start, block.start + block.count)}


def test_every_shipped_register_is_reachable_by_the_read_plan():
    """A register outside every block silently decodes as missing data."""
    for spec in builtin_specs():
        reachable = _covered_addresses(spec.read_plan())
        for definition in spec.registers:
            assert definition.address in reachable, f"{spec.driver_id}:{definition.key}"
            if definition.pair:
                assert definition.address + 1 in reachable, (
                    f"{spec.driver_id}:{definition.key} high"
                )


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
    assert {"renogy_rover", "powmr_hvm", "midnite_classic"} <= set(registry.ids())


def test_pair_high_word_outside_blocks_gets_its_own_block():
    spec = spec_from_dict(
        {
            "id": "p",
            "model": "p",
            "blocks": [{"start": "4100", "count": "2"}],
            "registers": [{"key": "total", "address": "4100", "pair": True}],
        }
    )
    assert [(b.start, b.count) for b in spec.read_plan()] == [(4100, 2)]

    spec = spec_from_dict(
        {
            "id": "p",
            "model": "p",
            "blocks": [{"start": "4100", "count": "1"}],
            "registers": [{"key": "total", "address": "4100", "pair": True}],
        }
    )
    assert [(b.start, b.count) for b in spec.read_plan()] == [(4100, 1), (4101, 1)]


def test_pwm_adc_map_is_a_virtual_register_file():
    """The ADC bridge's map must stay a plain map, not a special case.

    The whole reason a cheap PWM controller needs no new code path is that its
    measurements arrive as ordinary holding registers. If the block ever moves
    into a real device's address range, or a control (a writable register) shows
    up, that design has quietly broken.
    """
    spec = pwm_adc()
    assert list(spec.blocks) == [RegisterBlock(start=0x2000, count=6)]
    assert not spec.controls, "an ADC bridge has nothing to write back"
    assert all(r.unverified for r in spec.registers), (
        "a virtual map is a convention, not a measurement; every row is unverified"
    )
    assert {r.key for r in spec.registers} == {
        "battery_voltage",
        "panel_voltage",
        "battery_current",
        "shunt_voltage_mv",
        "pwm_duty",
        "charge_stage",
    }
    # The bridge scales to integers like every other map, so a wrong scale is a
    # wrong number rather than a wrong type.
    assert spec.register_map["battery_voltage"].scale == 100
    assert spec.register_map["battery_current"].signed


def test_pwm_adc_does_not_collide_with_a_real_map():
    """Virtual addresses must not sit inside any shipped hardware map's blocks."""
    virtual = {b.start: b.count for b in pwm_adc().blocks}
    for spec in builtin_specs():
        if spec.driver_id == "pwm_adc":
            continue
        for block in spec.blocks:
            for start, count in virtual.items():
                overlap = block.start < start + count and start < block.start + block.count
                assert not overlap, f"pwm_adc block {start:#06x} collides with {spec.driver_id}"
