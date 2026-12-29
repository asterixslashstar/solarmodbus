// Host stand-in for the Arduino core, used only by the parity harness.
//
// It declares what the pure-logic modules actually call, and defines the integer
// types itself rather than including <stdint.h>. That keeps the harness
// compilable in environments where the host's C library headers are not
// readable, and it documents exactly what rules.cpp depends on - which is the
// point of being able to test that module on a desktop at all.
#pragma once

typedef unsigned char uint8_t;
typedef signed char int8_t;
typedef unsigned short uint16_t;
typedef unsigned int uint32_t;
typedef int int32_t;
typedef short int16_t;
typedef __SIZE_TYPE__ size_t;

extern "C" {
size_t strlen(const char *s);
char *strchr(const char *s, int c);
char *strrchr(const char *s, int c);
int strcmp(const char *s1, const char *s2);
int strcasecmp(const char *s1, const char *s2);
int strncmp(const char *s1, const char *s2, size_t n);
int snprintf(char *buf, size_t size, const char *fmt, ...);
int sscanf(const char *s, const char *fmt, ...);
double atof(const char *s);
int atoi(const char *s);
unsigned long strtoul(const char *s, char **end, int base);
float fabsf(float x);
long lroundf(float x);
int printf(const char *fmt, ...);
char *fgets(char *buf, int size, void *stream);
extern void *stdin;
}

inline void delay(unsigned int) {}
inline unsigned long millis() { return 0; }
