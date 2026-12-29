// Modbus RTU master over SoftwareSerial + a 3.3 V MAX3232.
//
// Deliberately minimal: one function (0x03 read holding registers) and one
// batched block read per poll. The batched read is the whole robustness story -
// the reference library issues one transaction per getter (14 round-trips per
// sweep) and Renogy Rover 40A units are reported to freeze under aggressive
// polling.
//
// This path is gated on a CONFIRMED register map. The maps in
// src/solarmodbus/registers/ are still unconfirmed hypotheses; see
// docs/CONFIRMED-MAP.md.
#pragma once

#include <Arduino.h>
#include "config.h"
#include "regmap.h"

// Largest block in any shipped map (MidNite 4100 x52). A bigger block in a new
// map is caught by the bounds check in readRegisters rather than overflowing.
#define MODBUS_WORD_CAPACITY 96

class ModbusRtu {
public:
    void begin(uint8_t txPin, uint8_t rxPin, uint32_t baudrate, uint8_t slave);
    // Reads `count` registers from `start` into `out`. Returns the number read,
    // 0 on any failure. Never retries: a retry loop on a bus that has already
    // shown it can freeze turns one bad poll into a stall.
    uint8_t readRegisters(uint16_t start, uint8_t count, uint16_t *out);

    // The Modbus exception code from the last readRegisters() that got an
    // exception response, or 0 when the last failure was a timeout, a CRC
    // mismatch or a short frame. "The slave is there and refuses this register"
    // and "the slave is not answering" are different diagnoses, and the
    // difference is the whole point when confirming a register map
    // (docs/CONFIRMED-MAP.md).
    uint8_t lastException() const { return _lastException; }

private:
    uint8_t _slave = 1;
    int32_t _rxPin = -1;
    uint32_t _lastTransactionMs = 0;
    uint8_t _lastException = 0;
    // Minimum gap between transactions. Silence between frames is how RTU
    // delimits them; too short and the next frame is read as noise.
    static const uint32_t MIN_GAP_MS = 10;
};

// Reads every block of a profile - one transaction each - and decodes the
// registers it covers. Returns the number of readings written. A block that
// fails yields no readings from that block, which is what lets the rules treat
// a partially-failed sweep as stale rather than as fresh-but-wrong.
uint8_t sweepProfile(const ModbusProfile &profile, ModbusRtu &bus, Reading *out,
                     uint8_t maxReadings);

// Decodes one register out of an already-read block window. Exposed for tests.
float decodeRegister(const RegEntry &reg, const uint16_t *words, uint16_t blockStart);
