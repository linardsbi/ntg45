/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Standalone little-endian host for da810_checks.py. */
#include <stdio.h>
#include <stdlib.h>
#include "da810.h"

static uint32_t *pages[1 << 20];
static bool hint;
static unsigned output_lane;
static unsigned transmitted, completions;
enum { TRACK_PAIRS = 80000 };
static int32_t samples[3][TRACK_PAIRS][2];
static uint32_t last_frame[6];
static uint32_t cinit[339420 / 4]; /* Original input, independent of DSP writes. */

static uint32_t read_word(void *bus, uint32_t addr)
{
    uint32_t *page = pages[addr >> 12];
    return page ? page[(addr & 4095) >> 2] : 0;
}

static void capture(void *bus, unsigned ch, unsigned n, unsigned slot, uint32_t word)
{
    if (ch != 1) {
        return;
    }
    unsigned frame = transmitted / 6;
    if (slot > 1 || n < 7 || n > 9 || transmitted % 6 != slot * 3 + n - 7) {
        fprintf(stderr, "Unexpected McASP0 word on AXR%u slot %u at %u\n", n, slot, transmitted);
        exit(1);
    }
    last_frame[transmitted % 6] = word;
    if (frame < TRACK_PAIRS) {
        samples[n - 7][frame][slot] = word;
    }
    transmitted++;
}

static void write_word(void *bus, uint32_t addr, uint32_t value)
{
    if (addr == 0x01c02268 && (value & 0x2000) && !(read_word(bus, addr) & 0x2000)) {
        completions++;
    }
    uint32_t **page = &pages[addr >> 12];
    if (!*page) {
        *page = calloc(1024, sizeof(uint32_t));
        if (!*page) {
            exit(1);
        }
    }
    (*page)[(addr & 4095) >> 2] = value;
    if (addr == 0x01e10030 && (value & 4)) {
        hint = true;
    }
}

static void host_word(Da810 *d, unsigned off, uint32_t word)
{
    da810_host_write(d, off, word);
    da810_host_write(d, off + 2, word >> 16);
}

static uint32_t host_data(Da810 *d)
{
    uint32_t low = da810_host_read(d, 4);
    return low | (uint32_t)da810_host_read(d, 6) << 16;
}

static bool hpi_fifo_checks(void)
{
    Da810 d = { .read = read_word, .write = write_word,
                .timer_next = UINT64_MAX, .audio_next = UINT64_MAX };
    const uint32_t a = 0xc1004000;
    da810_hpi_init(&d);
    da810_host_write(&d, 0, DA810_HWOB);
    host_word(&d, 8, a);
    for (unsigned i = 0; i < 16; i++) {
        write_word(NULL, a + 4 * i, 0);
    }
    for (unsigned i = 1; i <= 3; i++) {
        host_word(&d, 4, i);
    }
    if (read_word(NULL, a) || read_word(NULL, a + 8)) {
        return false;
    }
    host_word(&d, 4, 4);
    if (read_word(NULL, a) != 1 || read_word(NULL, a + 12) != 4) {
        return false;
    }
    /* A new word restarts the partial burst timeout. */
    host_word(&d, 4, 5);
    d.cycles += 319;
    host_word(&d, 4, 6);
    d.cycles += 319;
    da810_peripherals(&d);
    if (read_word(NULL, a + 16) || read_word(NULL, a + 20)) {
        return false;
    }
    /* NOP 5 in parallel with a load. The burst expires after E1,
     * so E3 must see the new data and E5 must retire that value. */
    d.pc = a + 256;
    write_word(NULL, d.pc, 0x00008000);
    if (!da810_load_store(&d, a + 16, UINT32_MAX, 1, 4, false, false) ||
        !da810_step(&d) || d.cycles != 643 || d.reg[1] != 5 || read_word(NULL, a + 20) != 6) {
        return false;
    }
    /* FETCH fills eight slots. The fourth read captures the next four. */
    host_word(&d, 8, a);
    da810_host_write(&d, 0, DA810_HWOB | DA810_HPI_FETCH);
    write_word(NULL, a, 17);
    write_word(NULL, a + 28, 18);
    if ((da810_host_read(&d, 0) & DA810_HPI_FETCH) || read_word(NULL, DA810_HPIAR) != a) {
        return false;
    }
    for (unsigned i = 1; i <= 13; i++) {
        if (host_data(&d) != (i <= 6 ? i : i == 13 ? 20 : 0)) {
            return false;
        }
        if (i == 4) {
            write_word(NULL, a + 32, 19);
            write_word(NULL, a + 48, 20);
        }
    }
    /* Both direction changes flush a shared port. Reset drops the tail. */
    host_word(&d, 4, 21);
    write_word(NULL, a + 56, 22);
    if (host_data(&d) != 22 || read_word(NULL, a + 52) != 21) {
        return false;
    }
    host_word(&d, 8, a);
    host_word(&d, 4, 23);
    host_word(&d, 4, 24);
    da810_store(&d, DA810_HPIC, DA810_HPI_RESET);
    da810_store(&d, DA810_HPIC, 0);
    host_word(&d, 8, a);
    if (read_word(NULL, a) != 17 || read_word(NULL, a + 4) != 2) {
        return false;
    }
    host_word(&d, 4, 25);
    host_word(&d, 4, 26);
    da810_boot_reset(&d);
    return !d.hpi.count && !d.hpi.deadline && read_word(NULL, a) == 17 &&
           read_word(NULL, a + 4) == 2;
}

