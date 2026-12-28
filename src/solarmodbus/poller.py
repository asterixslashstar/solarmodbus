"""The long-lived poll loop: read, publish, and stay off the bus when things fail.

Safety-critical behaviour, all of it deliberate:

* the poll interval is floored by the driver map (10 s for the Rover) because
  Rover 40A units are reported to freeze under 3 s polling;
* a device that stops answering is published ``offline`` and polled at a
  backed-off interval instead of being hammered;
* availability is a real LWT on a process-level topic, so a crashed
  poller marks every device offline at once, while a single dead
  instrument only takes its own devices offline.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .client import DeviceClient, SweepResult
from .config import AppConfig, DeviceConfig, MqttSettings
from .discovery import build_discovery
from .publisher import Command, MqttPublisher
from .relays import NullBackend, RelayBackend, RelayController
from .rules import (
    STALE_HOLD,
    RuleEngine,
    VoltageRule,
    parse_rule_path,
    rule_config_paths,
    rule_config_values,
)

log = logging.getLogger(__name__)


@dataclass
class DeviceRuntime:
    config: DeviceConfig
    client: DeviceClient
    relays: RelayController
    rules: RuleEngine | None = None
    consecutive_failures: int = 0
    online: bool = False
    #: What was last published on the availability topic, so transitions are
    #: published exactly once. None means nothing published yet.
    published_availability: str | None = None
    last_sweep: SweepResult | None = None
    started_at: float = field(default_factory=time.monotonic)
    polls: int = 0
    errors: int = 0

    def backoff_interval(self, base_interval: float) -> float:
        """After repeated failures, poll less often, capped at 5 minutes."""
        if self.consecutive_failures == 0:
            return base_interval
        return min(base_interval * (2 ** min(self.consecutive_failures, 6)), 300.0)


class Poller:
    def __init__(
        self,
        app: AppConfig,
        *,
        publisher: MqttPublisher | None = None,
        backend: RelayBackend | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.app = app
        self.clock = clock
        self.sleep = sleep
        self._stop = threading.Event()
        self._publisher = publisher
        self._backend = backend or NullBackend()
        self.runtimes: dict[str, DeviceRuntime] = {}
        for device in app.devices:
            client = DeviceClient(
                device.driver, device.port, slave=device.slave, retry=device.retry
            )
            relays = RelayController(device, app.mqtt, self._backend, publisher)
            rules = RuleEngine(device.rules, relays.set, clock=clock) if device.rules else None
            self.runtimes[device.device_id] = DeviceRuntime(
                config=device, client=client, relays=relays, rules=rules
            )

    # --- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._publisher is None:
            self._publisher = MqttPublisher(self.app.mqtt, on_command=self._on_command)
            self._publisher.connect()
        else:
            self._publisher.on_command = self._on_command

        self._publisher.install_lwt()
        self._publisher.set_process_availability(True)
        for runtime in self.runtimes.values():
            self._publisher.publish_discovery(runtime.config)
            control_keys = (
                [c.key for c in runtime.config.driver.controls]
                if runtime.config.publish_controls
                else []
            )
            relay_keys = [r.key for r in runtime.config.relays]
            # Rule set points are writable too, and they are the only way to
            # tune a threshold without restarting the poller.
            rule_keys = list(rule_config_paths(runtime.config.rules)) if runtime.rules else []
            self._publisher.subscribe_commands(
                runtime.config, relay_keys + control_keys + rule_keys
            )
            runtime.relays.initialize()
            if runtime.rules is not None:
                self._publish_rule_config(runtime)

    def stop(self) -> None:
        self._stop.set()

    def shutdown(self) -> None:
        """Mark every device offline and close the broker connection.

        Publishing ``offline`` on the way out matters: without it, a clean exit
        leaves retained ``online`` in the broker and HA keeps showing the last
        values as if they were live.
        """
        if self._publisher is None:
            return
        for runtime in self.runtimes.values():
            self._set_online(runtime, False)
        self._publisher.set_process_availability(False)
        self._publisher.disconnect()

    def _on_command(self, command: Command) -> None:
        runtime = self.runtimes.get(command.device_id)
        if runtime is None:
            log.warning("command for unknown device %r", command.device_id)
            return
        if self._handle_rule_command(runtime, command):
            return
        owner = self._rule_owner(runtime, command.key)
        if owner is not None:
            log.warning(
                "manual command for relay %r on %s refused: it is driven by rule %r. "
                "Turn that rule off (its `enabled` switch) if you want the switch by hand.",
                command.key,
                command.device_id,
                owner.key,
            )
            return
        if runtime.relays.handle_command(command.key, command.payload) is not None:
            return
        control = next((c for c in runtime.config.driver.controls if c.key == command.key), None)
        if control is None:
            return
        if not runtime.config.publish_controls:
            log.warning("write to %s refused: publish_controls is false", command.key)
            return
        try:
            raw = round(float(command.payload) * control.scale)
        except ValueError:
            log.warning("bad value %r for %s", command.payload, command.key)
            return
        log.warning("writing control %s = %s on %s", command.key, raw, command.device_id)
        try:
            runtime.client.write(control.address, raw, control.function)
        except Exception as exc:
            log.error("control write failed: %s", exc)

    def _rule_owner(self, runtime: DeviceRuntime, key: str) -> VoltageRule | None:
        """The enabled rule driving this relay, if any.

        A manual switch command that fights an enabled rule is a 50 Hz argument
        between an operator and a state machine, and the state machine always
        wins on the next poll. Refusing with a message that names the rule is
        more useful than silently losing the fight: disabling the rule (a
        settable flag) is the explicit override.
        """
        if runtime.rules is None:
            return None
        return next((r for r in runtime.rules.rules if r.output == key and r.enabled), None)

    def _handle_rule_command(self, runtime: DeviceRuntime, command: Command) -> bool:
        """Apply a rule set-point change. Returns True when this was one.

        Set points are writable at runtime because that is how thresholds get
        tuned in practice: watch a dashboard, nudge a number, wait. The engine
        re-validates the pair, so a typo that would cause chatter is rejected
        and reported rather than applied.
        """
        if runtime.rules is None:
            return False
        parsed = parse_rule_path(command.key)
        if parsed is None:
            return False
        rule_key, register, field = parsed
        try:
            if field == "enabled":
                runtime.rules.set_enabled(
                    rule_key, command.payload.strip().upper() in {"ON", "1", "TRUE"}
                )
            else:
                value = float(command.payload)
                runtime.rules.set_point(
                    rule_key,
                    register,
                    engage=value if field == "engage" else None,
                    release=value if field == "release" else None,
                )
        except KeyError as exc:
            log.warning("rule command rejected: %s", exc)
        except ValueError as exc:
            log.error("rule command rejected (%s): %s", command.key, exc)
        else:
            self._publish_rule_config(runtime)
        return True

    def _publish_rule_config(self, runtime: DeviceRuntime) -> None:
        """Re-publish the rule number entities so HA shows the new values."""
        if self._publisher is None or runtime.rules is None:
            return
        self._publisher.publish_rule_config(runtime.config)
        self._publisher.publish_rule_values(runtime.config, rule_config_values(runtime.rules))

    # --- one cycle -----------------------------------------------------------
    def publish_final_availability(self, runtime: DeviceRuntime) -> None:
        """Publish the current availability, e.g. before a one-shot exit."""
        self._set_online(runtime, runtime.online)

    def poll_once(self, runtime: DeviceRuntime) -> SweepResult:
        result = runtime.client.sweep()
        runtime.polls += 1
        runtime.last_sweep = result

        if result.ok:
            runtime.consecutive_failures = 0
            if not runtime.online:
                log.info("%s is online", runtime.config.device_id)
                self._set_online(runtime, True)
            if self._publisher is not None:
                self._publisher.publish_state(runtime.config, result.readings)
        else:
            runtime.errors += 1
            runtime.consecutive_failures += 1
            log.warning(
                "%s poll failed (%d consecutive): %s",
                runtime.config.device_id,
                runtime.consecutive_failures,
                "; ".join(b.error or "" for b in result.blocks if not b.ok),
            )
            if runtime.consecutive_failures >= runtime.config.retry.max_consecutive_failures:
                if runtime.online or runtime.published_availability is None:
                    log.error(
                        "%s marked offline after %d failures",
                        runtime.config.device_id,
                        runtime.consecutive_failures,
                    )
                    self._set_online(runtime, False)
            else:
                # Partial data is still worth publishing; only full loss flips
                # availability.
                if self._publisher is not None and result.readings:
                    self._publisher.publish_state(runtime.config, result.readings)

        # Rules first, failsafe last: the failsafe is the safety layer, so it
        # gets the final word. A rule that wants to ride through a blind spell
        # says so with ``on_stale: hold``, which the failsafe then respects.
        if runtime.rules is not None:
            self._evaluate_rules(runtime, result)
        runtime.relays.apply_failsafe(
            comms_healthy=runtime.online,
            hold_keys=(
                {r.output for r in runtime.rules.rules if r.on_stale == STALE_HOLD}
                if runtime.rules
                else ()
            ),
        )
        return result

    def _evaluate_rules(self, runtime: DeviceRuntime, result: SweepResult) -> None:
        """Run the voltage rules against this poll and publish what changed.

        Only registers that actually arrived in *this* sweep count as fresh, so
        a partially-failed sweep cannot drive an inverter relay on a voltage
        read an hour ago. The engine's own ``on_stale`` handles the rest.
        """
        assert runtime.rules is not None
        runtime.rules.evaluate(
            result.readings,
            fresh=set(result.readings),
            online=runtime.online,
        )
        runtime.rules.settle()
        if self._publisher is not None:
            self._publisher.publish_rule_status(runtime.config, runtime.rules.status())

    def _set_online(self, runtime: DeviceRuntime, online: bool) -> None:
        """Publish an availability transition, but never the same one twice."""
        desired = "online" if online else "offline"
        runtime.online = online
        if runtime.published_availability == desired:
            return
        runtime.published_availability = desired
        if self._publisher is not None:
            self._publisher.set_availability(runtime.config, online)

    # --- main loop -----------------------------------------------------------
    def run_forever(self) -> None:
        self.start()
        # Nothing has been read yet, so start honest: offline until the first
        # successful poll flips it. Announcing online before any data would
        # show stale-or-nothing values as fresh.
        for runtime in self.runtimes.values():
            self._set_online(runtime, False)

        next_poll = {runtime.config.device_id: self.clock() for runtime in self.runtimes.values()}
        while not self._stop.is_set():
            now = self.clock()
            for runtime in self.runtimes.values():
                device_id = runtime.config.device_id
                if now < next_poll[device_id]:
                    continue
                self.poll_once(runtime)
                interval = runtime.backoff_interval(runtime.config.poll_interval)
                next_poll[device_id] = self.clock() + interval
            self.sleep(0.2)

        self.shutdown()

    def install_signal_handlers(self) -> None:
        def handler(signum: int, _frame: object) -> None:
            log.info("received signal %s, shutting down", signum)
            self.stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, handler)


def install_discovery_only(app: AppConfig, mqtt: MqttSettings) -> int:
    """Publish (or with a blank payload, remove) discovery configs and exit."""
    publisher = MqttPublisher(mqtt)
    publisher.connect()
    try:
        for device in app.devices:
            publisher.publish_discovery(device)
            log.info(
                "published %d configs for %s", len(build_discovery(device, mqtt)), device.device_id
            )
    finally:
        publisher.disconnect()
    return 0
