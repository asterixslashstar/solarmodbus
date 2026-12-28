"""Device driver contract: register maps as data, not code.

Adding a device means adding a driver (usually just a JSON map), never editing
the poller, publisher, or CLI. The same definitions are intended to generate a
C header later so firmware and Python share one source of truth.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from .scaling import apply_scale, decode_word, extract_bits, extract_signed

PACKAGE_REGISTERS_DIR = Path(__file__).parent / "registers"

# Parity names accepted in JSON maps and config files.
PARITY_NONE = "N"

# Device classes whose HA state_class must NOT be the default "measurement".
# Home Assistant accepts only these for cumulative quantities, and a mismatched
# pair makes the entity unusable, so a map that gets it wrong should fail at load
# rather than in a dashboard. Verified against home-assistant/core
# components/sensor/const.py DEVICE_CLASS_STATE_CLASSES.
CUMULATIVE_STATE_CLASSES = {
    "energy": {"total", "total_increasing"},
    "reactive_energy": {"total", "total_increasing"},
}


def parse_address(raw: int | str) -> int:
    """Accept ``0x0100``, ``"0x0100"``, ``"4501"`` or ``4501``."""
    if isinstance(raw, int):
        return raw
    text = raw.strip()
    return int(text, 16) if text.lower().startswith("0x") else int(text, 10)


@dataclass(frozen=True)
class RegisterDef:
    """One decoded value: where to read it and how to scale it."""

    key: str
    address: int
    scale: float = 1.0
    unit: str = ""
    device_class: str | None = None
    #: HA state_class. Only emitted alongside ``device_class``. Home Assistant
    #: rejects a payload whose pair is invalid — ``energy`` accepts only
    #: ``total``/``total_increasing``, never ``measurement`` — so maps that use
    #: a cumulative device class must say so.
    state_class: str = "measurement"
    signed: bool = False
    #: When set, the value is a bit field inside ``address``. With
    #: ``signed=True`` the mask spans sign-magnitude: top bit = sign.
    mask: int | None = None
    shift: int = 0
    #: True when the value spans ``address`` and ``address + 1``. The low word
    #: is at ``address`` (MidNite Classic writes ``([hi] << 16) + [lo]``).
    pair: bool = False
    #: True when the register came from a reference implementation and has not
    #: been confirmed against real hardware. Surfaced by the CLI, never hidden.
    unverified: bool = False
    note: str = ""

    @property
    def is_bit_field(self) -> bool:
        return self.mask is not None

    def decode(self, raw: int, high: int | None = None) -> float | int:
        if self.mask is not None:
            if self.signed:
                return extract_signed(raw, self.mask, self.shift)
            return apply_scale(extract_bits(raw, self.mask, self.shift), self.scale)
        return apply_scale(decode_word(raw, signed=self.signed, high=high), self.scale)


@dataclass(frozen=True)
class RegisterBlock:
    """A contiguous run of registers read in a single Modbus transaction.

    Batching is the main robustness measure: the reference library issues one
    transaction per getter (14 round-trips per sweep) and Renogy Rover 40A
    units are reported to freeze under aggressive polling.
    """

    start: int
    count: int
    function: int = 3

    def covers(self, address: int) -> bool:
        return self.start <= address < self.start + self.count

    def offset(self, address: int) -> int:
        return address - self.start


@dataclass(frozen=True)
class SerialSettings:
    """Serial line parameters. ``slave`` may be 255.

    minimalmodbus documents "1 to 247" but performs no validation on
    ``Instrument.address``; newer Rovers (e.g. RNG-CTRL-RVR40) use 255, so we
    scan and accept the full 1-255 range.
    """

    baudrate: int = 9600
    bytesize: int = 8
    parity: str = PARITY_NONE
    stopbits: int = 1
    timeout: float = 1.0
    slave: int = 1

    def replaced(self, **overrides: Any) -> SerialSettings:
        return replace(self, **{k: v for k, v in overrides.items() if v is not None})


@dataclass(frozen=True)
class ControlDef:
    """A writable register exposed to Home Assistant as a number/select."""

    key: str
    address: int
    function: int = 6
    scale: float = 1.0
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    options: Mapping[int, str] = field(default_factory=dict)
    unverified: bool = False
    note: str = ""


@dataclass(frozen=True)
class DriverSpec:
    """Concrete driver definition. This is what a JSON map deserialises to."""

    driver_id: str
    model: str
    manufacturer: str = ""
    serial: SerialSettings = field(default_factory=SerialSettings)
    blocks: Sequence[RegisterBlock] = ()
    registers: Sequence[RegisterDef] = ()
    controls: Sequence[ControlDef] = ()
    #: Registers tried, in order, when probing for a device during a scan.
    probe_registers: Sequence[int] = (0x0100,)
    #: Registers that live outside every block and need their own transaction.
    extra_registers: Sequence[int] = ()
    min_poll_interval: float = 10.0
    notes: str = ""

    # --- DeviceDriver protocol -------------------------------------------------
    @property
    def register_map(self) -> dict[str, RegisterDef]:
        return {r.key: r for r in self.registers}

    def block_for(self, address: int) -> RegisterBlock | None:
        for block in self.blocks:
            if block.covers(address):
                return block
        return None

    def read_plan(self) -> list[RegisterBlock]:
        """Blocks to read, plus one block per out-of-block register.

        A pair register's high word lives at ``address + 1``; if no block covers
        it, it gets its own transaction rather than decoding as missing.
        """
        plan = list(self.blocks)
        missing = list(self.extra_registers)
        for definition in self.registers:
            if not definition.pair:
                continue
            for address in (definition.address, definition.address + 1):
                if self.block_for(address) is None:
                    missing.append(address)
        for address in missing:
            if self.block_for(address) is None:
                plan.append(RegisterBlock(start=address, count=1))
        return plan

    def unverified_keys(self) -> list[str]:
        return [r.key for r in self.registers if r.unverified]


class DeviceDriver(Protocol):
    """The contract the poller, publisher, and CLI program against."""

    @property
    def driver_id(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def serial(self) -> SerialSettings: ...
    @property
    def blocks(self) -> Sequence[RegisterBlock]: ...
    @property
    def registers(self) -> Sequence[RegisterDef]: ...
    @property
    def register_map(self) -> Mapping[str, RegisterDef]: ...
    @property
    def probe_registers(self) -> Sequence[int]: ...
    def read_plan(self) -> list[RegisterBlock]: ...


# --- JSON map loading ---------------------------------------------------------


def _parity_from_json(value: Any) -> str:
    text = str(value).strip().upper()
    aliases = {"NONE": PARITY_NONE, "EVEN": "E", "ODD": "O", "N": PARITY_NONE, "E": "E", "O": "O"}
    try:
        return aliases[text]
    except KeyError as exc:
        raise ValueError(f"unsupported parity {value!r}") from exc


def spec_from_dict(data: Mapping[str, Any]) -> DriverSpec:
    """Build a :class:`DriverSpec` from a decoded JSON map."""
    serial_data = data.get("serial", {})
    serial = SerialSettings(
        baudrate=int(serial_data.get("baudrate", 9600)),
        bytesize=int(serial_data.get("bytesize", 8)),
        parity=_parity_from_json(serial_data.get("parity", PARITY_NONE)),
        stopbits=int(serial_data.get("stopbits", 1)),
        timeout=float(serial_data.get("timeout", 1.0)),
        slave=parse_address(serial_data.get("slave", 1)),
    )

    blocks = [
        RegisterBlock(
            start=parse_address(b["start"]),
            count=parse_address(b["count"]),
            function=int(b.get("function", 3)),
        )
        for b in data.get("blocks", ())
    ]

    registers: list[RegisterDef] = []
    for item in data.get("registers", ()):
        mask = item.get("mask")
        device_class = item.get("device_class")
        state_class = str(item.get("state_class", "measurement"))
        allowed = CUMULATIVE_STATE_CLASSES.get(str(device_class))
        if allowed is not None and state_class not in allowed:
            raise ValueError(
                f"{item.get('key')}: device_class {device_class!r} accepts state_class "
                f"{' or '.join(sorted(allowed))}, not {state_class!r}"
            )
        registers.append(
            RegisterDef(
                key=str(item["key"]),
                address=parse_address(item["address"]),
                scale=float(item.get("scale", 1.0)),
                unit=str(item.get("unit", "")),
                device_class=item.get("device_class"),
                state_class=str(item.get("state_class", "measurement")),
                signed=bool(item.get("signed", False)),
                mask=None if mask is None else parse_address(mask),
                shift=int(item.get("shift", 0)),
                pair=bool(item.get("pair", False)),
                unverified=bool(item.get("unverified", False)),
                note=str(item.get("note", "")),
            )
        )

    controls = [
        ControlDef(
            key=str(item["key"]),
            address=parse_address(item["address"]),
            function=int(item.get("function", 6)),
            scale=float(item.get("scale", 1.0)),
            unit=str(item.get("unit", "")),
            minimum=item.get("minimum"),
            maximum=item.get("maximum"),
            options={int(k): str(v) for k, v in (item.get("options") or {}).items()},
            unverified=bool(item.get("unverified", False)),
            note=str(item.get("note", "")),
        )
        for item in data.get("controls", ())
    ]

    return DriverSpec(
        driver_id=str(data["id"]),
        model=str(data.get("model", data["id"])),
        manufacturer=str(data.get("manufacturer", "")),
        serial=serial,
        blocks=blocks,
        registers=registers,
        controls=controls,
        probe_registers=[parse_address(a) for a in data.get("probe_registers", (0x0100,))],
        extra_registers=[parse_address(a) for a in data.get("extra_registers", ())],
        min_poll_interval=float(data.get("min_poll_interval", 10.0)),
        notes=str(data.get("notes", "")),
    )


def spec_to_dict(spec: DriverSpec) -> dict[str, Any]:
    """Serialise a spec back to the JSON map format (round-trips)."""
    return {
        "id": spec.driver_id,
        "manufacturer": spec.manufacturer,
        "model": spec.model,
        "serial": {
            "baudrate": spec.serial.baudrate,
            "bytesize": spec.serial.bytesize,
            "parity": spec.serial.parity,
            "stopbits": spec.serial.stopbits,
            "timeout": spec.serial.timeout,
            "slave": spec.serial.slave,
        },
        "blocks": [
            {"start": hex(b.start), "count": hex(b.count), "function": b.function}
            for b in spec.blocks
        ],
        "probe_registers": [hex(a) for a in spec.probe_registers],
        "extra_registers": [hex(a) for a in spec.extra_registers],
        "min_poll_interval": spec.min_poll_interval,
        "registers": [
            {
                "key": r.key,
                "address": hex(r.address),
                **({"scale": r.scale} if r.scale != 1.0 else {}),
                **({"unit": r.unit} if r.unit else {}),
                **({"device_class": r.device_class} if r.device_class else {}),
                **({"state_class": r.state_class} if r.state_class != "measurement" else {}),
                **({"signed": True} if r.signed else {}),
                **({"mask": hex(r.mask)} if r.mask is not None else {}),
                **({"shift": r.shift} if r.shift else {}),
                **({"pair": True} if r.pair else {}),
                **({"unverified": True} if r.unverified else {}),
                **({"note": r.note} if r.note else {}),
            }
            for r in spec.registers
        ],
        "controls": [
            {
                "key": c.key,
                "address": hex(c.address),
                "function": c.function,
                **({"scale": c.scale} if c.scale != 1.0 else {}),
                **({"unit": c.unit} if c.unit else {}),
                **({"minimum": c.minimum} if c.minimum is not None else {}),
                **({"maximum": c.maximum} if c.maximum is not None else {}),
                **({"options": {str(k): v for k, v in c.options.items()}} if c.options else {}),
                **({"unverified": True} if c.unverified else {}),
                **({"note": c.note} if c.note else {}),
            }
            for c in spec.controls
        ],
        "notes": spec.notes,
    }


class DriverRegistry:
    """Built-in drivers plus any JSON maps dropped in a registers directory."""

    def __init__(self) -> None:
        self._drivers: dict[str, DriverSpec] = {}

    def register(self, spec: DriverSpec) -> None:
        self._drivers[spec.driver_id] = spec

    def get(self, driver_id: str) -> DriverSpec:
        try:
            return self._drivers[driver_id]
        except KeyError:
            known = ", ".join(sorted(self._drivers)) or "(none)"
            raise KeyError(f"unknown driver {driver_id!r}; known drivers: {known}") from None

    def ids(self) -> list[str]:
        return sorted(self._drivers)

    def load_json(self, path: str | Path) -> DriverSpec:
        path = Path(path)
        spec = spec_from_dict(json.loads(path.read_text()))
        self.register(spec)
        return spec

    def load_dir(self, directory: str | Path) -> list[DriverSpec]:
        directory = Path(directory)
        return [self.load_json(p) for p in sorted(directory.glob("*.json"))]


def default_registry(extra_dirs: Iterable[str | Path] = ()) -> DriverRegistry:
    """Registry seeded with every map shipped in the package, plus user maps."""
    from .drivers import builtin_specs

    registry = DriverRegistry()
    for spec in builtin_specs():
        registry.register(spec)
    if PACKAGE_REGISTERS_DIR.is_dir():
        registry.load_dir(PACKAGE_REGISTERS_DIR)
    for directory in extra_dirs:
        registry.load_dir(directory)
    return registry
