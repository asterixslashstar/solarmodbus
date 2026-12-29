#include <LittleFS.h>
#include <ArduinoJson.h>
#include "config.h"
#include "regmap.h"

#define CONFIG_FILE "/config.json"
#define STATE_FILE "/state.json"

const char *deviceTypeName(DeviceType type) {
    switch (type) {
        case DEV_AUTO: return "auto";
        case DEV_ADS1115: return "ads1115";
        case DEV_INA226: return "ina226";
        case DEV_RENOGY_ROVER: return "renogy_rover";
        case DEV_POWMR_HVM: return "powmr_hvm";
        case DEV_MIDNITE_CLASSIC: return "midnite_classic";
        case DEV_PWM_ADC: return "pwm_adc";
        default: return "unknown";
    }
}

DeviceType deviceTypeFromName(const char *name) {
    if (strcasecmp(name, "auto") == 0) return DEV_AUTO;
    if (strcasecmp(name, "ads1115") == 0) return DEV_ADS1115;
    if (strcasecmp(name, "ina226") == 0) return DEV_INA226;
    if (strcasecmp(name, "renogy_rover") == 0) return DEV_RENOGY_ROVER;
    if (strcasecmp(name, "renogy") == 0) return DEV_RENOGY_ROVER;
    if (strcasecmp(name, "powmr_hvm") == 0) return DEV_POWMR_HVM;
    if (strcasecmp(name, "powmr") == 0) return DEV_POWMR_HVM;
    if (strcasecmp(name, "midnite_classic") == 0) return DEV_MIDNITE_CLASSIC;
    if (strcasecmp(name, "midnite") == 0) return DEV_MIDNITE_CLASSIC;
    if (strcasecmp(name, "pwm_adc") == 0) return DEV_PWM_ADC;
    return DEV_UNKNOWN;
}

static void copyString(const JsonObject obj, const char *key, char *out, size_t size) {
    const char *value = obj[key];
    if (value != nullptr) {
        snprintf(out, size, "%s", value);
    }
}

static Comparator parseComparator(const char *text) {
    // Anything unrecognised is treated as `above`, which is the common case and
    // the safe one: an unparseable comparator must not flip a rule into watching
    // for undervoltage.
    return (text != nullptr && strcasecmp(text, "below") == 0) ? CMP_BELOW : CMP_ABOVE;
}

static StaleAction parseStale(const char *text) {
    if (text == nullptr) return STALE_OFF;
    if (strcasecmp(text, "hold") == 0) return STALE_HOLD;
    if (strcasecmp(text, "on") == 0) return STALE_ON;
    return STALE_OFF;
}

// Mirrors rule_from_dict + RuleSource.validate: an inverted engage/release pair
// is rejected here rather than allowed to chatter forever.
static bool parseRule(JsonObject data, Rule *rule, char *error, size_t errorSize) {
    copyString(data, "key", rule->key, sizeof(rule->key));
    copyString(data, "output", rule->output, sizeof(rule->output));
    if (rule->key[0] == '\0' || rule->output[0] == '\0') {
        snprintf(error, errorSize, "rule needs both key and output");
        return false;
    }

    JsonArray sources = data["sources"];
    if (sources.isNull() || sources.size() == 0) {
        snprintf(error, errorSize, "rule %s: needs at least one source", rule->key);
        return false;
    }
    if (sources.size() > RULE_MAX_SOURCES) {
        snprintf(error, errorSize, "rule %s: more than %d sources", rule->key, RULE_MAX_SOURCES);
        return false;
    }

    for (JsonObject source : sources) {
        RuleSource &parsed = rule->sources[rule->sourceCount];
        copyString(source, "register", parsed.registerKey, sizeof(parsed.registerKey));
        if (parsed.registerKey[0] == '\0') {
            snprintf(error, errorSize, "rule %s: a source has no register", rule->key);
            return false;
        }
        if (!source["engage"].is<float>() && !source["engage"].is<int>()) {
            snprintf(error, errorSize, "rule %s: %s needs a numeric engage", rule->key,
                     parsed.registerKey);
            return false;
        }
        parsed.engage = source["engage"];
        parsed.comparator = parseComparator(source["comparator"]);
        // Missing release stays NaN so the default hysteresis band applies,
        // exactly like release=None in rules.py.
        parsed.release = source["release"].is<float>() || source["release"].is<int>()
                             ? (float)source["release"]
                             : nanf("");
        if (source["minimum"].is<float>() || source["minimum"].is<int>()) parsed.minimum = source["minimum"];
        if (source["maximum"].is<float>() || source["maximum"].is<int>()) parsed.maximum = source["maximum"];
        if (source["step"].is<float>() || source["step"].is<int>()) parsed.step = source["step"];
        parsed.release = RuleEngine::effectiveRelease(parsed.engage, parsed.release, parsed.comparator);
        if (!RuleEngine::validPair(parsed)) {
            snprintf(error, errorSize,
                     "rule %s: %s release must be %s engage or the output chatters", rule->key,
                     parsed.registerKey, parsed.comparator == CMP_ABOVE ? "below" : "above");
            return false;
        }
        rule->sourceCount++;
    }

    if (data["debounce"].is<float>() || data["debounce"].is<int>()) {
        const float seconds = data["debounce"];
        rule->debounceMs = seconds > 0 ? (uint32_t)(seconds * 1000.0f) : 0;
    }
    rule->onStale = parseStale(data["on_stale"]);
    if (!data["enabled"].isNull()) {
        rule->enabled = data["enabled"];
    }
    return true;
}

