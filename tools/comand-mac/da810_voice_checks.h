/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Offline DSP1 microphone / speech input and DSP2 CD recording. */
#include <math.h>

static unsigned mic_words, mic_output;

static uint32_t mic_input(void *bus, unsigned ch, unsigned n, unsigned slot)
{
    /* A square wave on McASP1 AXR0, one period per 64 input words. */
    if (ch == 2 && !n) {
        return mic_words++ & 32 ? 0xff000000 : 0x01000000;
    }
    return 0;
}

static void mic_capture(void *bus, unsigned ch, unsigned n, unsigned slot, uint32_t word)
{
    if (ch == 3 && n == 1 && (int16_t)word) {
        mic_output++;
    }
    capture(bus, ch, n, slot, word);
}

static bool voice_wait(Da810 *d, unsigned cycles, bool expect_hint)
{
    static Da810Idle idle;
    memset(&idle, 0, sizeof idle);
    uint64_t end = d->cycles + cycles;
    while (!hint && d->cycles < end) {
        if (!da810_idle(d, &idle, end) && !da810_step(d)) {
            return false;
        }
    }
    if (hint != expect_hint) {
        fprintf(stderr, "Unexpected DSP voice interrupt state at %08x\n", d->pc);
        return false;
    }
    if (hint) {
        hint = false;
        da810_hpic(d, 5);
    }
    return true;
}

/* Mode 13 in DSP1.DLL's MicModeSet table. Send a different square wave on
 * each slot, one at a time, with silence around the two bursts. */
static int stereo_pulse(unsigned index, unsigned slot)
{
    if (index < 512 || (index - 512) / 512 != slot) {
        return 0;
    }
    return index & (slot ? 16 : 32) ? 1 : -1;
}

static uint32_t stereo_input(void *bus, unsigned ch, unsigned n, unsigned slot)
{
    return ch == 2 && !n ? stereo_pulse(mic_words++, slot) * 0x02000000 : 0;
}

static void stereo_capture(void *bus, unsigned ch, unsigned n, unsigned slot, uint32_t word)
{
    /* Both channels arrive 639 slots after the input at the firmware's
     * measured gain of 2.29086. mic_words includes the most recent input. */
    if (ch == 3 && n == 1 && mic_words >= 640 && mic_words < 640 + 1792) {
        int32_t expected = stereo_pulse(mic_words - 640, slot) * 76868504;
        mic_output += (int32_t)word == expected;
    }
    capture(bus, ch, n, slot, word);
}

static bool mic_mode(Da810 *d, unsigned mode)
{
    host_word(d, 8, HOST + 4);
    host_word(d, 4, 2);
    host_word(d, 4, 0);
    if (!command(d, HOST, (mode << 16) | 0x104, 0x8104)) {
        return false;
    }
    /* Mode changes log command 6 at c012e5f0. */
    static const unsigned events[] = {0x100, 0x101, 0x222, 0x104};
    for (unsigned i = 0; i < (mode == 1 ? 4 : 1); i++) {
        if (!voice_wait(d, 4000000, true)) {
            return false;
        }
        host_word(d, 8, HOST + 32);
        if (host_data(d) != 0x10006 || host_data(d) != events[i]) {
            return false;
        }
        host_word(d, 8, HOST + 32);
        host_word(d, 4, 0x18006);
    }
    return true;
}

static bool da810_stereo_checks(Da810 *d)
{
    if (!mic_mode(d, 2)) {
        return false;
    }
    mic_words = mic_output = 0;
    d->rx = stereo_input;
    d->tx = stereo_capture;
    bool ok = voice_wait(d, 24000000, false);
    d->rx = NULL;
    d->tx = capture;
    fprintf(stderr, "DSP stereo input: %u words, %u matched after 639 slots\n", mic_words, mic_output);
    return ok && mic_output == 1792;
}

