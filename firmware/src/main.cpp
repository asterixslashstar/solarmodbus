// solarmodbus ESP8266 bridge: one build, every supported device.
//
// The device type is configuration, not a compile flag. The MQTT contract is the
// one the Python poller uses, so Home Assistant entities, dashboards and
// automations do not change when the host is removed. Rules run here, locally,
// because a Home Assistant automation cannot fire when the broker or the host is
// down and a battery that keeps feeding an inverter through an outage is the
// failure this exists to prevent.
//
// Order of work in loop(): read -> publish -> rules -> failsafe. The failsafe
// gets the final word, exactly as in poller.py, so a rule that wants to ride
// through a blind spell has to say so with on_stale: hold.
#include <Arduino.h>
#include <PubSubClient.h>
#include <Wire.h>
#include <ESP8266WiFi.h>
#include <WiFiClient.h>

#include "config.h"
#include "discovery.h"
#include "modbus.h"
#include "regmap.h"
#include "relay.h"
#include "rules.h"
#include "sensors.h"

#define MQTT_PACKET_SIZE 1024

// Largest register count of any shipped map (MidNite Classic, 32). A map with
// more is truncated by sweepProfile rather than overflowing the stack, and the
// truncation is visible on the console.
#define MAX_READINGS 40

static Config cfg;
static WiFiClient wifiClient;
static PubSubClient mqtt(wifiClient);
static RelayOutputs relays;
static AdcFrontEnd adc;
static ModbusRtu bus;

static DeviceType resolved = DEV_UNKNOWN;
static const ModbusProfile *profile = nullptr;
static uint8_t adcAddress = 0;
static bool deviceOnline = false;
static bool brokerOnline = false;
static uint32_t lastBrokerPingMs = 0;
static uint32_t lastPollMs = 0;
static uint32_t lastWifiAttemptMs = 0;
static uint8_t consecutiveSweepFailures = 0;
// What was last written to the device availability topic: -1 nothing, 0
// offline, 1 online. Transitions only, like DeviceRuntime.published_availability
// on the host, so a poll that changes nothing does not cost a retained publish.
static int8_t publishedDeviceAvailability = -1;

// --- small helpers -----------------------------------------------------------

static void logLine(const char *text) {
    Serial.println(text);
}

static void logKeyValue(const char *label, const char *value) {
    Serial.printf("%s: %s\n", label, value);
}

static void publishText(const char *topic, const char *payload, bool retained) {
    mqtt.publish(topic, (const uint8_t *)payload, strlen(payload), retained);
}

static void publishFloat(const char *topic, float value, bool retained) {
    // Two decimals is the resolution that matters for volts and amps, and it
    // keeps the payload short on a device with ~40 kB of heap.
    char buf[24];
    snprintf(buf, sizeof(buf), "%.2f", value);
    publishText(topic, buf, retained);
}

static void publishAvailability(bool online) {
    const int8_t desired = online ? 1 : 0;
    if (publishedDeviceAvailability == desired) {
        return;
    }
    publishedDeviceAvailability = desired;
    char topic[128];
    topicAvailability(cfg, topic, sizeof(topic));
    publishText(topic, online ? Discovery::ONLINE : Discovery::OFFLINE, true);
}

// --- device resolution -------------------------------------------------------

static bool isI2cType(DeviceType type) {
    return type == DEV_ADS1115 || type == DEV_INA226;
}

