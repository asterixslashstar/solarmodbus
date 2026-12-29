"""Config file model: one YAML file describing every monitored device.

Deliberately dependency-light (PyYAML only) so the config layer cannot be the
reason the poller fails to start at 2 a.m.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .client import RetryPolicy
from .driver import DriverRegistry, DriverSpec, default_registry, parse_address
from .rules import VoltageRule, rules_from_dicts

DEFAULT_MQTT_HOST = "127.0.0.1"
DEFAULT_MQTT_PORT = 1883
DEFAULT_TOPIC_ROOT = "solar"
DEFAULT_DISCOVERY_PREFIX = "homeassistant"

#: A command token is one MQTT topic segment, so it must not contain a slash or
#: a wildcard. Validating it here prevents a typo from silently widening or
#: narrowing the set of topics this process subscribes to.
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_-]+")

#: Same pattern rules.py uses for rule keys and outputs: a relay key is an MQTT
#: topic segment too, and a dot or slash in it produces a discovery topic HA
#: rejects and a command topic this process cannot subscribe to.
_SAFE_KEY = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class MqttSettings:
    host: str = DEFAULT_MQTT_HOST
    port: int = DEFAULT_MQTT_PORT
    username: str | None = None
    password: str | None = None
    client_id: str = "solarmodbus"
    topic_root: str = DEFAULT_TOPIC_ROOT
    discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX
    tls: bool = False
    #: Shared secret for *write* commands. Empty means commands are unauthenticated
    #: and the broker's own auth/ACL is the only gate (see docs/MQTT-AUTH.md).
    #: When set, a command payload must arrive as ``"<token>::<value>"``; the
    #: discovery payloads this app publishes embed the token automatically, so
    #: Home Assistant keeps working and an unknown client on the WiFi does not.
    command_token: str = ""

    def availability_topic(self, device_id: str) -> str:
        return f"{self.topic_root}/{device_id}/availability"

    def process_availability_topic(self) -> str:
        """One topic for the whole process, used as the MQTT last will.

        paho allows a single will per connection, so a per-device will cannot
        work: with two devices only the last registered would survive. The
        process will plus per-device topics, combined by HA's
        ``availability_mode: "all"``, gives both behaviours.
        """
        return f"{self.topic_root}/_process/availability"

    def state_topic(self, device_id: str, key: str) -> str:
        return f"{self.topic_root}/{device_id}/state/{key}"

    def command_topic(self, device_id: str, key: str) -> str:
        """Topic a write command arrives on.

        When ``command_token`` is set it becomes a path segment, which keeps the
        scheme uniform across switches, numbers and selects — Home Assistant
        cannot prefix a payload for a ``number`` entity, but it will happily use
        whatever command topic a discovery config names. It is a gate against
        anything on the LAN that can read the bus but does not know the token;
        broker authentication is still the real boundary (docs/MQTT-AUTH.md).
        """
        token = f"{self.command_token}/" if self.command_token else ""
        return f"{self.topic_root}/{device_id}/set/{token}{key}"

    def config_topic(self, device_id: str, component: str, object_id: str) -> str:
        """Discovery config topic for one entity.

        ``object_id`` is sanitised because HA's discovery topic matcher only
        accepts ``[a-zA-Z0-9_-]`` there: a dotted rule path
        (``rule.inverter.battery_voltage.engage``) is a valid MQTT topic segment
        but an illegal HA object id, and HA silently drops the config with
        "Received message on illegal discovery topic". The dots are kept in the
        state and command topics, which HA takes from the payload rather than
        deriving, and in ``unique_id``, which is what pins the entity id.
        """
        return (
            f"{self.discovery_prefix}/{component}/{device_id}/{object_id.replace('.', '-')}/config"
        )


@dataclass(frozen=True)
class RelayDef:
    """A relay exposed to HA as a ``switch``.

    Phase 1 drives relays from a relay board attached to the host; the same
    definitions carry over unchanged to the ESP8266 bridge later.
    """

    key: str
    name: str
    safe_state: bool = False  # state to force on comms loss
    hold_on_comms_loss: bool = False  # e.g. a pump you do not want stopped
    initial_state: bool = False


@dataclass(frozen=True)
class DeviceConfig:
    device_id: str
    driver: DriverSpec
    port: str
    slave: int
    poll_interval: float
    name: str
    retry: RetryPolicy
    publish_controls: bool
    relays: tuple[RelayDef, ...] = ()
    #: Local voltage rules (LVD/HVD/diverter). Evaluated here, not in HA, so a
    #: broker or host outage cannot leave an inverter running on a flat battery.
    rules: tuple[VoltageRule, ...] = ()

    @property
    def min_interval(self) -> float:
        return self.driver.min_poll_interval


@dataclass(frozen=True)
class AppConfig:
    mqtt: MqttSettings
    devices: tuple[DeviceConfig, ...]
    log_level: str = "INFO"


def _relay_from_dict(data: dict[str, Any]) -> RelayDef:
    key = str(data["key"])
    if not _SAFE_KEY.fullmatch(key):
        raise ValueError(
            f"relay key {key!r} may only contain letters, digits, underscore and hyphen - "
            "it becomes an MQTT topic segment"
        )
    return RelayDef(
        key=key,
        name=str(data.get("name", data["key"])),
        safe_state=bool(data.get("safe_state", False)),
        hold_on_comms_loss=bool(data.get("hold_on_comms_loss", False)),
        initial_state=bool(data.get("initial_state", False)),
    )


def device_from_dict(data: dict[str, Any], registry: DriverRegistry) -> DeviceConfig:
    driver_id = str(data.get("driver") or data["device_id"])
    spec = registry.get(driver_id)
    slave = data.get("slave")
    serial = spec.serial.replaced(
        slave=None if slave is None else parse_address(slave),
        baudrate=data.get("baudrate"),
        timeout=data.get("serial_timeout"),
    )
    driver = DriverSpec(
        driver_id=spec.driver_id,
        model=spec.model,
        manufacturer=spec.manufacturer,
        serial=serial,
        blocks=spec.blocks,
        registers=spec.registers,
        controls=spec.controls,
        probe_registers=spec.probe_registers,
        extra_registers=spec.extra_registers,
        min_poll_interval=spec.min_poll_interval,
        notes=spec.notes,
    )
    interval = float(data.get("poll_interval", driver.min_poll_interval))
    if interval < driver.min_poll_interval:
        raise ValueError(
            f"device {data.get('device_id')!r}: poll_interval {interval}s is below the "
            f"{driver.min_poll_interval}s floor for driver {driver_id}. Aggressive "
            "polling has been reported to freeze Renogy controllers."
        )
    retry_data = data.get("retry", {})
    relays = tuple(_relay_from_dict(r) for r in data.get("relays", ()))
    rules = rules_from_dicts(data.get("rules"))
    _validate_rules(str(data["device_id"]), driver, relays, rules)
    return DeviceConfig(
        device_id=str(data["device_id"]),
        driver=driver,
        port=str(data["port"]),
        slave=driver.serial.slave,
        poll_interval=interval,
        name=str(data.get("name", f"{driver.manufacturer} {driver.model}")),
        retry=RetryPolicy(
            attempts=int(retry_data.get("attempts", 3)),
            base_delay=float(retry_data.get("base_delay", 0.25)),
            max_delay=float(retry_data.get("max_delay", 2.0)),
            max_consecutive_failures=int(retry_data.get("max_consecutive_failures", 5)),
        ),
        publish_controls=bool(data.get("publish_controls", False)),
        relays=relays,
        rules=rules,
    )


def _validate_rules(
    device_id: str,
    driver: DriverSpec,
    relays: tuple[RelayDef, ...],
    rules: tuple[VoltageRule, ...],
) -> None:
    """Cross-check rules against the driver map and the declared relays.

    A rule that watches a register the driver does not read, or drives an output
    that is not a relay, can never do anything — and it fails *silently*, which
    is the worst way for a battery-protection feature to be broken. Catching it
    at config load turns a silent no-op into a startup error.
    """
    if not rules:
        return
    known_registers = set(driver.register_map)
    relay_keys = {relay.key for relay in relays}
    for rule in rules:
        where = f"device {device_id!r} rule {rule.key!r}"
        if rule.output not in relay_keys:
            known = ", ".join(sorted(relay_keys)) or "(no relays declared)"
            raise ValueError(
                f"{where}: output {rule.output!r} is not a declared relay. Relay keys: {known}"
            )
        for source in rule.sources:
            if source.register not in known_registers:
                raise ValueError(
                    f"{where}: register {source.register!r} is not in driver "
                    f"{driver.driver_id!r}. Readable registers: "
                    f"{', '.join(sorted(known_registers))}"
                )


def load_config(path: str | Path, extra_register_dirs: list[str] | None = None) -> AppConfig:
    path = Path(path)
    data: dict[str, Any] = yaml.safe_load(path.read_text()) or {}
    registry = default_registry(extra_register_dirs or [])

    mqtt_data = data.get("mqtt", {})
    mqtt = MqttSettings(
        host=str(mqtt_data.get("host", DEFAULT_MQTT_HOST)),
        port=int(mqtt_data.get("port", DEFAULT_MQTT_PORT)),
        username=mqtt_data.get("username"),
        password=mqtt_data.get("password"),
        client_id=str(mqtt_data.get("client_id", "solarmodbus")),
        topic_root=str(mqtt_data.get("topic_root", DEFAULT_TOPIC_ROOT)).strip("/"),
        discovery_prefix=str(mqtt_data.get("discovery_prefix", DEFAULT_DISCOVERY_PREFIX)).strip(
            "/"
        ),
        tls=bool(mqtt_data.get("tls", False)),
        command_token=str(mqtt_data.get("command_token", "") or ""),
    )
    if mqtt.command_token and not _SAFE_TOKEN.fullmatch(mqtt.command_token):
        raise ValueError(
            f"{path}: mqtt.command_token {mqtt.command_token!r} may only contain letters, "
            "digits, underscore and hyphen - it is an MQTT topic segment, and a slash or "
            "wildcard character would change which topics are subscribed or published"
        )

    devices_raw = data.get("devices")
    if not devices_raw:
        raise ValueError(f"{path}: no 'devices' section")
    devices = tuple(device_from_dict(d, registry) for d in devices_raw)

    seen: set[str] = set()
    for device in devices:
        if device.device_id in seen:
            raise ValueError(f"{path}: duplicate device_id {device.device_id!r}")
        seen.add(device.device_id)

    return AppConfig(mqtt=mqtt, devices=devices, log_level=str(data.get("log_level", "INFO")))


DEFAULT_CONFIG_YAML = """\
# Copy to config.yaml (git-ignored) and edit.
log_level: INFO

mqtt:
  host: 127.0.0.1
  port: 1883
  topic_root: solar
  discovery_prefix: homeassistant

devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    # Leave slave unset for the map default (1). If `solarmodbus scan` reports
    # 255, set it here rather than editing the map.
    slave: 1
    poll_interval: 10      # never below the driver floor (10 s for Rover)
    name: Renogy Rover 12V
    retry:
      attempts: 3
      max_consecutive_failures: 5
    publish_controls: false
    relays: []
"""