/* DSP1 MicModeSet mode 1. Both AXR0 inputs run at 7,812.5 Hz in this
 * mode. Send four independent tones at 3, 7, 5 and 11 cycles per 128 frames. */
enum { MIX_WINDOW = 1024 };
static struct {
    unsigned in[4], out[2];
    int16_t pcm[2][MIX_WINDOW];
    bool invalid;
} mix;

static uint32_t mix_input(void *bus, unsigned ch, unsigned n, unsigned slot)
{
    static const unsigned bins[] = {3, 7, 5, 11};
    if (n || (ch != 2 && ch != 4)) {
        return 0;
    }
    unsigned i = ch - 2 + slot;
    return (int32_t)((1 << 25) * sin((6.283185307179586 / 128) * bins[i] * mix.in[i]++));
}

static void mix_capture(void *bus, unsigned ch, unsigned n, unsigned slot, uint32_t word)
{
    if (ch == 5 && n == 1) {
        unsigned i = mix.out[slot]++;
        /* c0131ed6 unmutes after 30 blocks of 128, plus serial buffering. */
        mix.invalid |= (word & 65535) != 0 || (i < 4096 && word);
        mix.pcm[slot][i % MIX_WINDOW] = word >> 16;
    }
}

static double mix_gain(unsigned slot, unsigned bin)
{
    double s = 0, c = 0;
    for (unsigned i = 0; i < MIX_WINDOW; i++) {
        double angle = (6.283185307179586 / 128) * bin * i;
        s += mix.pcm[slot][i] * sin(angle);
        c += mix.pcm[slot][i] * cos(angle);
    }
    /* The input peak was 512 counts in the upper halfword. */
    return hypot(s, c) / (MIX_WINDOW * 256);
}

static bool da810_mix_checks(Da810 *d)
{
    memset(&mix, 0, sizeof mix);
    d->rx = mix_input;
    d->tx = mix_capture;
    if (!voice_wait(d, 3500000, false) || !mic_mode(d, 1) || !voice_wait(d, 5000000, false) ||
        !command(d, HOST, 0x105, 0x8105)) {
        return false;
    }
    /* Measure after the mode change. The handshake itself may pause on
     * external fills. Each slot then repeats every 36,864 CPU cycles. */
    unsigned before[] = {mix.out[0], mix.out[1]};
    uint64_t start = d->cycles;
    if (!voice_wait(d, 210000000, false)) {
        return false;
    }
    for (unsigned i = 0; i < 2; i++) {
        unsigned n = mix.out[i] - before[i];
        if (n < (d->cycles - start) / 36864 || n > (d->cycles - start + 36863) / 36864) {
            return false;
        }
    }
    /* Slot 0 mixes both McASP1 inputs. Slot 1 carries McASP2 slot 0. */
    double a = mix_gain(0, 3), b = mix_gain(0, 7), c = mix_gain(1, 5);
    fprintf(stderr, "DSP McASP2: %u/%u samples, gains %.3f %.3f %.3f\n", mix.out[0], mix.out[1], a, b, c);
    return !mix.invalid &&
           fabs(a - 3.12) < 0.1 && fabs(b - 3.25) < 0.1 && fabs(c - 0.348) < 0.01 &&
           mix_gain(0, 11) < 0.01 && mix_gain(1, 11) < 0.01;
}

/* DspIstVrSignalRdy and DspIstSendDmaData use high halfword first
 * for addresses and byte counts in the DSP-to-host mailbox. */
