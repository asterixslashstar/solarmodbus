"""Config loading, including the poll-interval floor that protects the hardware."""

from __future__ import annotations

from pathlib import Path

import pytest

from solarmodbus.config import DEFAULT_CONFIG_YAML, MqttSettings, load_config

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return str(path)


def test_example_config_loads(tmp_path: Path) -> None:
    app = load_config(EXAMPLE)
    assert len(app.devices) == 1
    device = app.devices[0]
    assert device.device_id == "renogy12v"
    assert device.driver.driver_id == "renogy_rover"
    assert device.slave == 1
    assert app.mqtt.port == 1883


def test_default_config_yaml_is_loadable(tmp_path: Path) -> None:
    app = load_config(write(tmp_path, DEFAULT_CONFIG_YAML))
    assert app.devices[0].poll_interval == 10


def test_poll_interval_below_driver_floor_is_rejected(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    poll_interval: 3
""",
    )
    with pytest.raises(ValueError, match=r"below the 10\.0s floor"):
        load_config(path)


def test_slave_override_from_config(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    slave: 255
""",
    )
    device = load_config(path).devices[0]
    assert device.slave == 255
    assert device.driver.serial.slave == 255


def test_slave_255_is_accepted_not_rejected(tmp_path: Path) -> None:
    """minimalmodbus documents 1-247 but accepts 255; newer Rovers need it."""
    path = write(
        tmp_path,
        """
devices:
  - device_id: rover
    driver: renogy_rover
    port: /dev/ttyUSB0
    slave: 0xFF
""",
    )
    assert load_config(path).devices[0].slave == 255


def test_duplicate_device_ids_rejected(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: a
    driver: renogy_rover
    port: /dev/ttyUSB0
  - device_id: a
    driver: renogy_rover
    port: /dev/ttyUSB1
""",
    )
    with pytest.raises(ValueError, match="duplicate device_id"):
        load_config(path)


def test_missing_devices_section_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no 'devices' section"):
        load_config(write(tmp_path, "mqtt:\n  host: localhost\n"))


def test_unknown_driver_error_lists_known_drivers(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: x
    driver: not_a_device
    port: /dev/ttyUSB0
""",
    )
    with pytest.raises(KeyError, match="renogy_rover"):
        load_config(path)


def test_relays_parsed_with_safe_state(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    relays:
      - key: relay_1
        name: PV diverter
        safe_state: false
      - key: relay_2
        name: Pump
        hold_on_comms_loss: true
""",
    )
    relays = load_config(path).devices[0].relays
    assert [r.key for r in relays] == ["relay_1", "relay_2"]
    assert relays[1].hold_on_comms_loss is True
    assert relays[0].safe_state is False


def test_topic_helpers_produce_the_shared_contract(tmp_path: Path) -> None:
    app = load_config(EXAMPLE)
    mqtt = app.mqtt
    assert mqtt.availability_topic("renogy12v") == "solar/renogy12v/availability"
    assert mqtt.state_topic("renogy12v", "solar_power") == "solar/renogy12v/state/solar_power"
    assert mqtt.command_topic("renogy12v", "relay_1") == "solar/renogy12v/set/relay_1"
    assert (
        mqtt.config_topic("renogy12v", "sensor", "solar_power")
        == "homeassistant/sensor/renogy12v/solar_power/config"
    )


def test_two_devices_on_different_drivers(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
  - device_id: powmr48v
    driver: powmr_hvm
    port: /dev/ttyUSB1
    poll_interval: 15
""",
    )
    devices = load_config(path).devices
    assert [d.slave for d in devices] == [1, 5]
    assert devices[1].driver.serial.baudrate == 2400


# --- rules --------------------------------------------------------------------

RULES_YAML = """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    relays:
      - key: inverter
        name: 120V inverter
        safe_state: false
    rules:
      - key: inverter
        output: inverter
        debounce: 30
        sources:
          - register: solar_voltage
            engage: 15.0
            release: 13.0
            minimum: 0
            maximum: 40
          - register: battery_voltage
            engage: 12.6
            release: 12.0
            minimum: 10
            maximum: 16
"""


def test_rules_are_parsed_onto_the_device(tmp_path: Path) -> None:
    device = load_config(write(tmp_path, RULES_YAML)).devices[0]
    assert len(device.rules) == 1
    rule = device.rules[0]
    assert rule.key == "inverter"
    assert rule.debounce == 30
    assert [s.register for s in rule.sources] == ["solar_voltage", "battery_voltage"]
    assert rule.sources[1].engage == 12.6


def test_rule_watching_an_unknown_register_is_rejected(tmp_path: Path) -> None:
    """A rule on a register the driver never reads can only fail silently."""
    path = write(
        tmp_path,
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    relays:
      - key: inverter
    rules:
      - key: inverter
        output: inverter
        sources:
          - register: ac_voltage
            engage: 15.0
""",
    )
    with pytest.raises(ValueError, match="not in driver 'renogy_rover'"):
        load_config(path)


def test_rule_driving_an_undeclared_relay_is_rejected(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
    rules:
      - key: inverter
        output: inverter
        sources:
          - register: battery_voltage
            engage: 12.6
""",
    )
    with pytest.raises(ValueError, match="not a declared relay"):
        load_config(path)


def test_command_token_becomes_a_topic_segment() -> None:
    """The token is a path segment, so discovery and commands stay in step."""
    plain = MqttSettings()
    assert plain.command_topic("d", "relay_1") == "solar/d/set/relay_1"

    gated = MqttSettings(command_token="k7x9")
    assert gated.command_topic("d", "relay_1") == "solar/d/set/k7x9/relay_1"


def test_command_token_with_a_slash_is_rejected(tmp_path: Path) -> None:
    """A slash would silently change which topics are subscribed."""
    path = write(
        tmp_path,
        """
mqtt:
  command_token: "bad/token"
devices:
  - device_id: renogy12v
    driver: renogy_rover
    port: /dev/ttyUSB0
""",
    )
    with pytest.raises(ValueError, match="command_token"):
        load_config(path)
