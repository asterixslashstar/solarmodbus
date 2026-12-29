#include "rules.h"

// The ESP8266 printf does not support %f unless built with full printf, which
// costs ~16 kB of flash. Reason strings are the one place that wants decimals,
// so they format volts as integer + hundredths instead.
static void appendText(char *buf, size_t size, const char *text) {
    const size_t used = strlen(buf);
    if (used + 1 >= size) {
        return;
    }
    snprintf(buf + used, size - used, "%s", text);
}

static void appendNumber(char *buf, size_t size, float value) {
    const bool neg = value < 0;
    const long scaled = lroundf(fabsf(value) * 100.0f);
    char num[32];
    snprintf(num, sizeof(num), "%s%ld.%02ld", neg ? "-" : "", scaled / 100, scaled % 100);
    appendText(buf, size, num);
}

// The reason strings are part of the contract with the Python engine: they are
// published verbatim to an HA diagnostic sensor and the parity harness diffs
// them, so the wording here matches rules.py character for character apart from
// number formatting (Python writes 13.0, this writes 13.00).
static const char *staleName(StaleAction action) {
    switch (action) {
        case STALE_HOLD: return "hold";
        case STALE_ON: return "on";
        default: return "off";
    }
}

float RuleEngine::effectiveRelease(float engage, float release, Comparator comparator) {
    if (release != release) {  // NaN means "not configured"
        return comparator == CMP_ABOVE ? engage - RULE_DEFAULT_HYSTERESIS
                                       : engage + RULE_DEFAULT_HYSTERESIS;
    }
    return release;
}

bool RuleEngine::validPair(const RuleSource &source) {
    if (source.comparator == CMP_ABOVE) {
        // Release below engage, or the output chatters on every sag.
        return source.release < source.engage;
    }
    return source.release > source.engage;
}

bool RuleEngine::setPoint(Rule &rule, const char *registerKey, bool isEngage, float value) {
    for (uint8_t i = 0; i < rule.sourceCount; i++) {
        RuleSource &source = rule.sources[i];
        if (strcmp(source.registerKey, registerKey) != 0) {
            continue;
        }
        // Validate the *resulting* pair before committing, so a typo typed into
        // a dashboard cannot create a relay oscillator.
        RuleSource probe = source;
        if (isEngage) {
            probe.engage = value;
        } else {
            probe.release = value;
        }
        if (!validPair(probe)) {
            return false;
        }
        source = probe;
        return true;
    }
    return false;
}

bool RuleEngine::setEnabled(Rule &rule, const char *payload) {
    const char *text = payload;
    while (*text == ' ' || *text == '\t') {
        text++;
    }
    const bool on = (strcasecmp(text, "ON") == 0 || strcmp(text, "1") == 0 ||
                     strcasecmp(text, "TRUE") == 0);
    const bool off = (strcasecmp(text, "OFF") == 0 || strcmp(text, "0") == 0 ||
                      strcasecmp(text, "FALSE") == 0);
    if (!on && !off) {
        return false;
    }
    rule.enabled = on;
    return true;
}

const char *RuleEngine::statusPath(const Rule &rule, char *buf, size_t size) {
    snprintf(buf, size, "rule.%s.status", rule.key);
    return buf;
}

// The stale path: a rule that cannot see must decide from on_stale, not from
// data of unknown age. Mirrors RuleEngine._handle_stale in rules.py, including
// leaving the per-source latches alone so hysteresis survives a blind spell.
static bool handleStale(Rule &rule, const char *why) {
    rule.reason[0] = '\0';
    if (rule.onStale == STALE_HOLD) {
        // rules.py writes "holding: <why>", reason last.
        appendText(rule.reason, sizeof(rule.reason), "holding: ");
        appendText(rule.reason, sizeof(rule.reason), why);
        return false;
    }
    appendText(rule.reason, sizeof(rule.reason), why);
    appendText(rule.reason, sizeof(rule.reason), ": on_stale=");
    appendText(rule.reason, sizeof(rule.reason), staleName(rule.onStale));
    const bool desired = rule.onStale == STALE_ON;
    if (rule.applied == (int8_t)desired) {
        return false;
    }
    // Forget the verdict so the next good poll re-decides from scratch. Without
    // this, a rule that went stale while satisfied would come back online, see
    // the same verdict, and leave the relay stuck off after the failsafe turned
    // it off.
    rule.satisfied = -1;
    rule.applied = desired ? 1 : 0;
    return true;
}

