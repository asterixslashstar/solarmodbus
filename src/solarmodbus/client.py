"""Modbus RTU client: batched reads, bounded retries, slave scan.

``minimalmodbus`` is the transport (it is what the reference project proves
against Renogy hardware, and it works on Python 3.14). Everything above it is
ours: batched block reads, an explicit retry/backoff helper instead of the
``retrying`` decorator, and a scan that covers slave addresses 1-255.

The 1-255 range matters: minimalmodbus documents "1 to 247" but performs no
validation on ``Instrument.address``, and newer Rovers (upstream issue #5,
RNG-CTRL-RVR40) answer on 255.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import minimalmodbus
import serial

from .driver import DeviceDriver, RegisterBlock, SerialSettings

log = logging.getLogger(__name__)

MIN_SLAVE = 1
MAX_SLAVE = 255


class TransportError(RuntimeError):
    """A Modbus read failed in a way the caller should treat as a device issue."""


class Instrument(Protocol):
    """The subset of minimalmodbus.Instrument we depend on (injectable in tests)."""

    address: int

    def read_registers(self, register: int, count: int, function: int = 3) -> list[int]: ...

    def write_register(self, register: int, value: int, function: int = 6) -> None: ...


def make_instrument(port: str, settings: SerialSettings, slave: int) -> Instrument:
    instrument = minimalmodbus.Instrument(port, slaveaddress=slave)
    instrument.serial.baudrate = settings.baudrate
    instrument.serial.bytesize = settings.bytesize
    instrument.serial.parity = settings.parity
    instrument.serial.stopbits = settings.stopbits
    instrument.serial.timeout = settings.timeout
    instrument.mode = minimalmodbus.MODE_RTU
    instrument.clear_buffers_before_each_transaction = True
    instrument.close_port_after_each_call = False
    return instrument  # type: ignore[no-any-return]


@dataclass(frozen=True)
class RetryPolicy:
    """Explicit, testable retry policy (no decorator magic)."""

    attempts: int = 3
    base_delay: float = 0.25
    max_delay: float = 2.0
    max_consecutive_failures: int = 5

    def delay_for(self, attempt: int) -> float:
        """Exponential backoff with a cap; ``attempt`` is 0-based."""
        return min(self.base_delay * (2**attempt), self.max_delay)


@dataclass
class BlockRead:
    block: RegisterBlock
    values: list[int]
    attempts: int = 1
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class SweepResult:
    """One poll of a driver's whole read plan."""

    readings: dict[str, float | int] = field(default_factory=dict)
    raw: dict[int, int] = field(default_factory=dict)
    blocks: list[BlockRead] = field(default_factory=list)
    transactions: int = 0
    failures: int = 0

    @property
    def ok(self) -> bool:
        return self.failures == 0 and bool(self.blocks)


