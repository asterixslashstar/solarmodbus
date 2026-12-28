"""MidNite Solar Classic charge controller driver (Classic 150 by default).

Addresses are the on-the-wire packet addresses, i.e. the documented MidNite
register numbers minus one: the spec's own note says the map "starts at register
4101 but the packet itself sends out address 4100". Every register in the JSON
map records the documented number it came from.

Cross-checked against MidNite's MODBUS Network Spec Rev C.4 and three
independent implementations (ClassicDIY/ClassicMQTT, qcda1/ha_midnite_classic,
jbakuwel/venus-midnite). They agree on the main block; the one disagreement is
the lifetime-energy scale factor, flagged in the map. Nothing is confirmed on
hardware, so every row is marked unverified.
"""

from __future__ import annotations

from ..driver import DriverSpec, spec_from_dict
from ._maps import load

DRIVER_ID = "midnite_classic"


def midnite_classic() -> DriverSpec:
    """The Classic map as shipped in ``solarmodbus/registers/midnite_classic.json``."""
    return spec_from_dict(load(DRIVER_ID))


SPEC = midnite_classic()
