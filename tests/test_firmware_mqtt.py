"""The firmware must publish the same MQTT contract as the Python publisher.

The whole point of the shared contract is that swapping the host poller for an
ESP8266 changes no entity id, dashboard card or automation in Home Assistant.
These tests compare the topic shapes and the discovery payload keys between the
two implementations, so a change on one side has to be made on the other.
"""

from __future__ import annotations

from pathlib import Path

from solarmodbus.client import RetryPolicy
from solarmodbus.config import DeviceConfig, MqttSettings, RelayDef
from solarmodbus.discovery import (
    connection_payload,
    rule_entries,
    sensor_payload,
    switch_payload,
)
from solarmodbus.drivers import renogy_rover
from solarmodbus.rules import RuleSource, VoltageRule

REPO = Path(__file__).resolve().parents[1]

#: Emitted by the firmware's shared addAvailability/addDeviceBlock helpers, so
#: they are asserted once in test_availability_pairs_match rather than per entity.
SHARED_HELPER_KEYS = {"availability", "availability_mode", "device"}
FIRMWARE_DISCOVERY = REPO / "firmware" / "src" / "discovery.cpp"


def settings() -> MqttSettings:
    return MqttSettings(topic_root="solar", discovery_prefix="homeassistant", command_token="tok")


def device() -> DeviceConfig:
    return DeviceConfig(
        device_id="solar1",
        name="Solar",
        driver=renogy_rover(),
        port="/dev/null",
        slave=1,
        poll_interval=10.0,
        retry=RetryPolicy(),
        publish_controls=False,
        relays=(RelayDef(key="inverter", name="Inverter"),),
        rules=(
            VoltageRule(
                key="inverter",
                output="inverter",
                sources=(RuleSource(register="battery_voltage", engage=12.6, release=12.0),),
            ),
        ),
    )


def firmware_source() -> str:
    return FIRMWARE_DISCOVERY.read_text()


def test_topic_shapes_match() -> None:
    """Same topic strings, built from the same config fields."""
    mqtt = settings()
    config = device()
    source = firmware_source()

    expected = [
        # (python topic, the snprintf format that must appear in the firmware)
        (mqtt.availability_topic(config.device_id), '"%s/%s/availability"'),
        (mqtt.process_availability_topic(), '"%s/_process/availability"'),
        (mqtt.state_topic(config.device_id, "battery_voltage"), '"%s/%s/state/%s"'),
        (mqtt.command_topic(config.device_id, "inverter"), '"%s/%s/set/%s/%s"'),
        (
            mqtt.config_topic(config.device_id, "sensor", "battery_voltage"),
            '"%s/%s/%s/%s/config"',
        ),
    ]
    for topic, fmt in expected:
        assert fmt in source, f"firmware has no topic builder with format {fmt}"
        assert topic.count("/") >= 2

    # The token is a path segment on both sides, which is what lets HA embed it
    # in a discovery payload it cannot prefix a payload with.
    assert mqtt.command_topic("solar1", "inverter") == "solar/solar1/set/tok/inverter"


def test_availability_pairs_match() -> None:
    mqtt = settings()
    payload = connection_payload(device(), mqtt)
    assert payload["payload_on"] == "online"
    assert payload["payload_off"] == "offline"
    source = firmware_source()
    assert 'Discovery::ONLINE = "online"' in source
    assert 'Discovery::OFFLINE = "offline"' in source
    # Both availability topics and availability_mode: "all" on both sides.
    assert '"availability_mode"' in source
    assert '"payload_available"' in source and '"payload_not_available"' in source


def test_firmware_brings_both_availability_topics_online() -> None:
    """A retained LWT is not a claim of life.

    The device topic is written by ``publishAvailability`` and the process topic
    is the last will, so the firmware has to publish ``online`` there after each
    connect or the retained ``offline`` from the previous drop keeps every entity
    unavailable forever. Both are transitions only, like the host's
    ``DeviceRuntime.published_availability``.
    """
    main = (REPO / "firmware" / "src" / "main.cpp").read_text()
    connect = main[main.index("static bool ensureMqtt()") :]
    connect = connect[: connect.index("\n}\n")]
    # The will is registered on the process topic and `online` follows the connect.
    assert "Discovery::OFFLINE)) {" in connect, "no last will on the process topic"
    assert connect.index("mqtt.connect(") < connect.index(
        "publishText(willTopic, Discovery::ONLINE, true)"
    ), "process availability is not published after connecting"
    # Device availability is written on transitions only, not every poll.
    assert "publishedDeviceAvailability == desired" in main


