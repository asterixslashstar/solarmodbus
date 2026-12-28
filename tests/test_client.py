"""Client behaviour with a fake instrument: batching, retries, scan range.

No serial layer here; the fake records the exact transaction sequence, which is
what protects against the reference library's 14-round-trips-per-sweep problem.
"""

from __future__ import annotations

import minimalmodbus
import pytest
import serial

from solarmodbus.client import DeviceClient, RetryPolicy, ScanHit, TransportError, scan_slaves
from solarmodbus.driver import RegisterBlock
from solarmodbus.drivers import renogy_rover

from .conftest import FakeInstrument, rover_values


def _rover_values() -> dict[tuple[int, int, int], list[int]]:
    return rover_values(slave=1)


def test_sweep_uses_exactly_one_transaction():
    fake = FakeInstrument(_rover_values())
    client = DeviceClient(renogy_rover(), "/dev/null", instrument=fake)
    result = client.sweep()
    assert fake.calls == [(1, 0x0100, 0x11, 3)]
    assert result.transactions == 1
    assert result.ok


def test_sweep_decodes_scaled_and_signed_values():
    fake = FakeInstrument(_rover_values())
    client = DeviceClient(renogy_rover(), "/dev/null", instrument=fake)
    readings = client.sweep().readings
    assert readings["battery_soc"] == 87
    assert readings["battery_voltage"] == 12.6
    assert readings["battery_current"] == -5.0
    assert readings["battery_temperature"] == 34
    assert readings["controller_temperature"] == 42
    assert readings["solar_power"] == 100


def test_retry_backs_off_then_succeeds():
    fake = FakeInstrument(_rover_values(), fail_times=2)
    slept: list[float] = []
    client = DeviceClient(
        renogy_rover(),
        "/dev/null",
        instrument=fake,
        retry=RetryPolicy(attempts=3, base_delay=0.5),
        sleep=slept.append,
    )
    result = client.sweep()
    assert result.ok
    assert slept == [0.5, 1.0]
    assert result.blocks[0].attempts == 3


def test_persistent_failure_reports_instead_of_raising():
    fake = FakeInstrument({}, fail_times=99)
    client = DeviceClient(
        renogy_rover(),
        "/dev/null",
        instrument=fake,
        retry=RetryPolicy(attempts=2),
        sleep=lambda _s: None,
    )
    result = client.sweep()
    assert result.failures == 1
    assert result.readings == {}
    assert "NoResponseError" in (result.blocks[0].error or "")


def test_consecutive_failure_cap_is_enforced_by_caller_policy():
    policy = RetryPolicy(attempts=4, max_consecutive_failures=5)
    assert policy.attempts == 4
    assert [policy.delay_for(i) for i in range(5)] == [0.25, 0.5, 1.0, 2.0, 2.0]


def test_scan_covers_slave_255():
    """The reference library scans 1..247 and cannot find a Rover on 255."""

    class Probe:
        def __init__(self) -> None:
            self.address = 1
            self.seen: list[int] = []

        def read_registers(self, register: int, count: int, function: int = 3) -> list[int]:
            self.seen.append(self.address)
            if self.address == 255:
                return [126]
            raise minimalmodbus.NoResponseError("nobody home")

        def write_register(self, register: int, value: int, function: int = 6) -> None:
            raise AssertionError("scan must not write")

    probe = Probe()
    hits = scan_slaves(renogy_rover(), "/dev/null", instrument=probe, low=250, high=255)
    assert hits == [ScanHit(slave=255, register=0x0100, value=126)]
    assert 255 in probe.seen


def test_scan_rejects_out_of_range_bounds():
    with pytest.raises(ValueError):
        scan_slaves(renogy_rover(), "/dev/null", low=0, high=255)
    with pytest.raises(ValueError):
        scan_slaves(renogy_rover(), "/dev/null", low=1, high=256)


def test_scan_tries_each_probe_register():
    class Probe:
        def __init__(self) -> None:
            self.address = 1
            self.registers: list[int] = []

        def read_registers(self, register: int, count: int, function: int = 3) -> list[int]:
            self.registers.append(register)
            if register == 0x1402 and self.address == 3:
                return [7]
            raise minimalmodbus.NoResponseError("nope")

        def write_register(self, register: int, value: int, function: int = 6) -> None:
            raise AssertionError("scan must not write")

    probe = Probe()
    hits = scan_slaves(renogy_rover(), "/dev/null", instrument=probe, low=3, high=3)
    assert hits == [ScanHit(slave=3, register=0x1402, value=7)]
    # Stops at the first probe that answers, so 0x000C is never tried.
    assert probe.registers == [0x0100, 0x1402]


def test_read_raw_raises_transport_error_on_serial_failure():
    class Broken:
        address = 1

        def read_registers(self, register: int, count: int, function: int = 3) -> list[int]:
            raise serial.SerialException("permission denied")

        def write_register(self, register: int, value: int, function: int = 6) -> None:
            raise AssertionError("must not write")

    client = DeviceClient(renogy_rover(), "/dev/ttyUSB0", instrument=Broken())
    with pytest.raises(TransportError, match="permission denied"):
        client.read_raw(0x0100, 4)


def test_write_does_not_retry():
    class WriteOnce:
        address = 1

        def __init__(self) -> None:
            self.writes = 0

        def read_registers(self, register: int, count: int, function: int = 3) -> list[int]:
            raise AssertionError("must not read")

        def write_register(self, register: int, value: int, function: int = 6) -> None:
            self.writes += 1
            raise minimalmodbus.ModbusException("bus error")

    fake = WriteOnce()
    client = DeviceClient(renogy_rover(), "/dev/null", instrument=fake)
    with pytest.raises(TransportError):
        client.write(5017, 2)
    assert fake.writes == 1


def test_slave_override_reaches_the_instrument():
    fake = FakeInstrument({(255, 0x0100, 3): [0] * 0x11})
    client = DeviceClient(renogy_rover(), "/dev/null", slave=255, instrument=fake)
    client.sweep()
    assert fake.calls[0][0] == 255


def test_block_covers_and_offset():
    block = RegisterBlock(start=0x0100, count=0x11)
    assert block.covers(0x0100) and block.covers(0x0110)
    assert not block.covers(0x0111)
    assert block.offset(0x0107) == 7