static void parseChannel(JsonObject data, AdcChannelConfig *channel) {
    channel->mux = data["mux"] | channel->mux;
    channel->fsr = data["fsr"] | channel->fsr;
    channel->ratio = data["ratio"] | channel->ratio;
    channel->bias = data["bias"] | channel->bias;
    channel->commonPositive = data["common_positive"] | channel->commonPositive;
    copyString(data, "key", channel->key, sizeof(channel->key));
}

static void parseRelay(JsonObject data, RelayConfig *relay) {
    relay->pin = data["pin"] | relay->pin;
    relay->activeLow = data["active_low"] | relay->activeLow;
    relay->safeState = data["safe_state"] | relay->safeState;
    relay->holdOnCommsLoss = data["hold_on_comms_loss"] | relay->holdOnCommsLoss;
    relay->initialState = data["initial_state"] | relay->initialState;
    copyString(data, "key", relay->key, sizeof(relay->key));
}

// state.json holds only what the operator changed at runtime. Applied after
// config.json so a reboot cannot silently revert a tuned threshold.
static void mergeRuntimeState(Config &config) {
    if (!LittleFS.exists(STATE_FILE)) {
        return;
    }
    File file = LittleFS.open(STATE_FILE, "r");
    if (!file) {
        return;
    }
    StaticJsonDocument<2048> doc;
    const DeserializationError err = deserializeJson(doc, file);
    file.close();
    if (err) {
        return;
    }
    JsonArray rules = doc.as<JsonObject>()["rules"];
    for (JsonObject saved : rules) {
        const char *key = saved["key"];
        if (key == nullptr) {
            continue;
        }
        for (uint8_t r = 0; r < config.ruleCount; r++) {
            Rule &rule = config.rules[r];
            if (strcmp(rule.key, key) != 0) {
                continue;
            }
            if (!saved["enabled"].isNull()) {
                rule.enabled = saved["enabled"];
            }
            JsonArray sources = saved["sources"];
            for (JsonObject source : sources) {
                const char *reg = source["register"];
                if (reg == nullptr) {
                    continue;
                }
                // Re-validated: a hand-edited state.json must not be able to
                // create a relay oscillator either.
                const bool isEngage = strcmp(source["field"] | "engage", "engage") == 0;
                RuleEngine::setPoint(rule, reg, isEngage, source["value"]);
            }
        }
    }
}

