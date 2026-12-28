"""Discovery payload shape and the relay failsafe.

The discovery field names are asserted here rather than trusted. The allowed-key
sets below were checked against Home Assistant's own docs and source
(``homeassistant/components/sensor/const.py`` for the device_class/state_class
pairs); HA rejects an entire payload on an unknown key, so an invented field
means zero entities appear and the failure looks like a broker problem.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from solarmodbus.client import RetryPolicy
from solarmodbus.config import AppConfig, DeviceConfig, MqttSettings, load_config
from solarmodbus.discovery import build_discovery, sensor_payload
from solarmodbus.driver import default_registry
from solarmodbus.relays import NullBackend, RelayController

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


@pytest.fixture()
def app() -> AppConfig:
    return load_config(EXAMPLE)


def test_every_register_gets_a_sensor_config(app: AppConfig) -> None:
    device = app.devices[0]
    entries = build_discovery(device, app.mqtt)
    topics = [topic for topic, _ in entries]
    for definition in device.driver.registers:
        assert app.mqtt.config_topic(device.device_id, "sensor", definition.key) in topics
    assert app.mqtt.config_topic(device.device_id, "binary_sensor", "connection") in topics


def test_sensor_payload_carries_units_and_device_class(app: AppConfig) -> None:
    device = app.devices[0]
    definition = device.driver.register_map["battery_voltage"]
    payload = sensor_payload(device, app.mqtt, definition)
    assert payload["unit_of_measurement"] == "V"
    assert payload["device_class"] == "voltage"
    assert payload["state_class"] == "measurement"
    assert payload["unique_id"] == "renogy12v-battery_voltage"
    assert payload["device"]["identifiers"] == ["renogy12v"]


def test_unverified_register_is_visually_flagged(app: AppConfig) -> None:
    device = app.devices[0]
    definition = device.driver.register_map["battery_current"]
    payload = sensor_payload(device, app.mqtt, definition)
    assert payload.get("icon") == "mdi:help-circle"


def test_all_entities_share_one_device_block(app: AppConfig) -> None:
    device = app.devices[0]
    identifiers = {
        json.dumps(payload["device"]) for _, payload in build_discovery(device, app.mqtt)
    }
    assert len(identifiers) == 1


#: Keys HA accepts in a single-component discovery payload. HA rejects the whole
#: payload on an unknown key, so an invented field means zero entities appear
#: and the failure looks like a broker problem. This list is the guard.
ALLOWED_ENTITY_KEYS = {
    "name",
    "unique_id",
    "default_entity_id",
    "object_id",
    "state_topic",
    "command_topic",
    "availability_topic",
    "availability",
    "payload_on",
    "payload_off",
    "state_on",
    "state_off",
    "optimistic",
    "unit_of_measurement",
    "device_class",
    "state_class",
    "icon",
    "entity_category",
    "device",
    "min",
    "max",
    "step",
    "mode",
    "json_attributes_topic",
    "enabled_by_default",
    "qos",
    "retain",
    "value_template",
    "availability_mode",
}
ALLOWED_DEVICE_KEYS = {
    "identifiers",
    "connections",
    "name",
    "manufacturer",
    "model",
    "model_id",
    "sw_version",
    "hw_version",
    "configuration_url",
    "serial_number",
    "suggested_area",
    "via_device",
    "entry_type",
}
ALLOWED_AVAILABILITY_KEYS = {"topic", "payload_available", "payload_not_available"}


def test_no_unknown_keys_in_discovery_payloads(app: AppConfig) -> None:
    device = app.devices[0]
    for topic, payload in build_discovery(device, app.mqtt):
        unknown = set(payload) - ALLOWED_ENTITY_KEYS
        assert not unknown, f"{topic}: HA would reject unknown key(s) {unknown}"
        device_keys = set(payload.get("device", {})) - ALLOWED_DEVICE_KEYS
        assert not device_keys, f"{topic}: unknown device key(s) {device_keys}"
        for entry in payload.get("availability", []):
            bad = set(entry) - ALLOWED_AVAILABILITY_KEYS
            assert not bad, f"{topic}: unknown availability key(s) {bad}"


def test_midnite_discovery_payloads_are_valid_and_use_cumulative_state_classes() -> None:
    """The Classic is the only shipped map with device_class: energy.

    HA accepts only total/total_increasing there, so this asserts the payloads
    HA would actually see, not just the map.
    """
    driver = default_registry().get("midnite_classic")
    mqtt = MqttSettings()
    device = DeviceConfig(
        device_id="classic150",
        driver=driver,
        port="/dev/ttyUSB0",
        slave=10,
        poll_interval=10,
        name="MidNite Classic 150",
        retry=RetryPolicy(),
        publish_controls=True,
    )
    entries = build_discovery(device, mqtt)
    assert len(entries) == len(driver.registers) + 1 + 4  # sensors + connection + numbers

    for topic, payload in entries:
        unknown = set(payload) - ALLOWED_ENTITY_KEYS
        assert not unknown, f"{topic}: HA would reject unknown key(s) {unknown}"

    by_key = {p["unique_id"]: p for _, p in entries}
    energy = by_key["classic150-lifetime_energy"]
    assert energy["device_class"] == "energy"
    assert energy["state_class"] == "total_increasing"
    assert by_key["classic150-energy_today"]["state_class"] == "total"
    # A plain measurement must not have drifted.
    assert by_key["classic150-battery_voltage"]["state_class"] == "measurement"
    # Controls opted in, so the set points appear as config-category numbers.
    absorb = by_key["classic150-absorb_voltage"]
    assert absorb["entity_category"] == "config"
    assert absorb["unit_of_measurement"] == "V"
    # mppt_mode has options, so it is not published as a number.
    assert "classic150-mppt_mode" not in by_key


def test_entities_watch_both_device_and_process_availability(app: AppConfig) -> None:
    """A crashed poller must take every device offline, while one dead
    instrument only takes its own devices offline. That needs both topics,
    combined with availability_mode=all."""
    device = app.devices[0]
    for topic, payload in build_discovery(device, app.mqtt):
        if "availability" not in payload:
            continue
        topics = {entry["topic"] for entry in payload["availability"]}
        assert topics == {
            app.mqtt.availability_topic(device.device_id),
            app.mqtt.process_availability_topic(),
        }, topic
        assert payload["availability_mode"] == "all", topic


def test_payloads_are_json_serialisable(app: AppConfig) -> None:
    device = app.devices[0]
    for _, payload in build_discovery(device, app.mqtt):
        json.dumps(payload)


def test_controls_only_publish_when_opted_in(tmp_path: Path) -> None:
    """Only drivers with writable registers produce number entities, and only
    when the operator has explicitly opted in."""
    from dataclasses import replace

    path = tmp_path / "config.yaml"
    path.write_text(
        """
