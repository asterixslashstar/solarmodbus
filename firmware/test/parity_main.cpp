// Runs the firmware's rule engine over scenarios on stdin and prints the output
// level after each poll, so the Python engine can be compared against it.
//
// Scenario format (one per block):
//   RULE <output> <debounce_ms> <off|hold|on> <enabled 0|1>
//   SRC <register> <engage> <release> <above|below>
//   ...
//   POLL <now_ms> <online 0|1> [<key=value> ...]
//   ...
//   END
// Output: one line per poll with the level of the rule's output, or '-' when
// nothing has been applied yet.
#include "rules.h"

static Comparator parseComparator(const char *text) {
    return strcmp(text, "below") == 0 ? CMP_BELOW : CMP_ABOVE;
}

static StaleAction parseStale(const char *text) {
    if (strcmp(text, "hold") == 0) return STALE_HOLD;
    if (strcmp(text, "on") == 0) return STALE_ON;
    return STALE_OFF;
}

int main() {
    char line[512];
    Rule rule{};
    rule.sourceCount = 0;
    bool level = false;
    bool anyLevel = false;

    while (fgets(line, sizeof(line), stdin)) {
        char *nl = strchr(line, '\n');
        if (nl) *nl = '\0';
        if (line[0] == '\0' || line[0] == '#') continue;

        char tag[16];
        if (sscanf(line, "%15s", tag) != 1) continue;

        if (strcmp(tag, "RULE") == 0) {
            char output[24], stale[16];
            unsigned int debounce = 0;
            int enabled = 1;
            sscanf(line, "%*s %23s %u %15s %d", output, &debounce, stale, &enabled);
            rule = Rule{};
            snprintf(rule.key, sizeof(rule.key), "test");
            snprintf(rule.output, sizeof(rule.output), "%s", output);
            rule.debounceMs = debounce;
            rule.onStale = parseStale(stale);
            rule.enabled = enabled != 0;
            anyLevel = false;
        } else if (strcmp(tag, "SRC") == 0) {
            char reg[24], cmp[16];
            float engage = 0, release = 0;
            sscanf(line, "%*s %23s %f %f %15s", reg, &engage, &release, cmp);
            RuleSource &source = rule.sources[rule.sourceCount++];
            snprintf(source.registerKey, sizeof(source.registerKey), "%s", reg);
            source.engage = engage;
            source.release = release;
            source.comparator = parseComparator(cmp);
        } else if (strcmp(tag, "POLL") == 0) {
            unsigned long now = 0;
            int online = 1;
            sscanf(line, "%*s %lu %d", &now, &online);
            Reading readings[8];
            uint8_t count = 0;
            char *cursor = line;
            // Skip "POLL <now> <online>", then read key=value pairs.
            for (int skip = 0; skip < 3 && cursor; skip++) {
                cursor = strchr(cursor, ' ');
                if (cursor) cursor++;
            }
            while (cursor && count < 8) {
                char *space = strchr(cursor, ' ');
                char *eq = strchr(cursor, '=');
                if (eq && (!space || eq < space)) {
                    *eq = '\0';
                    readings[count].key = cursor;
                    readings[count].value = atof(eq + 1);
                    count++;
                }
                if (!space) break;
                cursor = space + 1;
            }
            if (RuleEngine::evaluate(rule, readings, count, online != 0, (uint32_t)now)) {
                level = rule.applied == 1;
                anyLevel = true;
            }
            if (RuleEngine::settle(rule, (uint32_t)now)) {
                level = rule.applied == 1;
                anyLevel = true;
            }
            printf("%c\n", !anyLevel ? '-' : (level ? '1' : '0'));
        }
    }
    return 0;
}
