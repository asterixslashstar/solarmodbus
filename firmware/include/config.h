// Runtime configuration, loaded from config.json on LittleFS.
//
// One firmware build serves every supported device: the device type is data.
// Auto-detection covers the I2C types only (an I2C probe plus a chip-ID read
// cannot be wrong); the Modbus types must be declared, because a Modbus read
// that answers tells you something is there, not what it is. Guessing a
// register map is how you end up writing a set point into an inverter.
//
// The JSON keys deliberately match config.example.yaml on the host, so the same
// mental model applies to both halves of the project.
#pragma once

#include <Arduino.h>
#include "rules.h"

enum DeviceType : uint8_t {
    DEV_AUTO = 0,     // resolve by probing I2C
    DEV_ADS1115,      // generic PWM controller via an external ADC
    DEV_INA226,       // bus voltage (+ current with a shunt)
    DEV_RENOGY_ROVER,
    DEV_POWMR_HVM,
    DEV_MIDNITE_CLASSIC,
    // An ADC bridge that presents its measurements as a Modbus register file
    // (registers/pwm_adc.json). Read exactly like a real instrument.
    DEV_PWM_ADC,
    DEV_UNKNOWN,
};

const char *deviceTypeName(DeviceType type);
DeviceType deviceTypeFromName(const char *name);

// Serial settings for the Modbus types. Defaults come from the generated
// profile, so a config only has to name the device type unless it needs to
// override the slave address.
struct BusSerialConfig {
    uint32_t baudrate = 0;   // 0 = take it from the profile
    uint8_t slave = 0;       // 0 = take it from the profile
};

struct RelayConfig {
    uint8_t pin = 0;         // GPIO
    bool activeLow = true;   // most opto relay modules are active-low
    bool safeState = false;  // level to force when the broker is lost
    bool holdOnCommsLoss = false;
    bool initialState = false;
    char key[24] = "relay_1";
};

struct AdcChannelConfig {
    uint8_t mux = 0;         // ADS1115 input: 0..3 (AIN0..AIN3)
    float fsr = 4.096f;      // full-scale range for the PGA setting, volts
    // Scaling applied to every reading of this channel:
    //
    //     v_channel = v_adc * ratio + bias
    //
    // `bias` is added *after* the divider ratio, in channel volts, so it is not
    // the voltage an operator measures at the bottom of the divider. A divider
    // whose bottom is biased to Vbias with ratio r needs
    //
    //     bias = Vbias * (1 - r)
    //
    // e.g. a 3.3 V bias with ratio 5 is bias = -13.2, not 3.3. The bias exists
    // because a common-positive controller drives PV- to about -(Voc - Vbatt)
    // when the PWM MOSFET is off, and the ADC pin cannot go below ground.
    // These numbers are per-build hardware and stay UNVERIFIED until measured
    // with a multimeter: measure the pin voltage in both PWM states, then solve
    // for ratio and bias from those two numbers.
    float ratio = 1.0f;
    float bias = 0.0f;
    char key[24] = "battery_voltage";  // register key this channel publishes
    // PV- channel on a common-positive controller: panel voltage is published
    // as v_batt - v_pv_minus.
    bool commonPositive = false;
};

struct WifiConfig {
    char ssid[33] = "";
    char password[65] = "";
};

struct MqttConfig {
    char host[64] = "127.0.0.1";
    uint16_t port = 1883;
    char user[32] = "";
    char pass[65] = "";
    char root[32] = "solar";
    char discoveryPrefix[32] = "homeassistant";
    // Gate for write commands, mirroring the host app: with a token set, the
    // command topic carries it as a path segment
    // (<root>/<device>/set/<token>/<key>), exactly like MqttSettings.command_topic
    // on the host. A gate, not authentication - the token is visible in the
    // retained discovery payloads. Broker auth + TLS is the boundary
    // (docs/MQTT-AUTH.md).
    char commandToken[32] = "";
    // Broker-loss seconds before relays go to their safe state. 0 (the default)
    // means broker loss alone never forces anything, which is what the host
    // poller does: the rules run locally and keep deciding from fresh readings,
    // so a WiFi or broker outage must not cut a diverter that is protecting the
    // battery from overcharge. Set it non-zero to fail safe when the device
    // becomes unwatchable - sensible for an inverter whose safe state is OFF,
    // wrong for a dump load whose safe state is ON.
    uint16_t failsafeAfterSeconds = 0;
};

#define MAX_CHANNELS 4
#define MAX_RELAYS 2
#define MAX_RULES 4

struct Config {
    DeviceType deviceType = DEV_AUTO;
    char deviceId[32] = "solar1";
    char deviceName[48] = "Solar";
    uint16_t pollIntervalMs = 10000;

    WifiConfig wifi;
    MqttConfig mqtt;
    BusSerialConfig serial;

    // I2C on NodeMCU: D1 = GPIO5 (SCL), D2 = GPIO4 (SDA). Deliberately not
    // GPIO15 or GPIO12, which are boot-mode pins.
    uint8_t i2cSda = 4;
    uint8_t i2cScl = 5;
    // Modbus on SoftwareSerial: D7 = GPIO13 (TX), D5 = GPIO14 (RX).
    uint8_t modbusTx = 13;
    uint8_t modbusRx = 14;

    AdcChannelConfig channels[MAX_CHANNELS];
    uint8_t channelCount = 0;

    RelayConfig relays[MAX_RELAYS];
    uint8_t relayCount = 0;

    // Rules live here rather than in a separate structure so the parsed config
    // and the live engine state are the same object: set points arrive over
    // MQTT, mutate these, and get persisted back to LittleFS.
    Rule rules[MAX_RULES];
    uint8_t ruleCount = 0;

    // Set by load(): the file was missing or unparseable, so defaults are in
    // use. The device still publishes, and says so, rather than sitting quiet.
    bool usingDefaults = false;
    char error[160] = "";

    // Fills `config` and returns whether it parsed cleanly; on failure the
    // defaults plus `error` are left in place. Not returned by value: this
    // struct is ~4 kB and the ESP8266 stack is small enough that a second copy
    // on it risks colliding with the heap.
    static bool load(Config *config);

    // Set points changed over MQTT go to state.json, never back into
    // config.json: the config file is the operator's, and rewriting it from a
    // parsed struct would silently drop anything this build does not
    // understand. state.json is merged over config.json at load.
    static bool persistRuntimeState(const Config &config);

    // Cross-field checks the parser cannot do locally: relay keys and pins
    // against each other, rule outputs against the declared relays, and the
    // number-entity bounds. Mirrors what rules_from_dicts + _validate_rules
    // enforce on the host, so the same bad config fails the same way on both
    // halves instead of driving two relays from one GPIO on the device.
    // load() calls it after merging state.json; setup() calls it again after
    // applyProfileDefaults if it changes anything that participates.
    static bool validate(Config &config);
};
