#include <PubSubClient.h>
#include <ArduinoJson.h>
#include "discovery.h"

const char *Discovery::ONLINE = "online";
const char *Discovery::OFFLINE = "offline";

void topicAvailability(const Config &c, char *out, size_t size) {
    snprintf(out, size, "%s/%s/availability", c.mqtt.root, c.deviceId);
}

void topicProcessAvailability(const Config &c, char *out, size_t size) {
    snprintf(out, size, "%s/_process/availability", c.mqtt.root);
}

void topicState(const Config &c, const char *key, char *out, size_t size) {
    snprintf(out, size, "%s/%s/state/%s", c.mqtt.root, c.deviceId, key);
}

void topicCommand(const Config &c, const char *key, char *out, size_t size) {
    if (c.mqtt.commandToken[0] != '\0') {
        snprintf(out, size, "%s/%s/set/%s/%s", c.mqtt.root, c.deviceId, c.mqtt.commandToken, key);
    } else {
        snprintf(out, size, "%s/%s/set/%s", c.mqtt.root, c.deviceId, key);
    }
}

void topicConfig(const Config &c, const char *component, const char *objectId, char *out,
                 size_t size) {
    // HA's discovery topic matcher allows only [A-Za-z0-9_-] in the object id, so
    // a dotted rule path has to be flattened here. The state and command topics
    // keep the dotted key (HA reads those from the payload), and unique_id is
    // unchanged, so the entity id does not move.
    char flat[128];
    size_t o = 0;
    for (size_t i = 0; objectId[i] != '\0' && o + 1 < sizeof(flat); i++) {
        flat[o++] = objectId[i] == '.' ? '-' : objectId[i];
    }
    flat[o] = '\0';
    snprintf(out, size, "%s/%s/%s/%s/config", c.mqtt.discoveryPrefix, component, c.deviceId,
             flat);
}

// --- payload building -------------------------------------------------------
// StaticJsonDocument is reused rather than constructed per entity: the ESP8266
// has ~40 kB of free heap and a per-entity allocation churns it.

static const size_t DOC_SIZE = 1024;

static void addAvailability(StaticJsonDocument<DOC_SIZE> &doc, const Config &c) {
    JsonArray availability = doc.createNestedArray("availability");
    char topic[128];
    topicAvailability(c, topic, sizeof(topic));
    JsonObject device = availability.createNestedObject();
    device["topic"] = topic;
    device["payload_available"] = Discovery::ONLINE;
    device["payload_not_available"] = Discovery::OFFLINE;
    topicProcessAvailability(c, topic, sizeof(topic));
    JsonObject process = availability.createNestedObject();
    process["topic"] = topic;
    process["payload_available"] = Discovery::ONLINE;
    process["payload_not_available"] = Discovery::OFFLINE;
    // Either one going offline marks the entity unavailable: the device topic
    // covers a dead instrument, the process topic covers this firmware's LWT.
    doc["availability_mode"] = "all";
}

static void addDeviceBlock(StaticJsonDocument<DOC_SIZE> &doc, const Config &c,
                           const ModbusProfile *profile, DeviceType resolved) {
    JsonObject device = doc.createNestedObject("device");
    JsonArray ids = device.createNestedArray("identifiers");
    ids.add(c.deviceId);
    device["name"] = c.deviceName;
    if (profile != nullptr) {
        device["manufacturer"] = profile->manufacturer;
        device["model"] = profile->model;
    } else {
        device["manufacturer"] = "solarmodbus";
        device["model"] = deviceTypeName(resolved);
    }
}

static bool publishPayload(StaticJsonDocument<DOC_SIZE> &doc, const char *topic,
                           PubSubClient *client) {
    char buf[DOC_SIZE];
    const size_t len = serializeJson(doc, buf);
    if (len == 0 || len >= sizeof(buf)) {
        return false;
    }
    return client->publish(topic, (const uint8_t *)buf, len, true);
}

// Mirrors _rule_name() on the host: each part has underscores turned into
// spaces and each word capitalised, so the entity name is identical whichever
// half of the project created it.
static void ruleLabel(const char *a, const char *b, const char *c, char *out, size_t size) {
    size_t o = 0;
    const char *parts[3] = {a, b, c};
    for (uint8_t p = 0; p < 3; p++) {
        if (p > 0 && o + 1 < size) {
            out[o++] = ' ';
        }
        bool cap = true;
        for (const char *it = parts[p]; *it != '\0' && o + 1 < size; ++it) {
            if (*it == '_') {
                out[o++] = ' ';
                cap = true;
                continue;
            }
            out[o++] = cap ? (char)toupper((unsigned char)*it) : *it;
            cap = false;
        }
    }
    out[o] = '\0';
}

