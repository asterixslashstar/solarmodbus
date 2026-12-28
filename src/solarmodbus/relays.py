"""Relay outputs and the comms-loss failsafe.

Decision logic belongs in Home Assistant automations, not here. This module
owns only two things: applying commands that arrive from HA, and forcing the
configured safe state when the device (or the broker) goes away.

Phase 1 supports GPIO via sysfs and USB relay boards that expose a shell
command; the ESP8266 bridge later implements the same MQTT contract, so HA
automations never change.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .config import DeviceConfig, MqttSettings, RelayDef

log = logging.getLogger(__name__)


class RelayBackend(Protocol):
    def set(self, key: str, state: bool) -> bool:
        """Apply the state and report the level actually achieved."""

    def read(self, key: str) -> bool | None:
        """Current level, or None when the board cannot report it."""


@dataclass
class NullBackend:
    """For dry runs and tests: remembers the requested state only."""

    states: dict[str, bool] = field(default_factory=dict)

    def set(self, key: str, state: bool) -> bool:
        self.states[key] = state
        return state

    def read(self, key: str) -> bool | None:
        return self.states.get(key)


@dataclass
class SysfsGpioBackend:
    """Drive GPIOs through /sys/class/gpio (no extra dependencies).

    ``pins`` maps relay key -> GPIO number. Export/direction is handled here so
    a missing export produces a reported failure rather than a silent no-op.
    """

    pins: dict[str, int]
    base: Path = Path("/sys/class/gpio")

    def _value_path(self, key: str) -> Path:
        return self.base / f"gpio{self.pins[key]}" / "value"

    def _export(self, key: str) -> None:
        pin = self.pins[key]
        export = self.base / "export"
        if not (self.base / f"gpio{pin}").exists():
            try:
                export.write_text(str(pin))
                (self.base / f"gpio{pin}" / "direction").write_text("out")
            except OSError as exc:
                raise RuntimeError(f"cannot export GPIO{pin} for relay {key}: {exc}") from exc

    def set(self, key: str, state: bool) -> bool:
        try:
            self._export(key)
            self._value_path(key).write_text("1" if state else "0")
        except (OSError, RuntimeError) as exc:
            log.error("relay %s write failed: %s", key, exc)
            return self.read(key) or False
        return state

    def read(self, key: str) -> bool | None:
        try:
            return self._value_path(key).read_text().strip() == "1"
        except OSError:
            return None


@dataclass
class CommandBackend:
    """Shell out to whatever the relay board's vendor CLI is.

    ``template`` is formatted with ``{key}`` and ``{state}`` (``on``/``off``).
    Useful for USB relay boards whose only interface is a helper binary.
    """

    template: str
    states: dict[str, bool] = field(default_factory=dict)

    def set(self, key: str, state: bool) -> bool:
        command = self.template.format(key=key, state="on" if state else "off")
        if not shutil.which(command.split()[0]):
            log.error("relay command %r not found", command.split()[0])
            return self.states.get(key, False)
        try:
            completed = subprocess.run(
                command, shell=True, check=False, capture_output=True, timeout=5
            )
        except subprocess.TimeoutExpired:
            log.error("relay command timed out: %s", command)
            return self.states.get(key, False)
        if completed.returncode != 0:
            log.error(
                "relay command failed rc=%s: %s",
                completed.returncode,
                completed.stderr.decode(errors="replace").strip(),
            )
            return self.states.get(key, False)
        self.states[key] = state
        return state

    def read(self, key: str) -> bool | None:
        return self.states.get(key)


@dataclass
class RelayController:
    """Applies HA switch commands and enforces the failsafe."""

    config: DeviceConfig
    mqtt: MqttSettings
    backend: RelayBackend
    publisher: object | None = None
    states: dict[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for relay in self.config.relays:
            self.states.setdefault(relay.key, relay.initial_state)

    def _relay(self, key: str) -> RelayDef | None:
        for relay in self.config.relays:
            if relay.key == key:
                return relay
        return None

    def _echo(self, key: str, state: bool) -> None:
        """Publish the *actual* level so HA's switch cannot drift from reality."""
        if self.publisher is None or not hasattr(self.publisher, "publish_switch_state"):
            return
        self.publisher.publish_switch_state(self.config, key, state)

    def initialize(self) -> None:
        """Put every relay in its configured initial state at startup.

        Without this, a relay board can come up in whatever state the last run
        left it, which is exactly the kind of surprise a diverter load should
        not get.
        """
        for relay in self.config.relays:
            applied = self.backend.set(relay.key, relay.initial_state)
            self.states[relay.key] = applied
            self._echo(relay.key, applied)

    def set(self, key: str, state: bool) -> bool:
        """Apply and return the level actually achieved (not a success flag)."""
        relay = self._relay(key)
        if relay is None:
            log.warning("ignoring command for unknown relay %r on %s", key, self.config.device_id)
            return self.states.get(key, False)
        applied = self.backend.set(key, state)
        self.states[key] = applied
        log.info("relay %s on %s -> %s", key, self.config.device_id, "ON" if applied else "OFF")
        self._echo(key, applied)
        return applied

    def handle_command(self, key: str, payload: str) -> bool | None:
        """Return the resulting level, or None when this is not a relay command."""
        if self._relay(key) is None:
            return None
        text = payload.strip().upper()
        if text in {"ON", "1", "TRUE"}:
            return self.set(key, True)
        if text in {"OFF", "0", "FALSE"}:
            return self.set(key, False)
        if text == "TOGGLE":
            return self.set(key, not self.states.get(key, False))
        log.warning("unrecognised relay payload %r for %s", payload, key)
        return None

    def apply_failsafe(self, comms_healthy: bool, hold_keys: Iterable[str] = ()) -> None:
        """Force safe state when the device stops answering.

        ``hold_on_comms_loss`` relays (a pump, say) keep their last level; the
        rest go to ``safe_state``. This is the only decision logic that lives in
        the poller, and it exists because HA cannot act if this process dies.

        ``hold_keys`` adds relays whose *rule* declared ``on_stale: hold``.
        Without that, a rule written to ride through a blind spell would be
        overridden by the generic failsafe two lines later, and the operator
        would have no way to express "keep this one as it is".
        """
        if comms_healthy:
            return
        extra = set(hold_keys)
        for relay in self.config.relays:
            if relay.hold_on_comms_loss or relay.key in extra:
                log.info(
                    "relay %s holding %s through comms loss", relay.key, self.states.get(relay.key)
                )
                continue
            if self.states.get(relay.key) != relay.safe_state:
                log.warning(
                    "comms loss: forcing relay %s on %s to safe state %s",
                    relay.key,
                    self.config.device_id,
                    "ON" if relay.safe_state else "OFF",
                )
                self.set(relay.key, relay.safe_state)

    def publish_all_states(self) -> None:
        for key, state in self.states.items():
            self._echo(key, state)