static void resolveDeviceType() {
    // Auto-detection covers the I2C types only. A Modbus read that answers tells
    // you something is there, not what it is, and guessing a register map is how
    // you end up writing a set point into an inverter.
    if (isI2cType(cfg.deviceType)) {
        // Declared type: the bus still has to be started and the chip address
        // still has to be found. A declared type pins *which* chip it is, not
        // which of the eight addresses it sits on.
        Wire.begin(cfg.i2cSda, cfg.i2cScl);
        const bool found = cfg.deviceType == DEV_ADS1115
                               ? adc.detectAds1115(cfg.i2cSda, cfg.i2cScl, &adcAddress)
                               : adc.detectIna226(cfg.i2cSda, cfg.i2cScl, &adcAddress);
        resolved = cfg.deviceType;
        if (!found) {
            Serial.println("declared I2C device not found on the bus; publishing nothing");
            resolved = DEV_UNKNOWN;
        }
        return;
    }
    if (cfg.deviceType != DEV_AUTO) {
        resolved = cfg.deviceType;
        return;
    }
    Wire.begin(cfg.i2cSda, cfg.i2cScl);
    if (adc.detectAds1115(cfg.i2cSda, cfg.i2cScl, &adcAddress)) {
        resolved = DEV_ADS1115;
        return;
    }
    if (adc.detectIna226(cfg.i2cSda, cfg.i2cScl, &adcAddress)) {
        resolved = DEV_INA226;
        return;
    }
    resolved = DEV_UNKNOWN;
}

static void applyProfileDefaults() {
    if (profile == nullptr) {
        return;
    }
    if (cfg.serial.baudrate == 0) {
        cfg.serial.baudrate = profile->baudrate;
    }
    if (cfg.serial.slave == 0) {
        cfg.serial.slave = profile->slave;
    }
    // A map's own poll floor wins if it is longer than the configured interval:
    // Rover 40A units are reported to freeze under aggressive polling.
    if (cfg.pollIntervalMs < profile->minPollMs) {
        cfg.pollIntervalMs = (uint16_t)profile->minPollMs;
    }
}

// --- reading -----------------------------------------------------------------

// Exponential backoff after repeated failures, capped at 5 minutes, exactly like
// DeviceRuntime.backoff_interval on the host: a device that has stopped answering
// is polled less often, not hammered. The floor still applies, so a backed-off
// Rover never gets polled faster than its own map allows.
static uint32_t pollIntervalMs() {
    uint32_t interval = cfg.pollIntervalMs;
    const uint8_t failures = consecutiveSweepFailures;
    if (failures == 0) {
        return interval;
    }
    for (uint8_t i = 0; i < failures && i < 6; i++) {
        interval *= 2;
    }
    const uint32_t cap = 300000UL;
    return interval > cap ? cap : interval;
}