// The unit a rule threshold is measured in, taken from the register it watches.
// Without it the HA number entity is a bare figure and an operator has to
// remember whether 12.6 means volts or something else.
static const char *unitForRegister(const Config &config, const ModbusProfile *profile,
                                   const char *key) {
    if (profile != nullptr) {
        for (uint8_t i = 0; i < profile->regCount; i++) {
            if (strcmp(profile->regs[i].key, key) == 0) {
                return profile->regs[i].unit;
            }
        }
        return "";
    }
    for (uint8_t i = 0; i < config.channelCount; i++) {
        if (strcmp(config.channels[i].key, key) == 0) {
            return "V";  // the ADC path publishes volts
        }
    }
    return "";
}

static void titleCase(const char *key, char *out, size_t size) {
    size_t o = 0;
    bool cap = true;
    for (size_t i = 0; key[i] != '\0' && o + 1 < size; i++) {
        const char ch = key[i];
        if (ch == '_') {
            out[o++] = ' ';
            cap = true;
            continue;
        }
        out[o++] = cap ? (char)toupper((unsigned char)ch) : ch;
        cap = false;
    }
    out[o] = '\0';
}

static uint8_t publishRuleEntities(const Config &config, DeviceType resolved,
                                   const ModbusProfile *profile, PubSubClient *client);

uint8_t Discovery::publish(const Config &config, DeviceType resolved,
                           const ModbusProfile *profile, PubSubClient *client) {
    uint8_t count = 0;
    char topic[160];
    char unique[176];
    char label[96];

    // --- sensors -------------------------------------------------------------
    if (profile != nullptr) {
        for (uint8_t i = 0; i < profile->regCount; i++) {
            const RegEntry &reg = profile->regs[i];
            StaticJsonDocument<DOC_SIZE> doc;
            titleCase(reg.key, label, sizeof(label));
            doc["name"] = label;
            snprintf(unique, sizeof(unique), "%s-%s", config.deviceId, reg.key);
            doc["unique_id"] = unique;
            char state[128];
            topicState(config, reg.key, state, sizeof(state));
            doc["state_topic"] = state;
            addAvailability(doc, config);
            if (reg.unit[0] != '\0') {
                doc["unit_of_measurement"] = reg.unit;
            }
            if (reg.deviceClass[0] != '\0') {
                doc["device_class"] = reg.deviceClass;
                // Straight from the map: a cumulative class with "measurement"
                // makes the entity unusable in HA, so the map declares the pair.
                doc["state_class"] = reg.stateClass;
            }
            if (reg.unverified) {
                // Flag unconfirmed registers visually instead of hiding them: a
                // wrong scale factor is more dangerous invisible than marked.
                doc["icon"] = "mdi:help-circle";
            }
            addDeviceBlock(doc, config, profile, resolved);
            topicConfig(config, "sensor", reg.key, topic, sizeof(topic));
            if (publishPayload(doc, topic, client)) {
                count++;
            }
        }
    } else {
        // ADC-backed device: the channel keys are the entity list.
        for (uint8_t i = 0; i < config.channelCount; i++) {
            const char *key = config.channels[i].key;
            StaticJsonDocument<DOC_SIZE> doc;
            titleCase(key, label, sizeof(label));
            doc["name"] = label;
            snprintf(unique, sizeof(unique), "%s-%s", config.deviceId, key);
            doc["unique_id"] = unique;
            char state[128];
            topicState(config, key, state, sizeof(state));
            doc["state_topic"] = state;
            addAvailability(doc, config);
            doc["unit_of_measurement"] = "V";
            doc["device_class"] = "voltage";
            doc["state_class"] = "measurement";
            addDeviceBlock(doc, config, profile, resolved);
            topicConfig(config, "sensor", key, topic, sizeof(topic));
            if (publishPayload(doc, topic, client)) {
                count++;
            }
        }
    }

    // --- connection binary sensor -------------------------------------------
    {
        StaticJsonDocument<DOC_SIZE> doc;
        doc["name"] = "Connection";
        snprintf(unique, sizeof(unique), "%s-connection", config.deviceId);
        doc["unique_id"] = unique;
        char avail[128];
        topicAvailability(config, avail, sizeof(avail));
        doc["state_topic"] = avail;
        doc["payload_on"] = Discovery::ONLINE;
        doc["payload_off"] = Discovery::OFFLINE;
        doc["device_class"] = "problem";
        doc["entity_category"] = "diagnostic";
        addDeviceBlock(doc, config, profile, resolved);
        topicConfig(config, "binary_sensor", "connection", topic, sizeof(topic));
        if (publishPayload(doc, topic, client)) {
            count++;
        }
    }

    // --- relay switches ------------------------------------------------------
    for (uint8_t i = 0; i < config.relayCount; i++) {
        StaticJsonDocument<DOC_SIZE> doc;
        titleCase(config.relays[i].key, label, sizeof(label));
        doc["name"] = label;
        snprintf(unique, sizeof(unique), "%s-%s", config.deviceId, config.relays[i].key);
        doc["unique_id"] = unique;
        char state[128], command[160];
        topicState(config, config.relays[i].key, state, sizeof(state));
        topicCommand(config, config.relays[i].key, command, sizeof(command));
        doc["state_topic"] = state;
        doc["command_topic"] = command;
        doc["payload_on"] = "ON";
        doc["payload_off"] = "OFF";
        doc["state_on"] = "ON";
        doc["state_off"] = "OFF";
        // Optimistic entities lie about the real coil state when the bridge is
        // unreachable, so the firmware echoes the actual level back.
        doc["optimistic"] = false;
        addAvailability(doc, config);
        addDeviceBlock(doc, config, profile, resolved);
        topicConfig(config, "switch", config.relays[i].key, topic, sizeof(topic));
        if (publishPayload(doc, topic, client)) {
            count++;
        }
    }

    count += publishRuleEntities(config, resolved, profile, client);
    return count;
}

