// Voltage rules: the local state machine that decides when a relay may be on.
//
// Direct port of src/solarmodbus/rules.py. Keeping the two behaviourally
// identical is what lets a rule be tuned on the host and then run on the device
// with no surprise. It lives on the device for the same reason it lives in the
// poller: a Home Assistant automation cannot fire if the broker or the host is
// down, and a battery that keeps feeding an inverter through an outage is the
// failure this exists to prevent.
//
// Convention, stated once because it is easy to invert: `engage` is the value at
// which the rule turns its output ON, `release` the value at which it turns OFF.
// For comparator ABOVE that means engage > release (on at 12.6 V, off at
// 12.0 V). Engage is inclusive, release is exclusive.
#pragma once

#include <Arduino.h>

enum Comparator : uint8_t { CMP_ABOVE = 0, CMP_BELOW };
enum StaleAction : uint8_t { STALE_OFF = 0, STALE_HOLD, STALE_ON };

// Default hysteresis band when a config omits `release`. 0.3 V is a sane gap for
// a 12 V or 24 V lead-acid bank.
#define RULE_DEFAULT_HYSTERESIS 0.3f
#define RULE_DEFAULT_DEBOUNCE_MS 10000
#define RULE_MAX_SOURCES 3

struct RuleSource {
    char registerKey[24];
    float engage;
    float release;      // already defaulted, never NaN after parsing
    Comparator comparator;
    // Bounds for the HA number entity this rule publishes. HA's MQTT number
    // defaults to 0-100, which would make a 48 V set point uneditable, so the
    // rule declares its own range exactly as RuleSource does in rules.py.
    float minimum = 0.0f;
    float maximum = 1000.0f;
    float step = 0.1f;
    // Latched verdict for this source. Two sources in one rule must not share a
    // latch, otherwise one input's hysteresis is driven by the other.
    int8_t latched = -1;  // -1 unknown, 0 false, 1 true
};

struct Rule {
    char key[24];
    char output[24];     // relay key this rule drives
    RuleSource sources[RULE_MAX_SOURCES];
    uint8_t sourceCount = 0;
    uint32_t debounceMs = RULE_DEFAULT_DEBOUNCE_MS;
    StaleAction onStale = STALE_OFF;
    bool enabled = true;
    // Engine state.
    int8_t satisfied = -1;
    int8_t applied = -1;
    uint32_t sinceMs = 0;
    char reason[160] = "";
};

struct Reading {
    const char *key;
    float value;
};

class RuleEngine {
public:
    // Returns true when an output level changed and should be applied.
    static bool evaluate(Rule &rule, const Reading *readings, uint8_t count, bool online,
                         uint32_t nowMs);
    static bool settle(Rule &rule, uint32_t nowMs);
    // Re-validates a runtime edit; false leaves the rule untouched.
    static bool setPoint(Rule &rule, const char *registerKey, bool isEngage, float value);
    static bool setEnabled(Rule &rule, const char *payload);
    static bool validPair(const RuleSource &source);
    static float effectiveRelease(float engage, float release, Comparator comparator);
    // "<root>-<path>" style key used for the set-point entities' unique_id.
    static const char *statusPath(const Rule &rule, char *buf, size_t size);
};
