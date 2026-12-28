"""Pure unit tests for the decoding layer.

These are the tests the reference library never had runnable: it wrote a test
for ``extract_bits`` but never committed the helper, so its only test file
fails with ImportError.
"""

from __future__ import annotations

import pytest

from solarmodbus.scaling import (
    apply_scale,
    combine_words,
    decode_word,
    extract_bits,
    extract_signed,
)


def test_extract_bits_matches_upstream_test_cases():
    # Exact cases from renogymodbus test/test_extract_bits.py, which could never run.
    assert extract_bits(11, 0b11, 0) == 3
    assert extract_bits(11, 0b1, 0) == 1
    # The docstring case: field of two bits taken from bit position 2.
    assert extract_bits(0b1011, 0b11, 2) == 2


def test_extract_bits_rejects_negative_input():
    with pytest.raises(ValueError):
        extract_bits(-1, 0b1)


def test_battery_temperature_low_half_of_0x0103():
    # magnitude bits 0-6, sign bit 7: 0x00A2 -> sign 1, magnitude 34 -> -34 C
    assert extract_signed(0x00A2, 0xFF, 0) == -34
    assert extract_signed(0x0022, 0xFF, 0) == 34


def test_controller_temperature_high_half_of_0x0103():
    # magnitude bits 8-14, sign bit 15: 0xAA00 -> sign 1, magnitude 0x2A=42 -> -42 C
    assert extract_signed(0xAA00, 0xFF, 8) == -42
    assert extract_signed(0x2A00, 0xFF, 8) == 42


def test_both_temperatures_from_one_register():
    raw = 0xAA00 | 0x0022  # controller -42 C, battery +34 C
    assert extract_signed(raw, 0xFF, 0) == 34
    assert extract_signed(raw, 0xFF, 8) == -42


def test_decode_word_signed_roundtrip():
    assert decode_word(0xFFFF, signed=True) == -1
    assert decode_word(0x8000, signed=True) == -32768
    assert decode_word(0x7FFF, signed=True) == 32767
    assert decode_word(0xFFFF) == 65535


def test_decode_word_rejects_out_of_range():
    with pytest.raises(ValueError):
        decode_word(0x1_0000)


def test_negative_battery_current_is_representable():
    # -5.00 A at scale 100 arrives as 0xFE0C (-500) on a signed register.
    assert (-500) % 0x10000 == 0xFE0C
    raw = decode_word((-500) % 0x10000, signed=True)
    assert apply_scale(raw, 100) == -5


def test_apply_scale_keeps_whole_numbers_int():
    assert apply_scale(126, 10) == 12.6
    assert apply_scale(120, 10) == 12
    assert isinstance(apply_scale(120, 10), int)
    assert apply_scale(1234, 1) == 1234


def test_apply_scale_avoids_float_noise():
    assert apply_scale(3, 100) == 0.03


def test_combine_words():
    assert combine_words(0x0001, 0x0000) == 65536
    assert combine_words(0x0000, 0x0064) == 100
