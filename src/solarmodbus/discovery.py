"""Home Assistant MQTT discovery payloads.

One device block per monitored device, so HA groups every entity under a single
card. Field names follow the long-standing discovery convention; they were not
re-checked against live HA docs, so the payloads are asserted by tests rather
than trusted.
"""

from __future__ import annotations

from typing import Any

from .config import DeviceConfig, MqttSettings
from .driver import ControlDef, RegisterDef

ONLINE = "online"
OFFLINE = "offline"

#: Registers whose value is an enum-ish code: publish as a plain sensor unless
#: the map supplies options, in which case HA gets a text sensor.
MAX_REGISTER_BATCH = 60


def device_block(config: DeviceConfig) -> dict[str, Any]:
    driver = config.driver
    return {
        "identifiers": [config.device_id],
        "name": config.name,
        "manufacturer": driver.manufacturer or "Unknown",
        "model": driver.model,
    }


def _availability_entries(config: DeviceConfig, mqtt: MqttSettings) -> list[dict[str, Any]]:
    """Device availability plus the process-level will.

    ``availability_mode: "all"`` means either one going offline marks the
    entity unavailable: the device topic covers a dead/unreachable instrument,
    the process topic covers this poller crashing.
    """
    return [
        {
            "topic": topic,
            "payload_available": ONLINE,
            "payload_not_available": OFFLINE,
        }
        for topic in (mqtt.availability_topic(config.device_id), mqtt.process_availability_topic())
    ]


def sensor_payload(
    config: DeviceConfig,
    mqtt: MqttSettings,
    definition: RegisterDef,
) -> dict[str, Any]:
    """Discovery payload for one numeric sensor."""
    unique = f"{config.device_id}-{definition.key}"
    payload: dict[str, Any] = {
        "name": definition.key.replace("_", " ").title(),
        "unique_id": unique,
        "state_topic": mqtt.state_topic(config.device_id, definition.key),
        "availability": _availability_entries(config, mqtt),
        "availability_mode": "all",
        "device": device_block(config),
    }
    if definition.unit:
        payload["unit_of_measurement"] = definition.unit
    if definition.device_class:
        payload["device_class"] = definition.device_class
        # Not always "measurement": HA rejects measurement for cumulative
        # classes like energy, so the map declares the right one.
        payload["state_class"] = definition.state_class
    if definition.unverified:
        # Flag unconfirmed registers visually instead of hiding them: a wrong
        # scale factor is more dangerous when invisible than when marked.
        payload["icon"] = "mdi:help-circle"
    return payload


def connection_payload(config: DeviceConfig, mqtt: MqttSettings) -> dict[str, Any]:
    """Binary sensor that makes staleness visible on the dashboard."""
    return {
        "name": "Connection",
        "unique_id": f"{config.device_id}-connection",
        "state_topic": mqtt.availability_topic(config.device_id),
        "payload_on": ONLINE,
        "payload_off": OFFLINE,
        "device_class": "problem",
        "entity_category": "diagnostic",
        "device": device_block(config),
    }


def switch_payload(
    config: DeviceConfig, mqtt: MqttSettings, relay_key: str, name: str
) -> dict[str, Any]:
    return {
        "name": name,
        "unique_id": f"{config.device_id}-{relay_key}",
        "state_topic": mqtt.state_topic(config.device_id, relay_key),
        "command_topic": mqtt.command_topic(config.device_id, relay_key),
        "payload_on": "ON",
        "payload_off": "OFF",
        "state_on": "ON",
        "state_off": "OFF",
        # Optimistic entities lie about the real coil state when the bridge is
        # unreachable, so the bridge must echo the actual level back.
        "optimistic": False,
        "availability": _availability_entries(config, mqtt),
        "availability_mode": "all",
        "device": device_block(config),
    }


def number_payload(
    config: DeviceConfig, mqtt: MqttSettings, control: ControlDef
) -> dict[str, Any] | None:
    """A writable register as an HA ``number``. Select-style controls are left
    to a later pass: writing setpoints is gated behind an explicit opt-in."""
    if control.options:
        return None
    payload: dict[str, Any] = {
        "name": control.key.replace("_", " ").title(),
        "unique_id": f"{config.device_id}-{control.key}",
        "state_topic": mqtt.state_topic(config.device_id, control.key),
        "command_topic": mqtt.command_topic(config.device_id, control.key),
        "availability": _availability_entries(config, mqtt),
        "availability_mode": "all",
        "device": device_block(config),
        "entity_category": "config",
    }
    if control.unit:
        payload["unit_of_measurement"] = control.unit
    if control.minimum is not None:
        payload["min"] = control.minimum
    if control.maximum is not None:
        payload["max"] = control.maximum
    return payload


def build_discovery(
    config: DeviceConfig,
    mqtt: MqttSettings,
    *,
    include_relays: bool = True,
) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(topic, payload)`` pairs for every entity of one device."""
    entries: list[tuple[str, dict[str, Any]]] = []
    for definition in config.driver.registers:
        topic = mqtt.config_topic(config.device_id, "sensor", definition.key)
        entries.append((topic, sensor_payload(config, mqtt, definition)))

    entries.append(
        (
            mqtt.config_topic(config.device_id, "binary_sensor", "connection"),
            connection_payload(config, mqtt),
        )
    )

    if include_relays:
        for relay in config.relays:
            entries.append(
                (
                    mqtt.config_topic(config.device_id, "switch", relay.key),
                    switch_payload(config, mqtt, relay.key, relay.name),
                )
            )

    if config.publish_controls:
        for control in config.driver.controls:
            payload = number_payload(config, mqtt, control)
            if payload is not None:
                entries.append(
                    (mqtt.config_topic(config.device_id, "number", control.key), payload)
                )

    return entries


def remove_discovery(config: DeviceConfig, mqtt: MqttSettings) -> list[str]:
    """Topics to blank out (empty retained payload) when retiring a device."""
    return [topic for topic, _ in build_discovery(config, mqtt)]
