"""Shared test doubles.

``FakeInstrument`` stands in for ``minimalmodbus.Instrument`` so the client,
poller and CLI can be tested without a serial layer, and so the *sequence* of
Modbus transactions is assertable — that is what guards the batching contract.
"""

from __future__ import annotations

import minimalmodbus


class FakeInstrument:
    """Records every read; raises the errors minimalmodbus actually raises."""

    def __init__(
        self,
        values: dict[tuple[int, int, int], list[int]] | None = None,
        fail_times: int = 0,
    ) -> None:
        self.address = 1
        self.values = values or {}
        self.fail_times = fail_times
        self.calls: list[tuple[int, int, int, int]] = []

    def read_registers(self, register: int, count: int, function: int = 3) -> list[int]:
        self.calls.append((self.address, register, count, function))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise minimalmodbus.NoResponseError("no response")
        key = (self.address, register, function)
        if key not in self.values:
            raise minimalmodbus.NoResponseError(f"no data for {hex(register)}+{count}")
        return self.values[key][:count]

    def write_register(self, register: int, value: int, function: int = 6) -> None:
        self.calls.append((self.address, register, value, function))


def rover_values(slave: int = 1) -> dict[tuple[int, int, int], list[int]]:
    """One 0x0100+0x11 block with values matching the documented scales."""
    block = [0] * 0x11
    block[0x00] = 87  # SOC 87 %
    block[0x01] = 126  # 12.6 V
    block[0x02] = 0xFE0C  # -5.00 A (two's complement)
    block[0x03] = 0x2A22  # controller +42 C, battery +34 C
    block[0x04] = 121  # 12.1 V
    block[0x05] = 83  # 0.83 A
    block[0x06] = 10  # 10 W
    block[0x07] = 181  # 18.1 V
    block[0x08] = 555  # 5.55 A
    block[0x09] = 100  # 100 W
    block[0x0B] = 118
    block[0x0C] = 134
    block[0x0F] = 240
    block[0x10] = 0
    return {(slave, 0x0100, 3): block}