static bool hpi_checks(Da810 *d)
{
    da810_hpi_init(d);
    if (da810_host_read(d, 0) != 0x48 || da810_host_read(d, 2) != 0x48) {
        return false;
    }
    /* High half first, shared byte address, reads latch on the first beat. */
    da810_host_write(d, 0, 0);
    da810_host_write(d, 8, 0);
    da810_host_write(d, 10, 0x120);
    da810_host_write(d, 4, 0x1234);
    if (read_word(NULL, 0x120)) {
        return false;
    }
    da810_host_write(d, 6, 0x5678);
    if (da810_host_read(d, 8) || da810_host_read(d, 10) != 0x124) {
        return false;
    }
    da810_host_write(d, 8, 0);
    da810_host_write(d, 10, 0x120);
    if (da810_host_read(d, 12) != 0x1234) {
        return false;
    }
    write_word(NULL, 0x120, 0x12340000);
    if (da810_host_read(d, 14) != 0x5678 || read_word(NULL, DA810_HPIAR) != 0x120) {
        return false;
    }
    /* Low half first, independent word addresses. HPIASEL only affects HPIA. */
    write_word(NULL, DA810_SYS + 0x180, 0x8000);
    da810_host_write(d, 2, 0x201);
    host_word(d, 8, 0x50);
    da810_host_write(d, 0, 0xa01);
    host_word(d, 8, 0x48);
    write_word(NULL, 0x140, 0);
    host_word(d, 4, 0x01234567);
    if (da810_host_read(d, 2) != 0xb49 || read_word(NULL, 0x140) ||
        host_data(d) != 0x12340000 || da810_host_read(d, 8) != 0x49 ||
        da810_host_read(d, 10) || read_word(NULL, DA810_HPIAW) != 0x51) {
        return false;
    }
    /* Independent reads leave the write posted until HPIAW is loaded. */
    if (read_word(NULL, 0x140)) {
        return false;
    }
    da810_host_write(d, 0, 0x201);
    host_word(d, 8, 0x51);
    if (read_word(NULL, 0x140) != 0x01234567) {
        return false;
    }
    da810_store(d, DA810_HPIC, DA810_HPI_RESET);
    da810_host_write(d, 0, 1);
    host_word(d, 4, 42);
    if (da810_host_read(d, 0) != 0x1c9 || read_word(NULL, DA810_HPIAW) != 0x51) {
        return false;
    }
    da810_store(d, DA810_HPIC, DA810_HINT);
    da810_host_write(d, 0, 3);
    da810_store(d, DA810_HPIC, DA810_DSPINT);
    if (da810_host_read(d, 0) != 0x14d || !(read_word(NULL, DA810_INTC + 4) & 4)) {
        return false;
    }
    da810_host_write(d, 2, 5);
    write_word(NULL, DA810_SYS + 0x180, 0);
    da810_host_write(d, 0, 0);
    return !da810_host_read(d, 0) && read_word(NULL, DA810_HPIC) == 0x149;
}