// Reads one sweep into `readings`. The ADC path synthesises the same register
// keys a Modbus driver would, so the rules and the HA entities do not care which
// transport produced the number.
static uint8_t readSweep(Reading *readings, uint8_t capacity) {
    if (profile != nullptr) {
        const uint8_t count = sweepProfile(*profile, bus, readings, capacity);
        if (count > 0) {
            consecutiveSweepFailures = 0;
            deviceOnline = true;
        } else {
            consecutiveSweepFailures++;
            if (consecutiveSweepFailures >= 3) {
                deviceOnline = false;
            }
        }
        return count;
    }

    // Two passes: a common-positive panel channel needs the battery reading, and
    // the channel order in config.json must not decide whether it gets one.
    float volts[MAX_CHANNELS];
    bool valid[MAX_CHANNELS] = {false};
    bool any = false;
    for (uint8_t i = 0; i < cfg.channelCount; i++) {
        if (resolved == DEV_ADS1115) {
            if (adc.readAds1115(adcAddress, cfg.channels[i], &volts[i])) {
                valid[i] = true;
                any = true;
            }
        } else if (resolved == DEV_INA226) {
            // The INA226 has one bus register and one shunt register, so the
            // channel list selects *which quantity* each key publishes rather
            // than a multiplexer input.
            const bool wantsShunt = strcmp(cfg.channels[i].key, KEY_SHUNT_VOLTAGE_MV) == 0;
            const bool ok = wantsShunt ? adc.readIna226ShuntMillivolts(adcAddress, &volts[i])
                                       : adc.readIna226Bus(adcAddress, &volts[i]);
            if (ok) {
                valid[i] = true;
                any = true;
            }
        }
    }

    float battery = 0;
    bool haveBattery = false;
    for (uint8_t i = 0; i < cfg.channelCount; i++) {
        if (valid[i] && strcmp(cfg.channels[i].key, KEY_BATTERY_VOLTAGE) == 0) {
            battery = volts[i];
            haveBattery = true;
        }
    }

    uint8_t count = 0;
    for (uint8_t i = 0; i < cfg.channelCount && count < capacity; i++) {
        if (!valid[i]) {
            continue;
        }
        float value = volts[i];
        if (cfg.channels[i].commonPositive) {
            // Panel voltage on a common-positive controller is V_batt - V_PV-.
            // The PV- channel is biased to 3.3 V so the ADC pin stays in range;
            // that offset is already applied by the channel config.
            value = battery - volts[i];
        }
        readings[count].key = cfg.channels[i].key;
        readings[count].value = value;
        count++;
    }

    if (resolved == DEV_ADS1115 && haveBattery) {
        // PWM duty cycle: one instantaneous read bounces between 0 V and
        // -(Voc - Vbatt), so sample a burst and infer the charge stage. The
        // burst has to watch the PV- channel, not whichever one happens to be
        // first in the config.
        uint8_t pvIndex = 0;
        bool havePv = false;
        for (uint8_t i = 0; i < cfg.channelCount; i++) {
            if (cfg.channels[i].commonPositive) {
                pvIndex = i;
                havePv = true;
                break;
            }
        }
        if (havePv) {
            uint8_t stage = 0;
            const uint8_t duty = adc.pwmBurst(adcAddress, cfg.channels[pvIndex], 80, &stage);
            if (count < capacity) {
                readings[count].key = KEY_PWM_DUTY;
                readings[count].value = duty;
                count++;
            }
            if (count < capacity) {
                readings[count].key = KEY_CHARGE_STAGE;
                readings[count].value = stage;
                count++;
            }
        }
    }

    // Same three-failure floor as the Modbus path: one failed I2C read must not
    // mark a working instrument offline and trip the failsafe. A partial sweep
    // (any channel read) counts as healthy.
    if (any) {
        consecutiveSweepFailures = 0;
        deviceOnline = true;
    } else {
        consecutiveSweepFailures++;
        if (consecutiveSweepFailures >= 3) {
            deviceOnline = false;
        }
    }
    return count;
}

static void publishReadings(const Reading *readings, uint8_t count) {
    char topic[160];
    for (uint8_t i = 0; i < count; i++) {
        topicState(cfg, readings[i].key, topic, sizeof(topic));
        // Retained, like the host poller: a HA restart should show the last
        // reading immediately rather than an unknown entity until the next poll.
        // Staleness is what the availability topics are for, not payload
        // retention.
        publishFloat(topic, readings[i].value, true);
    }
}

// --- rules -------------------------------------------------------------------

static void publishRuleStatus() {
    char topic[160];
    char path[96];
    for (uint8_t r = 0; r < cfg.ruleCount; r++) {
        RuleEngine::statusPath(cfg.rules[r], path, sizeof(path));
        topicState(cfg, path, topic, sizeof(topic));
        // The reason verbatim, including empty. The host publishes "" for a rule
        // with no reason; inventing a "-" here would be a third state HA has to
        // special-case.
        publishText(topic, cfg.rules[r].reason, true);
    }
}

static void publishRuleValues() {
    char topic[160];
    char path[96];
    for (uint8_t r = 0; r < cfg.ruleCount; r++) {
        const Rule &rule = cfg.rules[r];
        for (uint8_t s = 0; s < rule.sourceCount; s++) {
            for (uint8_t f = 0; f < 2; f++) {
                snprintf(path, sizeof(path), "rule.%s.%s.%s", rule.key,
                         rule.sources[s].registerKey, f == 0 ? "engage" : "release");
                topicState(cfg, path, topic, sizeof(topic));
                publishFloat(topic, f == 0 ? rule.sources[s].engage : rule.sources[s].release,
                             true);
            }
        }
        snprintf(path, sizeof(path), "rule.%s.%s.enabled", rule.key, rule.output);
        topicState(cfg, path, topic, sizeof(topic));
        publishText(topic, rule.enabled ? "ON" : "OFF", true);
    }
}

