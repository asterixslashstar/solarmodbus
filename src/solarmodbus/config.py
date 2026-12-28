"""Config file model: one YAML file describing every monitored device.

Deliberately dependency-light (PyYAML only) so the config layer cannot be the
reason the poller fails to start at 2 a.m.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .client import RetryPolicy
from .driver import DriverRegistry, DriverSpec, default_registry, parse_address

DEFAULT_MQTT_HOST = "127.0.0.1"
DEFAULT_MQTT_PORT = 1883
DEFAULT_TOPIC_ROOT = "solar"
DEFAULT_DISCOVERY_PREFIX = "homeassistant"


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
        return f"{self.topic_root}/{device_id}/set/{key}"

    def config_topic(self, device_id: str, component: str, object_id: str) -> str:
        return f"{self.discovery_prefix}/{component}/{device_id}/{object_id}/config"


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

    @property
    def min_interval(self) -> float:
        return self.driver.min_poll_interval


@dataclass(frozen=True)
class AppConfig:
    mqtt: MqttSettings
    devices: tuple[DeviceConfig, ...]
    log_level: str = "INFO"


def _relay_from_dict(data: dict[str, Any]) -> RelayDef:
    return RelayDef(
        key=str(data["key"]),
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
        relays=tuple(_relay_from_dict(r) for r in data.get("relays", ())),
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
