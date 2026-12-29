"""Built-in drivers.

Each driver is a thin loader over a JSON register map in ``solarmodbus/registers``.
The map is the data; the Python here exists only so ``importlib`` discovery and a
future per-driver distribution have something to point at.

To split a driver into its own distribution later (e.g. ``solarmodbus-drivers-renogy``),
move ``registers/<id>.json`` plus a loader entry point::

    [project.entry-points."solarmodbus.drivers"]
    renogy_rover = "solarmodbus_drivers_renogy.rover:SPEC"

Do not publish a Renogy map to PyPI until it has been confirmed on real hardware.
"""

from __future__ import annotations

from collections.abc import Iterator

from ..driver import DriverSpec
from .midnite_classic import SPEC as MIDNITE_SPEC
from .midnite_classic import midnite_classic
from .powmr import SPEC as POWMR_SPEC
from .powmr import powmr_hvm
from .pwm_adc import SPEC as PWM_ADC_SPEC
from .pwm_adc import pwm_adc
from .renogy_rover import SPEC as RENOGY_SPEC
from .renogy_rover import renogy_rover

__all__ = ["builtin_specs", "midnite_classic", "powmr_hvm", "pwm_adc", "renogy_rover"]


def builtin_specs() -> Iterator[DriverSpec]:
    yield RENOGY_SPEC
    yield POWMR_SPEC
    yield MIDNITE_SPEC
    # Virtual map: an ADC bridge's register file, not a hardware layout.
    yield PWM_ADC_SPEC