static void publishRelayStates() {
    char topic[160];
    for (uint8_t i = 0; i < cfg.relayCount; i++) {
        bool level = false;
        if (relays.level(cfg.relays[i].key, &level)) {
            topicState(cfg, cfg.relays[i].key, topic, sizeof(topic));
            publishText(topic, level ? "ON" : "OFF", true);
        }
    }
}

// rule.<rule>.<register>.<field> - the same dotted key the host uses, so one
// subscribe pattern covers every set point of every rule.
static bool applyRuleCommand(const char *key, const char *payload) {
    if (strncmp(key, "rule.", 5) != 0) {
        return false;
    }
    char copy[96];
    snprintf(copy, sizeof(copy), "%s", key);
    char *parts[4] = {nullptr, nullptr, nullptr, nullptr};
    uint8_t index = 0;
    char *cursor = copy;
    while (index < 4) {
        parts[index++] = cursor;
        char *dot = strchr(cursor, '.');
        if (dot == nullptr) {
            break;
        }
        *dot = '\0';
        cursor = dot + 1;
    }
    if (index != 4 || strcmp(parts[0], "rule") != 0) {
        return true;  // looked like a rule path but is malformed: consumed, not relay-bound
    }
    const char *ruleKey = parts[1];
    const char *registerKey = parts[2];
    const char *field = parts[3];

    for (uint8_t r = 0; r < cfg.ruleCount; r++) {
        Rule &rule = cfg.rules[r];
        if (strcmp(rule.key, ruleKey) != 0) {
            continue;
        }
        bool changed = false;
        if (strcmp(field, "enabled") == 0) {
            changed = RuleEngine::setEnabled(rule, payload);
        } else if (strcmp(field, "engage") == 0 || strcmp(field, "release") == 0) {
            const float value = atof(payload);
            changed = RuleEngine::setPoint(rule, registerKey, strcmp(field, "engage") == 0, value);
            if (!changed) {
                Serial.println("set point rejected: release must stay on the far side of engage");
            }
        }
        if (changed) {
            // Re-publish the number entities so HA shows the real min/max/step,
            // then persist: a reboot must not silently revert a threshold
            // someone tuned last week. Only the rule entities move - the sensors
            // and switches are untouched by a threshold edit.
            publishRuleValues();
            Discovery().publishRules(cfg, resolved, profile, &mqtt);
            Config::persistRuntimeState(cfg);
        }
        return true;
    }
    Serial.println("rule command for unknown rule");
    return true;
}

// The relay a rule owns, if that rule is enabled. A manual switch command that
// fights an enabled rule is an argument between an operator and a state machine
// that the state machine always wins on the next poll, so it is refused with a
// message that names the rule. Disabling the rule is the supported override.
static const char *ruleOwner(const char *key) {
    for (uint8_t r = 0; r < cfg.ruleCount; r++) {
        if (cfg.rules[r].enabled && strcmp(cfg.rules[r].output, key) == 0) {
            return cfg.rules[r].key;
        }
    }
    return nullptr;
}

static void onMqttMessage(char *topic, byte *payload, unsigned int length) {
    char value[64];
    const unsigned int take = length < sizeof(value) - 1 ? length : sizeof(value) - 1;
    memcpy(value, payload, take);
    value[take] = '\0';

    const char *key = strrchr(topic, '/');
    key = (key == nullptr) ? topic : key + 1;

    if (applyRuleCommand(key, value)) {
        return;
    }
    if (const char *owner = ruleOwner(key)) {
        Serial.printf("manual command for %s refused: driven by rule %s. "
                      "Turn that rule off to use the switch by hand.\n", key, owner);
        return;
    }
    if (relays.handleCommand(cfg, key, value) != nullptr) {
        publishRelayStates();
        return;
    }
    Serial.printf("no handler for %s\n", key);
}

