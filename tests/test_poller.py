"""Poller policy: availability transitions, backoff, and partial data.

Uses a fake instrument so the failure paths (which are the ones that matter at
2 a.m.) are exercised without hardware or a broker.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from solarmodbus.client import RetryPolicy
from solarmodbus.config import AppConfig, DeviceConfig, MqttSettings, RelayDef
from solarmodbus.driver import default_registry
from solarmodbus.poller import DeviceRuntime, Poller
from solarmodbus.publisher import Command, Recorder
from solarmodbus.relays import NullBackend

from .conftest import FakeInstrument, rover_values


def _device_config(poll_interval: float = 10.0) -> DeviceConfig:
    spec = default_registry().get("renogy_rover")
    spec = replace(spec, min_poll_interval=0.0)
    return DeviceConfig(
        device_id="renogy12v",
        driver=spec,
        port="/dev/null",
        slave=255,
        poll_interval=poll_interval,
        name="Renogy Rover 12V",
        retry=RetryPolicy(attempts=1, max_consecutive_failures=3),
        publish_controls=False,
    )


class FakePublisher:
    """Records what the poller publishes; no broker needed."""

    def __init__(self) -> None:
        self.recorder = Recorder()
        self.availability: list[str] = []
        self.process_availability: list[str] = []
        self.lwt_installed = False
        self.states: dict[str, str] = {}
        self.rule_values: dict[str, float] = {}
        self.rule_status: dict[str, str] = {}
        self.subscribed: list[str] = []

    def publish_state(self, config: DeviceConfig, readings: Mapping[str, float | int]) -> None:
        for key, value in readings.items():
            self.states[key] = str(value)

    def set_availability(self, config: DeviceConfig, online: bool) -> None:
        self.availability.append("online" if online else "offline")

    def publish_switch_state(self, config: DeviceConfig, key: str, state: bool) -> None:
        self.recorder.publish(f"switch/{key}", "ON" if state else "OFF")

    def install_lwt(self) -> None:
        self.lwt_installed = True

    def set_process_availability(self, online: bool) -> None:
        self.process_availability.append("online" if online else "offline")

    def publish_discovery(self, config: DeviceConfig) -> None:
        pass

    def subscribe_commands(self, config: DeviceConfig, keys: list[str]) -> None:
        self.subscribed = keys

    def publish_rule_config(self, config: DeviceConfig) -> None:
        pass

    def publish_rule_values(self, config: DeviceConfig, values: Mapping[str, float]) -> None:
        self.rule_values = dict(values)

    def publish_rule_status(self, config: DeviceConfig, status: Mapping[str, object]) -> None:
        for rule_key, entry in status.items():
            reason = entry["reason"] if isinstance(entry, dict) else ""
            self.rule_status[f"rule.{rule_key}.status"] = str(reason)

    def disconnect(self) -> None:
        pass


def _poller(
    instrument: FakeInstrument, poll_interval: float = 10.0
) -> tuple[Poller, FakePublisher, DeviceRuntime]:
    config = _device_config(poll_interval)
    publisher = FakePublisher()
    app = AppConfig(mqtt=MqttSettings(), devices=(config,))
    poller = Poller(
        app,
        publisher=publisher,  # type: ignore[arg-type]
        backend=NullBackend(),
        sleep=lambda _s: None,
    )
    # Swap in the fake instrument; the real one would need a serial port.
    runtime = poller.runtimes["renogy12v"]
    runtime.client._instrument = instrument
    return poller, publisher, runtime


def test_first_successful_poll_marks_online_and_publishes_state() -> None:
    poller, publisher, runtime = _poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    result = poller.poll_once(runtime)
    assert result.ok
    assert publisher.availability == ["online"]
    assert publisher.states["battery_voltage"] == "12.6"


def test_repeated_failures_flip_availability_to_offline() -> None:
    poller, publisher, runtime = _poller(FakeInstrument({}, fail_times=99))
    poller.start()
    for _ in range(3):
        poller.poll_once(runtime)
    assert runtime.consecutive_failures == 3
    # Offline is published exactly once, not on every failed poll.
    assert publisher.availability == ["offline"]


def test_transient_failure_does_not_flip_availability() -> None:
    poller, publisher, runtime = _poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    runtime.client._instrument = FakeInstrument({}, fail_times=99)
    poller.poll_once(runtime)
    assert runtime.online is True
    assert publisher.availability == ["online"]


def test_backoff_grows_with_failures_and_is_capped() -> None:
    runtime = _poller(FakeInstrument(rover_values(slave=255)))[2]
    assert runtime.backoff_interval(10.0) == 10.0
    runtime.consecutive_failures = 1
    assert runtime.backoff_interval(10.0) == 20.0
    runtime.consecutive_failures = 2
    assert runtime.backoff_interval(10.0) == 40.0
    runtime.consecutive_failures = 20
    assert runtime.backoff_interval(10.0) == 300.0


def test_success_resets_backoff() -> None:
    poller, _publisher, runtime = _poller(FakeInstrument(rover_values(slave=255)))
    runtime.consecutive_failures = 4
    poller.poll_once(runtime)
    assert runtime.consecutive_failures == 0


def test_comms_loss_forces_relay_safe_state() -> None:
    config = replace(
        _device_config(),
        relays=(RelayDef(key="diverter", name="Diverter", safe_state=False, initial_state=True),),
    )
    app = AppConfig(mqtt=MqttSettings(), devices=(config,))
    backend = NullBackend()
    publisher = FakePublisher()
    poller = Poller(
        app,
        publisher=publisher,  # type: ignore[arg-type]
        backend=backend,
        sleep=lambda _s: None,
    )
    runtime = poller.runtimes["renogy12v"]
    runtime.client._instrument = FakeInstrument({}, fail_times=99)
    poller.start()
    for _ in range(3):
        poller.poll_once(runtime)
    assert backend.states["diverter"] is False


# --- voltage rules through the poll loop --------------------------------------


def _rule_device() -> DeviceConfig:
    """A Rover device with one relay and one inverter rule.

    The rule watches registers the Rover map actually provides, which is what
    makes the config-layer validation meaningful rather than decorative.
    """
    from solarmodbus.rules import rule_from_dict

    config = replace(
        _device_config(),
        relays=(RelayDef(key="inverter", name="Inverter", safe_state=False),),
        rules=(
            rule_from_dict(
                {
                    "key": "inverter",
                    "output": "inverter",
                    "debounce": 0,
                    "sources": [{"register": "battery_voltage", "engage": 12.6, "release": 12.0}],
                }
            ),
        ),
    )
    return config


def _rule_poller(
    instrument: FakeInstrument,
) -> tuple[Poller, FakePublisher, DeviceRuntime, NullBackend]:
    app = AppConfig(mqtt=MqttSettings(), devices=(_rule_device(),))
    publisher = FakePublisher()
    backend = NullBackend()
    poller = Poller(
        app,
        publisher=publisher,  # type: ignore[arg-type]
        backend=backend,
        sleep=lambda _s: None,
    )
    runtime = poller.runtimes["renogy12v"]
    runtime.client._instrument = instrument
    return poller, publisher, runtime, backend


def test_rules_drive_the_relay_from_the_poll_readings() -> None:
    """rover_values() reports 12.6 V, which is exactly the engage point."""
    poller, _publisher, runtime, backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True


def test_rules_turn_the_relay_off_when_the_battery_drops() -> None:
    values = rover_values(slave=255)
    poller, _publisher, runtime, backend = _rule_poller(FakeInstrument(values))
    poller.start()
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True

    # 11.9 V is below the release point: cut the inverter.
    values[(255, 0x0100, 3)][0x01] = 119
    poller.poll_once(runtime)
    assert backend.states["inverter"] is False

    # 12.3 V is between the points: must stay off so the battery recovers.
    values[(255, 0x0100, 3)][0x01] = 123
    poller.poll_once(runtime)
    assert backend.states["inverter"] is False

    values[(255, 0x0100, 3)][0x01] = 127
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True


def test_a_dead_instrument_forces_the_rule_output_to_safe_state() -> None:
    """Comms loss must override the rule, not leave the inverter running blind."""
    poller, _publisher, runtime, backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True

    runtime.client._instrument = FakeInstrument({}, fail_times=99)
    for _ in range(3):
        poller.poll_once(runtime)
    assert backend.states["inverter"] is False


def test_on_stale_hold_survives_the_comms_loss_failsafe() -> None:
    """A rule that says "hold" must not be overridden two lines later.

    Without the handoff, the generic failsafe would win every time and the
    operator would have no way to express "keep this one as it is".
    """
    from solarmodbus.rules import rule_from_dict

    config = replace(
        _rule_device(),
        rules=(
            rule_from_dict(
                {
                    "key": "pump",
                    "output": "inverter",
                    "debounce": 0,
                    "on_stale": "hold",
                    "sources": [{"register": "battery_voltage", "engage": 12.0}],
                }
            ),
        ),
    )
    app = AppConfig(mqtt=MqttSettings(), devices=(config,))
    backend = NullBackend()
    poller = Poller(
        app,
        publisher=FakePublisher(),  # type: ignore[arg-type]
        backend=backend,
        sleep=lambda _s: None,
    )
    runtime = poller.runtimes["renogy12v"]
    runtime.client._instrument = FakeInstrument(rover_values(slave=255))
    poller.start()
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True

    runtime.client._instrument = FakeInstrument({}, fail_times=99)
    for _ in range(3):
        poller.poll_once(runtime)
    assert backend.states["inverter"] is True, "on_stale: hold must survive comms loss"


def test_set_point_command_changes_the_threshold_without_a_restart() -> None:
    poller, publisher, runtime, backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True

    poller._on_command(
        Command(device_id="renogy12v", key="rule.inverter.battery_voltage.engage", payload="13.4")
    )
    rule = runtime.rules.rule("inverter") if runtime.rules else None
    source = rule.source("battery_voltage") if rule else None
    assert source is not None and source.engage == 13.4

    # Raising the engage point must not retroactively cut a source that is
    # already engaged - that would drop the inverter the instant someone typed
    # a new number. The new threshold takes effect on the next cycle.
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True

    values = rover_values(slave=255)
    values[(255, 0x0100, 3)][0x01] = 119  # below release: cuts out
    runtime.client._instrument = FakeInstrument(values)
    poller.poll_once(runtime)
    assert backend.states["inverter"] is False

    values[(255, 0x0100, 3)][0x01] = 130  # 13.0 V: above old engage, below new
    poller.poll_once(runtime)
    assert backend.states["inverter"] is False, "the raised engage point is in force"

    values[(255, 0x0100, 3)][0x01] = 135
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True
    assert publisher.rule_values["rule.inverter.battery_voltage.engage"] == 13.4


def test_a_rejected_set_point_leaves_the_rule_alone() -> None:
    poller, _publisher, runtime, backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    poller._on_command(
        Command(device_id="renogy12v", key="rule.inverter.battery_voltage.release", payload="13.9")
    )
    rule = runtime.rules.rule("inverter") if runtime.rules else None
    source = rule.source("battery_voltage") if rule else None
    assert source is not None
    assert (source.engage, source.release) == (12.6, 12.0)
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True


def test_manual_switch_command_is_refused_while_a_rule_is_enabled() -> None:
    """Otherwise an operator and the state machine argue every poll."""
    poller, _publisher, runtime, backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    poller._on_command(Command(device_id="renogy12v", key="inverter", payload="OFF"))
    assert backend.states["inverter"] is True, "the rule still owns the output"


def test_disabling_a_rule_by_switch_hands_the_output_to_the_operator() -> None:
    poller, _publisher, runtime, backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    assert backend.states["inverter"] is True

    poller._on_command(
        Command(device_id="renogy12v", key="rule.inverter.inverter.enabled", payload="OFF")
    )
    poller.poll_once(runtime)
    assert backend.states["inverter"] is False

    poller._on_command(Command(device_id="renogy12v", key="inverter", payload="ON"))
    assert backend.states["inverter"] is True, "with the rule off, the switch works"


def test_rule_status_is_published_each_poll() -> None:
    poller, publisher, runtime, _backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    poller.poll_once(runtime)
    assert "battery_voltage" in publisher.rule_status["rule.inverter.status"]


def test_rule_set_points_are_subscribed_as_command_topics() -> None:
    """If the topics are not subscribed, the number entities exist in HA and
    silently do nothing - the worst possible failure for a tuning control."""
    poller, publisher, _runtime, _backend = _rule_poller(FakeInstrument(rover_values(slave=255)))
    poller.start()
    assert "rule.inverter.battery_voltage.engage" in publisher.subscribed
    assert "rule.inverter.battery_voltage.release" in publisher.subscribed
    assert "rule.inverter.inverter.enabled" in publisher.subscribed
    assert "inverter" in publisher.subscribed, "the relay switch is still subscribed"
