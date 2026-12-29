// Runs the firmware's register decoder over cases on stdin so the Python
// decoder can be compared against it.
//
//   DECODE <profile_id> <register_key> <word0> [word1 ...]
//
// The words are the block window, indexed from the block's own start address,
// exactly as sweepProfile hands them to decodeRegister. Output is one decoded
// value per case with enough digits to expose a scale-factor disagreement.
#include "modbus.h"
#include "regmap.h"

int main() {
    char line[1024];
    while (fgets(line, sizeof(line), stdin)) {
        char *nl = strchr(line, '\n');
        if (nl) *nl = '\0';
        if (line[0] == '\0' || line[0] == '#') continue;

        char tag[16], profileId[32], key[32];
        if (sscanf(line, "%15s %31s %31s", tag, profileId, key) != 3) continue;
        if (strcmp(tag, "DECODE") != 0) continue;

        const ModbusProfile *profile = findModbusProfile(profileId);
        if (profile == nullptr) {
            printf("no such profile\n");
            continue;
        }
        const RegEntry *reg = nullptr;
        for (uint8_t i = 0; i < profile->regCount; i++) {
            if (strcmp(profile->regs[i].key, key) == 0) {
                reg = &profile->regs[i];
                break;
            }
        }
        if (reg == nullptr) {
            printf("no such register\n");
            continue;
        }
        const BlockDef &block = profile->blocks[reg->block];
        uint16_t words[MODBUS_WORD_CAPACITY];
        for (uint16_t i = 0; i < MODBUS_WORD_CAPACITY; i++) {
            words[i] = 0;
        }
        char *cursor = line;
        for (int skip = 0; skip < 3 && cursor; skip++) {
            cursor = strchr(cursor, ' ');
            if (cursor) cursor++;
        }
        uint16_t index = 0;
        while (cursor && index < block.count) {
            words[index++] = (uint16_t)strtoul(cursor, nullptr, 0);
            cursor = strchr(cursor, ' ');
            if (cursor) cursor++;
        }
        printf("%.6f\n", decodeRegister(*reg, words, block.start));
    }
    return 0;
}
