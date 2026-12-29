#include "relay.h"

int RelayOutputs::indexOf(const char *key) const {
    for (uint8_t i = 0; i < _count; i++) {
        // _count is bounded by cfg.relayCount at begin(); keys come from config.
        if (strcmp(_keys[i], key) == 0) {
            return (int)i;
        }
    }
    return -1;
}

void RelayOutputs::begin(const Config &config) {
    _count = config.relayCount;
    for (uint8_t i = 0; i < _count; i++) {
        const RelayConfig &relay = config.relays[i];
        memcpy(_keys[i], relay.key, sizeof(_keys[i]));
        _levels[i] = relay.initialState;
        pinMode(relay.pin, OUTPUT);
        // Write the level before anything can command it: a relay pin floating
        // at boot reads as an indeterminate load state.
        digitalWrite(relay.pin, relay.activeLow ? !_levels[i] : _levels[i]);
    }
    _initialised = true;
}

bool RelayOutputs::set(const Config &config, const char *key, bool state) {
    const int index = indexOf(key);
    if (index < 0 || !_initialised) {
        return false;
    }
    const RelayConfig &relay = config.relays[index];
    _levels[index] = state;
    digitalWrite(relay.pin, relay.activeLow ? !state : state);
    return true;
}

bool RelayOutputs::level(const char *key, bool *out) const {
    const int index = indexOf(key);
    if (index < 0) {
        return false;
    }
    *out = _levels[index];
    return true;
}

const char *RelayOutputs::handleCommand(const Config &config, const char *key,
                                        const char *payload) {
    const int index = indexOf(key);
    if (index < 0) {
        return nullptr;
    }
    const char *text = payload;
    while (*text == ' ' || *text == '\t') {
        text++;
    }
    const bool on = (strcasecmp(text, "ON") == 0 || strcmp(text, "1") == 0);
    const bool off = (strcasecmp(text, "OFF") == 0 || strcmp(text, "0") == 0);
    if (!on && !off) {
        return "";
    }
    set(config, key, on);
    return config.relays[index].key;
}

void RelayOutputs::applyFailsafe(const Config &config, bool healthy, const char *const *holdKeys,
                                 uint8_t holdCount) {
    if (healthy) {
        return;
    }
    for (uint8_t i = 0; i < _count; i++) {
        const RelayConfig &relay = config.relays[i];
        bool hold = relay.holdOnCommsLoss;
        for (uint8_t h = 0; h < holdCount && !hold; h++) {
            hold = strcmp(holdKeys[h], relay.key) == 0;
        }
        if (hold) {
            continue;
        }
        if (_levels[i] != relay.safeState) {
            set(config, relay.key, relay.safeState);
        }
    }
}
