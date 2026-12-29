// Guest side of the linuxdoom port. Windows CE owns the heap, files and clock.
#include "port.h"
#include "doomdef.h"
#include "doomstat.h"
#include "d_main.h"
#include "m_argv.h"
#include "i_system.h"
#include "i_net.h"
#include "i_video.h"
#include "i_sound.h"
#include "v_video.h"
#include "w_wad.h"

extern int ce_vsprintf(char *, const char *, va_list);
extern int ce__vsnprintf(char *, size_t, const char *, va_list);
extern FILE *ce_fopen(const char *, const char *);
extern int ce_fclose(FILE *);
extern int ce_fseek(FILE *, int, int);
extern int ce_ftell(FILE *);
extern size_t ce_fread(void *, size_t, size_t, FILE *);
extern size_t ce_fwrite(const void *, size_t, size_t, FILE *);

#ifdef DOOM_USB
extern unsigned ce_GetModuleFileNameW(void *, wchar_t *, unsigned);
#define IWAD "\\UH\\DOOM1.WAD"
#else
#define IWAD "\\Windows\\DOOM1.WAD"
#endif

static intptr_t unwind[5];
static int result;

_Noreturn void exit(int code) {
    result = code;
    __builtin_longjmp(unwind, 1);
}

int sprintf(char *out, const char *format, ...) {
    va_list args;
    va_start(args, format);
    int n = ce_vsprintf(out, format, args);
    va_end(args);
    return n;
}

void I_Error(char *format, ...) {
    char text[256];
    va_list args;
    va_start(args, format);
    ce__vsnprintf(text, sizeof(text)-1, format, args);
    va_end(args);
    text[sizeof(text)-1] = 0;
    sdk_log(text);
    exit(1);
}

int access(const char *name, int mode) {
    (void)mode;
    return strcmp(name, "/doom1.wad") == 0 ? 0 : -1;
}

int file_open(const char *name, int flags, ...) {
    char path[40];
    if (!access(name, 0) && !flags)
        strcpy(path, IWAD);
    else if (!strncmp(name, "doomsav", 7) && name[7] >= '0' && name[7] <= '5' && !strcmp(name+8, ".dsg"))
        sprintf(path, "\\disc on chip\\%s", name);
    else return -1;
    FILE *f = ce_fopen(path, flags ? "wb" : "rb");
    return f ? (int)f : -1;
}

int file_close(int fd) { return ce_fclose((FILE *)fd); }
int read(int fd, void *p, int n) { return ce_fread(p, 1, n, (FILE *)fd); }
int write(int fd, const void *p, int n) { return ce_fwrite(p, 1, n, (FILE *)fd); }
int lseek(int fd, int offset, int mode) { return ce_fseek((FILE *)fd, offset, mode); }
int fstat(int fd, struct stat *info) {
    if (lseek(fd, 0, SEEK_END)) return -1;
    info->st_size = ce_ftell((FILE *)fd);
    return lseek(fd, 0, SEEK_SET);
}

void I_InitNetwork(void) {
    static doomcom_t local;
    doomcom = &local;
    local.id = DOOMCOM_ID;
    local.ticdup = local.numnodes = local.numplayers = 1;
    netgame = false;
}
void I_NetCmd(void) { I_Error("Network play unavailable"); }
void I_Init(void) { I_InitSound(); }
void I_Quit(void) { I_ShutdownSound(); exit(0); }
byte *I_ZoneBase(int *size) {
    *size = 6 << 20;
    byte *p = malloc(*size);
    if (!p) I_Error("Not enough memory for the DOOM zone");
    return p;
}
byte *I_AllocLow(int length) {
    byte *p = malloc(length);
    if (!p) I_Error("Out of memory");
    return memset(p, 0, length);
}
ticcmd_t *I_BaseTiccmd(void) {
    static ticcmd_t empty;
    return &empty;
}
void I_Tactile(int a, int b, int c) { (void)a; (void)b; (void)c; }
void I_BeginRead(void) {}
void I_EndRead(void) {}
void I_ShutdownGraphics(void) {}
void I_UpdateNoBlit(void) {}
void I_InitGraphics(void) {
#ifdef DOOM_MAP
    // A direct map start has no previous screen to melt away.
    wipegamestate = GS_LEVEL;
#endif
    char text[64];
    sprintf(text, "DOOM 1.10 loaded %i lumps from DOOM1.WAD", numlumps);
    sdk_log(text);
}
void I_WaitVBL(int count) {
    I_SubmitSound();
    sdk_sleep(count * 1000 / 70);
}