devices:
  - device_id: powmr48v
    driver: powmr_hvm
    port: /dev/ttyUSB1
    publish_controls: true
"""
    )
    app = load_config(path)
    device = app.devices[0]
    assert device.driver.controls, "powmr map must expose controls for this test to mean anything"
    topics = [topic for topic, _ in build_discovery(device, app.mqtt)]
    assert any("/number/" in topic for topic in topics)
    opted_out = replace(device, publish_controls=False)
    assert not any("/number/" in topic for topic, _ in build_discovery(opted_out, app.mqtt))


def test_switch_payload_is_not_optimistic(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    relays:
      - key: relay_1
        name: PV diverter
"""
    )
    app = load_config(path)
    device = app.devices[0]
    entries = {topic: payload for topic, payload in build_discovery(device, app.mqtt)}
    switch = entries[app.mqtt.config_topic(device.device_id, "switch", "relay_1")]
    assert switch["optimistic"] is False
    assert switch["command_topic"] == "solar/renogy12v/set/relay_1"
    assert switch["state_topic"] == "solar/renogy12v/state/relay_1"


# --- relay failsafe -----------------------------------------------------------


def _relay_config(tmp_path: Path) -> tuple[AppConfig, DeviceConfig]:
    path = tmp_path / "config.yaml"
    path.write_text(
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    relays:
      - key: diverter
        name: PV diverter
        safe_state: false
        initial_state: true
      - key: pump
        name: Pump
        safe_state: false
        hold_on_comms_loss: true
        initial_state: true
"""
    )
    app = load_config(path)
    return app, app.devices[0]


def test_comms_loss_forces_safe_state(tmp_path: Path) -> None:
    app, device = _relay_config(tmp_path)
    backend = NullBackend()
    controller = RelayController(device, app.mqtt, backend)
    controller.initialize()
    assert backend.states == {"diverter": True, "pump": True}
    controller.apply_failsafe(comms_healthy=False)
    assert backend.states["diverter"] is False


def test_hold_on_comms_loss_keeps_the_pump_running(tmp_path: Path) -> None:
    app, device = _relay_config(tmp_path)
    backend = NullBackend()
    controller = RelayController(device, app.mqtt, backend)
    controller.initialize()
    controller.apply_failsafe(comms_healthy=False)
    assert backend.states["pump"] is True, "a pump must not be stopped by a comms blip"


def test_healthy_comms_changes_nothing(tmp_path: Path) -> None:
    app, device = _relay_config(tmp_path)
    backend = NullBackend()
    controller = RelayController(device, app.mqtt, backend)
    controller.apply_failsafe(comms_healthy=True)
    assert backend.states == {}


def test_unknown_relay_command_is_ignored(tmp_path: Path) -> None:
    app, device = _relay_config(tmp_path)
    controller = RelayController(device, app.mqtt, NullBackend())
    assert controller.handle_command("not_a_relay", "ON") is None


def test_toggle_and_payload_parsing(tmp_path: Path) -> None:
    app, device = _relay_config(tmp_path)
    backend = NullBackend()
    controller = RelayController(device, app.mqtt, backend)
    controller.initialize()  # initial_state: true
    assert backend.states["diverter"] is True
    assert controller.handle_command("diverter", "OFF") is False
    assert controller.handle_command("diverter", "TOGGLE") is True
    assert controller.handle_command("diverter", "banana") is None
