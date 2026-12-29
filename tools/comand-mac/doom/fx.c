// DOOM's I_* sound interface on the CE SDK's single asynchronous voice.
#include "port.h"
#include "i_sound.h"
#include "w_wad.h"
#include "z_zone.h"

static enum { IDLE, QUEUED, PLAYING, STOPPING } state;
static int handle, lump, volume, pitch, weight;
static uint32_t started, duration;

int I_GetSfxLumpNum(sfxinfo_t *sfx) {
    char name[9] = "DS";
    if (sfx->link) sfx = sfx->link;
    for (int i = 0; i < 6 && sfx->name[i]; ++i) name[i+2] = sfx->name[i];
    return W_CheckNumForName(name);  // Shareware omits many of the retail sounds.
}

int I_SoundIsPlaying(int h) {
    if (h != handle) return 0;
    if (state == PLAYING && sdk_millis() - started >= duration) state = IDLE;
    return state == PLAYING || state == QUEUED;
}

int I_StartSound(int id, int vol, int sep, int p, int priority) {
    (void)sep;
    (void)priority;  // s_sound passes 64 for almost every effect. Use the table.
    if (id <= 0 || id >= NUMSFX || vol <= 0 || S_sfx[id].lumpnum < 0) return 0;
    if (vol > 15) vol = 15;
    int importance = 128 - S_sfx[id].priority;
    if (I_SoundIsPlaying(handle) && importance * vol <= weight * volume) return 0;
    weight = importance;
    volume = vol;
    pitch = p < 0 ? 0 : p > 255 ? 255 : p;
    lump = S_sfx[id].lumpnum;
    state = QUEUED;
    handle = handle == INT32_MAX ? 1 : handle + 1;
    return handle;
}

void I_StopSound(int h) {
    if (h == handle && state != IDLE) state = STOPPING;
}

void I_UpdateSoundParams(int h, int vol, int sep, int p) {
    (void)sep;
    (void)p;  // Keep the randomized pitch selected at start.
    if (h != handle) return;
    if (vol <= 0) I_StopSound(h);
    else if (state == QUEUED) volume = vol > 15 ? 15 : vol;
}

// 16.16 source samples per output sample. Approximate 2^((pitch-128)/64)
// by interpolating between eighth-octaves without floating point.
static unsigned sample_step(unsigned rate) {
    static const unsigned octave[] = {16384,17867,19484,21247,23170,25268,27554,30048,32768};
    unsigned i = (pitch & 63) >> 3;
    unsigned scale = octave[i] + ((octave[i+1] - octave[i]) * (pitch & 7) >> 3);
    return ((scale * rate + 11025) / 22050) << (pitch >> 6);
}

static int play_effect(void) {
    int size = W_LumpLength(lump);
    if (size <= 40 || size > 65535 + 8) return 0;
    const uint8_t *d = W_CacheLumpNum(lump, PU_CACHE);
    if (d[0] != 3 || d[1] || d[6] || d[7]) return 0;
    unsigned rate = d[2] | (d[3] << 8);
    unsigned samples = d[4] | (d[5] << 8);
    if (rate < 8000 || samples <= 32 || samples > (unsigned)size - 8) return 0;

    // DMX pads each end with 16 samples. Keep one trailing sample for interpolation.
    d += 8 + 16;
    unsigned step = sample_step(rate);
    unsigned count = 1 + (((samples - 32) << 16) - 1) / step;
    int16_t *pcm = malloc(count * sizeof(*pcm));
    if (!pcm) return 0;
    int gain = (volume * 256 + 7) / 15;
    for (unsigned i = 0, pos = 0; i < count; ++i, pos += step) {
        const uint8_t *s = d + (pos >> 16);
        int frac = (pos >> 8) & 255;
        int sample = (s[0] - 128) * 256 + (s[1] - s[0]) * frac;
        pcm[i] = (sample * gain) >> 8;
    }
    int ok = sdk_play_pcm(pcm, count);
    free(pcm);
    if (!ok) return 0;
    started = sdk_millis();
    duration = (count * 1000 + 22049) / 22050;
    return 1;
}

// A tic can stop and restart multiple effects. Submit just the winner each frame.
void I_SubmitSound(void) {
    if (state == QUEUED && play_effect()) state = PLAYING;
    else if (state == STOPPING || state == QUEUED) {
        sdk_play_pcm(NULL, 0);
        state = IDLE;
    }
}

void I_ShutdownSound(void) { sdk_play_pcm(NULL, 0); state = IDLE; }
void I_InitSound(void) {}
void I_SetChannels(void) {}
void I_UpdateSound(void) {}

// Music is disabled.
void I_InitMusic(void) {}
void I_ShutdownMusic(void) {}
void I_SetMusicVolume(int v) { (void)v; }
void I_PauseSong(int h) { (void)h; }
void I_ResumeSong(int h) { (void)h; }
int I_RegisterSong(void *data) { (void)data; return 0; }
void I_PlaySong(int h, int looping) { (void)h; (void)looping; }
void I_StopSong(int h) { (void)h; }
void I_UnRegisterSong(int h) { (void)h; }
