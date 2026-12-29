// Functions prefixed with ce_ bind to the local image's coredll.dll.
#include "sdk.h"

extern void ce_SignalStarted(unsigned task);
extern void ce_Sleep(uint32_t ms);
extern int ce_PlaySoundW(const void *, void *, unsigned);
extern uint32_t ce_GetTickCount(void);
extern void *ce_malloc(size_t size);
extern void ce_free(void *ptr);
extern void *ce_memcpy(void *, const void *, size_t);
extern void *ce_memset(void *, int, size_t);
extern void *ce_memmove(void *, const void *, size_t);
extern int ce_memcmp(const void *, const void *, size_t);
extern size_t ce_strlen(const char *);
extern sdk_file ce_CreateFileW(const wchar_t *, uint32_t, uint32_t, void *, uint32_t, uint32_t, void *);
extern uint32_t ce_GetFileSize(sdk_file, uint32_t *);
extern int ce_ReadFile(sdk_file, void *, uint32_t, uint32_t *, void *);
extern uint32_t ce_SetFilePointer(sdk_file, int32_t, int32_t *, uint32_t);
extern int ce_CloseHandle(sdk_file);

void *malloc(size_t size) { return ce_malloc(size); }
void free(void *p) { ce_free(p); }
void *memcpy(void *d, const void *s, size_t n) { return ce_memcpy(d, s, n); }
void *memset(void *d, int c, size_t n) { return ce_memset(d, c, n); }
void *memmove(void *d, const void *s, size_t n) { return ce_memmove(d, s, n); }
int memcmp(const void *a, const void *b, size_t n) { return ce_memcmp(a, b, n); }
size_t strlen(const char *s) { return ce_strlen(s); }
uint32_t sdk_millis(void) { return ce_GetTickCount(); }
void sdk_sleep(uint32_t ms) { ce_Sleep(ms); }

sdk_file sdk_open(const wchar_t *path) {
    // GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING
    sdk_file f = ce_CreateFileW(path, 0x80000000u, 1, NULL, 3, 0, NULL);
    return f == (sdk_file)-1 ? NULL : f;
}
uint32_t sdk_size(sdk_file f) { return ce_GetFileSize(f, NULL); }
int sdk_read(sdk_file f, void *data, uint32_t size) {
    uint32_t count;
    if (size > INT32_MAX || !ce_ReadFile(f, data, size, &count, NULL)) return -1;
    return (int)count;
}
int sdk_seek(sdk_file f, uint32_t offset) {
    return offset <= INT32_MAX && ce_SetFilePointer(f, (int32_t)offset, NULL, 0) == offset;
}
void sdk_close(sdk_file f) { ce_CloseHandle(f); }

// The board's wave device takes mono PCM. PlaySoundW needs the header and
// samples to stay in memory until the asynchronous sound has stopped.
typedef struct {
    char riff[4];
    uint32_t size;
    char format[8];
    uint32_t format_size;
    uint16_t pcm, channels;
    uint32_t rate, byte_rate;
    uint16_t alignment, bits;
    char data[4];
    uint32_t bytes;
    int16_t samples[];
} Wave;
_Static_assert(sizeof(Wave) == 44, "PCM header");

int sdk_play_pcm(const int16_t *samples, size_t count) {
    static Wave *playing;
    if (count && (!samples || count > (SIZE_MAX - sizeof(Wave)) / 2)) return 0;
    if (playing) {
        if (!ce_PlaySoundW(NULL, NULL, 0)) return 0;
        free(playing);
        playing = NULL;
    }
    if (!count) return 1;
    unsigned bytes = count * 2;
    Wave *w = malloc(sizeof(Wave) + bytes);
    if (!w) return 0;
    *w = (Wave){"RIFF", 36+bytes, "WAVEfmt ", 16, 1, 1, 22050, 44100, 2, 16, "data", bytes};
    memcpy(w->samples, samples, bytes);
    if (!ce_PlaySoundW(w, NULL, 7)) {  // SND_MEMORY | SND_NODEFAULT | SND_ASYNC
        free(w);
        return 0;
    }
    playing = w;
    return 1;
}

// CE selects a no-op desktop display driver. The VM's debug display reads
// one resident SH-4 page at a time, immediately after the app touches it.
uint8_t sdk_pixels[200][320] __attribute__((aligned(4096)));
uint32_t sdk_palette[256] __attribute__((aligned(1024)));
extern void sdk_transfer(const void *page, unsigned command);
volatile uint32_t sdk_buttons;
char sdk_message[256] __attribute__((aligned(256)));

void sdk_log(const char *text) {
    size_t i = 0;
    while (i < sizeof(sdk_message) - 1 && text[i]) {
        sdk_message[i] = text[i];
        ++i;
    }
    sdk_message[i] = 0;
    sdk_transfer(sdk_message, 18);
}

unsigned sdk_keys(void) {
    sdk_transfer((const void *)&sdk_buttons, 0);
    return sdk_buttons;
}

unsigned sdk_keys_extended(void) {
    sdk_transfer((const void *)&sdk_buttons, 19);
    return sdk_buttons;
}

void sdk_present(void) {
    sdk_transfer(sdk_palette, 1);
    for (unsigned i = 0; i < sizeof(sdk_pixels); i += 4096)
        sdk_transfer((const uint8_t *)sdk_pixels + i, 2 + i / 4096);
}

// Only processes started by HKLM\\Init have a launch number to acknowledge.
#ifndef SDK_INIT
#define SDK_INIT 160
#endif

int sdk_start(void) {
#if SDK_INIT
    ce_SignalStarted(SDK_INIT);
#endif
    int status = app_main();
    sdk_play_pcm(NULL, 0);
    return status;
}
