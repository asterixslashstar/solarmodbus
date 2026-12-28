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
from solarmodbus.publisher import Recorder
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
        pass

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
