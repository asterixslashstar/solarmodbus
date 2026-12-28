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
from .rules import RULE_PATH_PREFIX, rule_path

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


# --- rule set points ----------------------------------------------------------


def _rule_name(*parts: str) -> str:
    return " ".join(p.replace("_", " ") for p in parts).title()


def rule_number_payload(
    config: DeviceConfig,
    mqtt: MqttSettings,
    path: str,
    *,
    label: str,
    unit: str,
    minimum: float,
    maximum: float,
    step: float,
) -> dict[str, Any]:
    """One rule threshold as an HA ``number`` in the config category.

    The explicit ``min``/``max`` are not decoration: HA's MQTT number defaults to
    0-100, so a 48 V battery threshold or a 300 V panel threshold would be
    uneditable without them. The bounds come from the rule, which is the only
    place that knows what the number means.
    """
    payload: dict[str, Any] = {
        "name": label,
        "unique_id": f"{config.device_id}-{path}",
        "state_topic": mqtt.state_topic(config.device_id, path),
        "command_topic": mqtt.command_topic(config.device_id, path),
        "availability": _availability_entries(config, mqtt),
        "availability_mode": "all",
        "device": device_block(config),
        "entity_category": "config",
        "min": minimum,
        "max": maximum,
        "step": step,
    }
    if unit:
        payload["unit_of_measurement"] = unit
    return payload


def rule_switch_payload(config: DeviceConfig, mqtt: MqttSettings, path: str) -> dict[str, Any]:
    """A rule's enabled flag as an HA ``switch``: the operator's override.

    Turning a rule off is the supported way to drive its relay by hand, which is
    why the poller refuses a manual relay command while the rule is enabled and
    says so.
    """
    rule_key = path.split(".")[1]
    return {
        "name": _rule_name(rule_key, "rule enabled"),
        "unique_id": f"{config.device_id}-{path}",
        "state_topic": mqtt.state_topic(config.device_id, path),
        "command_topic": mqtt.command_topic(config.device_id, path),
        "payload_on": "ON",
        "payload_off": "OFF",
        "state_on": "ON",
        "state_off": "OFF",
        "optimistic": False,
        "icon": "mdi:shield-check",
        "entity_category": "config",
        "availability": _availability_entries(config, mqtt),
        "availability_mode": "all",
        "device": device_block(config),
    }


def rule_status_payload(config: DeviceConfig, mqtt: MqttSettings, rule_key: str) -> dict[str, Any]:
    """Text sensor showing *why* a rule decided what it did.

    A relay that will not turn on is otherwise undiagnosable from a dashboard:
    the reason string is the difference between "the sensor is wrong" and
    "battery 11.4 V is below engage 12.0 V".
    """
    path = f"{RULE_PATH_PREFIX}.{rule_key}.status"
    return {
        "name": _rule_name(rule_key, "rule state"),
        "unique_id": f"{config.device_id}-{path}",
        "state_topic": mqtt.state_topic(config.device_id, path),
        "icon": "mdi:state-machine",
        "entity_category": "diagnostic",
        "availability": _availability_entries(config, mqtt),
        "availability_mode": "all",
        "device": device_block(config),
    }


def rule_entries(config: DeviceConfig, mqtt: MqttSettings) -> list[tuple[str, dict[str, Any]]]:
    """Discovery entries for every rule threshold, flag and status of a device."""
    entries: list[tuple[str, dict[str, Any]]] = []
    for rule in config.rules:
        for source in rule.sources:
            unit = config.driver.register_map.get(source.register)
            unit_of = unit.unit if unit else ""
            for field in ("engage", "release"):
                path = rule_path(rule.key, source.register, field)
                entries.append(
                    (
                        mqtt.config_topic(config.device_id, "number", path),
                        rule_number_payload(
                            config,
                            mqtt,
                            path,
                            label=_rule_name(rule.key, source.register, field),
                            unit=unit_of,
                            minimum=source.minimum,
                            maximum=source.maximum,
                            step=source.step,
                        ),
                    )
                )
        enabled_path = rule_path(rule.key, rule.output, "enabled")
        entries.append(
            (
                mqtt.config_topic(config.device_id, "switch", enabled_path),
                rule_switch_payload(config, mqtt, enabled_path),
            )
        )
        status_path = f"{RULE_PATH_PREFIX}.{rule.key}.status"
        entries.append(
            (
                mqtt.config_topic(config.device_id, "sensor", status_path),
                rule_status_payload(config, mqtt, rule.key),
            )
        )
    return entries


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

    # Rule thresholds are always published: an operator needs to be able to move
    # a threshold without editing YAML, and a rule whose set points are invisible
    # is a rule nobody can tune.
    entries.extend(rule_entries(config, mqtt))

    return entries


def remove_discovery(config: DeviceConfig, mqtt: MqttSettings) -> list[str]:
    """Topics to blank out (empty retained payload) when retiring a device."""
    return [topic for topic, _ in build_discovery(config, mqtt)]