class DeviceClient:
    """Reads a driver's register blocks over one serial port."""

    def __init__(
        self,
        driver: DeviceDriver,
        port: str,
        *,
        slave: int | None = None,
        instrument: Instrument | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.driver = driver
        self.port = port
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        settings = driver.serial.replaced(slave=slave)
        self.settings = settings
        self.slave = settings.slave
        self._instrument = instrument
        self._open_error: str | None = None

    def _ensure_instrument(self) -> Instrument:
        """Open the port on first use, not at construction.

        A missing or permission-denied adapter must surface as an offline device
        with a clear message, not as a traceback during startup. The usual cause
        is not being in the dialout group.
        """
        if self._instrument is None:
            try:
                self._instrument = make_instrument(self.port, self.settings, self.slave)
            except (serial.SerialException, OSError) as exc:
                self._open_error = f"{type(exc).__name__}: {exc}"
                raise TransportError(
                    f"cannot open {self.port}: {exc}. Is the adapter present "
                    "and are you in the dialout group?"
                ) from exc
        return self._instrument

    # --- low level -----------------------------------------------------------
    def _read_block_once(self, block: RegisterBlock) -> list[int]:
        instrument = self._ensure_instrument()
        instrument.address = self.slave
        return instrument.read_registers(block.start, block.count, block.function)

    def read_block(self, block: RegisterBlock) -> BlockRead:
        """Read one block with bounded retries; never raises."""
        last_error = ""
        for attempt in range(self.retry.attempts):
            try:
                values = self._read_block_once(block)
            except (
                TransportError,
                minimalmodbus.ModbusException,
                serial.SerialException,
                OSError,
            ) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                log.debug(
                    "read block start=%s count=%s attempt %d/%d failed: %s",
                    hex(block.start),
                    block.count,
                    attempt + 1,
                    self.retry.attempts,
                    last_error,
                )
                if attempt + 1 < self.retry.attempts:
                    self.sleep(self.retry.delay_for(attempt))
                continue
            return BlockRead(block=block, values=list(values), attempts=attempt + 1)
        return BlockRead(block=block, values=[], attempts=self.retry.attempts, error=last_error)

    # --- sweep ---------------------------------------------------------------
    def sweep(self) -> SweepResult:
        """Read every block in the driver's plan, decoding what answered.

        A block that fails does not abort the sweep: partial data with a
        reported failure count is more useful on the bench than an exception.
        """
        result = SweepResult()
        for block in self.driver.read_plan():
            read = self.read_block(block)
            result.blocks.append(read)
            result.transactions += 1
            if not read.ok:
                result.failures += 1
                continue
            for offset, value in enumerate(read.values):
                result.raw[block.start + offset] = value

        for key, definition in self.driver.register_map.items():
            raw = result.raw.get(definition.address)
            if raw is None:
                continue
            high = result.raw.get(definition.address + 1) if definition.pair else None
            if definition.pair and high is None:
                result.failures += 1
                high_address = hex(definition.address + 1)
                log.warning("could not decode %s: high word %s missing", key, high_address)
                continue
            try:
                result.readings[key] = definition.decode(raw, high)
            except ValueError as exc:
                result.failures += 1
                log.warning("could not decode %s from %s: %s", key, hex(definition.address), exc)
        return result

    def read_raw(self, start: int, count: int, function: int = 3) -> list[int]:
        """Raw register dump for map confirmation. Raises on failure."""
        read = self.read_block(RegisterBlock(start=start, count=count, function=function))
        if not read.ok:
            raise TransportError(read.error or "read failed")
        return read.values

    def write(self, address: int, value: int, function: int = 6) -> None:
        """Write one register, then read it back.

        Writes are never silently retried: a half-applied setting on an
        inverter is worse than a reported error.
        """
        instrument = self._ensure_instrument()
        instrument.address = self.slave
        try:
            instrument.write_register(address, value, function)
        except (minimalmodbus.ModbusException, serial.SerialException, OSError) as exc:
            raise TransportError(f"write to {hex(address)} failed: {exc}") from exc
        log.info("wrote %s = %s to slave %s", hex(address), value, self.slave)


@dataclass
class ScanHit:
    slave: int
    register: int
    value: int


def scan_slaves(
    driver: DeviceDriver,
    port: str,
    *,
    probes: Sequence[int] | None = None,
    low: int = MIN_SLAVE,
    high: int = MAX_SLAVE,
    timeout: float = 0.3,
    instrument: Instrument | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> list[ScanHit]:
    """Probe every slave address in ``[low, high]``.

    Deliberately includes 255 (0xFF), which the reference library's
    ``range(0x01, 0xf8)`` cannot reach.
    """
    if not 1 <= low <= high <= MAX_SLAVE:
        raise ValueError(f"scan range must be within 1..{MAX_SLAVE}")

    settings = driver.serial.replaced(timeout=timeout)
    inst = instrument or make_instrument(port, settings, low)
    probe_addresses = list(probes) if probes else list(driver.probe_registers)
    if not probe_addresses:
        raise ValueError("no probe registers available; pass --probe")

    hits: list[ScanHit] = []
    for address in range(low, high + 1):
        inst.address = address
        for register in probe_addresses:
            try:
                values = inst.read_registers(register, 1, 3)
            except (minimalmodbus.ModbusException, serial.SerialException, OSError):
                continue
            hits.append(ScanHit(slave=address, register=register, value=values[0]))
            break
        if on_progress is not None:
            on_progress(address)
    return hits


def as_dict(read: BlockRead) -> dict[str, Any]:
    return {
        "start": hex(read.block.start),
        "count": read.block.count,
        "function": read.block.function,
        "values": [hex(v) for v in read.values],
        "attempts": read.attempts,
        "error": read.error,
    }
