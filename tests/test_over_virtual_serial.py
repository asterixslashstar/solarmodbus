"""End-to-end test over a virtual serial pair: real Modbus framing, no hardware.

Exercises minimalmodbus, pymodbus's RTU slave, byte framing, timeouts and the
scan path together. Skipped if socat is unavailable.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(ROOT / "src"))

from solarmodbus.cli import main as cli_main  # noqa: E402
from solarmodbus.client import DeviceClient, scan_slaves  # noqa: E402
from solarmodbus.driver import DeviceDriver  # noqa: E402
from solarmodbus.drivers import midnite_classic, renogy_rover  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("socat") is None, reason="socat not installed")


@pytest.fixture(scope="module")
def virtual_port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """socat PTY pair + fake rover bound to the far end; returns the near end."""
    yield from _virtual_port(tmp_path_factory, "renogy_rover", 255, renogy_rover())


@pytest.fixture(scope="module")
def midnite_port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Same wiring, but the MidNite map and its default slave 10."""
    yield from _virtual_port(tmp_path_factory, "midnite_classic", 10, midnite_classic())


def _virtual_port(
    tmp_path_factory: pytest.TempPathFactory, driver_id: str, slave: int, probe_driver: DeviceDriver
) -> Iterator[str]:
    """Bring up a PTY pair with the simulator on the far end; yield the near end."""
    directory = tmp_path_factory.mktemp(f"pty-{driver_id}")
    link_a = directory / "client"
    link_b = directory / "server"

    socat = subprocess.Popen(
        [
            "socat",
            "-d",
            "-d",
            f"pty,raw,echo=0,link={link_a}",
            f"pty,raw,echo=0,link={link_b}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 10
        while not (link_a.exists() and link_b.exists()):
            if time.time() > deadline:
                raise RuntimeError("socat did not create the PTY links")
            time.sleep(0.05)

        server = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPTS / "fake_rover.py"),
                "--port",
                str(link_b),
                "--driver",
                driver_id,
                "--slave",
                str(slave),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while server.poll() is None and not _port_ready(probe_driver, str(link_a), slave):
            time.sleep(0.2)
            if time.time() > deadline:
                break

        yield str(link_a)
    finally:
        for process in (locals().get("server"), socat):
            if process is None:
                continue
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover
                process.kill()


def _port_ready(driver: DeviceDriver, link: str, slave: int) -> bool:
    client = DeviceClient(driver, str(link), slave=slave)
    return client.sweep().ok


def test_sweep_over_real_modbus_framing(virtual_port: str) -> None:
    client = DeviceClient(renogy_rover(), virtual_port, slave=255)
    result = client.sweep()
    assert result.transactions == 1
    assert result.ok
    assert result.readings["battery_soc"] == 87
    assert result.readings["battery_voltage"] == 12.6
    assert result.readings["battery_current"] == 5.0
    assert result.readings["battery_temperature"] == 24
    assert result.readings["controller_temperature"] == 41


def test_scan_finds_slave_255_over_the_wire(virtual_port: str) -> None:
    """The whole point: the reference library's 1..247 scan could never find this."""
    hits = scan_slaves(renogy_rover(), virtual_port, low=250, high=255, timeout=0.3)
    assert [hit.slave for hit in hits] == [255]


def test_scan_of_wrong_range_finds_nothing(virtual_port: str) -> None:
    hits = scan_slaves(renogy_rover(), virtual_port, low=1, high=5, timeout=0.2)
    assert hits == []


def test_cli_read_reports_one_transaction(
    virtual_port: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli_main(["read", "--port", virtual_port, "--driver", "renogy_rover", "--slave", "255"])
    assert code == 0
    out = capsys.readouterr().out
    assert "transactions=1" in out
    assert "battery_voltage" in out
    assert "[UNVERIFIED]" in out


def test_cli_read_json_is_machine_readable(
    virtual_port: str, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    code = cli_main(
        ["read", "--port", virtual_port, "--driver", "renogy_rover", "--slave", "255", "--json"]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transactions"] == 1
    assert payload["slave"] == 255
    assert payload["readings"]["solar_power"] == 100


def test_timeout_on_absent_slave_is_reported_not_raised(virtual_port: str) -> None:
    client = DeviceClient(renogy_rover(), virtual_port, slave=7)
    result = client.sweep()
    assert result.failures == 1
    assert result.readings == {}


def test_midnite_sweep_decodes_pairs_and_bit_fields(midnite_port: str) -> None:
    """The Classic is the driver that needs 32-bit pairs and byte-pair fields."""
    client = DeviceClient(midnite_classic(), midnite_port, slave=10)
    result = client.sweep()
    assert result.ok
    assert result.readings["unit_type"] == 150
    assert result.readings["pcb_revision"] == 10
    assert result.readings["battery_voltage"] == 12.6
    assert result.readings["pv_voltage"] == 120.1
    assert result.readings["charge_stage"] == 4
    assert result.readings["operating_state"] == 3
    # 32-bit pair, low word first: 673 kWh and 1183023 Ah must survive the split.
    assert result.readings["lifetime_energy"] == 673
    assert result.readings["lifetime_amp_hours"] == 1183023
    assert result.readings["info_flags"] == 0x2000
    # Out-of-block registers still arrive, as their own transactions.
    assert result.readings["modbus_address"] == 10
    assert result.readings["battery_current_unfiltered"] == 41.5
    assert result.transactions == len(midnite_classic().read_plan())


def test_midnite_scan_finds_default_slave_10(midnite_port: str) -> None:
    hits = scan_slaves(midnite_classic(), midnite_port, low=8, high=12, timeout=0.3)
    assert [hit.slave for hit in hits] == [10]
