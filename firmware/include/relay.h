// Relay outputs and the comms-loss failsafe.
//
// Mirrors src/solarmodbus/relays.py: the failsafe is the only decision logic
// that lives here besides the rules, and it gets the final word each poll.
#pragma once

#include <Arduino.h>
#include "config.h"

class RelayOutputs {
public:
    void begin(const Config &config);

    // Returns false for an unknown key.
    bool set(const Config &config, const char *key, bool state);
    bool level(const char *key, bool *out) const;
    // Applies an HA switch payload ("ON"/"OFF"). nullptr when the key is not a
    // relay, false when the payload was not a level.
    const char *handleCommand(const Config &config, const char *key, const char *payload);

    // Forces safe state when the device or broker stops answering. Relays with
    // hold_on_comms_loss, and outputs whose rule declared on_stale: hold, keep
    // their last level.
    void applyFailsafe(const Config &config, bool healthy, const char *const *holdKeys,
                       uint8_t holdCount);

    uint8_t count() const { return _count; }

private:
    uint8_t _count = 0;
    char _keys[MAX_RELAYS][24];
    bool _levels[MAX_RELAYS] = {false, false};
    bool _initialised = false;

    int indexOf(const char *key) const;
};