static uint32_t load_record(Da810 *d)
{
    uint32_t header[3];
    if (fread(header, sizeof header, 1, stdin) != 1 || ((header[0] | header[1]) & 3) ||
        header[1] > 1125320 || header[0] + header[1] < header[0]) {
        fprintf(stderr, "Invalid DA810 image record\n");
        exit(1);
    }
    bool table = header[0] == 0xc0163280;
    if (table && header[1] != sizeof cinit) {
        fprintf(stderr, "Unexpected DA810 initialization table size\n");
        exit(1);
    }
    host_word(d, 8, header[0]);
    for (unsigned i = 0; i < header[1]; i += 4) {
        uint32_t word;
        if (fread(&word, sizeof word, 1, stdin) != 1) {
            fprintf(stderr, "Short DA810 image record\n");
            exit(1);
        }
        host_word(d, 4, word);
        if (table) {
            cinit[i / 4] = word;
        }
    }
    return header[0];
}

static bool check_data(Da810 *d)
{
    unsigned count = 0, bytes = 0, offset = 0;
    while (offset + 4 <= sizeof cinit && cinit[offset / 4]) {
        unsigned size = cinit[offset / 4];
        if (offset + 8 > sizeof cinit || size > sizeof cinit - offset - 8) {
            return false;
        }
        uint32_t dest = cinit[offset / 4 + 1];
        const unsigned char *src = (const unsigned char *)cinit + offset + 8;
        for (unsigned i = 0; i < size; i++) {
            uint32_t addr = dest + i;
            if ((uint8_t)(da810_cache_peek(d, addr & ~3u) >> ((addr & 3) * 8)) != src[i]) {
                fprintf(stderr, "Record %u mismatch at %08x\n", count, addr);
                return false;
            }
        }
        count++;
        bytes += size;
        offset += (size + 15) & ~7u;
    }
    fprintf(stderr, "DA810 initialization: %u records, %u bytes\n", count, bytes);
    return offset + 4 == sizeof cinit && count == 344 && bytes == 335421;
}

enum { MP3 = 0, WMA = 1, AAC = 3 };
enum { HOST = 0x11800400, DEC1 = 0x11800480 };

static bool command(Da810 *d, uint32_t slot, unsigned request, unsigned expected)
{
    uint64_t start = d->cycles;
    unsigned before = d->returns;
    host_word(d, 8, slot);
    host_word(d, 4, request);
    if (!da810_hpic(d, 3) || da810_hpic(d, 3)) {
        return false;
    }
    /* Standalone 20 ms host budget, including cold decoder setup. */
    while (d->cycles - start < 5760000 && da810_step(d)) {
        uint32_t reply = da810_master_read(d, slot);
        if ((reply & 0x8000) && d->returns > before && d->pipeline >= d->busy_until &&
            !(d->control[2] & 16) && (d->control[4] & 16)) {
            fprintf(stderr, "DSP %08x %04x -> %08x after %u cycles at %08x\n",
                    slot, request, reply, (unsigned)(d->cycles - start), d->pc);
            return !(read_word(NULL, 0x01e10030) & 2) && reply == expected;
        }
    }
    fprintf(stderr, "Missing reply to %04x at %08x, PC %08x\n", request, slot, d->pc);
    return false;
}

static uint8_t encoded[65536];
static unsigned encoded_bytes;

static bool request_size(unsigned decoder, unsigned request, unsigned size)
{
    if (decoder == WMA) {
        static const unsigned packets[] = {30, 1292, 11776, 12800};
        return request < sizeof packets / sizeof *packets && size == packets[request];
    }
    if (decoder == AAC) {
        return request == 0 ? size == 16 : size == 1544 || size == 3072;
    }
    if (request < 2) {
        return size == 3072;
    }
    return encoded_bytes ? size == 9216 : size == 5760 || size == 2304 || size == 3072;
}

#include "da810_transport_checks.h"
#include "da810_voice_checks.h"
#include "da810_multi_checks.h"

