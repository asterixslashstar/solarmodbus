"""PowMr hybrid inverter driver.

Read blocks and serial settings come from the `powmr_comm` firmware; register
meanings come from odya-kun/esphome-powmr-hybrid-inverter. Nothing here is
confirmed on hardware, so every register is marked unverified.
"""

from __future__ import annotations

from ..driver import DriverSpec, spec_from_dict
from ._maps import load

DRIVER_ID = "powmr_hvm"


def powmr_hvm() -> DriverSpec:
    """The PowMr map as shipped in ``solarmodbus/registers/powmr_hvm.json``."""
    return spec_from_dict(load(DRIVER_ID))


SPEC = powmr_hvm()
