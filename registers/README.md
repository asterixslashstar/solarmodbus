# Confirmed device maps

Drop a `<driver_id>.json` here to **override** the built-in map of the same id.
Run with:

```bash
solarmodbus run --config config.yaml --registers-dir ./registers
solarmodbus read --port /dev/ttyUSB0 --driver renogy_rover --registers-dir ./registers
```

This is where the map goes once it has been measured on real hardware — see
[`../docs/CONFIRMED-MAP.md`](../docs/CONFIRMED-MAP.md) for the worksheet. Until
then the built-in maps in `src/solarmodbus/registers/` carry
`"unverified": true` on every row that came from a reference implementation
rather than from a measurement.

Community contributions belong here: a new device is a JSON file, not a Python
change.