def test_sensor_payload_keys_match() -> None:
    mqtt = settings()
    config = device()
    definition = config.driver.register_map["battery_voltage"]
    payload = sensor_payload(config, mqtt, definition)
    source = firmware_source()
    sensors = _firmware_section(source, "sensors ")
    for key in payload:
        if key in SHARED_HELPER_KEYS:
            continue
        assert f'"{key}"' in sensors, f"firmware sensor payload is missing {key!r}"


def test_switch_payload_keys_match() -> None:
    mqtt = settings()
    config = device()
    payload = switch_payload(config, mqtt, "inverter", "Inverter")
    source = _firmware_section(firmware_source(), "relay switches")
    for key in payload:
        if key in SHARED_HELPER_KEYS:
            continue
        assert f'"{key}"' in source, f"firmware switch payload is missing {key!r}"
    # Non-optimistic on both sides: an optimistic entity lies about the coil.
    assert payload["optimistic"] is False
    assert '"optimistic"' in source


def test_rule_set_point_payloads_match() -> None:
    mqtt = settings()
    config = device()
    entries = dict(rule_entries(config, mqtt))
    source = _firmware_section(firmware_source(), "rule set points")

    number_keys: set[str] = set()
    switch_keys: set[str] = set()
    for topic, payload in entries.items():
        component = topic.split("/")[1]
        if component == "number":
            number_keys |= set(payload)
        elif component == "switch":
            switch_keys |= set(payload)
    for key in (number_keys | switch_keys) - SHARED_HELPER_KEYS:
        assert f'"{key}"' in source, f"firmware rule payload is missing {key!r}"

    # The explicit bounds are the difference between an editable 48 V threshold
    # and an uneditable 0-100 box.
    assert {"min", "max", "step"} <= number_keys


def test_rule_mqtt_paths_are_the_same_dotted_keys() -> None:
    """rule.<rule>.<register>.<field> on both sides, one topic segment each.

    The dotted key survives in the state and command topics. In the *discovery*
    topic it is flattened to dashes, because HA's discovery matcher rejects dots
    in the object id (see test_discovery_topics_are_legal_ha_topics).
    """
    mqtt = settings()
    config = device()
    paths = {topic.split("/")[3] for topic, _ in rule_entries(config, mqtt)}
    assert "rule-inverter-battery_voltage-engage" in paths
    assert "rule-inverter-battery_voltage-release" in paths
    assert "rule-inverter-inverter-enabled" in paths
    assert "rule-inverter-status" in paths
    # The dotted key is what the payload names, and it is unchanged.
    entries = dict(rule_entries(config, mqtt))
    state = entries[
        mqtt.config_topic(config.device_id, "number", "rule.inverter.battery_voltage.engage")
    ]
    assert state["state_topic"] == "solar/solar1/state/rule.inverter.battery_voltage.engage"
    assert state["command_topic"] == "solar/solar1/set/tok/rule.inverter.battery_voltage.engage"
    assert state["unique_id"] == "solar1-rule.inverter.battery_voltage.engage"

    source = firmware_source()
    assert '"rule.%s.%s.%s"' in source
    assert '"rule.%s.%s.enabled"' in source
    # The status path is built by the rule engine on both sides, not by the
    # discovery publisher.
    assert '"rule.%s.status"' in (REPO / "firmware" / "src" / "rules.cpp").read_text()
    # A dotted key must survive as one MQTT topic segment: no slashes.
    for path in paths:
        assert "/" not in path


def _firmware_section(source: str, marker: str) -> str:
    """One entity block of the firmware publisher, delimited by its comment."""
    start = source.index(f"// --- {marker}")
    rest = source[start + len(f"// --- {marker}") :]
    nxt = rest.find("\n    // --- ")
    return rest if nxt == -1 else rest[:nxt]
