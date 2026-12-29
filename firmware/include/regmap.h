// Register layouts: ADC chips by hand, Modbus profiles generated.
//
// The ADS1115/INA226 blocks are transcribed from the TI data sheets
// (ADS1115 SBAS444, INA226 SBOS547). The Modbus tables at the bottom are
// generated from src/solarmodbus/registers/*.json by firmware/tools/gen_regmap.py,
// which reads the maps through the app's own loader. That is what keeps a scale
// factor from drifting apart in two languages; tests/test_firmware_regmap.py
// fails if the generated header goes stale.
#pragma once

#include <Arduino.h>

// --- ADS1115 -----------------------------------------------------------------
// Four registers selected by an address pointer byte.
#define ADS1115_REG_CONVERT 0x00
#define ADS1115_REG_CONFIG 0x01
#define ADS1115_REG_LO_THRESH 0x02
#define ADS1115_REG_HI_THRESH 0x03

// Config reset value. Reading it back is how the ADS1115 is auto-detected: it
// is the only chip on the bus whose register 0x01 reads 0x8583 after power-up.
#define ADS1115_CONFIG_RESET 0x8583

#define ADS1115_OS_START 0x8000       // write 1 = start a single conversion
// MUX: single-ended inputs.
#define ADS1115_MUX_AIN0_GND 0x4000
#define ADS1115_MUX_AIN1_GND 0x4400
#define ADS1115_MUX_AIN2_GND 0x4800
#define ADS1115_MUX_AIN3_GND 0x4C00
// PGA: full-scale range.
#define ADS1115_PGA_6144 0x0000
#define ADS1115_PGA_4096 0x0200
#define ADS1115_PGA_2048 0x0400  // reset value
#define ADS1115_PGA_1024 0x0600
#define ADS1115_PGA_0512 0x0800
#define ADS1115_PGA_0256 0x0A00
#define ADS1115_MODE_CONTINUOUS 0x0000
#define ADS1115_MODE_SINGLE 0x0100
#define ADS1115_DR_860 0x00E0
// Comparator disabled. Anything else can latch the alert pin and look like a
// fault.
#define ADS1115_COMP_QUE_DISABLE 0x0003

// Conversion register is 16-bit two's complement, LSB = FSR / 32768.

// --- INA226 ------------------------------------------------------------------
#define INA226_REG_CONFIG 0x00
#define INA226_REG_SHUNT 0x01      // signed, LSB 2.5 uV, full scale 81.92 mV
#define INA226_REG_BUS 0x02        // LSB 1.25 mV, full scale 40.96 V
#define INA226_REG_POWER 0x03      // LSB 25 * current_lsb
#define INA226_REG_CURRENT 0x04    // signed, LSB = current_lsb
#define INA226_REG_CALIB 0x05      // CAL = 0.00512 / (current_lsb * R_shunt)
#define INA226_REG_MFG_ID 0xFE     // 0x5449 ("TI")
#define INA226_REG_DIE_ID 0xFF     // 0x2260 / 0x2261

// --- synthetic register keys -------------------------------------------------
// The ADC-backed device publishes the same keys a Modbus driver would, so the
// HA entities and the rules do not care which transport produced the number.
// These must match registers/pwm_adc.json exactly; tests/test_firmware_regmap.py
// fails if a key appears in one and not the other.
#define KEY_BATTERY_VOLTAGE "battery_voltage"
#define KEY_PANEL_VOLTAGE "panel_voltage"
#define KEY_BATTERY_CURRENT "battery_current"
#define KEY_SHUNT_VOLTAGE_MV "shunt_voltage_mv"
#define KEY_PWM_DUTY "pwm_duty"
#define KEY_CHARGE_STAGE "charge_stage"

// --- Modbus profiles (generated) ---------------------------------------------
// One row per register in a map: where to read it and how to decode it. The
// decode rules are the same ones src/solarmodbus/scaling.py implements:
//
//   mask == 0            value = word / scale          (signed flag = two's comp)
//   mask != 0, !signed   value = ((word >> shift) & mask) / scale
//   mask != 0, signed    sign-magnitude field: top bit of the field is the sign
//   pair                 32-bit value, low word at `address`, high at +1
//
// `block` indexes the block whose read fills the word, so a sweep is one
// transaction per block rather than one per register.

struct BlockDef {
    uint16_t start;
    uint16_t count;
};

struct RegEntry {
    const char *key;
    uint16_t address;
    float scale;
    uint16_t mask;   // 0 = plain word
    uint8_t shift;
    uint8_t flags;   // bit0 signed, bit1 pair
    uint8_t block;
    const char *unit;
    const char *deviceClass;
    // Carried through because Home Assistant rejects a payload whose
    // device_class/state_class pair is invalid: `energy` accepts only
    // total/total_increasing, never measurement.
    const char *stateClass;
    uint8_t unverified;
};

#define REG_FLAG_SIGNED 0x01
#define REG_FLAG_PAIR 0x02

struct ModbusProfile {
    const char *id;
    const char *model;
    const char *manufacturer;
    uint32_t baudrate;
    uint8_t slave;
    const BlockDef *blocks;
    uint8_t blockCount;
    const RegEntry *regs;
    uint8_t regCount;
    uint32_t minPollMs;
};

#include "device_profile_gen.h"

// Looks a profile up by map id. Returns nullptr for an unknown id rather than
// falling back to some other device's register layout.
const ModbusProfile *findModbusProfile(const char *id);

// Decodes one register out of an already-read block window. Pure, and covered
// by firmware/test/ against the Python decoder.
float decodeRegister(const RegEntry &reg, const uint16_t *words, uint16_t blockStart);