static uint32_t epoch;
int I_GetTime(void) {
    uint32_t ms = sdk_millis() - epoch;
    return ms / 1000 * TICRATE + ms % 1000 * TICRATE / 1000;
}
void I_StartFrame(void) {}
void I_StartTic(void) {
    extern int saveStringEnter;
    static unsigned old;
    static const byte keys[] = {
        KEY_UPARROW, KEY_DOWNARROW, KEY_LEFTARROW, KEY_RIGHTARROW,
        ' ', KEY_ESCAPE, KEY_ENTER, KEY_RCTRL, KEY_RSHIFT, KEY_TAB,
        'w', 'a', 's', 'd', 'y', 'n',
        '1', '2', '3', '4', '5', '6', '7', ',', '.', '-', '=', KEY_PAUSE,
        KEY_RALT, KEY_F2, KEY_F3, KEY_BACKSPACE
    };
    unsigned now = sdk_keys_extended();
    if (!saveStringEnter) {
        // Fold aliases before detecting edges. Releasing W must not release a held Up.
        if (now & SDK_W) now |= SDK_UP;
        if (now & SDK_S) now |= SDK_DOWN;
        if (now & SDK_A) now |= SDK_COMMA;
        if (now & SDK_D) now |= SDK_PERIOD;
        now &= ~(SDK_W | SDK_S | SDK_A | SDK_D);
    }
    for (unsigned i = 0; i < sizeof(keys); ++i) {
        if ((old ^ now) & (1u << i)) {
            event_t event = { now & (1u << i) ? ev_keydown : ev_keyup, keys[i], 0, 0 };
            D_PostEvent(&event);
        }
    }
    old = now;
}
void I_SetPalette(byte *p) {
    const byte *gamma = gammatable[usegamma];
    for (int i = 0; i < 256; ++i, p += 3)
        sdk_palette[i] = (gamma[p[0]] << 16) | (gamma[p[1]] << 8) | gamma[p[2]];
}
void I_ReadScreen(byte *out) { memcpy(out, screens[0], sizeof(sdk_pixels)); }
void I_FinishUpdate(void) {
    I_ReadScreen(&sdk_pixels[0][0]);
    sdk_present();
}

int app_main(void) {
#ifdef DOOM_USB
    // Check where CE actually loaded the process before opening the adjacent WAD.
    static const wchar_t expected[] = L"\\UH\\DOOM.EXE";
    wchar_t path[260];
    if (ce_GetModuleFileNameW(NULL, path, 260) != sizeof(expected) / sizeof(*path) - 1 ||
        memcmp(path, expected, sizeof(expected))) {
        sdk_log("Unexpected CE executable path for USB DOOM");
        return 1;
    }
    sdk_log("CE loaded \\UH\\DOOM.EXE");
#endif
#ifdef DOOM_MAP
    static char map[] = {'0' + DOOM_MAP, 0};
    static char *argv[] = {"doom", "-warp", "1", map, NULL};
#else
    static char *argv[] = {"doom", NULL};
#endif
    if (!__builtin_setjmp(unwind)) {
        myargv = argv;
        myargc = sizeof(argv) / sizeof(argv[0]) - 1;
        singletics = true;  // One tic per frame, paced by the interactive panel.
        epoch = sdk_millis();
        D_DoomMain();
    }
    return result;
}
