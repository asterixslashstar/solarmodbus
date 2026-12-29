// Pure register decoding: no hardware, no transport. Split out from modbus.cpp
// so it can be compiled and tested on a desktop (firmware/test/), which is the
// only way to pin the claim that the firmware and src/solarmodbus/scaling.py
// agree about scale factors, signedness and bit fields.
#include "regmap.h"

// Same rules as src/solarmodbus/scaling.py: plain word, bit field,
// sign-magnitude bit field, or a 32-bit pair with the low word at the lower
// address (MidNite Classic writes ([hi] << 16) + [lo]).

float decodeRegister(const RegEntry &reg, const uint16_t *words, uint16_t blockStart) {
    const uint16_t word = words[reg.address - blockStart];
    uint32_t combined = word;
    if (reg.flags & REG_FLAG_PAIR) {
        combined = ((uint32_t)words[reg.address - blockStart + 1] << 16) | word;
    }

    if (reg.mask != 0) {
        // Mask is applied after shifting, so it is relative to the field.
        const uint32_t field = (combined >> reg.shift) & reg.mask;
        if (reg.flags & REG_FLAG_SIGNED) {
            // Sign-magnitude: the field's top bit is the sign.
            const uint32_t signBit = 1UL << (__builtin_popcount(reg.mask) - 1);
            if (field & signBit) {
                return -(float)(field & ~signBit) / reg.scale;
            }
        }
        return (float)field / reg.scale;
    }

    if (reg.flags & REG_FLAG_SIGNED) {
        const uint8_t bits = (reg.flags & REG_FLAG_PAIR) ? 32 : 16;
        if (combined >= (1UL << (bits - 1))) {
            return -(float)((1UL << bits) - combined) / reg.scale;
        }
    }
    return (float)combined / reg.scale;
}

const ModbusProfile *findModbusProfile(const char *id) {
    for (uint8_t i = 0; i < MODBUS_PROFILE_COUNT; i++) {
        if (strcmp(MODBUS_PROFILES[i].id, id) == 0) {
            return &MODBUS_PROFILES[i];
        }
    }
    return nullptr;
}
