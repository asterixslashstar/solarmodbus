"""Renogy Rover driver.

Structured as a standalone module so publishing it as ``solarmodbus-drivers-renogy``
later is a folder move rather than a rewrite. Do not publish until the map has
been confirmed on real hardware — see docs/CONFIRMED-MAP.md.
"""

from __future__ import annotations

from ..driver import DriverSpec, spec_from_dict
from ._maps import load

DRIVER_ID = "renogy_rover"


def renogy_rover() -> DriverSpec:
    """The Rover map as shipped in ``solarmodbus/registers/renogy_rover.json``."""
    return spec_from_dict(load(DRIVER_ID))


SPEC = renogy_rover()
