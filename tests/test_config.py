"""Config loading, including the poll-interval floor that protects the hardware."""

from __future__ import annotations

from pathlib import Path

import pytest

from solarmodbus.config import DEFAULT_CONFIG_YAML, load_config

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