bool RuleEngine::evaluate(Rule &rule, const Reading *readings, uint8_t count, bool online,
                          uint32_t nowMs) {
    if (!rule.enabled) {
        return handleStale(rule, "disabled");
    }
    if (!online) {
        return handleStale(rule, "device offline");
    }

    // Resolve every source first. If any reading is absent, no latch is touched:
    // a partially-failed poll must not advance half the hysteresis state.
    const Reading *found[RULE_MAX_SOURCES];
    for (uint8_t i = 0; i < rule.sourceCount; i++) {
        found[i] = nullptr;
        for (uint8_t j = 0; j < count; j++) {
            if (strcmp(readings[j].key, rule.sources[i].registerKey) == 0) {
                found[i] = &readings[j];
                break;
            }
        }
        if (found[i] == nullptr) {
            // Names the missing registers, as rules.py does: "which sensor died"
            // is the question this string exists to answer.
            char why[120];
            snprintf(why, sizeof(why), "no fresh reading for ");
            for (uint8_t missing = 0; missing < rule.sourceCount; missing++) {
                if (found[missing] != nullptr) {
                    continue;
                }
                if (strlen(why) > strlen("no fresh reading for ")) {
                    appendText(why, sizeof(why), ", ");
                }
                appendText(why, sizeof(why), rule.sources[missing].registerKey);
            }
            return handleStale(rule, why);
        }
    }

    char detail[160];
    detail[0] = '\0';
    bool satisfied = true;
    for (uint8_t i = 0; i < rule.sourceCount; i++) {
        RuleSource &source = rule.sources[i];
        const float value = found[i]->value;
        const bool above = source.comparator == CMP_ABOVE;
        const float release = source.release;
        // Engage is inclusive, release is exclusive: sitting exactly on the
        // release point keeps the current state rather than flicking.
        const bool engaged = above ? value >= source.engage : value <= source.engage;
        const bool released = above ? value < release : value > release;

        bool verdict;
        if (source.latched < 0) {
            verdict = engaged;
            appendText(detail, sizeof(detail), source.registerKey);
            appendText(detail, sizeof(detail), " ");
            appendNumber(detail, sizeof(detail), value);
            // No "engage"/"release" word in the first-look branch: rules.py
            // writes "<register> <value> >= <engage>", and the parity harness
            // diffs these strings.
            appendText(detail, sizeof(detail), above ? " >= " : " <= ");
            appendNumber(detail, sizeof(detail), source.engage);
        } else if (source.latched) {
            verdict = !released;
            appendText(detail, sizeof(detail), source.registerKey);
            appendText(detail, sizeof(detail), " ");
            appendNumber(detail, sizeof(detail), value);
            appendText(detail, sizeof(detail),
                       verdict ? (above ? " < release " : " > release ") : " crossed release ");
            appendNumber(detail, sizeof(detail), release);
        } else {
            verdict = engaged;
            appendText(detail, sizeof(detail), source.registerKey);
            appendText(detail, sizeof(detail), " ");
            appendNumber(detail, sizeof(detail), value);
            // rules.py writes "still < engage" / "still > engage" here; the
            // "still" is what tells an operator the value never got near the
            // threshold rather than crossing it back.
            appendText(detail, sizeof(detail),
                       verdict ? " crossed engage "
                               : (above ? " still < engage " : " still > engage "));
            appendNumber(detail, sizeof(detail), source.engage);
        }
        source.latched = verdict ? 1 : 0;
        satisfied = satisfied && verdict;
        if (i + 1 < rule.sourceCount) {
            appendText(detail, sizeof(detail), "; ");
        }
    }

    if (rule.satisfied < 0) {
        // First look: act at once. Otherwise the output sits undecided until the
        // first threshold crossing, which for an engage-at-15 V rule means an
        // inverter that never turns on.
        rule.satisfied = satisfied ? 1 : 0;
        rule.sinceMs = nowMs;
        snprintf(rule.reason, sizeof(rule.reason), "initial: ");
        appendText(rule.reason, sizeof(rule.reason), detail);
        const bool desired = satisfied;
        if (rule.applied == (int8_t)desired) {
            return false;
        }
        rule.applied = desired ? 1 : 0;
        return true;
    }

    if ((bool)rule.satisfied == satisfied) {
        snprintf(rule.reason, sizeof(rule.reason), "holding %s: ", satisfied ? "on" : "off");
        appendText(rule.reason, sizeof(rule.reason), detail);
        return false;
    }

    rule.satisfied = satisfied ? 1 : 0;
    rule.sinceMs = nowMs;
    if (rule.debounceMs > 0) {
        snprintf(rule.reason, sizeof(rule.reason), "debouncing ");
        appendNumber(rule.reason, sizeof(rule.reason), (float)rule.debounceMs / 1000.0f);
        appendText(rule.reason, sizeof(rule.reason), "s: ");
        appendText(rule.reason, sizeof(rule.reason), detail);
        return false;
    }
    snprintf(rule.reason, sizeof(rule.reason), "%s", detail);
    rule.applied = satisfied ? 1 : 0;
    return true;
}

bool RuleEngine::settle(Rule &rule, uint32_t nowMs) {
    if (rule.satisfied < 0 || rule.applied == rule.satisfied) {
        return false;
    }
    if (nowMs - rule.sinceMs < rule.debounceMs) {
        return false;
    }
    // Seconds, not milliseconds: the fixture and rules.py both speak seconds, and
    // the parity diff compares these strings literally.
    snprintf(rule.reason, sizeof(rule.reason), "settled after ");
    appendNumber(rule.reason, sizeof(rule.reason), (float)rule.debounceMs / 1000.0f);
    appendText(rule.reason, sizeof(rule.reason), "s");
    rule.applied = rule.satisfied;
    return true;
}
