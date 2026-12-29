#include <Wire.h>
#include "sensors.h"
#include "regmap.h"

static bool i2cReadRegister16(uint8_t address, uint8_t reg, uint16_t *out) {
    Wire.beginTransmission(address);
    Wire.write(reg);
    if (Wire.endTransmission(false) != 0) {
        return false;
    }
    if (Wire.requestFrom((int)address, 2) != 2) {
        return false;
    }
    *out = ((uint16_t)Wire.read() << 8) | Wire.read();
    return true;
}

static bool i2cWriteRegister16(uint8_t address, uint8_t reg, uint16_t value) {
    Wire.beginTransmission(address);
    Wire.write(reg);
    Wire.write((uint8_t)(value >> 8));
    Wire.write((uint8_t)(value & 0xFF));
    return Wire.endTransmission() == 0;
}

bool AdcFrontEnd::detectAds1115(uint8_t sda, uint8_t scl, uint8_t *address) {
    for (uint8_t candidate = 0x48; candidate <= 0x4B; candidate++) {
        uint16_t config = 0;
        // The config register reads its reset value only on a real, unconfigured
        // ADS1115. Any other chip at that address will not answer 0x8583.
        if (i2cReadRegister16(candidate, ADS1115_REG_CONFIG, &config) &&
            config == ADS1115_CONFIG_RESET) {
            *address = candidate;
            return true;
        }
    }
    return false;
}

bool AdcFrontEnd::detectIna226(uint8_t sda, uint8_t scl, uint8_t *address) {
    for (uint8_t candidate = 0x40; candidate <= 0x4F; candidate++) {
        uint16_t mfg = 0, die = 0;
        if (!i2cReadRegister16(candidate, INA226_REG_MFG_ID, &mfg) || mfg != 0x5449) {
            continue;
        }
        if (!i2cReadRegister16(candidate, INA226_REG_DIE_ID, &die)) {
            continue;
        }
        if (die == 0x2260 || die == 0x2261) {
            *address = candidate;
            return true;
        }
    }
    return false;
}

static uint16_t pgaForFsr(float fsr) {
    if (fsr > 5.0f) return ADS1115_PGA_6144;
    if (fsr > 3.0f) return ADS1115_PGA_4096;
    if (fsr > 1.5f) return ADS1115_PGA_2048;
    if (fsr > 0.75f) return ADS1115_PGA_1024;
    if (fsr > 0.38f) return ADS1115_PGA_0512;
    return ADS1115_PGA_0256;
}

static uint16_t muxForChannel(uint8_t mux) {
    switch (mux) {
        case 1: return ADS1115_MUX_AIN1_GND;
        case 2: return ADS1115_MUX_AIN2_GND;
        case 3: return ADS1115_MUX_AIN3_GND;
        default: return ADS1115_MUX_AIN0_GND;
    }
}

bool AdcFrontEnd::readAds1115(uint8_t address, const AdcChannelConfig &channel, float *volts) {
    const uint16_t config = ADS1115_OS_START | muxForChannel(channel.mux) | pgaForFsr(channel.fsr) |
                            ADS1115_MODE_SINGLE | ADS1115_DR_860 | ADS1115_COMP_QUE_DISABLE;
    if (!i2cWriteRegister16(address, ADS1115_REG_CONFIG, config)) {
        return false;
    }
    // 860 SPS is 1.16 ms per conversion; 5 ms is generous and keeps the poll
    // budget predictable.
    delay(5);
    uint16_t raw = 0;
    if (!i2cReadRegister16(address, ADS1115_REG_CONVERT, &raw)) {
        return false;
    }
    // Conversion register is two's complement; LSB = FSR / 32768.
    const int16_t signedRaw = (int16_t)raw;
    const float adcVolts = (float)signedRaw * channel.fsr / 32768.0f;
    *volts = adcVolts * channel.ratio + channel.bias;
    return true;
}

bool AdcFrontEnd::readIna226Bus(uint8_t address, float *volts) {
    uint16_t raw = 0;
    if (!i2cReadRegister16(address, INA226_REG_BUS, &raw)) {
        return false;
    }
    *volts = (float)raw * 0.00125f;  // LSB 1.25 mV
    return true;
}

bool AdcFrontEnd::readIna226ShuntMillivolts(uint8_t address, float *millivolts) {
    uint16_t raw = 0;
    if (!i2cReadRegister16(address, INA226_REG_SHUNT, &raw)) {
        return false;
    }
    *millivolts = (float)(int16_t)raw * 0.0025f;  // LSB 2.5 uV
    return true;
}

uint8_t AdcFrontEnd::pwmBurst(uint8_t address, uint8_t mux, uint32_t windowMs, uint8_t *stage) {
    AdcChannelConfig channel;
    channel.mux = mux;
    channel.fsr = 4.096f;
    channel.ratio = 1.0f;
    channel.bias = 0.0f;

    uint32_t started = millis();
    uint16_t samples = 0;
    uint16_t low = 0;
    while (millis() - started < windowMs) {
        float volts = 0;
        if (!readAds1115(address, channel, &volts)) {
            continue;
        }
        samples++;
        // "Low" means the MOSFET is off: PV- has been pulled negative relative
        // to BATT-. The threshold is deliberately coarse - the swing is volts,
        // not millivolts, and PWM noise is the thing being averaged out.
        if (volts < -0.5f) {
            low++;
        }
    }
    if (samples == 0) {
        *stage = 0;
        return 0;
    }
    const uint8_t offPercent = (uint8_t)((uint32_t)low * 100UL / samples);
    const uint8_t duty = (uint8_t)(100 - offPercent);
    if (duty >= 98) {
        *stage = 2;  // bulk: continuously on
    } else if (duty <= 2) {
        *stage = 0;  // night / idle
    } else {
        *stage = 1;  // absorption or float: pulsing
    }
    return duty;
}
