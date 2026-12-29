// Home Assistant MQTT discovery payloads.
//
// Field-for-field the same shape the Python publisher emits
// (src/solarmodbus/discovery.py), because the point of the shared MQTT contract
// is that swapping the host poller for this device does not change a single HA
// entity id, dashboard card or automation.
#pragma once

#include <Arduino.h>
#include "config.h"
#include "regmap.h"

class PubSubClient;

// Topic helpers, mirroring MqttSettings on the host. Kept as free functions over
// the config so a topic is always built from the same root the discovery
// payloads name.
void topicAvailability(const Config &c, char *out, size_t size);
void topicProcessAvailability(const Config &c, char *out, size_t size);
void topicState(const Config &c, const char *key, char *out, size_t size);
// Command topic. With a command token set it becomes a path segment, exactly as
// MqttSettings.command_topic does; HA embeds the token in the discovery payload,
// so the dashboard keeps working while a stranger on the WiFi cannot publish.
void topicCommand(const Config &c, const char *key, char *out, size_t size);
void topicConfig(const Config &c, const char *component, const char *objectId, char *out,
                 size_t size);

class Discovery {
public:
    // Publishes every entity for the device. Returns the count.
    uint8_t publish(const Config &config, DeviceType resolved, const ModbusProfile *profile,
                    PubSubClient *client);

    // Publishes only the rule entities. A set-point edit changes the min/max/step
    // of the rule number entities and nothing else, and republishing the whole
    // device for one slider nudge is ~40 retained publishes on a MidNite map.
    // Mirrors publish_rule_config() on the host.
    uint8_t publishRules(const Config &config, DeviceType resolved,
                         const ModbusProfile *profile, PubSubClient *client);

    static const char *ONLINE;
    static const char *OFFLINE;
};
