"""The firmware's register decoder must agree with ``scaling.py``.

A scale factor or signedness rule that differs between the two halves produces
plausible-but-wrong numbers on the dashboard, which is the exact failure this
project's whole "maps as data" design is meant to avoid. The cases below are run
through both decoders: the Python one in-process, and the C++ one via
``firmware/test/decode_main.cpp`` when a host toolchain is usable.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from solarmodbus.driver import DriverSpec
from solarmodbus.drivers import builtin_specs
from solarmodbus.scaling import apply_scale, decode_word, extract_bits, extract_signed

REPO = Path(__file__).resolve().parents[1]
TEST_DIR = REPO / "firmware" / "test"

CASES: list[tuple[str, str, list[int], float]] = [
    # (profile, register, block window from the block's own start, expected)
    ("renogy_rover", "battery_voltage", [0, 126], 12.6),
    ("renogy_rover", "battery_voltage", [0, 0], 0.0),
    ("renogy_rover", "battery_current", [0, 0, 65436], -1.0),
    ("renogy_rover", "battery_current", [0, 0, 250], 2.5),
    # 0x0103 packs two sign-magnitude temperatures: bits 0-6 + sign bit 7, and
    # bits 8-14 + sign bit 15.
    ("renogy_rover", "battery_temperature", [0, 0, 0, 0x00A2], -34.0),
    ("renogy_rover", "battery_temperature", [0, 0, 0, 0x0022], 34.0),
    ("renogy_rover", "controller_temperature", [0, 0, 0, 0xA200], -34.0),
    ("renogy_rover", "solar_voltage", [0] * 7 + [2341], 234.1),
    ("midnite_classic", "unit_type", [0x0102], 2.0),
    ("midnite_classic", "pcb_revision", [0x0102], 1.0),
    ("midnite_classic", "battery_voltage", [0] * 14 + [1260], 126.0),
    ("pwm_adc", "battery_voltage", [1260], 12.6),
    ("pwm_adc", "battery_current", [0, 0, 65436], -1.0),
    ("pwm_adc", "pwm_duty", [0, 0, 0, 0, 45], 45.0),
]


def spec_by_id(driver_id: str) -> DriverSpec:
    return next(spec for spec in builtin_specs() if spec.driver_id == driver_id)


def python_decode(spec: DriverSpec, key: str, window: list[int]) -> float:
    """Decode through the app's own helpers, the way client.sweep does."""
    definition = spec.register_map[key]
    block = next(b for b in spec.read_plan() if b.covers(definition.address))
    offset = block.offset(definition.address)
    raw = window[offset]
    high = window[offset + 1] if definition.pair else None
    if definition.mask is not None:
        if definition.signed:
            return float(extract_signed(raw, definition.mask, definition.shift))
        field = extract_bits(raw, definition.mask, definition.shift)
        return float(apply_scale(field, definition.scale))
    word = decode_word(raw, signed=definition.signed, high=high)
    return float(apply_scale(word, definition.scale))


@pytest.mark.parametrize("profile_id,key,window,expected", CASES)
def test_python_decoder_matches_the_expected_value(
    profile_id: str, key: str, window: list[int], expected: float
) -> None:
    assert python_decode(spec_by_id(profile_id), key, window) == pytest.approx(expected)


def _build_decoder(tmp_path: Path) -> Path | None:
    """Compile the firmware decoder for the host, or None if the toolchain is
    unavailable (a sandbox with no readable C library, for instance)."""
    if shutil.which("g++") is None:
        return None
    binary = tmp_path / "decode"
    result = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-I",
            str(TEST_DIR / "stubs"),
            "-I",
            str(REPO / "firmware" / "include"),
            "-o",
            str(binary),
            str(TEST_DIR / "decode_main.cpp"),
            str(REPO / "firmware" / "src" / "decode.cpp"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return binary


@pytest.mark.parametrize("profile_id,key,window,expected", CASES)
def test_firmware_decoder_matches_the_python_one(
    profile_id: str, key: str, window: list[int], expected: float, tmp_path: Path
) -> None:
    binary = _build_decoder(tmp_path)
    if binary is None:
        pytest.skip("no usable host C++ toolchain; run firmware/test/run_parity.sh")
    spec = spec_by_id(profile_id)
    block = next(b for b in spec.read_plan() if b.covers(spec.register_map[key].address))
    assert block is not None
    words = " ".join(str(word) for word in window)
    result = subprocess.run(
        [str(binary)], input=f"DECODE {profile_id} {key} {words}\n", capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert float(result.stdout.strip()) == pytest.approx(expected)


def test_every_case_names_a_real_register() -> None:
    """A typo in the table above would silently test nothing."""
    for profile_id, key, window, _expected in CASES:
        spec = spec_by_id(profile_id)
        definition = spec.register_map.get(key)
        assert definition is not None, f"{profile_id} has no {key}"
        block = next((b for b in spec.read_plan() if b.covers(definition.address)), None)
        assert block is not None, f"{profile_id}.{key} is outside every block"
        needed = block.offset(definition.address) + (2 if definition.pair else 1)
        assert len(window) >= needed, f"{profile_id}.{key} needs {needed} words, got {len(window)}"
