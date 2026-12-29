"""Generic PWM charge controller seen through an external ADC.

The cheap PWM controllers this exists for have no serial port at all, so the
measurements come from an ADS1115 or INA226 on a small MCU bridge. Rather than
teach the app a second transport, the bridge presents its readings as a *virtual
register file* and this driver is that file's map: same ``RegisterDef`` rows, same
discovery, same voltage rules, no new code path.

That is a deliberate one-off. Analog sensing is a solved problem with a
datasheet; the engineering effort here stays aimed at the serial devices, where
the real risk is a wrong scale factor or a bus that freezes under polling.
"""

from __future__ import annotations

from ..driver import DriverSpec, spec_from_dict
from ._maps import load

DRIVER_ID = "pwm_adc"

#: The virtual addresses the bridge must expose. Kept here so the firmware and
#: the host agree on one convention rather than inventing one each.
VIRTUAL_BLOCK_START = 0x2000


def pwm_adc() -> DriverSpec:
    """The virtual map shipped in ``solarmodbus/registers/pwm_adc.json``."""
    return spec_from_dict(load(DRIVER_ID))


SPEC = pwm_adc()
