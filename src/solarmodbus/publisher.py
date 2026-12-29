"""MQTT publishing: retained state, LWT availability, discovery, command intake.

The broker is the only contract between this process, the firmware that may
replace it later, and Home Assistant. Availability is a real LWT so a crashed
poller shows as *unavailable* rather than as last-known-good forever.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from .config import DeviceConfig, MqttSettings
from .discovery import OFFLINE, ONLINE, build_discovery, rule_entries
from .rules import RULE_PATH_PREFIX

log = logging.getLogger(__name__)

QOS = 1


@dataclass
class Command:
    device_id: str
    key: str
    payload: str


class MqttPublisher:
    """One client per process; topics are namespaced per device."""

    def __init__(
        self,
        mqtt_settings: MqttSettings,
        *,
        client: mqtt.Client | None = None,
        on_command: Callable[[Command], None] | None = None,
    ) -> None:
        self.settings = mqtt_settings
        self.on_command = on_command
        self._connected = threading.Event()
        self._command_topics: set[str] = set()

        client_id = f"{mqtt_settings.client_id}-{threading.get_ident()}"
        self._client = client or mqtt.Client(
            CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv311
        )
        if mqtt_settings.username:
            self._client.username_pw_set(mqtt_settings.username, mqtt_settings.password)
        if mqtt_settings.tls:
            self._client.tls_set()

        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    # --- connection ----------------------------------------------------------
    def _on_connect(
        self, _client: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, *_: Any
    ) -> None:
        log.info("connected to %s:%s (%s)", self.settings.host, self.settings.port, reason_code)
        self._connected.set()
        for topic in self._command_topics:
            self._client.subscribe(topic, qos=QOS)

    def _on_disconnect(self, _client: mqtt.Client, _userdata: Any, *_args: Any) -> None:
        self._connected.clear()
        log.warning("disconnected from broker; paho will keep retrying")

    def _on_message(self, _client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        if self.on_command is None:
            return
        key = message.topic.rsplit("/", 1)[-1]
        device_id = message.topic.split("/")[1] if len(message.topic.split("/")) > 1 else ""
        try:
            self.on_command(Command(device_id=device_id, key=key, payload=message.payload.decode()))
        except Exception:  # pragma: no cover - defensive: never kill the network thread
            log.exception("command handler failed for %s", message.topic)

    def connect(self, timeout: float = 10.0) -> None:
        self._client.connect(self.settings.host, self.settings.port, keepalive=30)
        self._client.loop_start()
        if not self._connected.wait(timeout=timeout):
            raise ConnectionError(
                f"no CONNACK from {self.settings.host}:{self.settings.port} in {timeout}s"
            )

    def disconnect(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    # --- publishing ----------------------------------------------------------
    def publish_json(
        self, topic: str, payload: Mapping[str, Any], *, retained: bool = True
    ) -> None:
        self._publish(topic, json.dumps(payload, sort_keys=True), retained=retained)

    def publish_text(self, topic: str, payload: str, *, retained: bool = True) -> None:
        self._publish(topic, payload, retained=retained)

    def _publish(self, topic: str, payload: str, *, retained: bool) -> None:
        info = self._client.publish(topic, payload, qos=QOS, retain=retained)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            log.warning("publish to %s returned rc=%s", topic, info.rc)

    def publish_discovery(self, config: DeviceConfig) -> None:
        for topic, payload in build_discovery(config, self.settings):
            self.publish_json(topic, payload)
        log.info(
            "published %d discovery configs for %s", len(config.driver.registers), config.device_id
        )

    def set_availability(self, config: DeviceConfig, online: bool) -> None:
        """Publish availability. Uses a plain publish, not the LWT itself."""
        self.publish_text(
            self.settings.availability_topic(config.device_id),
            ONLINE if online else OFFLINE,
        )

    def install_lwt(self) -> None:
        """Register the single process-level last will.

        paho keeps one will per client, so this is per *process*, not per
        device: registering it per device would silently leave every device
        except the last without a will.
        """
        self._client.will_set(
            self.settings.process_availability_topic(),
            OFFLINE,
            qos=QOS,
            retain=True,
        )

    def set_process_availability(self, online: bool) -> None:
        self.publish_text(
            self.settings.process_availability_topic(),
            ONLINE if online else OFFLINE,
        )

    def subscribe_commands(self, config: DeviceConfig, keys: list[str]) -> None:
        for key in keys:
            topic = self.settings.command_topic(config.device_id, key)
            self._command_topics.add(topic)
            if self.connected:
                self._client.subscribe(topic, qos=QOS)

    def publish_state(self, config: DeviceConfig, readings: Mapping[str, float | int]) -> None:
        for key, value in readings.items():
            self.publish_text(self.settings.state_topic(config.device_id, key), str(value))

    def publish_switch_state(self, config: DeviceConfig, key: str, state: bool) -> None:
        self.publish_text(
            self.settings.state_topic(config.device_id, key), "ON" if state else "OFF"
        )

    def publish_rule_config(self, config: DeviceConfig) -> None:
        """(Re-)publish the rule threshold entities after a set-point change.

        Re-publishing rather than patching: HA re-reads a retained discovery
        payload in place, so the entity's min/max/step follow the rule instead
        of freezing at whatever they were when the process started.
        """
        for topic, payload in rule_entries(config, self.settings):
            self.publish_json(topic, payload)

    def publish_rule_status(self, config: DeviceConfig, status: Mapping[str, Any]) -> None:
        """Publish each rule's verdict and the reason behind it.

        The reason string is what makes "why won't the inverter turn on"
        answerable from a dashboard instead of from the log file. The relay's own
        switch entity already carries the output level, so only the reason needs
        its own topic.
        """
        for rule_key, entry in status.items():
            self.publish_text(
                self.settings.state_topic(
                    config.device_id, f"{RULE_PATH_PREFIX}.{rule_key}.status"
                ),
                str(entry.get("reason") or ""),
            )

    def publish_rule_values(self, config: DeviceConfig, values: Mapping[str, float | str]) -> None:
        """Publish the current value of every rule threshold.

        Retained, so HA shows the real set points immediately after a restart
        rather than an empty entity until the next change.
        """
        for path, value in values.items():
            self.publish_text(self.settings.state_topic(config.device_id, path), str(value))


@dataclass
class Recorder:
    """In-memory stand-in used by tests and ``--dry-run``."""

    messages: list[tuple[str, str, bool]] = field(default_factory=list)

    def publish(self, topic: str, payload: str, retained: bool = True) -> None:
        self.messages.append((topic, payload, retained))

    def topics(self) -> list[str]:
        return [topic for topic, _, _ in self.messages]

    def find(self, topic: str) -> str | None:
        for candidate, payload, _ in reversed(self.messages):
            if candidate == topic:
                return payload
        return None