static bool voice_buffer(Da810 *d, uint32_t box, unsigned op, uint32_t addr, unsigned size,
                         Da810Track *tracks)
{
    /* Recording shares HINT with all three decoders. They may request
     * another input block while an encode is in progress. */
    uint64_t limit = d->cycles + 28800000;
    for (;;) {
        if (d->cycles >= limit || !voice_wait(d, limit - d->cycles, true)) {
            return false;
        }
        if (!tracks || (da810_master_read(d, box) & 65535) == op) {
            break;
        }
        if (!decoder_request(d, tracks)) {
            return false;
        }
    }
    host_word(d, 8, box);
    uint32_t cmd = host_data(d), middle = host_data(d), last = host_data(d);
    unsigned bytes = (middle & 0xffff0000) | (last & 65535);
    /* Input repeats the requested size in h5:h6. Output h5=2 marks EOF. */
    if (cmd != ((addr & 0xffff0000) | op) || (middle & 65535) != (addr & 65535) ||
        bytes != size || (op == 0x21 && (last >> 16) != 2)) {
        fprintf(stderr, "Unexpected DSP buffer at %08x: %08x %08x %08x\n", box, cmd, middle, last);
        return false;
    }
    host_word(d, 8, box);
    host_word(d, 4, cmd | 0x8000);
    host_word(d, 8, addr);
    return true;
}

static bool da810_mic_checks(Da810 *d)
{
    /* Mic initialization and start/stop take effect asynchronously.
     * Stopping speech capture delivers a final 12,000-byte block. */
    mic_words = mic_output = 0;
    d->rx = mic_input;
    d->tx = mic_capture;
    bool mic = voice_wait(d, 3500000, false) && command(d, HOST, 0x105, 0x8105) &&
               voice_wait(d, 10000000, false) && command(d, HOST, 0x106, 0x8106) &&
               voice_wait(d, 4000000, false) && command(d, HOST, 0x10109, 0x8109) &&
               voice_wait(d, 10000000, false) && command(d, HOST, 0x109, 0x8109) &&
               voice_buffer(d, HOST + 32, 0x10a, 0xc0200000, 12000, NULL);
    d->rx = NULL;
    d->tx = capture;
    if (!mic || mic_words < 2500 || mic_output < 100) {
        return false;
    }
    fprintf(stderr, "DSP microphone: %u words, %u nonzero output words\n", mic_words, mic_output);
    return true;
}

static bool da810_record_checks(Da810 *d, Da810Track *tracks)
{
    /* Each buffer holds 48 CD sectors, packed little-endian stereo. */
    enum { ENC = HOST + 64, BYTES = 48 * 2352 };
    if (!command(d, ENC, 0x32, 0x8032)) {
        return false;
    }
    for (unsigned block = 0; block < 4; block++) {
        if (!voice_buffer(d, ENC + 32, 0x35, 0xc0357000 + block % 2 * BYTES, BYTES, tracks)) {
            return false;
        }
        for (unsigned i = 0; i < BYTES / 4; i++) {
            double phase = (block * (BYTES / 4) + i) * (6.283185307179586 * 500 / 44100);
            uint16_t left = (int16_t)(8000 * sin(phase));
            uint16_t right = (int16_t)(8000 * sin(2 * phase));
            host_word(d, 4, left | ((uint32_t)right << 16));
        }
        da810_master_write(d, ENC + 4, (BYTES & 65535) | (block == 3 ? 0x20000 : 0));
        if (!command(d, ENC, (BYTES & 0xffff0000) | 0x33, 0x8033)) {
            return false;
        }
    }
    /* 100 MPEG-1 Layer III frames at the firmware default of 192 kb/s. */
    const unsigned size = 62694;
    if (!voice_buffer(d, ENC + 32, 0x21, 0xc03c5400, size, tracks)) {
        return false;
    }
    encoded_bytes = size;
    for (unsigned i = 0; i < encoded_bytes; i += 4) {
        uint32_t word = host_data(d);
        memcpy(encoded + i, &word, sizeof word);
    }
    fprintf(stderr, "DSP recording: %u stereo pairs, %u MP3 bytes\n", BYTES, encoded_bytes);
    da810_master_write(d, ENC + 4, encoded_bytes);
    return command(d, ENC, 0x22, 0x8022) && command(d, ENC, 0x34, 0x8034);
}
