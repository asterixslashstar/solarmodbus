"""Command line interface.

``scan`` and ``raw`` are the Milestone-1 deliverable: they exist to confirm the
register map on real hardware, which is the one thing no amount of code can
establish. ``read`` is the human-readable bench dump.

    solarmodbus scan --port /dev/ttyUSB0 --driver renogy_rover
    solarmodbus read --port /dev/ttyUSB0 --driver renogy_rover --slave 255
    solarmodbus raw  --port /dev/ttyUSB0 --driver renogy_rover --start 0x0100 --count 0x11
    solarmodbus drivers
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from .client import DeviceClient, RetryPolicy, TransportError, as_dict, scan_slaves
from .driver import DriverRegistry, RegisterDef, default_registry, parse_address
from .scaling import decode_word

PROG = "solarmodbus"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__.splitlines()[0])
    parser.add_argument(
        "--registers-dir",
        action="append",
        default=[],
        metavar="DIR",
        help="directory of extra JSON register maps (repeatable)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    drivers = sub.add_parser("drivers", help="list known drivers and their serial settings")
    drivers.add_argument(
        "--show-registers", action="store_true", help="print each register definition"
    )

    scan = sub.add_parser("scan", help="find the slave address (scans 1-255, incl. 255)")
    _add_port_args(scan)
    scan.add_argument("--low", type=int, default=1)
    scan.add_argument("--high", type=int, default=255)
    scan.add_argument("--timeout", type=float, default=0.3, help="per-probe timeout in seconds")
    scan.add_argument(
        "--probe",
        action="append",
        default=[],
        metavar="REG",
        help="register to probe (repeatable); defaults to the driver's probe_registers",
    )

    read = sub.add_parser("read", help="one-shot decoded dump of every register in the map")
    _add_port_args(read)
    read.add_argument("--retries", type=int, default=3)
    read.add_argument("--json", action="store_true", help="machine-readable output")

    raw = sub.add_parser("raw", help="raw register dump for map confirmation")
    _add_port_args(raw)
    raw.add_argument(
        "--start", required=True, metavar="REG", help="start register, e.g. 0x0100 or 4501"
    )
    raw.add_argument("--count", default="16", metavar="N", help="number of registers, hex allowed")
    raw.add_argument("--function", type=int, default=3)
    raw.add_argument("--retries", type=int, default=3)

    write = sub.add_parser("write", help="write one register (requires --yes)")
    _add_port_args(write)
    write.add_argument("--reg", required=True, metavar="REG")
    write.add_argument("--value", required=True, type=int)
    write.add_argument("--function", type=int, default=6)
    write.add_argument(
        "--yes", action="store_true", help="required: writes change device behaviour"
    )

    rules = sub.add_parser(
        "rules", help="show the voltage rules a config file defines, and validate them"
    )
    rules.add_argument("--config", default="config.yaml")
    rules.add_argument(
        "--json", action="store_true", help="machine-readable, for diffing two configs"
    )

    run = sub.add_parser("run", help="the long-lived poller + MQTT publisher")
    run.add_argument("--config", default="config.yaml")
    run.add_argument("--dry-run", action="store_true", help="poll and print; no MQTT, no relays")
    run.add_argument("--once", action="store_true", help="single poll cycle, then exit")
    run.add_argument(
        "--publish-discovery-only", action="store_true", help="push HA configs and exit"
    )

    return parser


def _add_port_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", required=True, help="serial port, e.g. /dev/ttyUSB0")
    parser.add_argument("--driver", required=True, help="driver id (see `solarmodbus drivers`)")
    parser.add_argument("--slave", type=int, help="slave address; default from the driver map")
    parser.add_argument("--baudrate", type=int, help="override the driver's baudrate")


def _registry(args: argparse.Namespace) -> DriverRegistry:
    return default_registry(args.registers_dir)


def _client(args: argparse.Namespace, registry: DriverRegistry) -> DeviceClient:
    driver = registry.get(args.driver)
    if getattr(args, "baudrate", None):
        driver = replace(driver, serial=driver.serial.replaced(baudrate=args.baudrate))
    return DeviceClient(
        driver,
        args.port,
        slave=args.slave,
        retry=RetryPolicy(attempts=max(1, args.retries)),
    )


def cmd_drivers(args: argparse.Namespace, registry: DriverRegistry) -> int:
    for driver_id in registry.ids():
        driver = registry.get(driver_id)
        s = driver.serial
        print(
            f"{driver_id:<16} {driver.manufacturer} {driver.model}"
            f"  {s.baudrate}{s.bytesize}{s.parity}{s.stopbits} slave={s.slave}"
            f" blocks={[hex(b.start) + '+' + str(b.count) for b in driver.blocks]}"
            f" registers={len(driver.registers)} controls={len(driver.controls)}"
        )
        unverified = driver.unverified_keys()
        if unverified:
            print(f"{'':<16}   unverified: {', '.join(unverified)}")
        if args.show_registers:
            for r in driver.registers:
                flags = " [UNVERIFIED]" if r.unverified else ""
                scale = f" /{r.scale}" if r.scale != 1 else ""
                field = f" mask={hex(r.mask)}<<{r.shift}" if r.mask is not None else ""
                print(
                    f"{'':<16}   {hex(r.address):<8} {r.key:<28}"
                    f"{r.unit:<4}{scale}{field}{flags}" + (f"  # {r.note}" if r.note else "")
                )
    return 0


def cmd_scan(args: argparse.Namespace, registry: DriverRegistry) -> int:
    driver = registry.get(args.driver)
    probes = [parse_address(p) for p in args.probe] or list(driver.probe_registers)
    print(
        f"scanning slaves {args.low}-{args.high} on {args.port}"
        f" at {args.baudrate or driver.serial.baudrate}"
        f"{driver.serial.bytesize}{driver.serial.parity}{driver.serial.stopbits}"
        f", probes={[hex(p) for p in probes]}",
        file=sys.stderr,
    )
    hits = scan_slaves(
        driver,
        args.port,
        probes=probes,
        low=args.low,
        high=args.high,
        timeout=args.timeout,
        on_progress=lambda a: print(f"\r  {a}", end="", file=sys.stderr) if a % 10 else None,
    )
    print("", file=sys.stderr)
    if not hits:
        print("No device answered. Checks, in order:", file=sys.stderr)
        for hint in (
            "  1. Are you in the dialout group? (groups | grep dialout) - needs re-login",
            "  2. Is the port present? (ls -l /dev/ttyUSB*)",
            "  3. Wrong baudrate? Try --baudrate 2400 for PowMr, 9600 for Renogy",
            "  4. TX/RX swapped, or missing common ground",
            "  5. Port may be RS485, not RS232 - try an RS485 adapter",
            "  6. Probe register may not exist: --probe 0x0107 --probe 0x1402",
        ):
            print(hint, file=sys.stderr)
        return 1
    for hit in hits:
        where = f"{hex(hit.register)} = {hit.value}"
        print(f"slave {hit.slave:<4} (0x{hit.slave:02X}) answered on {where}")
    hint = f"{PROG} read --port {args.port} --driver {args.driver} --slave {hits[0].slave}"
    print(f"\nUse: {hint}")
    return 0


def cmd_read(args: argparse.Namespace, registry: DriverRegistry) -> int:
    client = _client(args, registry)
    result = client.sweep()
    driver = registry.get(args.driver)

    if args.json:
        import json

        print(
            json.dumps(
                {
                    "driver": driver.driver_id,
                    "slave": client.slave,
                    "transactions": result.transactions,
                    "failures": result.failures,
                    "readings": result.readings,
                    "raw": {hex(k): v for k, v in sorted(result.raw.items())},
                    "blocks": [as_dict(b) for b in result.blocks],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"{driver.manufacturer} {driver.model}  slave={client.slave}  port={args.port}")
        print(f"transactions={result.transactions}  failures={result.failures}")
        width = max((len(r.key) for r in driver.registers), default=8)
        for definition in driver.registers:
            raw = result.raw.get(definition.address)
            value = result.readings.get(definition.key)
            flag = "  [UNVERIFIED]" if definition.unverified else ""
            if raw is None:
                print(
                    f"  {hex(definition.address):<8} {definition.key:<{width}}  -- no data --{flag}"
                )
            else:
                shown = "--" if value is None else f"{value}{definition.unit}"
                print(
                    f"  {hex(definition.address):<8} {definition.key:<{width}}  {shown:<14}{flag}"
                )
        if driver.unverified_keys():
            print(
                "\nRows marked UNVERIFIED are transcribed from a reference implementation"
                "\nand have not been confirmed on this unit."
            )
    return 0 if result.ok else 2


def cmd_raw(args: argparse.Namespace, registry: DriverRegistry) -> int:
    client = _client(args, registry)
    start = parse_address(args.start)
    count = parse_address(args.count)
    try:
        values = client.read_raw(start, count, args.function)
    except TransportError as exc:
        print(f"read failed: {exc}", file=sys.stderr)
        return 2
    driver = registry.get(args.driver)
    by_address: dict[int, list[RegisterDef]] = {}
    for definition in driver.registers:
        by_address.setdefault(definition.address, []).append(definition)
    print(f"# {count} registers from {hex(start)} (function {args.function})")
    for offset, value in enumerate(values):
        address = start + offset
        signed = decode_word(value, signed=True)
        line = f"{hex(address):<8} {value:>6}  0x{value:04X}  signed={signed:>7}"
        for definition in by_address.get(address, ()):
            decoded = definition.decode(value)
            flag = " [UNVERIFIED]" if definition.unverified else ""
            line += f"  {definition.key} -> {decoded}{definition.unit}{flag}"
        print(line)
    return 0


def cmd_write(args: argparse.Namespace, registry: DriverRegistry) -> int:
    if not args.yes:
        print("Refusing to write without --yes: writes change device behaviour.", file=sys.stderr)
        return 1
    client = _client(args, registry)
    client.write(parse_address(args.reg), args.value, args.function)
    return 0


def cmd_rules(args: argparse.Namespace, _registry: DriverRegistry) -> int:
    """Print the rules a config defines.

    Exists because a rule that references a register the driver does not read,
    or an output that is not a declared relay, fails at config load. Being able
    to check that without starting the poller (and without a broker) is what
    makes the validation usable.
    """
    from .config import load_config

    app = load_config(args.config)
    if args.json:
        import json

        print(
            json.dumps(
                {d.device_id: [r.to_dict() for r in d.rules] for d in app.devices},
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    for device in app.devices:
        if not device.rules:
            print(f"{device.device_id}: no rules")
            continue
        print(f"{device.device_id} ({device.driver.driver_id})")
        for rule in device.rules:
            state = "enabled" if rule.enabled else "DISABLED"
            print(
                f"  {rule.key} -> relay {rule.output!r}  [{state}]  "
                f"debounce={rule.debounce}s  on_stale={rule.on_stale}"
            )
            for source in rule.sources:
                unit = device.driver.register_map[source.register].unit
                print(
                    f"    {source.register:<24} {source.comparator:<6}"
                    f"  on at {source.engage}{unit}"
                    f"  off at {source.effective_release}{unit}"
                    f"  (bounds {source.minimum}..{source.maximum})"
                )
            if rule.note:
                print(f"    note: {rule.note}")
        relay_keys = {r.key for r in device.relays}
        unruled = sorted(relay_keys - {r.output for r in device.rules})
        if unruled:
            print(f"  relays with no rule (manual/HA only): {', '.join(unruled)}")
    return 0


def cmd_run(args: argparse.Namespace, registry: DriverRegistry) -> int:
    import logging

    from .config import load_config
    from .poller import Poller, install_discovery_only

    app = load_config(args.config, args.registers_dir)
    logging.basicConfig(
        level=getattr(logging, app.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.publish_discovery_only:
        return install_discovery_only(app, app.mqtt)

    if args.dry_run:
        from .relays import NullBackend

        poller = Poller(app, publisher=None, backend=NullBackend())
        for runtime in poller.runtimes.values():
            result = poller.poll_once(runtime)
            counts = f"transactions={result.transactions} failures={result.failures}"
            print(f"{runtime.config.device_id}: {counts}")
            for key, value in sorted(result.readings.items()):
                print(f"  {key} = {value}")
            if runtime.rules is not None:
                for rule_key, entry in runtime.rules.status().items():
                    applied = entry["applied"]
                    level = "ON" if applied else "OFF" if applied is not None else "--"
                    print(f"  rule {rule_key}: relay {entry['output']!r} = {level}")
                    print(f"    {entry['reason']}")
        return 0 if all(r.last_sweep and r.last_sweep.ok for r in poller.runtimes.values()) else 2

    poller = Poller(app)
    poller.install_signal_handlers()
    if args.once:
        poller.start()
        failures = 0
        for runtime in poller.runtimes.values():
            result = poller.poll_once(runtime)
            poller.publish_final_availability(runtime)
            failures += result.failures
        poller.shutdown()
        return 0 if failures == 0 else 2
    poller.run_forever()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    registry = _registry(args)
    handlers: dict[str, Any] = {
        "drivers": cmd_drivers,
        "scan": cmd_scan,
        "read": cmd_read,
        "raw": cmd_raw,
        "write": cmd_write,
        "rules": cmd_rules,
        "run": cmd_run,
    }
    try:
        result: int = handlers[args.command](args, registry)
        return result
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(
            f"error: {exc}\nIs the port present and are you in the dialout group?", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
