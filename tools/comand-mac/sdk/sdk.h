#ifndef COMAND_SDK_H
#define COMAND_SDK_H

#include <stddef.h>
#include <stdint.h>

// Write colour indices, then present the whole image. Palette entries use 0x00RRGGBB.
extern uint8_t sdk_pixels[200][320];
extern uint32_t sdk_palette[256];
enum {
    SDK_UP = 1, SDK_DOWN = 2, SDK_LEFT = 4, SDK_RIGHT = 8,
    SDK_ACTION = 16, SDK_BACK = 32,

    // Extended input separates Enter from Space (SDK_ACTION). Escape is SDK_BACK.
    SDK_ENTER = 1u << 6, SDK_FIRE = 1u << 7, SDK_RUN = 1u << 8, SDK_TAB = 1u << 9,
    SDK_W = 1u << 10, SDK_A = 1u << 11, SDK_S = 1u << 12, SDK_D = 1u << 13,
    SDK_Y = 1u << 14, SDK_N = 1u << 15,
    SDK_1 = 1u << 16, SDK_2 = 1u << 17, SDK_3 = 1u << 18, SDK_4 = 1u << 19,
    SDK_5 = 1u << 20, SDK_6 = 1u << 21, SDK_7 = 1u << 22,
    SDK_COMMA = 1u << 23, SDK_PERIOD = 1u << 24, SDK_MINUS = 1u << 25,
    SDK_EQUALS = 1u << 26, SDK_P = 1u << 27, SDK_STRAFE = 1u << 28,
    SDK_F2 = 1u << 29, SDK_F3 = 1u << 30, SDK_BACKSPACE = 1u << 31
};

int app_main(void);
void sdk_present(void);
unsigned sdk_keys(void);
unsigned sdk_keys_extended(void);
uint32_t sdk_millis(void);
void sdk_sleep(uint32_t ms);
void sdk_log(const char *text);

// Copies mono 22,050 Hz samples and starts one asynchronous effect. Returns
// nonzero on success. A new effect replaces the old one. Pass NULL, 0 to stop.
int sdk_play_pcm(const int16_t *samples, size_t count);

// Data supplied at launch lives under \Windows. Paths are UTF-16 (L"\\Windows\\example.bin").
typedef void *sdk_file;
sdk_file sdk_open(const wchar_t *path);
uint32_t sdk_size(sdk_file file);
int sdk_read(sdk_file file, void *data, uint32_t size);
int sdk_seek(sdk_file file, uint32_t offset);
void sdk_close(sdk_file file);

#if __STDC_HOSTED__
#include <stdlib.h>
#include <string.h>
#else
void *malloc(size_t size);
void free(void *p);
void *memcpy(void *dst, const void *src, size_t n);
void *memset(void *dst, int c, size_t n);
void *memmove(void *dst, const void *src, size_t n);
int memcmp(const void *a, const void *b, size_t n);
size_t strlen(const char *text);
#endif

#endif
