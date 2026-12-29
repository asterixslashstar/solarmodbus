// Host stand-in for the Arduino Wire (I2C) library, used only by the host test
// harnesses. The pure functions in sensors.cpp (scaleChannel, pwmVerdict) need
// no bus, but they live in the same translation unit as the I2C reads, so
// linking that unit needs these symbols to exist. They do nothing and report
// "no device", which is the honest answer on a desktop.
#pragma once

#include "Arduino.h"

class TwoWire {
public:
    void begin() {}
    void begin(int, int) {}
    uint8_t beginTransmission(uint8_t) { return 0; }
    size_t write(uint8_t) { return 1; }
    uint8_t endTransmission(bool = true) { return 2; }  // NACK: nothing there
    uint8_t requestFrom(int, int) { return 0; }
    int read() { return -1; }
};

// Defined here rather than extern: the host harnesses are single translation
// unit, and a bare extern would leave the link unresolved.
inline TwoWire Wire;