// --- connection --------------------------------------------------------------

static bool ensureWifi() {
    if (WiFi.status() == WL_CONNECTED) {
        return true;
    }
    const uint32_t now = millis();
    if (now - lastWifiAttemptMs < 5000) {
        return false;
    }
    lastWifiAttemptMs = now;
    if (cfg.wifi.ssid[0] == '\0') {
        logLine("no wifi ssid configured; running without MQTT");
        return false;
    }
    Serial.printf("connecting to %s\n", cfg.wifi.ssid);
    WiFi.mode(WIFI_STA);
    WiFi.begin(cfg.wifi.ssid, cfg.wifi.password);
    return WiFi.status() == WL_CONNECTED;
}

static bool ensureMqtt() {
    if (mqtt.connected()) {
        return true;
    }
    if (!ensureWifi()) {
        return false;
    }
    char willTopic[128];
    topicProcessAvailability(cfg, willTopic, sizeof(willTopic));
    // One will per connection, and it is the process-level topic: a crashed
    // bridge must show as unavailable rather than as last-known-good forever.
    if (!mqtt.connect(cfg.deviceId, cfg.mqtt.user[0] ? cfg.mqtt.user : nullptr,
                      cfg.mqtt.pass[0] ? cfg.mqtt.pass : nullptr, willTopic, 1, true,
                      Discovery::OFFLINE)) {
        Serial.printf("mqtt connect failed, rc=%d\n", mqtt.state());
        return false;
    }
    // Subscribe to the whole set subtree rather than one topic per key: the rule
    // set points are numerous and their topics depend on the token.
    char filter[192];
    if (cfg.mqtt.commandToken[0] != '\0') {
        snprintf(filter, sizeof(filter), "%s/%s/set/%s/+", cfg.mqtt.root, cfg.deviceId,
                 cfg.mqtt.commandToken);
    } else {
        snprintf(filter, sizeof(filter), "%s/%s/set/+", cfg.mqtt.root, cfg.deviceId);
    }
    mqtt.subscribe(filter, 1);
    // The will only says what happens when this connection dies; it says nothing
    // about the connection being alive. Without this publish, the retained
    // `offline` from the previous drop stays in the broker forever and every
    // entity of every device sits unavailable after the first reconnect. Mirrors
    // set_process_availability(True) in poller.start.
    publishText(willTopic, Discovery::ONLINE, true);
    Serial.println("mqtt connected");
    return true;
}

// --- setup / loop ------------------------------------------------------------

