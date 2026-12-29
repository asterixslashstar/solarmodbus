// Host stand-in for the Arduino SoftwareSerial class. The parity harness links
// modbus.cpp for its decoder only; the byte-level transport is hardware and is
// not exercised here.
#pragma once

#include "Arduino.h"

class SoftwareSerial {
public:
    SoftwareSerial(int rxPin, int txPin) : _rx(rxPin), _tx(txPin) {}
    void begin(unsigned long) {}
    int available() { return 0; }
    int read() { return -1; }
    size_t write(const uint8_t *, size_t) { return 0; }
    void flush() {}

private:
    int _rx;
    int _tx;
};

inline void pinMode(uint8_t, uint8_t) {}
inline void digitalWrite(uint8_t, uint8_t) {}
