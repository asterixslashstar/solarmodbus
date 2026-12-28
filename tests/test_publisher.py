"""Publisher behaviour with a fake paho client.

The broker is not reachable from this environment, so the parts that matter are
asserted against a recording client: the last-will registration (paho keeps one
will per connection, so per-device registration is a bug), retained state, and
command routing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from solarmodbus.config import DeviceConfig, MqttSettings, load_config
from solarmodbus.discovery import OFFLINE, ONLINE
from solarmodbus.publisher import Command, MqttPublisher


@dataclass
class Will:
    topic: str
    payload: str
    qos: int
    retain: bool


@dataclass
class FakePahoClient:
    # Not frozen: MqttPublisher assigns on_connect/on_disconnect/on_message.
    """Stands in for paho.mqtt.client.Client, recording what was requested."""

    wills: list[Will] = field(default_factory=list)
    published: list[tuple[str, str, bool, int]] = field(default_factory=list)
    subscriptions: list[str] = field(default_factory=list)
    rc: int = 0

    def will_set(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
        # paho semantics: a second will_set replaces the first. Only the last
        # survives to the broker, which is why the will must be process-level.
        self.wills = [Will(topic, payload, qos, retain)]

    def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> _Info:
        self.published.append((topic, payload, retain, qos))
        return _Info(self.rc)

    def subscribe(self, topic: str, qos: int = 0) -> None:
        self.subscriptions.append(topic)

    def loop_start(self) -> None:
        pass

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def connect(self, *args: object, **kwargs: object) -> None:
        pass


class _Info:
    def __init__(self, rc: int) -> None:
        self.rc = rc


@pytest.fixture()
def device() -> DeviceConfig:
    from pathlib import Path

    app = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    return app.devices[0]


def _publisher(client: FakePahoClient) -> MqttPublisher:
    return MqttPublisher(MqttSettings(), client=client)  # type: ignore[arg-type]


def test_lwt_is_registered_once_on_the_process_topic(device: DeviceConfig) -> None:
    client = FakePahoClient()
    publisher = _publisher(client)
    publisher.install_lwt()
    assert len(client.wills) == 1
    will = client.wills[0]
    assert will.topic == "solar/_process/availability"
    assert will.payload == OFFLINE
    assert will.retain is True


def test_state_is_published_retained(device: DeviceConfig) -> None:
    client = FakePahoClient()
    publisher = _publisher(client)
    publisher.publish_state(device, {"solar_power": 100})
    topic, payload, retained, qos = client.published[0]
    assert topic == "solar/renogy12v/state/solar_power"
    assert payload == "100"
    assert retained is True
    assert qos == 1


def test_availability_uses_the_documented_payloads(device: DeviceConfig) -> None:
    client = FakePahoClient()
    publisher = _publisher(client)
    publisher.set_availability(device, True)
    publisher.set_availability(device, False)
    topics = [(t, p) for t, p, _, _ in client.published]
    assert topics == [
        ("solar/renogy12v/availability", ONLINE),
        ("solar/renogy12v/availability", OFFLINE),
    ]


def test_process_availability_is_separate_from_device_availability() -> None:
    client = FakePahoClient()
    publisher = _publisher(client)
    publisher.set_process_availability(True)
    assert client.published[0][0] == "solar/_process/availability"


def test_command_subscription_and_routing(device: DeviceConfig) -> None:
    received: list[Command] = []
    client = FakePahoClient()
    publisher = MqttPublisher(MqttSettings(), client=client, on_command=received.append)  # type: ignore[arg-type]
    publisher.subscribe_commands(device, ["relay_1"])
    assert publisher._command_topics == {"solar/renogy12v/set/relay_1"}

    class _Msg:
        topic = "solar/renogy12v/set/relay_1"
        payload = b"ON"

    publisher._on_message(client, None, _Msg())  # type: ignore[arg-type]
    assert received == [Command(device_id="renogy12v", key="relay_1", payload="ON")]


def test_command_handler_failure_does_not_raise(device: DeviceConfig) -> None:
    def boom(_command: Command) -> None:
        raise RuntimeError("handler blew up")

    client = FakePahoClient()
    publisher = MqttPublisher(MqttSettings(), client=client, on_command=boom)  # type: ignore[arg-type]

    class _Msg:
        topic = "solar/renogy12v/set/relay_1"
        payload = b"ON"

    publisher._on_message(client, None, _Msg())  # type: ignore[arg-type]
