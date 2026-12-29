// Runs the firmware's ADC scaling and PWM burst arithmetic for the host test
// suite (tests/test_firmware_pwm.py). No hardware: the samples are fed in as the
// volts at the ADC pin, scaled through the channel's own ratio and bias, exactly
// as pwmBurst does.
//
//   SCALE <ratio> <bias> <pin_volts>            -> one scaled value
//   BURST <ratio> <bias> <pin_volts>...         -> "<duty>\t<stage>"
//
// The point of the case table is the biased divider: with the front end this
// project specifies, the pin never goes below ground, so a burst that counted
// raw pin volts would report full duty in the dark.
#include "sensors.h"

int main() {
    char line[1024];
    while (fgets(line, sizeof(line), stdin)) {
        char *nl = strchr(line, '\n');
        if (nl) {
            *nl = '\0';
        }
        if (line[0] == '\0' || line[0] == '#') {
            continue;
        }

        char tag[16];
        if (sscanf(line, "%15s", tag) != 1) {
            continue;
        }
        AdcChannelConfig channel;
        float ratio = 1.0f, bias = 0.0f;
        if (sscanf(line, "%*s %f %f", &ratio, &bias) != 2) {
            continue;
        }
        channel.ratio = ratio;
        channel.bias = bias;

        // The samples follow the channel description.
        float samples[64];
        uint16_t count = 0;
        char *cursor = line;
        for (int skip = 0; skip < 3 && cursor; skip++) {
            cursor = strchr(cursor, ' ');
            if (cursor) {
                cursor++;
            }
        }
        while (cursor && count < 64) {
            char *space = strchr(cursor, ' ');
            samples[count++] = (float)atof(cursor);
            if (!space) {
                break;
            }
            cursor = space + 1;
        }

        if (strcmp(tag, "SCALE") == 0) {
            printf("%.6f\n", AdcFrontEnd::scaleChannel(samples[0], channel));
        } else {
            for (uint16_t i = 0; i < count; i++) {
                samples[i] = AdcFrontEnd::scaleChannel(samples[i], channel);
            }
            uint8_t stage = 0;
            const uint8_t duty = AdcFrontEnd::pwmVerdict(samples, count, &stage);
            printf("%u\t%u\n", (unsigned)duty, (unsigned)stage);
        }
    }
    return 0;
}
