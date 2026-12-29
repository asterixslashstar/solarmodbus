"""The firmware's ADC scaling and PWM burst arithmetic, run on the host.

``pwmBurst`` infers the charge stage of a PWM controller by counting how much of
a burst window PV- sits below zero. The front end this project specifies biases
the bottom of the divider to 3.3 V so the ADC pin never goes below ground, which
means the count has to happen on the *scaled* channel voltage: counting raw pin
volts reports full duty in the dark. These cases pin that, and the scaling
convention (``v = v_adc * ratio + bias``, bias applied after the ratio).

The C++ side is ``firmware/test/pwm_main.cpp``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TEST_DIR = REPO / "firmware" / "test"

SCALE_CASES: list[tuple[float, float, float, float]] = [
    # (ratio, bias, pin volts, expected channel volts)
    (1.0, 0.0, 1.5, 1.5),
    (5.0, 0.0, 2.5, 12.5),
    # The documented convention: bias is added after the ratio, so a 3.3 V bias
    # at the bottom of a 5:1 divider is bias = 3.3 * (1 - 5) = -13.2.
    (5.0, -13.2, 2.64, 0.0),
    (5.0, -13.2, 2.7, 0.3),
    (5.0, -13.2, 2.52, -0.6),
]

BURST_CASES: list[tuple[float, float, list[float], int, int]] = [
    # (ratio, bias, pin volts, expected duty, expected stage)
    #
    # MOSFET off for the whole window: the pin is below the zero-crossing at
    # 2.64 V, so duty 0 and stage 0 (night). Counting raw pin volts here would
    # have reported full duty, which is the bug this case exists to catch.
    (5.0, -13.2, [2.52] * 8, 0, 0),
    # MOSFET on the whole window: duty 100, stage 2 (bulk).
    (5.0, -13.2, [2.76] * 8, 100, 2),
    # Half and half: a pulsing controller, stage 1.
    (5.0, -13.2, [2.76, 2.52] * 6, 50, 1),
    # Unbiased channel, the plain-divider case: negative pin volts are off.
    (5.0, 0.0, [-1.0, 1.0] * 5, 50, 1),
    (5.0, 0.0, [1.0] * 5, 100, 2),
    # No samples at all: nothing decided.
    (5.0, -13.2, [], 0, 0),
]


@pytest.fixture(scope="module")
def pwm_binary(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Path to the host harness, compiled once per module."""
    if shutil.which("g++") is None:
        pytest.skip("no usable host C++ toolchain; run firmware/test/run_parity.sh")
    binary = tmp_path_factory.mktemp("pwm") / "pwm"
    result = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-Wall",
            "-I",
            str(TEST_DIR / "stubs"),
            "-I",
            str(REPO / "firmware" / "include"),
            "-o",
            str(binary),
            str(TEST_DIR / "pwm_main.cpp"),
            str(REPO / "firmware" / "src" / "sensors.cpp"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"host harness build failed:\n{result.stderr}")
    return str(binary)


def _run(binary: str, stdin: str) -> list[str]:
    result = subprocess.run([binary], input=stdin, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()


def _duty(binary: str, ratio: float, bias: float, samples: list[float]) -> tuple[int, int]:
    words = " ".join(f"{s:.4f}" for s in samples)
    duty, stage = _run(binary, f"BURST {ratio} {bias} {words}\n")[0].split("\t")
    return int(duty), int(stage)


@pytest.mark.parametrize("ratio,bias,pin,expected", SCALE_CASES)
def test_channel_scaling_matches_the_documented_formula(
    pwm_binary: str, ratio: float, bias: float, pin: float, expected: float
) -> None:
    (value,) = _run(pwm_binary, f"SCALE {ratio} {bias} {pin}\n")
    assert float(value) == pytest.approx(expected, abs=1e-4)


@pytest.mark.parametrize("ratio,bias,samples,duty,stage", BURST_CASES)
def test_burst_counts_scaled_excursions_not_pin_volts(
    pwm_binary: str, ratio: float, bias: float, samples: list[float], duty: int, stage: int
) -> None:
    got = _duty(pwm_binary, ratio, bias, samples)
    assert got == (duty, stage), f"samples {samples} on ratio {ratio} bias {bias}"


def test_biased_front_end_reports_night_in_the_dark(pwm_binary: str) -> None:
    """The regression this whole case table is about.

    With the plan's biased divider, every sample of a dark window is a *positive*
    pin voltage. A burst that ignored the channel's ratio and bias counted that as
    "MOSFET on" and reported 100 % duty forever, so charge_stage read bulk at
    midnight. The same front end must read 0 % in the dark, 100 % lit and 50 %
    while the controller pulses.
    """
    ratio, bias = 5.0, -13.2
    assert _duty(pwm_binary, ratio, bias, [2.52] * 10) == (0, 0)
    assert _duty(pwm_binary, ratio, bias, [2.76] * 10) == (100, 2)
    assert _duty(pwm_binary, ratio, bias, [2.76, 2.52] * 5) == (50, 1)


def test_pwm_burst_uses_the_configured_channel() -> None:
    """The call site must pass the channel, not a hand-built one.

    A structural check because the hardware path itself cannot be exercised
    here: pwmBurst takes the AdcChannelConfig, so its ratio and bias are the
    operator's measured ones.
    """
    sensors = (REPO / "firmware" / "src" / "sensors.cpp").read_text()
    header = (REPO / "firmware" / "include" / "sensors.h").read_text()
    assert "pwmBurst(uint8_t address, const AdcChannelConfig &channel" in header
    assert "AdcChannelConfig channel;" not in sensors, "pwmBurst builds a throwaway channel"
    main = (REPO / "firmware" / "src" / "main.cpp").read_text()
    assert "adc.pwmBurst(adcAddress, cfg.channels[pvIndex]" in main