static bool stream(Da810 *d, unsigned decoder, uint64_t duration, bool full)
{
    Da810Track t;
    if (!track_start(d, &t, decoder) || !track_run(d, &t, d->cycles + duration)) {
        return false;
    }
    unsigned pairs = transmitted / 6 - t.first;
    fprintf(stderr, "DSP stream: %u requests, %u bytes, %u stereo pairs\n", t.requests, t.bytes, pairs);
    if (t.ended || t.requests < (full || decoder == WMA ? 4 : 2) ||
        pairs < 11520 || da810_master_read(d, t.port) != 0x8012 || !track_output(pairs)) {
        return false;
    }
    if (!full) {
        return true;
    }
    if (!command(d, t.port, 0x36, 0x8036)) {
        return false;
    }
    uint32_t position = da810_master_read(d, t.port + 4);
    if (!position || position > t.bytes || !command(d, t.port, 3, 0x8003)) {
        fprintf(stderr, "Invalid decoder position %u/%u or missing Stop\n", position, t.bytes);
        return false;
    }
    unsigned from = transmitted / 6;
    if (!track_quiet(d, 75000000) || transmitted / 6 - from < 9216) {
        return false;
    }
    fprintf(stderr, "Decoder position %u bytes, silent after Stop at pair %u\n", position, transmitted / 6);
    return true;
}

#include "da810_cpu_checks.h"
#include "da810_float_checks.h"
#include "da810_dma_checks.h"
#include "da810_timer_checks.h"
#include "da810_pins_checks.h"
#include "da810_soc_checks.h"

static bool boot(Da810 *d, bool full)
{
    transmitted = completions = 0;
    hint = false;
    da810_boot_reset(d);
    if (read_word(NULL, 0x01c02250) || read_word(NULL, 0x01c02268) ||
        read_word(NULL, 0x01d00044) || read_word(NULL, 0x01d04180) ||
        d->audio_next != UINT64_MAX || d->timer_next != UINT64_MAX ||
        da810_host_read(d, 0) != 0x48) {
        fprintf(stderr, "Stale peripheral state at DSP reset\n");
        return false;
    }
    da810_host_write(d, 0, DA810_HWOB);
    uint32_t entry = load_record(d);
    host_word(d, 8, DA810_BOOTADDR);
    host_word(d, 4, entry);
    host_word(d, 8, DA810_BOOTADDR);
    if (host_data(d) != entry || da810_host_write(d, 0, DA810_HWOB) ||
        !da810_host_write(d, 2, DA810_HWOB | DA810_DSPINT) ||
        da810_host_write(d, 2, DA810_HWOB | DA810_DSPINT)) {
        return false;
    }
    d->pc = read_word(NULL, DA810_BOOTADDR);
    while (!hint && d->cycles < 4000000 && da810_step(d)) {}
    if (!hint || da810_master_read(d, 0x1181fff8) != 0x77777777) {
        fprintf(stderr, "Bootstrap failed at %08x\n", d->pc);
        return false;
    }
    if (da810_hpic(d, 5) || read_word(NULL, DA810_HPIC) != 0x149) {
        return false;
    }
    hint = false;
    for (unsigned i = 0; i < 16; i++) {
        load_record(d);
    }
    host_word(d, 8, DA810_BOOTADDR);
    host_word(d, 4, 0xc022f000);
    bool entered = false, verified = false, idle = false;
    /* Allow cold initialization of the external SDRAM and caches. */
    while (d->cycles < 24000000 && !hint) {
        if (d->pc == 0xc022f000) {
            entered = da810_master_read(d, 0x1181fff8) == 0x99999999;
        }
        if (d->pc == 0xc0316fa4) {
            if (!entered || !check_data(d)) {
                fprintf(stderr, "DA810 initialization failed\n");
                return false;
            }
            verified = true;
        }
        if (d->pc == 0xc0145248 && d->returns) {
            idle = true;
            break;
        }
        if (!da810_step(d)) {
            break;
        }
    }
    if (!verified || !idle || !d->returns || d->interrupts != d->returns ||
        (d->control[26] & 12) != 12 || d->control[29] || d->control[31] ||
        d->control[5] != 0x80001c00 || read_word(NULL, 0x01c20018) != 24000 ||
        read_word(NULL, 0x01c04024) != 0xc0214000 + 4 * (transmitted + 3) ||
        read_word(NULL, 0x01c045e4) != 0xc0221800) {
        fprintf(stderr, "DA810 startup or timer failed at %08x after %u cycles (%u/%u)\n",
                d->pc, (unsigned)d->cycles, d->returns, d->interrupts);
        return false;
    }
    fprintf(stderr, "Scheduler reached idle, Timer 0 returned %u times\n", d->returns);
    if (full && !da810_reload_checks()) {
        fprintf(stderr, "DSP nested loop copy failed\n");
        return false;
    }
    if (full && !da810_idle_checks(d)) {
        fprintf(stderr, "DSP idle equivalence check failed\n");
        return false;
    }
    /* CE initializes all five command slots with bit 15 set. */
    for (unsigned i = 0; i < 5; i++) {
        da810_master_write(d, 0x11800400 + 64 * i, 0x8000);
    }
    return command(d, HOST, 1, 0x8001) && command(d, HOST, 0x100, 0x8100) &&
           command(d, HOST, 0x10c, 0x2810c) && command(d, HOST, 0x25, 0x7dc8025);
}

