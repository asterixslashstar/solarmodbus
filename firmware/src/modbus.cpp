#include <SoftwareSerial.h>
#include "modbus.h"

static SoftwareSerial *_port = nullptr;
static uint8_t _txPin = 0;

static uint16_t crc16(const uint8_t *data, size_t length) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < length; i++) {
        crc ^= data[i];
        for (uint8_t bit = 0; bit < 8; bit++) {
            if (crc & 1) {
                crc = (crc >> 1) ^ 0xA001;
            } else {
                crc >>= 1;
            }
        }
    }
    return crc;
}

void ModbusRtu::begin(uint8_t txPin, uint8_t rxPin, uint32_t baudrate, uint8_t slave) {
    _txPin = txPin;
    _rxPin = rxPin;
    _slave = slave;
    if (_port == nullptr) {
        _port = new SoftwareSerial(rxPin, txPin);
    }
    _port->begin(baudrate);
    pinMode(txPin, OUTPUT);
    digitalWrite(txPin, HIGH);  // UART idle high
}

uint8_t ModbusRtu::readRegisters(uint16_t start, uint8_t count, uint16_t *out) {
    _lastException = 0;
    if (_port == nullptr || count == 0 || count > 60) {
        return 0;
    }
    const uint32_t sinceLast = millis() - _lastTransactionMs;
    if (sinceLast < MIN_GAP_MS) {
        delay(MIN_GAP_MS - sinceLast);
    }

    uint8_t frame[8];
    frame[0] = _slave;
    frame[1] = 0x03;
    frame[2] = (uint8_t)(start >> 8);
    frame[3] = (uint8_t)(start & 0xFF);
    frame[4] = (uint8_t)(count >> 8);
    frame[5] = (uint8_t)(count & 0xFF);
    const uint16_t crc = crc16(frame, 6);
    frame[6] = (uint8_t)(crc & 0xFF);
    frame[7] = (uint8_t)(crc >> 8);

    while (_port->available()) {
        _port->read();  // discard any stale bytes from a previous timeout
    }
    _port->write(frame, 8);
    _port->flush();
    _lastTransactionMs = millis();

    // Response: addr, func, byte count, data..., crc16. An exception response is
    // addr, func|0x80, code, crc16 - five bytes, so it must be recognised before
    // the length check, or a slave that refuses this register is indistinguishable
    // from a slave that is not answering.
    uint8_t expected = 5 + (uint8_t)(count * 2);
    uint8_t rx[128];
    uint8_t got = 0;
    const uint32_t deadline = millis() + 500;
    while (got < expected && millis() < deadline) {
        if (!_port->available()) {
            continue;
        }
        rx[got++] = (uint8_t)_port->read();
        if (got == 2 && (rx[1] & 0x80) && rx[1] != 0x03) {
            expected = 5;  // exception frame: read the code and the CRC
        }
    }
    _lastTransactionMs = millis();

    if (got == expected && rx[0] == _slave && (rx[1] & 0x80) && rx[1] != 0x03) {
        const uint16_t want = crc16(rx, (size_t)got - 2);
        const uint16_t have = (uint16_t)rx[got - 2] | ((uint16_t)rx[got - 1] << 8);
        if (want == have) {
            _lastException = rx[2];
        }
        return 0;
    }

    if (got != expected || rx[0] != _slave || rx[1] != 0x03 || rx[2] != (uint8_t)(count * 2)) {
        return 0;
    }
    const uint16_t want = crc16(rx, (size_t)got - 2);
    const uint16_t have = (uint16_t)rx[got - 2] | ((uint16_t)rx[got - 1] << 8);
    if (want != have) {
        return 0;
    }
    for (uint8_t i = 0; i < count; i++) {
        out[i] = ((uint16_t)rx[3 + i * 2] << 8) | rx[4 + i * 2];
    }
    return count;
}

// --- sweep -------------------------------------------------------------------

uint8_t sweepProfile(const ModbusProfile &profile, ModbusRtu &bus, Reading *out,
                     uint8_t maxReadings) {
    static uint16_t words[MODBUS_WORD_CAPACITY];
    uint8_t count = 0;

    for (uint8_t b = 0; b < profile.blockCount; b++) {
        const BlockDef &block = profile.blocks[b];
        if (block.count > MODBUS_WORD_CAPACITY) {
            continue;
        }
        if (bus.readRegisters(block.start, block.count, words) == 0) {
            // Whole block failed; its registers are simply absent. An exception
            // code is worth printing because it separates "this register does not
            // exist on this device" from "the device is not on the bus", which is
            // the question being answered when confirming a map.
            if (bus.lastException() != 0) {
                Serial.printf("modbus exception %u at block %u+%u\n", (unsigned)bus.lastException(),
                              (unsigned)block.start, (unsigned)block.count);
            }
            continue;
        }
        for (uint8_t i = 0; i < profile.regCount; i++) {
            const RegEntry &reg = profile.regs[i];
            if (reg.block != b) {
                continue;
            }
            if (count >= maxReadings) {
                return count;
            }
            // A pair register's high word must be inside the same block.
            if ((reg.flags & REG_FLAG_PAIR) &&
                reg.address + 1 >= block.start + block.count) {
                continue;
            }
            out[count].key = reg.key;
            out[count].value = decodeRegister(reg, words, block.start);
            count++;
        }
    }
    return count;
}