void setup() {
    Serial.begin(115200);
    delay(200);
    Serial.println();
    Serial.println("solarmodbus esp8266");

    const bool ok = Config::load(&cfg);
    if (!ok) {
        Serial.printf("config: %s\n", cfg.error);
    }
    logKeyValue("device_id", cfg.deviceId);
    logKeyValue("device_type", deviceTypeName(cfg.deviceType));

    // A file that is missing or unparseable still leaves a working device on
    // defaults, which is what usingDefaults means. A file that parsed but failed
    // validation is different: it names two relays on one GPIO, or a rule that
    // drives nothing. Starting those outputs is a hardware fault, so the relays
    // stay uninitialised and the device publishes availability only.
    const bool relaysSafe = ok || cfg.usingDefaults;
    if (!relaysSafe) {
        Serial.println("config invalid: relay outputs left disabled. Fix config.json and reboot.");
    } else {
        relays.begin(cfg);
    }
    resolveDeviceType();
    logKeyValue("resolved", deviceTypeName(resolved));

    if (resolved != DEV_ADS1115 && resolved != DEV_INA226 && resolved != DEV_UNKNOWN) {
        // Every serial type resolves to a generated profile; the map id is the
        // device-type name, which is why the two lists cannot drift apart.
        profile = findModbusProfile(deviceTypeName(resolved));
        if (profile == nullptr) {
            Serial.println("no generated profile for that device type");
        } else {
            applyProfileDefaults();
            bus.begin(cfg.modbusTx, cfg.modbusRx, cfg.serial.baudrate, cfg.serial.slave);
            Serial.printf("modbus %s slave %u at %lu\n", profile->id, cfg.serial.slave,
                          (unsigned long)cfg.serial.baudrate);
        }
    } else if (resolved == DEV_UNKNOWN) {
        Serial.println("no device detected and none declared; publishing availability only");
    }

    mqtt.setBufferSize(MQTT_PACKET_SIZE);
    mqtt.setServer(cfg.mqtt.host, cfg.mqtt.port);
    mqtt.setCallback(onMqttMessage);
    mqtt.setKeepAlive(30);

    if (ensureMqtt()) {
        brokerOnline = true;
        lastBrokerPingMs = millis();
        const uint8_t entities = Discovery().publish(cfg, resolved, profile, &mqtt);
        Serial.printf("published %u discovery configs\n", entities);
        publishRuleValues();
        publishRelayStates();
        publishAvailability(deviceOnline);
    }
}

void loop() {
    const uint32_t now = millis();

    if (ensureMqtt()) {
        if (!brokerOnline) {
            brokerOnline = true;
            // A broker restart clears retained messages, so the next
            // availability publish has to go out even if the state never changed.
            publishedDeviceAvailability = -1;
            Serial.println("broker back");
            publishAvailability(deviceOnline);
        }
        lastBrokerPingMs = now;
        mqtt.loop();
    } else if (brokerOnline) {
        brokerOnline = false;
        Serial.println("broker lost");
    }

    // The instrument going quiet always triggers the failsafe, exactly as in
    // poller.py. Losing the broker does not by itself: the rules still have
    // fresh local readings and keep deciding, so a WiFi outage must not cut a
    // load the rules currently want on. Opt in with mqtt.failsafe_after.
    const bool brokerHealthy =
        cfg.mqtt.failsafeAfterSeconds == 0 ||
        (brokerOnline && now - lastBrokerPingMs < (uint32_t)cfg.mqtt.failsafeAfterSeconds * 1000UL);

    if (now - lastPollMs < pollIntervalMs()) {
        // Debounce windows are measured on the clock, so a verdict can mature
        // between polls. settle() is what applies it.
        for (uint8_t r = 0; r < cfg.ruleCount; r++) {
            if (RuleEngine::settle(cfg.rules[r], now)) {
                relays.set(cfg, cfg.rules[r].output, cfg.rules[r].applied == 1);
                publishRelayStates();
            }
        }
        mqtt.loop();
        delay(20);
        return;
    }
    lastPollMs = now;

    Reading readings[MAX_READINGS];
    const uint8_t count = readSweep(readings, MAX_READINGS);
    if (brokerOnline) {
        publishAvailability(deviceOnline);
        publishReadings(readings, count);
    }

    for (uint8_t r = 0; r < cfg.ruleCount; r++) {
        const bool changed =
            RuleEngine::evaluate(cfg.rules[r], readings, count, deviceOnline, now);
        if (changed) {
            relays.set(cfg, cfg.rules[r].output, cfg.rules[r].applied == 1);
        }
    }
    publishRuleStatus();

    const char *holdKeys[MAX_RULES];
    uint8_t holdCount = 0;
    for (uint8_t r = 0; r < cfg.ruleCount; r++) {
        if (cfg.rules[r].onStale == STALE_HOLD) {
            holdKeys[holdCount++] = cfg.rules[r].output;
        }
    }
    relays.applyFailsafe(cfg, deviceOnline && brokerHealthy, holdKeys, holdCount);
    publishRelayStates();
}
