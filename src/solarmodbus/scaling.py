"""Pure decoding helpers: bit-field extraction, signed fields, scaling.

No I/O and no third-party imports here — this is the layer that gets the most
tests, because it is where a wrong scale factor silently produces plausible
but false numbers.
"""

from __future__ import annotations


def extract_bits(value: int, mask: int, shift: int = 0) -> int:
    """Return the bit field of ``value`` selected by ``mask`` after ``shift``.

    ``mask`` is applied *after* shifting, so it is relative to the field, not
    to ``value``. Example (the case upstream wrote a test for but never
    committed the helper for)::

        >>> extract_bits(0b1011, 0b11, 2)
        2
    """
    if value < 0:
        raise ValueError("extract_bits expects an unsigned register value")
    if mask < 0 or shift < 0:
        raise ValueError("mask and shift must be non-negative")
    return (value >> shift) & mask


def extract_signed(value: int, mask: int, shift: int = 0) -> int:
    """Like :func:`extract_bits`, but the field is sign-magnitude.

    ``mask`` must span the sign bit *and* the magnitude, with the sign in the
    field's top bit. Renogy register ``0x0103`` holds battery temperature as
    magnitude in bits 0-6 with sign in bit 7 (mask ``0xFF``, shift 0) and
    controller temperature as magnitude in bits 8-14 with sign in bit 15
    (mask ``0xFF``, shift 8)::

        >>> extract_signed(0x00A2, 0xFF, 0)   # sign set, magnitude 34
        -34
    """
    magnitude = extract_bits(value, mask, shift)
    sign_bit = 1 << (mask.bit_length() - 1)
    if magnitude & sign_bit:
        return -(magnitude & ~sign_bit)
    return magnitude


def decode_word(value: int, *, signed: bool = False, high: int | None = None) -> int:
    """Interpret a 16-bit register as unsigned or two's-complement signed.

    Pass ``high`` to decode a 32-bit pair. MidNite Classic builds 32-bit values
    as ``([hi] << 16) + [lo]`` with the **low word at the lower address**, so
    ``value`` is the lower address and ``high`` the next one::

        >>> decode_word(0x0001, high=0x0002)   # [4127]<<16 | [4126]
        131073
    """
    if high is None:
        if not 0 <= value <= 0xFFFF:
            raise ValueError(f"register value out of 16-bit range: {value!r}")
        combined, bits = value, 16
    else:
        if not 0 <= value <= 0xFFFF or not 0 <= high <= 0xFFFF:
            raise ValueError(f"register pair out of 16-bit range: {value!r}, {high!r}")
        combined, bits = (high << 16) | value, 32
    if signed and combined >= 1 << (bits - 1):
        return combined - (1 << bits)
    return combined


def apply_scale(value: int, scale: float) -> float | int:
    """Divide by ``scale``; return an int when the result is exact.

    Keeping whole numbers as ints makes MQTT payloads and dashboards readable
    (``12`` not ``12.0``) without hiding genuine fractions like ``12.6``.
    """
    if scale == 1:
        return value
    result = value / scale
    if result.is_integer():
        return int(result)
    return round(result, 6)


def combine_words(high: int, low: int) -> int:
    """Combine two 16-bit registers into a 32-bit value (big-endian word order)."""
    return (high << 16) | low