int main(int argc, char **argv)
{
    bool mixing = argc == 2 && !strcmp(argv[1], "--mix");
    bool multi = argc == 2 && !strcmp(argv[1], "--multi");
    bool full = argc == 1, voice = multi || (argc == 2 && !strcmp(argv[1], "--voice"));
    bool transport = argc == 2 && !strcmp(argv[1], "--transport");
    bool restart = argc == 2 && !strcmp(argv[1], "--restart");
    unsigned decoder = MP3;
    if (argc == 2 && !strcmp(argv[1], "--aac")) {
        decoder = AAC;
    } else if (argc == 2 && !strcmp(argv[1], "--wma")) {
        decoder = WMA;
    } else if (argc == 2 && !strcmp(argv[1], "--dec2")) {
        output_lane = 1;
    } else if (argc == 2 && !strcmp(argv[1], "--dec3")) {
        output_lane = 2;
    } else if (!mixing && !restart && !transport && !voice && !full && (argc != 2 || strcmp(argv[1], "--signal"))) {
        return 2;
    }
    if (!da810_arithmetic_checks() || !da810_packet_checks() || !da810_vector_checks() ||
        !da810_bank_checks() || !da810_interlock_checks() || !da810_replay_checks() ||
        !da810_interrupt_checks() || !da810_float_checks()) {
        fprintf(stderr, "DSP packet checks failed\n");
        return 1;
    }
    static Da810Cache cache;
    Da810 d = { .read = read_word, .write = write_word, .tx = capture, .cache = &cache };
    if (mixing) {
        return !boot(&d, false) || !da810_mix_checks(&d);
    }
    if (!boot(&d, full) || (restart && (!stream(&d, MP3, 95000000, false) || !boot(&d, false))) ||
        (voice && (!da810_mic_checks(&d) || !(multi ? da810_multi_checks(&d) : da810_record_checks(&d, NULL)))) ||
        !(transport ? da810_transport_checks(&d) : stream(&d, decoder, voice ? 96000000 :
                full || decoder != MP3 ? 160000000 : 95000000, full))) {
        fprintf(stderr, "DSP stream failed at %08x after %u cycles\n", d.pc, (unsigned)d.cycles);
        return 1;
    }
    if (!full) {
        return 0;
    }
    if (!stream(&d, AAC, 160000000, true)) {
        fprintf(stderr, "Decoder restart failed at %08x after %u cycles\n", d.pc, (unsigned)d.cycles);
        return 1;
    }
    fprintf(stderr, "PC %08x after %u cycles, %u returns, %u output completions, frames %u %u %u %u %u\n",
           d.pc, (unsigned)d.cycles, d.returns, completions,
           d.frames[1], d.frames[2], d.frames[3], d.frames[4], d.frames[5]);
    if (d.cycles < 470000000 || d.returns < 1600 || completions < 28 ||
        read_word(NULL, 0x01c02268) || d.frames[1] < 69000 || transmitted != d.frames[1] * 6 + d.slot[1] * 3 ||
        d.frames[2] < 24500 || d.frames[3] - d.frames[2] > 1 ||
        d.frames[4] < 12250 || d.frames[5] - d.frames[4] > 1) {
        return 1;
    }
    return !da810_stereo_checks(&d) || !da810_soc_checks(&d) || !da810_dma_checks(&d) ||
           !da810_timer_checks() || !hpi_checks(&d) || !hpi_fifo_checks();
}
