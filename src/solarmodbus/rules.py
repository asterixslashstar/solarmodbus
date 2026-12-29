"""Voltage rules: the local state machine that decides when a relay may be on.

This is the piece that answers "run the 120 V inverter only when the panel and
the battery are both above X, and do not switch it back on until the battery has
recovered to Y". It lives here, in the process closest to the hardware, rather
than in Home Assistant automations, for one reason: an HA automation cannot fire
if this process or the broker is down, and a battery that keeps feeding an
inverter through an outage is the exact failure this feature exists to prevent.
The same state machine is ported to the ESP8266 firmware so the behaviour
survives removing the host entirely.

Decisions worth knowing before editing:

* **Hysteresis is mandatory.** One threshold plus a voltage that sags under load
  is an on/off oscillator. Each source carries separate engage and release set
  points, and an impossible pair (release above engage for an ``above`` rule) is
  rejected at config load rather than silently chattering forever.
* **Debounce is measured in seconds, not samples**, so the configured value
  means the same thing at every poll interval.
* **A rule only acts on a reading from this poll.** A missing value holds the
  last decision, or forces the output per ``on_stale``, instead of inventing a
  decision from data that is ten minutes old.
* **Sources are latched individually and then ANDed**, so
  "panel above 15 V AND battery above 12.0 V, release at 13 V / 11.5 V"
  releases each input at its own point rather than all-or-nothing.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol

log = logging.getLogger(__name__)

#: Satisfied while the source is above its set points.
ABOVE = "above"
#: Satisfied while the source is below its set points.
BELOW = "below"
COMPARATORS = (ABOVE, BELOW)

#: What a rule does with its output when the readings stop arriving.
STALE_OFF = "off"
STALE_HOLD = "hold"
STALE_ON = "on"
STALE_ACTIONS = (STALE_OFF, STALE_HOLD, STALE_ON)

#: Default hysteresis band when a config omits ``release``, in the units of the
#: source. 0.3 V is a sane gap for a 12 V or 24 V lead-acid bank: small enough
#: that the relay does not look stuck, large enough that load sag cannot cross
#: it twice in a row.
DEFAULT_HYSTERESIS = 0.3

#: Default seconds a condition must hold before the output changes.
DEFAULT_DEBOUNCE = 10.0


# --- MQTT path mapping --------------------------------------------------------
#
# A rule set point is addressed by a dotted path that is used *identically* as
# the last segment of both the state topic and the command topic. Keeping it one
# segment (rather than nested topics) is what lets a single subscribe pattern and
# a single key lookup cover every set point of every rule.

RULE_PATH_PREFIX = "rule"
RULE_PATH_FIELDS = ("engage", "release", "enabled")
_SAFE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def rule_path(rule_key: str, register: str, field: str) -> str:
    """The MQTT key for one set point: ``rule.<rule>.<register>.<field>``."""
    return f"{RULE_PATH_PREFIX}.{rule_key}.{register}.{field}"


def parse_rule_path(key: str) -> tuple[str, str, str] | None:
    """Inverse of :func:`rule_path`. None when ``key`` is not a rule path.

    Rule keys and register keys are validated to contain no dots, so the split
    is unambiguous.
    """
    parts = key.split(".")
    if len(parts) != 4 or parts[0] != RULE_PATH_PREFIX:
        return None
    _prefix, rule_key, register, field = parts
    if field not in RULE_PATH_FIELDS:
        return None
    return rule_key, register, field


def rule_config_paths(rules: Iterable[VoltageRule]) -> dict[str, tuple[str, str, str]]:
    """Every addressable set point of every rule, keyed by MQTT path."""
    out: dict[str, tuple[str, str, str]] = {}
    for rule in rules:
        for source in rule.sources:
            for field in ("engage", "release"):
                path = rule_path(rule.key, source.register, field)
                out[path] = (rule.key, source.register, field)
        out[rule_path(rule.key, rule.output, "enabled")] = (rule.key, rule.output, "enabled")
    return out


def rule_config_values(engine: RuleEngine) -> dict[str, float | str]:
    """Current value of every set point, keyed by MQTT path.

    ``release`` is published as the *effective* value, so a rule that relies on
    the default hysteresis band still shows a real number in HA instead of an
    empty box an operator would have to guess at.

    ``enabled`` is published as ``"ON"``/``"OFF"`` because that is what the
    discovery payload declares (``state_on``/``state_off``) and what the firmware
    publishes; a bare ``1``/``0`` leaves the HA switch entity unknown.
    """
    values: dict[str, float | str] = {}
    for rule in engine.rules:
        for source in rule.sources:
            values[rule_path(rule.key, source.register, "engage")] = source.engage
            values[rule_path(rule.key, source.register, "release")] = source.effective_release
        values[rule_path(rule.key, rule.output, "enabled")] = "ON" if rule.enabled else "OFF"
    return values


class RuleAction(Protocol):
    """What a rule does when it fires. ``RelayController.set`` satisfies this."""

    def __call__(self, key: str, state: bool) -> bool: ...


def _number(data: Mapping[str, Any], key: str, where: str) -> float:
    """Read a required numeric field with an error that names the rule."""
    if key not in data:
        raise ValueError(f"{where}: {key!r} is required")
    try:
        return float(data[key])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where}: {key!r} must be a number, got {data[key]!r}") from exc


@dataclass
class RuleSource:
    """One measured quantity a rule watches, with its own pair of set points.

    ``engage`` is the value at which the source becomes satisfied; ``release``
    is the value at which it stops being satisfied. With ``comparator: above``
    that means ``engage > release``; with ``below`` it is reversed. The gap
    between them is the hysteresis band.

    Mutable on purpose: the thresholds are adjustable at runtime over MQTT,
    which is how set points get tuned without editing YAML and restarting.
    """

    register: str
    engage: float
    release: float | None = None
    comparator: str = ABOVE
    #: Bounds for the Home Assistant number entity. HA's MQTT number defaults to
    #: 0-100, which would make a 48 V or 300 V set point uneditable, so the rule
    #: declares its own range.
    minimum: float = 0.0
    maximum: float = 1000.0
    step: float = 0.1

    @property
    def effective_release(self) -> float:
        if self.release is not None:
            return self.release
        if self.comparator == ABOVE:
            return self.engage - DEFAULT_HYSTERESIS
        return self.engage + DEFAULT_HYSTERESIS

    def validate(self, where: str) -> None:
        if self.comparator not in COMPARATORS:
            raise ValueError(
                f"{where}: comparator must be {' or '.join(COMPARATORS)}, got {self.comparator!r}"
            )
        if not _SAFE_KEY.fullmatch(self.register):
            raise ValueError(
                f"{where}: register {self.register!r} may only contain letters, digits, "
                "underscore and hyphen - it becomes part of an MQTT topic segment"
            )
        if self.maximum <= self.minimum:
            raise ValueError(
                f"{where}: {self.register} maximum ({self.maximum}) must be above "
                f"minimum ({self.minimum})"
            )
        if self.step <= 0:
            raise ValueError(f"{where}: {self.register} step must be > 0")
        release = self.effective_release
        if self.comparator == ABOVE and release >= self.engage:
            raise ValueError(
                f"{where}: {self.register} release ({release}) must be below engage "
                f"({self.engage}) for comparator 'above', otherwise the output chatters"
            )
        if self.comparator == BELOW and release <= self.engage:
            raise ValueError(
                f"{where}: {self.register} release ({release}) must be above engage "
                f"({self.engage}) for comparator 'below', otherwise the output chatters"
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "register": self.register,
            "engage": self.engage,
            "comparator": self.comparator,
        }
        if self.release is not None:
            payload["release"] = self.release
        if self.minimum != 0.0:
            payload["minimum"] = self.minimum
        if self.maximum != 1000.0:
            payload["maximum"] = self.maximum
        if self.step != 0.1:
            payload["step"] = self.step
        return payload


@dataclass(frozen=True)
class VoltageRule:
    """A named rule: its sources ANDed together drive one relay output."""

    key: str
    output: str
    sources: tuple[RuleSource, ...]
    #: Seconds the condition must hold before the output changes. Guards
    #: against a momentary sag under load looking like a real event.
    debounce: float = DEFAULT_DEBOUNCE
    #: What to do when the readings stop arriving. ``off`` is the default: a
    #: rule that cannot see should not keep an inverter running on faith.
    on_stale: str = STALE_OFF
    enabled: bool = True
    note: str = ""

    def __post_init__(self) -> None:
        if not self.sources:
            raise ValueError(f"rule {self.key!r}: needs at least one source")
        if self.on_stale not in STALE_ACTIONS:
            raise ValueError(
                f"rule {self.key!r}: on_stale must be one of {', '.join(STALE_ACTIONS)}"
            )
        if self.debounce < 0:
            raise ValueError(f"rule {self.key!r}: debounce must be >= 0")
        for source in self.sources:
            source.validate(f"rule {self.key!r} -> {self.output}")

    def source(self, register: str) -> RuleSource | None:
        for source in self.sources:
            if source.register == register:
                return source
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "output": self.output,
            "sources": [s.to_dict() for s in self.sources],
            "debounce": self.debounce,
            "on_stale": self.on_stale,
            "enabled": self.enabled,
            **({"note": self.note} if self.note else {}),
        }


def rule_from_dict(data: Mapping[str, Any]) -> VoltageRule:
    """Build a rule from a config mapping. Bad rules fail at config load."""
    key = str(data["key"])
    where = f"rule {key!r}"
    sources_raw = data.get("sources")
    if not sources_raw:
        raise ValueError(f"{where}: 'sources' is required")
    sources: list[RuleSource] = []
    for item in sources_raw:
        register = str(item["register"])
        source_where = f"{where} source {register!r}"
        sources.append(
            RuleSource(
                register=register,
                engage=_number(item, "engage", source_where),
                release=(
                    None if item.get("release") is None else _number(item, "release", source_where)
                ),
                comparator=str(item.get("comparator", ABOVE)),
                minimum=float(item.get("minimum", 0.0)),
                maximum=float(item.get("maximum", 1000.0)),
                step=float(item.get("step", 0.1)),
            )
        )
    return VoltageRule(
        key=key,
        output=str(data.get("output") or key),
        sources=tuple(sources),
        debounce=float(data.get("debounce", DEFAULT_DEBOUNCE)),
        on_stale=str(data.get("on_stale") or STALE_OFF),
        enabled=bool(data.get("enabled", True)),
        note=str(data.get("note", "")),
    )


def rules_from_dicts(data: Any) -> tuple[VoltageRule, ...]:
    """Parse a list of rule mappings, rejecting duplicate keys early."""
    rules = tuple(rule_from_dict(item) for item in (data or ()))
    seen: set[str] = set()
    for rule in rules:
        if rule.key in seen:
            raise ValueError(f"duplicate rule key {rule.key!r}")
        if not rule.output:
            raise ValueError(f"rule {rule.key!r}: output is required")
        for name in (rule.key, rule.output):
            if not _SAFE_KEY.fullmatch(name):
                raise ValueError(
                    f"rule key/output {name!r} may only contain letters, digits, "
                    "underscore and hyphen - it becomes an MQTT topic segment"
                )
        seen.add(rule.key)
    return rules


@dataclass
class RuleState:
    """Mutable per-rule state: the verdict in force and when it started."""

    #: The condition's verdict. None means "not evaluated yet".
    satisfied: bool | None = None
    #: The level last applied to the output, so a no-op is not republished.
    applied: bool | None = None
    #: Clock value when the verdict last flipped, for debounce.
    since: float | None = None
    reason: str = ""


class RuleEngine:
    """Evaluates one device's rules against the readings of a single poll.

    ``clock`` is injectable so the debounce windows are testable without
    sleeping. :meth:`set_point` mutates thresholds at runtime; the validation
    config load performs runs again there, because a bad number typed into a
    dashboard would otherwise be a relay oscillator at 2 a.m.
    """

    def __init__(
        self,
        rules: Iterable[VoltageRule],
        action: RuleAction,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rules: tuple[VoltageRule, ...] = tuple(rules)
        self.action = action
        self.clock = clock
        self.states: dict[str, RuleState] = {rule.key: RuleState() for rule in self.rules}
        #: Per-source latch keyed ``(rule key, register)``. Two sources in one
        #: rule must not clobber each other's hysteresis.
        self._latches: dict[tuple[str, str], RuleState] = {}

    # --- introspection -------------------------------------------------------
    def rule(self, key: str) -> VoltageRule | None:
        for candidate in self.rules:
            if candidate.key == key:
                return candidate
        return None

    def outputs(self) -> set[str]:
        """Relay keys owned by rules. Manual commands to these are refused."""
        return {rule.output for rule in self.rules}

    def registers(self) -> set[str]:
        """Every register any rule depends on."""
        return {source.register for rule in self.rules for source in rule.sources}

    # --- runtime configuration ----------------------------------------------
    def set_point(
        self,
        rule_key: str,
        register: str,
        *,
        engage: float | None = None,
        release: float | None = None,
    ) -> tuple[float, float]:
        """Change a rule's thresholds live. Returns the resulting pair.

        Raises ``KeyError`` for an unknown rule or register and ``ValueError``
        for a pair that would chatter. A rejected edit is rolled back, so a
        typo in a dashboard cannot leave the rule half-changed.
        """
        target = self.rule(rule_key)
        if target is None:
            raise KeyError(f"unknown rule {rule_key!r}")
        source = target.source(register)
        if source is None:
            raise KeyError(f"rule {rule_key!r} does not watch {register!r}")

        was_engage, was_release = source.engage, source.release
        if engage is not None:
            source.engage = float(engage)
        if release is not None:
            source.release = float(release)
        try:
            source.validate(f"rule {rule_key!r} -> {target.output}")
        except ValueError:
            source.engage, source.release = was_engage, was_release
            raise
        log.info(
            "rule %s %s set points: engage=%s release=%s",
            rule_key,
            register,
            source.engage,
            source.effective_release,
        )
        return source.engage, source.effective_release

    def set_enabled(self, rule_key: str, enabled: bool) -> None:
        """Flip a rule on or off without touching its thresholds."""
        index = next((i for i, r in enumerate(self.rules) if r.key == rule_key), None)
        if index is None:
            raise KeyError(f"unknown rule {rule_key!r}")
        self.rules = (
            *self.rules[:index],
            replace(self.rules[index], enabled=enabled),
            *self.rules[index + 1 :],
        )
        log.info("rule %s %s", rule_key, "enabled" if enabled else "disabled")

    # --- evaluation ----------------------------------------------------------
    def _source_verdict(
        self, rule: VoltageRule, source: RuleSource, readings: Mapping[str, float]
    ) -> tuple[bool, str]:
        """Latch one source and report its verdict with the reason.

        Once engaged, a source stays engaged until it crosses *release*, never
        until it crosses engage again. That is what hysteresis means, and it is
        why the inverter does not cycle every time a cloud passes.
        """
        latch = self._latches.setdefault((rule.key, source.register), RuleState())
        value = readings[source.register]
        above = source.comparator == ABOVE
        release = source.effective_release
        # The engage comparison is inclusive and the release comparison is not:
        # "on at 12.6 V" means 12.6 counts, while sitting exactly on the release
        # point keeps the current state rather than flicking.
        engaged = value >= source.engage if above else value <= source.engage
        released = value < release if above else value > release

        if latch.satisfied is None:
            symbol = ">=" if above else "<="
            return engaged, f"{source.register} {value} {symbol} {source.engage}"

        if latch.satisfied:
            if released:
                return False, f"{source.register} {value} crossed release {release}"
            symbol = "<" if above else ">"
            return True, f"{source.register} {value} {symbol} release {release}"

        if engaged:
            symbol = ">=" if above else "<="
            return True, f"{source.register} {value} crossed engage {source.engage}"
        symbol = "<" if above else ">"
        return False, f"{source.register} {value} still {symbol} engage {source.engage}"

    def evaluate(
        self,
        readings: Mapping[str, float],
        *,
        fresh: set[str] | None = None,
        online: bool = True,
    ) -> list[tuple[str, bool, str]]:
        """Update every rule from this poll. Returns the changes applied.

        ``fresh`` names the registers that arrived in *this* poll. When it is
        None, everything in ``readings`` counts as fresh, which is correct for a
        poller that publishes a complete sweep each cycle.

        A verdict that has just flipped is *not* applied here unless debounce is
        zero; :meth:`settle` applies it once the window has elapsed.
        """
        changes: list[tuple[str, bool, str]] = []
        for rule in self.rules:
            state = self.states[rule.key]
            missing = [
                s.register
                for s in rule.sources
                if s.register not in readings or (fresh is not None and s.register not in fresh)
            ]

            if not rule.enabled or not online or missing:
                reason = (
                    "disabled"
                    if not rule.enabled
                    else "device offline"
                    if not online
                    else "no fresh reading for " + ", ".join(missing)
                )
                self._handle_stale(rule, state, reason, changes)
                continue

            verdicts = [self._source_verdict(rule, source, readings) for source in rule.sources]
            for source, (verdict, _why) in zip(rule.sources, verdicts, strict=True):
                self._latches[(rule.key, source.register)].satisfied = verdict
            satisfied = all(verdict for verdict, _why in verdicts)
            reason = "; ".join(why for _verdict, why in verdicts)

            if state.satisfied is None:
                # First look: act at once. Otherwise the output sits undecided
                # until the first threshold crossing, which for an
                # engage-at-15 V rule means an inverter that never turns on.
                state.satisfied = satisfied
                state.since = self.clock()
                state.reason = f"initial: {reason}"
                if state.applied != satisfied:
                    self._apply(rule, state, satisfied, state.reason, changes)
                continue

            if satisfied == state.satisfied:
                state.reason = f"holding {'on' if satisfied else 'off'}: {reason}"
                continue

            state.satisfied = satisfied
            state.since = self.clock()
            if rule.debounce > 0:
                state.reason = f"debouncing {rule.debounce}s: {reason}"
                continue
            # The reason is recorded here as well: this is the branch where the
            # output actually changes with no debounce, and the HA status sensor
            # has to show why it changed rather than the previous poll's reason.
            state.reason = reason
            self._apply(rule, state, satisfied, reason, changes)
        return changes

    def settle(self) -> list[tuple[str, bool, str]]:
        """Apply verdicts whose debounce window has elapsed.

        Called once per poll after :meth:`evaluate`. Measuring the window on the
        real clock rather than by counting polls means a failed poll delays the
        switch instead of skipping the debounce entirely.
        """
        changes: list[tuple[str, bool, str]] = []
        now = self.clock()
        for rule in self.rules:
            state = self.states[rule.key]
            if state.satisfied is None or state.applied == state.satisfied:
                continue
            if state.since is None or now - state.since < rule.debounce:
                continue
            state.reason = f"settled after {rule.debounce}s"
            self._apply(rule, state, bool(state.satisfied), state.reason, changes)
        return changes

    def _handle_stale(
        self,
        rule: VoltageRule,
        state: RuleState,
        reason: str,
        changes: list[tuple[str, bool, str]],
    ) -> None:
        if rule.on_stale == STALE_HOLD:
            state.reason = f"holding: {reason}"
            return
        desired = rule.on_stale == STALE_ON
        state.reason = f"{reason}: on_stale={rule.on_stale}"
        if state.applied != desired:
            self._apply(rule, state, desired, state.reason, changes)
        # Forget the verdict so the next good poll re-decides from scratch.
        # Without this, a rule that went stale while "satisfied" would come back
        # online, see the same verdict, decide nothing changed, and leave the
        # relay stuck off forever after the failsafe turned it off.
        state.satisfied = None
        state.since = None

    def _apply(
        self,
        rule: VoltageRule,
        state: RuleState,
        desired: bool,
        reason: str,
        changes: list[tuple[str, bool, str]],
    ) -> None:
        applied = self.action(rule.output, desired)
        state.applied = applied
        changes.append((rule.output, applied, reason))
        log.info("rule %s -> %s %s (%s)", rule.key, rule.output, "ON" if applied else "OFF", reason)

    # --- reporting -----------------------------------------------------------
    def status(self) -> dict[str, dict[str, Any]]:
        """Per-rule verdicts, for the CLI and for HA diagnostic sensors."""
        return {
            rule.key: {
                "output": rule.output,
                "enabled": rule.enabled,
                "satisfied": self.states[rule.key].satisfied,
                "applied": self.states[rule.key].applied,
                "reason": self.states[rule.key].reason,
            }
            for rule in self.rules
        }

    def to_dict(self) -> dict[str, Any]:
        return {rule.key: rule.to_dict() for rule in self.rules}