uint8_t Discovery::publishRules(const Config &config, DeviceType resolved,
                                const ModbusProfile *profile, PubSubClient *client) {
    return publishRuleEntities(config, resolved, profile, client);
}

// --- rule set points ---------------------------------------------------------
// Split out so a set-point edit can republish just these (see publishRules).

static uint8_t publishRuleEntities(const Config &config, DeviceType resolved,
                                   const ModbusProfile *profile, PubSubClient *client) {
    uint8_t count = 0;
    char topic[160];
    char unique[176];
    char label[96];

    // Always published: an operator needs to be able to move a threshold
    // without reflashing, and a rule whose set points are invisible is a rule
    // nobody can tune.
    for (uint8_t r = 0; r < config.ruleCount; r++) {
        const Rule &rule = config.rules[r];
        for (uint8_t s = 0; s < rule.sourceCount; s++) {
            for (uint8_t f = 0; f < 2; f++) {
                const char *field = f == 0 ? "engage" : "release";
                char path[96];
                snprintf(path, sizeof(path), "rule.%s.%s.%s", rule.key,
                         rule.sources[s].registerKey, field);
                StaticJsonDocument<DOC_SIZE> doc;
                ruleLabel(rule.key, rule.sources[s].registerKey, field, label, sizeof(label));
                doc["name"] = label;
                snprintf(unique, sizeof(unique), "%s-%s", config.deviceId, path);
                doc["unique_id"] = unique;
                char state[160], command[192];
                topicState(config, path, state, sizeof(state));
                topicCommand(config, path, command, sizeof(command));
                doc["state_topic"] = state;
                doc["command_topic"] = command;
                // Explicit min/max/step: HA's MQTT number defaults to 0-100, so
                // a 48 V battery threshold would be uneditable without them.
                doc["entity_category"] = "config";
                doc["min"] = rule.sources[s].minimum;
                doc["max"] = rule.sources[s].maximum;
                doc["step"] = rule.sources[s].step;
                const char *unit = unitForRegister(config, profile, rule.sources[s].registerKey);
                if (unit[0] != '\0') {
                    doc["unit_of_measurement"] = unit;
                }
                addAvailability(doc, config);
                addDeviceBlock(doc, config, profile, resolved);
                topicConfig(config, "number", path, topic, sizeof(topic));
                if (publishPayload(doc, topic, client)) {
                    count++;
                }
            }
        }

        char enabledPath[96];
        snprintf(enabledPath, sizeof(enabledPath), "rule.%s.%s.enabled", rule.key, rule.output);
        {
            StaticJsonDocument<DOC_SIZE> doc;
            ruleLabel(rule.key, "rule", "enabled", label, sizeof(label));
            doc["name"] = label;
            snprintf(unique, sizeof(unique), "%s-%s", config.deviceId, enabledPath);
            doc["unique_id"] = unique;
            char state[160], command[192];
            topicState(config, enabledPath, state, sizeof(state));
            topicCommand(config, enabledPath, command, sizeof(command));
            doc["state_topic"] = state;
            doc["command_topic"] = command;
            doc["payload_on"] = "ON";
            doc["payload_off"] = "OFF";
            doc["state_on"] = "ON";
            doc["state_off"] = "OFF";
            doc["optimistic"] = false;
            doc["icon"] = "mdi:shield-check";
            doc["entity_category"] = "config";
            addAvailability(doc, config);
            addDeviceBlock(doc, config, profile, resolved);
            topicConfig(config, "switch", enabledPath, topic, sizeof(topic));
            if (publishPayload(doc, topic, client)) {
                count++;
            }
        }

        char statusPath[96];
        RuleEngine::statusPath(rule, statusPath, sizeof(statusPath));
        {
            StaticJsonDocument<DOC_SIZE> doc;
            ruleLabel(rule.key, "rule", "state", label, sizeof(label));
            doc["name"] = label;
            snprintf(unique, sizeof(unique), "%s-%s", config.deviceId, statusPath);
            doc["unique_id"] = unique;
            char state[160];
            topicState(config, statusPath, state, sizeof(state));
            doc["state_topic"] = state;
            doc["icon"] = "mdi:state-machine";
            doc["entity_category"] = "diagnostic";
            addAvailability(doc, config);
            addDeviceBlock(doc, config, profile, resolved);
            topicConfig(config, "sensor", statusPath, topic, sizeof(topic));
            if (publishPayload(doc, topic, client)) {
                count++;
            }
        }
    }

    return count;
}