bool Config::load(Config *configPtr) {
    Config &config = *configPtr;
    const bool ok = true;

    if (!LittleFS.begin()) {
        snprintf(config.error, sizeof(config.error),
                 "LittleFS mount failed; running on defaults");
        config.usingDefaults = true;
        return false;
    }
    if (!LittleFS.exists(CONFIG_FILE)) {
        snprintf(config.error, sizeof(config.error),
                 "%s missing; running on defaults", CONFIG_FILE);
        config.usingDefaults = true;
        return false;
    }

    File file = LittleFS.open(CONFIG_FILE, "r");
    if (!file) {
        snprintf(config.error, sizeof(config.error), "%s could not be opened", CONFIG_FILE);
        config.usingDefaults = true;
        return false;
    }
    StaticJsonDocument<8192> doc;
    const DeserializationError err = deserializeJson(doc, file);
    file.close();
    if (err) {
        snprintf(config.error, sizeof(config.error), "%s is not valid JSON: %s", CONFIG_FILE,
                 err.c_str());
        config.usingDefaults = true;
        return false;
    }

    JsonObject root = doc.as<JsonObject>();
    copyString(root, "device_id", config.deviceId, sizeof(config.deviceId));
    copyString(root, "name", config.deviceName, sizeof(config.deviceName));
    config.pollIntervalMs = root["poll_interval"] | config.pollIntervalMs;

    const char *type = root["device_type"];
    if (type != nullptr) {
        config.deviceType = deviceTypeFromName(type);
        if (config.deviceType == DEV_UNKNOWN) {
            snprintf(config.error, sizeof(config.error), "unknown device_type %s", type);
            return false;
        }
    }

    JsonObject wifi = root["wifi"];
    copyString(wifi, "ssid", config.wifi.ssid, sizeof(config.wifi.ssid));
    copyString(wifi, "password", config.wifi.password, sizeof(config.wifi.password));

    JsonObject mqtt = root["mqtt"];
    copyString(mqtt, "host", config.mqtt.host, sizeof(config.mqtt.host));
    config.mqtt.port = mqtt["port"] | config.mqtt.port;
    copyString(mqtt, "username", config.mqtt.user, sizeof(config.mqtt.user));
    copyString(mqtt, "password", config.mqtt.pass, sizeof(config.mqtt.pass));
    copyString(mqtt, "topic_root", config.mqtt.root, sizeof(config.mqtt.root));
    copyString(mqtt, "discovery_prefix", config.mqtt.discoveryPrefix,
               sizeof(config.mqtt.discoveryPrefix));
    copyString(mqtt, "command_token", config.mqtt.commandToken, sizeof(config.mqtt.commandToken));
    config.mqtt.failsafeAfterSeconds = mqtt["failsafe_after"] | config.mqtt.failsafeAfterSeconds;

    JsonObject serial = root["serial"];
    config.serial.baudrate = serial["baudrate"] | 0;
    config.serial.slave = serial["slave"] | 0;

    config.i2cSda = root["i2c_sda"] | config.i2cSda;
    config.i2cScl = root["i2c_scl"] | config.i2cScl;
    config.modbusTx = root["modbus_tx"] | config.modbusTx;
    config.modbusRx = root["modbus_rx"] | config.modbusRx;

    JsonArray channels = root["channels"];
    for (JsonObject channel : channels) {
        if (config.channelCount >= MAX_CHANNELS) {
            break;
        }
        parseChannel(channel, &config.channels[config.channelCount++]);
    }

    JsonArray relays = root["relays"];
    for (JsonObject relay : relays) {
        if (config.relayCount >= MAX_RELAYS) {
            break;
        }
        parseRelay(relay, &config.relays[config.relayCount++]);
    }

    JsonArray rules = root["rules"];
    for (JsonObject rule : rules) {
        if (config.ruleCount >= MAX_RULES) {
            break;
        }
        Rule &target = config.rules[config.ruleCount];
        if (!parseRule(rule, &target, config.error, sizeof(config.error))) {
            return false;
        }
        config.ruleCount++;
    }

    // A rule that names a relay this device does not have is a typo that would
    // otherwise be invisible: the rule would evaluate and drive nothing.
    for (uint8_t r = 0; r < config.ruleCount; r++) {
        bool found = false;
        for (uint8_t i = 0; i < config.relayCount; i++) {
            found = found || strcmp(config.rules[r].output, config.relays[i].key) == 0;
        }
        if (!found) {
            snprintf(config.error, sizeof(config.error), "rule %s drives unknown output %s",
                     config.rules[r].key, config.rules[r].output);
            return false;
        }
    }

    mergeRuntimeState(config);
    return ok;
}

bool Config::persistRuntimeState(const Config &config) {
    StaticJsonDocument<2048> doc;
    JsonArray rules = doc.createNestedArray("rules");
    for (uint8_t r = 0; r < config.ruleCount; r++) {
        const Rule &rule = config.rules[r];
        JsonObject entry = rules.createNestedObject();
        entry["key"] = rule.key;
        entry["enabled"] = rule.enabled;
        JsonArray sources = entry.createNestedArray("sources");
        for (uint8_t s = 0; s < rule.sourceCount; s++) {
            JsonObject item = sources.createNestedObject();
            item["register"] = rule.sources[s].registerKey;
            item["field"] = "engage";
            item["value"] = rule.sources[s].engage;
            JsonObject release = sources.createNestedObject();
            release["register"] = rule.sources[s].registerKey;
            release["field"] = "release";
            release["value"] = rule.sources[s].release;
        }
    }
    File file = LittleFS.open(STATE_FILE, "w");
    if (!file) {
        return false;
    }
    serializeJson(doc, file);
    file.close();
    return true;
}
