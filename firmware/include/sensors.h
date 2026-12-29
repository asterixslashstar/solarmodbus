// ADC front end: ADS1115 and INA226 over I2C.
//
// The ESP8266's own ADC is deliberately unused: 1 V full-scale, 11-bit,
// non-linear near the rails and noisy. A 16-bit external converter is the whole
// point of this path.
#pragma once

#include <Arduino.h>
#include "config.h"

class AdcFrontEnd {
public:
    // Samples kept for one burst window. readAds1115 waits 5 ms per conversion,
    // so an 80 ms window yields a dozen or so; the cap keeps the burst from
    // putting a kilobyte on the ESP8266's small loop stack.
    static const uint16_t PWM_BURST_CAPACITY = 32;

    // Probes 0x48-0x4B and confirms by reading the config register back as its
    // reset value. Returns false when nothing answered, which is how DEV_AUTO
    // resolves to DEV_UNKNOWN rather than guessing.
    bool detectAds1115(uint8_t sda, uint8_t scl, uint8_t *address);
    // Probes 0x40-0x4F and confirms manufacturer ID 0x5449 plus die ID
    // 0x2260/0x2261. A false positive here is essentially impossible, which is
    // why this type may auto-detect and a Modbus type may not.
    bool detectIna226(uint8_t sda, uint8_t scl, uint8_t *address);

    // One single-shot conversion per channel. Continuous mode is not used: the
    // channels are read once per poll and single-shot avoids the PGA settling
    // question when multiplexing across inputs.
    bool readAds1115(uint8_t address, const AdcChannelConfig &channel, float *volts);

    bool readIna226Bus(uint8_t address, float *volts);
    bool readIna226ShuntMillivolts(uint8_t address, float *millivolts);

    // PWM duty cycle over a burst window. A cheap PWM controller chops PV- at
    // roughly 25-100 Hz, so one instantaneous read bounces between 0 V (MOSFET
    // on) and -(Voc - Vbatt) (off). Sampling a 50-100 ms burst and counting the
    // low excursions gives a duty cycle, and duty infers the charge stage
    // without a serial port.
    //
    // `channel` is the *configured* PV- channel, ratio and bias included: the
    // burst counts excursions of the real PV- voltage, not of the biased divider
    // at the ADC pin. With the front end this project specifies (divider bottom
    // biased to 3.3 V) the pin sits near +0.9 V when the MOSFET is off, so
    // counting on raw pin volts would report 100 % duty in the dark.
    //
    // Returns duty 0..100 and sets *stage: 0 night/idle, 1 absorption/float
    // (pulsing), 2 bulk (continuously on).
    uint8_t pwmBurst(uint8_t address, const AdcChannelConfig &channel, uint32_t windowMs,
                     uint8_t *stage);

    // The counting half of a burst, with no hardware in it: the scaled channel
    // volts (see scaleChannel) in, duty and stage out. Split out so the
    // arithmetic is testable on a host (firmware/test/pwm_main.cpp).
    static uint8_t pwmVerdict(const float *channelVolts, uint16_t count, uint8_t *stage);

    // The channel's own scaling: v_channel = v_adc * ratio + bias. Exposed so the
    // burst and a test can apply exactly what readAds1115 applies.
    static float scaleChannel(float adcVolts, const AdcChannelConfig &channel);
};
