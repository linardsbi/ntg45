/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Synthetic arithmetic packet stream, with no dependency on the DVD. */
static uint32_t da810_arithmetic_read(void *bus, uint32_t addr)
{
    static const uint32_t program[] = {
        0xed3ae4aa, /* SHL A1,8,A2 then SHR A2,8,A3 (S3i cst3=7) */
        0x038f50f2, /* MVD A3,B7 */
        0x03044480, /* MPYHL A2,A1,A6 */
        0x00000000, /* NOP */
        0x0210d43a, /* ADD A6,B5:B4,B5:B4 */
        0x02104c22, /* SHL B5:B4,2,B5:B4 */
        0x0010081a, /* SAT B5:B4,B0 */
        0xe0200000, /* First word is compact */
        0x0411ed22, /* SHR B5:B4,15,B9:B8 */
    };
    return addr < sizeof program ? program[addr / 4] : 0;
}

static bool da810_arithmetic_checks(void)
{
    Da810 d = {.read = da810_arithmetic_read, .audio_next = UINT64_MAX, .timer_next = UINT64_MAX};
    d.reg[1] = 0xff0003;
    d.reg[36] = 0xc0000000;
    d.reg[37] = 0xff;
    for (unsigned cycle = 1; cycle <= 10; cycle++) {
        if (!da810_step(&d) || d.reg[39] != (cycle < 6 ? 0 : 0xffff0003) ||
            d.control[21] != (cycle < 9 ? 0u : 2u) ||
            (d.control[1] & 0x200) != (cycle < 9 ? 0u : 0x200u)) {
            return false; /* MVD takes four cycles. */
        }
    }
    return d.reg[2] == 0xff000300 && d.reg[6] == (uint32_t)-768 &&
           d.reg[36] == 0xfffff400 && d.reg[37] == 0xfe && d.reg[32] == 0x80000000 &&
           d.reg[40] == 0xfffdffff && d.reg[41] == 0xff;
}


static uint32_t da810_loop_read(void *opaque, uint32_t addr)
{
    static const uint32_t code[] = {
        /* SPLOOP 1, LDW *A5++,A2, NOP 4, SPKERNEL 5,0 || ADD A2,A3,A3, MV A3,A4 */
        0x00038000, 0x01143664, 0x00006000, 0x0a034001, 0x018c4078, 0x020c0fd8, 0, 0,
        /* SPLOOPD 1 || MVC B1,ILC, ADD 1,A1,A1, SPMASK L1 || ADD 2,A2,A2,
         * SPKERNEL 1,0 || ADD 1,B2,B2, NOP */
        0x0003a001, 0x068403a2, 0x00842058, 0x00070001, 0x01084058, 0x08034001,
        0x0108205a, 0,
        /* [B0] SPLOOPW 4, SUB B0,1,B0, NOP 2, SPKERNEL */
        0x2183e000, 0x0003e05a, 0x00002000, 0x00034000, 0,
        /* SUBSP .S2X A2,B3,B4 and .L2X A2,B3,B5, SUBDP .S2X A3:A2,B7:B6,B9:B8 */
        0x02087eba, 0x028c52ba, 0x0408defa, 0x0000a000,
    };
    if (addr == 128 || addr == 132) {
        return addr == 128 ? 0x001800e2 : 0x00008000; /* INT4: B IRP, NOP 5 */
    }
    return addr < sizeof code ? code[addr / 4] : addr >= 256 ? 1 + (addr - 256) / 4 : 0;
}

static bool da810_until(Da810 *d, uint32_t end, unsigned cycles)
{
    while (d->cycles < cycles && da810_step(d)) {}
    return d->pc == end && !d->loop.ii && d->cycles == cycles;
}

static uint32_t da810_vector_read(void *bus, uint32_t addr)
{
    return addr < 128 ? ((uint32_t *)bus)[addr / 4] : 0;
}

static void da810_vector_write(void *bus, uint32_t addr, uint32_t value)
{
    if (addr < 128) {
        ((uint32_t *)bus)[addr / 4] = value;
    }
}

/* LDW *A4,A6 || LDW *B4,B6 followed by four NOPs. The same
 * word can be broadcast, the next word uses its own bank, and
 * the next row in the same bank takes an extra bus cycle. */
static bool da810_bank_checks(void)
{
    uint32_t words[32] = {0x03100265, 0x031002e6, 0x00006000};
    for (unsigned offset = 0; offset <= 32; offset += 4) {
        Da810 d = {.bus = words, .read = da810_vector_read, .timer_next = UINT64_MAX,
                   .audio_next = UINT64_MAX};
        d.reg[4] = 0xc0000000;
        d.reg[36] = d.reg[4] + offset;
        d.reg[6] = d.reg[38] = 1;
        if (!da810_until(&d, 12, 5 + (offset == 32)) || d.pipeline != 5 || d.reg[6] || d.reg[38]) {
            return false;
        }
    }
    Da810Transfer a = {.addr = 0x11800100, .size = 2, .store = true};
    Da810Transfer b = {.addr = 0x11800102, .size = 2, .store = true};
    if (da810_bank_conflict(&a, &b)) {
        return false;
    }
    b.store = false;
    if (!da810_bank_conflict(&a, &b)) {
        return false; /* A read beside a write cannot use the same bank. */
    }
    a.store = false;
    a.size = 8;
    b.addr += 34;
    return da810_bank_conflict(&a, &b); /* Second half of the 64-bit load. */
}

/* Cross-file reads wait on ALU results, including delayed results
 * and address updates. Loads themselves bypass this interlock. */
static bool da810_interlock_checks(void)
{
    uint32_t words[32] = {
        0x00800078, 0x0084507a, 0x02043078, 0, 0x0290507a, 0x00004000,
        0x03103264, 0x0090507a, 0x00004000, 0x0298507a,
        0x03040c80, 0, 0x0298507a, 0x00004000,
        0x000403a2, 0x03100264, 0x00006000
    };
    Da810 d = {.bus = words, .read = da810_vector_read, .timer_next = UINT64_MAX,
               .audio_next = UINT64_MAX, .ts_enabled = true};
    d.reg[0] = 2;
    d.reg[34] = 3;
    /* A1 = A0 + A0, B1 = B2 + A1, A4 = A1 + B1, NOP, B5 = B2 + A4. */
    if (!da810_until(&d, 24, 10) || d.pipeline != 8 || d.reg[37] != 14) {
        return false;
    }
    words[31] = 17;
    d.reg[4] = 120;
    /* LDW *++A4[1],A6. B1 uses the updated A4 immediately. After
     * three NOPs B5 can use the fetched A6 without another stall. */
    if (!da810_until(&d, 40, 17) || d.reg[33] != 127 || d.reg[37] != 20) {
        return false;
    }
    /* MPY A0,A1,A6, NOP, ADD B2,A6,B5. */
    if (!da810_until(&d, 56, 24) || d.reg[37] != 11) {
        return false;
    }
    /* AMR write, then an address that uses it (SPRUFE8B §7.15). */
    d.reg[33] = 0;
    return da810_until(&d, 68, 31) && d.pipeline == 26 && d.reg[6] == 17 &&
           da810_control_read(&d, 10, 0) == 31;
}

/* The write to A1 and read from A1 through .L2X are adjacent.
 * The program fetch stalls once. A replay has no such interlock.
 * Only an active consumer triggers the loop buffer exception. */
static bool da810_replay_checks(void)
{
    uint32_t words[32] = {
        0x00838000, 0x00800078, 0x00034001, 0x2084507a,
    }; /* SPLOOP 2, ADD A0,A0,A1, SPKERNEL || [B0] ADD B2,A1,B1 */
    const Da810 init = {.bus = words, .read = da810_vector_read,
                        .timer_next = UINT64_MAX, .audio_next = UINT64_MAX,
                        .control = {[13] = 3, [26] = 4}, .reg = {[0] = 2, [34] = 3}};
    Da810 d = init;
    if (!da810_until(&d, 16, 8) || d.pipeline != 7 || d.reg[33] || d.control[29]) {
        return false;
    }
    d = init;
    for (unsigned i = 0; i < 4; ++i) {
        if (!da810_step(&d)) {
            return false;
        }
    }
    d.reg[32] = 1;
    if (!da810_step(&d) || d.pc != 32 || d.cycles != 14 || d.reg[33] ||
        d.control[7] != 16 || d.control[28] != 0x14004 || d.control[29] != 2 ||
        d.control[31] != 0x180 || d.loop.ii) {
        return false;
    }

    /* SPLOOP 2, LDW *A5++,A2, SPKERNEL, NOP 4. The transfer in
     * each even row wraps within the circular 16-byte buffer. The
     * empty row still ages pending loads through E3 and E5. */
    d = init;
    words[1] = 0x01143664;
    words[2] = 0x00034000;
    words[3] = 0x00006000;
    words[16] = 11;
    words[17] = 22;
    words[19] = 33;
    d.reg[5] = 76;
    d.control[0] = 0x30004;
    if (!da810_until(&d, 12, 7) || d.reg[5] != 72 || d.reg[2] != 33 ||
        !da810_until(&d, 16, 11) || d.reg[2] != 22) {
        return false;
    }

    /* A pending LDW *A4,A6 from the first iteration still completes
     * during entry, while the replay that required an AMR stall does not. */
    d = init;
    words[0] = 0x00038000;
    words[1] = 0x00034001;
    words[2] = 0x03100264;
    if (!da810_step(&d) || !da810_step(&d)) {
        return false;
    }
    d.amr_written = true;
    d.reg[4] = 4;
    return da810_step(&d) && d.pc == 32 && d.cycles == 11 && d.reg[6] == words[0] &&
           d.control[7] == 12 && d.control[31] == 0x180;
}

static bool da810_vector_checks(void)
{
    /* A2 and A5:A4 are arguments, A7:A6 receives the result. Check the
     * boundary cycle too, including SSR updates one cycle after saturation. */
    static const struct {
        uint32_t op, a2, a4, a5, a6, a7;
        unsigned latency, flags;
    } vectors[] = {
        {0x03100938, 0, UINT32_MAX, 0, 0x4f800000, 0, 4, 0}, /* INTSPU */
        {0x03100718, 0, 0, 128, UINT32_MAX, 127, 1, 1}, /* ABS 40 */
        {0x03104b00, -2, -3, 0, 6, -2, 4, 0}, /* MPY32SU */
        {0x03104670, -2, -3, 0, 6, -3, 4, 0}, /* MPY32US */
        {0x03104a00, -2, -3, 0, 6, 0, 4, 0}, /* MPY32 */
        {0x03104a38, -2, -2, 255, 1, 0, 1, 0}, /* CMPEQ 40 */
        {0x03104be0, 24 * 33, 128, 0, -128, 0, 1, 0}, /* EXT */
        {0x03104820, 1, INT32_MAX, 0, INT32_MAX, 0, 1, 4}, /* SADD .S */
        {0x031041f8, INT32_MIN, 1, 0, INT32_MIN, 0, 1, 1}, /* SSUB */
        {0x03104d00, 32768, 32768, 0, INT32_MAX, 0, 2, 16}, /* SMPY */
        {0x0c6e4e1e, 32768, 32768, 0, INT32_MAX, 0, 2, 16}, /* compact SMPY */
    };
    uint32_t words[32] = {0};
    const Da810 init = {.bus = words, .read = da810_vector_read, .write = da810_vector_write,
                        .audio_next = UINT64_MAX, .timer_next = UINT64_MAX};
    for (unsigned i = 0; i < sizeof vectors / sizeof *vectors; i++) {
        Da810 d = init;
        words[0] = vectors[i].op;
        words[7] = words[0] == 0x0c6e4e1e ? 0xe0204000 : 0;
        d.reg[2] = vectors[i].a2;
        d.reg[4] = vectors[i].a4;
        d.reg[5] = vectors[i].a5;
        unsigned t = vectors[i].latency;
        for (unsigned j = 1; j <= t + 1; j++) {
            if (!da810_step(&d) || d.reg[6] != (j < t ? 0 : vectors[i].a6) ||
                d.reg[7] != (j < t ? 0 : vectors[i].a7) ||
                d.control[21] != (j <= t ? 0 : vectors[i].flags)) {
                fprintf(stderr, "Arithmetic check %08x failed at cycle %u\n", words[0], j);
                return false;
            }
        }
    }

    Da810 d = init;
    words[0] = 0xc3105a64; /* [A0] LDW *++A4[A2], A6 */
    words[7] = 0xe0100000;
    d.reg[2] = 2;
    if (!da810_step(&d) || d.cycles != 5 || d.pc != 4 || d.reg[4] || d.reg[6]) {
        return false;
    }
    words[1] = 0x0000e120; /* BNOP +0, 7 */
    if (!da810_step(&d) || d.cycles != 11 || d.pc) {
        return false;
    }

    /* A4 wraps at 32 bytes, B4 at 64. One 8-byte write straddles the
     * boundary. Subsequent loads see both its tail and the adjacent bytes. */
    d = init;
    words[7] = 0;
    words[31] = 0x12345678;
    words[17] = 0x98765432;
    d.reg[36] = 126;
    d.reg[6] = 0x04030201;
    d.reg[7] = 0x08070605;
    da810_control_write(&d, 0, (5 << 21) | (4 << 16) | (2 << 8) | 1);
    words[0] = 0x031077f4; /* STNDW A7:A6,*B4++(3) */
    if (!da810_step(&d) || d.reg[36] != 65 || words[31] != 0x12345678) {
        return false;
    }
    d.reg[7] = 0; /* E1 already captured the store. */
    words[23] = 0;
    d.reg[4] = 94;
    words[1] = 0x03100334; /* LDNW *A4,A6 */
    words[2] = 0x03103d40; /* ADDAW A4,1,A6 */
    if (!da810_step(&d) || words[31] != 0x12345678 || !da810_step(&d) ||
        words[31] != 0x02015678 || words[16] != 0x06050403 || words[17] != 0x98760807 ||
        d.reg[6] != 66) {
        return false;
    }
    words[23] = 0xaabbccdd; /* A DMA write just before the load reaches E3. */
    if (!da810_step(&d) || d.reg[6] != 66) {
        return false;
    }
    words[23] = 0;
    if (!da810_until(&d, 24, 6) || d.reg[6] != 0x0403aabb) {
        return false;
    }
    d.reg[4] = 92;
    d.reg[2] = 2;
    words[6] = 0x03105a64; /* LDW *++A4[A2],A6 */
    return da810_until(&d, 44, 11) && d.reg[4] == 68 && d.reg[6] == words[17];
}

static bool da810_interrupt_checks(void)
{
    uint32_t words[32] = {0};
    Da810 d = {.bus = words, .read = da810_vector_read, .write = da810_vector_write,
               .audio_next = UINT64_MAX, .timer_next = UINT64_MAX};
    words[0] = 0x401c00e2; /* [B1] B NRP, predicate false */
    words[8] = 0x301c00e2; /* [!B0] B NRP */
    words[9] = 0x00008000; /* NOP 5 */
    da810_control_write(&d, 4, 18);
    da810_control_write(&d, 1, 2); /* GIE clear, PGIE set */
    if (!da810_step(&d)) {
        return false;
    }
    d.control[2] = 18;
    words[31] = 0x1234;
    if (!da810_until(&d, 24, 6) || d.interrupts ||
        !da810_load_store(&d, 124, UINT32_MAX, 1, 4, false, false)) {
        return false; /* Even an untaken branch protects the delay slots. */
    }
    da810_interrupts(&d);
    if (d.pc != 32 || d.cycles != 15 || d.reg[1] != 0x1234 || d.control[7] != 24 ||
        d.control[4] != 17 || d.control[2] != 16 || d.control[1] != 2 || d.control[26] != 0x200 ||
        !da810_until(&d, 24, 21) || d.returns != 1 || d.control[4] != 19 || d.control[26]) {
        return false;
    }
    da810_control_write(&d, 1, 1);
    da810_interrupts(&d);
    if (d.pc != 128 || d.control[6] != 24 || d.control[2] || d.interrupts != 2) {
        return false;
    }
    d.loop.ii = 1;
    d.control[2] = 2;
    da810_interrupts(&d);
    if (d.loop.ii || d.control[28] != 0x4200 || d.control[7] != 128 || da810_missed_stall(&d)) {
        return false;
    }

    /* With GEE set, NMI is a sticky exception even in branch slots. */
    d = (Da810){.bus = words, .read = da810_vector_read,
                .audio_next = UINT64_MAX, .timer_next = UINT64_MAX};
    da810_control_write(&d, 26, 4);
    da810_control_write(&d, 26, 11); /* GEE stays set */
    da810_control_write(&d, 4, 2);
    d.control[2] = 2;
    da810_interrupts(&d);
    if (d.pc != 32 || d.control[26] != 0x404 || d.control[28] != 0x1000f ||
        d.control[4] != 1 || d.control[1] & 1 || d.control[29] != 0x80000000u ||
        !da810_until(&d, 0, 15) || d.control[26] != 15 || !(d.control[1] & 1)) {
        return false;
    }
    d.control[2] = 2;
    da810_interrupts(&d);
    if (d.interrupts != 1 || d.control[2] || !da810_step(&d)) {
        return false; /* Repeated edge ignored until ECR clears NXF. */
    }
    da810_control_write(&d, 29, 0x80000000u);
    d.control[2] = 2;
    da810_interrupts(&d);
    if (d.pc != 32 || d.control[28] != 0x1800f || d.control[7] != 4) {
        return false;
    }
    /* Internal exceptions ignore NMIE. A second fault saves IRP and
     * ITSR without overwriting the first fault's return state. */
    d.loop.ii = 1;
    if (!da810_missed_stall(&d) || d.pc || d.loop.ii || d.control[6] != 32 ||
        d.control[27] != 0x4404 || d.control[7] != 4 || d.control[28] != 0x1800f ||
        d.control[29] != 0x80000002u || d.control[31] != 0x180) {
        return false;
    }
    da810_control_write(&d, 29, 2);
    da810_control_write(&d, 31, ~0x1ffu);
    return d.control[29] == 0x80000000u && !d.control[31];
}

static bool da810_packet_checks(void)
{
    const Da810 init = {.read = da810_loop_read, .audio_next = UINT64_MAX, .timer_next = UINT64_MAX};
    Da810 d = init;
    d.reg[5] = 256;
    if (!da810_until(&d, 24, 8) || d.reg[4] || d.reg[5] != 256) {
        return false; /* ILC=0 suppresses the entire load and its auto-increment. */
    }
    d = init;
    d.control[13] = 5;
    d.reg[5] = 256;
    if (!da810_until(&d, 24, 12) || d.reg[4] != 15 || d.reg[5] != 276) {
        return false; /* Five overlapping loads summed at exactly five cycles' latency. */
    }
    d = init;
    d.pc = 32;
    d.reg[33] = 2;
    if (!da810_until(&d, 64, 9) || d.reg[1] != 5 || d.reg[2] != 2 || d.reg[34] != 6) {
        return false; /* Six iterations with a single masked L1 slot. */
    }
    d = init;
    d.pc = 64;
    d.reg[32] = 2;
    if (!da810_until(&d, 80, 13) || d.reg[32] != UINT32_MAX) {
        return false; /* The while condition sees B0 three cycles before each boundary. */
    }
    /* Interrupt all three kernels while live. Neither the parallel MVC
     * nor the masked ADD may run twice on re-entry. Older overlapping
     * loads must complete and contribute to the sum exactly once. */
    for (unsigned entry = 0; entry <= 64; entry += 32) {
        d = init;
        d.pc = entry;
        d.reg[5] = 256;
        d.reg[33] = d.reg[32] = 22;
        d.control[13] = 26;
        da810_control_write(&d, 1, 1);
        da810_control_write(&d, 4, 18);
        while (d.cycles < 11 && da810_step(&d)) {}
        if (!(da810_control_read(&d, 26, 0) & 0x4000)) {
            return false;
        }
        d.control[2] = 16;
        unsigned end = entry == 0 ? 24 : entry == 32 ? 64 : 80;
        while ((d.pc != end || d.loop.ii || !d.returns) && d.cycles < 200 && da810_step(&d)) {}
        if (d.pc != end || d.control[6] != entry || d.control[27] != 0x4001 ||
            d.interrupts != 1 || d.returns != 1 || da810_control_read(&d, 26, 0) != 1 ||
            (entry == 0 && (d.reg[4] != 351 || d.reg[5] != 360)) ||
            (entry == 32 && (d.reg[1] != 25 || d.reg[2] != 2 || d.reg[34] != 26)) ||
            (entry == 64 && d.reg[32] != UINT32_MAX)) {
            fprintf(stderr, "Interrupted loop %u failed at %08x after %u cycles\n",
                    entry, d.pc, (unsigned)d.cycles);
            return false;
        }
    }
    d = init;
    d.pc = 84;
    d.reg[2] = 0x3fa00000;
    d.reg[35] = 0x3e800000;
    d.reg[3] = 0x3ff40000;
    d.reg[39] = 0x3fd00000;
    return da810_until(&d, 100, 9) && d.reg[36] == 0x3f800000 && d.reg[37] == d.reg[36] &&
           d.reg[41] == 0x3ff00000 && d.reg[40] == d.reg[2];
}

/* Exercise both nested software pipelines in the original image with
 * private buffers. Each invocation must copy four independent 96-word
 * spans, reusing the loop rows between channels without reloading code. */
typedef struct {
    unsigned written[4];
    bool invalid;
} Da810LoopCopy;

static uint32_t da810_copy_read(void *bus, uint32_t addr)
{
    if (addr >= 0x10c18 && addr < 0x10c28) {
        return 0x20000 + ((addr - 0x10c18) / 4) * 4096;
    }
    if (addr >= 0xc04a4000 && addr < 0xc04a5010) {
        return addr ^ 0xaaaaaaaa;
    }
    return read_word(NULL, addr);
}

static void da810_copy_write(void *bus, uint32_t addr, uint32_t value)
{
    Da810LoopCopy *copy = bus;
    unsigned channel = (addr - 0x20000) / 4096;
    unsigned index = (addr & 4095) / 4;
    if (channel >= 4 || index >= 96 || copy->written[channel] % 96 != index ||
        value != da810_copy_read(bus, 0xc04a4000 + channel * 1028 + 4 * index)) {
        copy->invalid = true;
        return;
    }
    copy->written[channel]++;
}

static bool da810_reload_checks(void)
{
    Da810LoopCopy copy = {0};
    Da810 d = {.pc = 0xc00c3760, .bus = &copy, .read = da810_copy_read, .write = da810_copy_write,
               .timer_next = UINT64_MAX, .audio_next = UINT64_MAX};
    d.reg[47] = 0x10000;
    while ((d.pc != 0xc00c3866 || d.loop.ii || d.loop.stalls) && d.cycles < 5000) {
        if (!da810_step(&d) || copy.invalid) {
            return false;
        }
    }
    for (unsigned i = 0; i < 4; i++) {
        if (copy.written[i] != 192) {
            return false;
        }
    }
    return d.pc == 0xc00c3866 && !d.loop.ii && d.control[13] == 0 && d.control[14] == 96 &&
           da810_fetch_delay(7, da810_kernel_field(0x5c67)) == 35;
}

/* Private RAM overlays for differential checks. Never advance the guest or
 * replace its program words to exercise the optimizer. */
static uint32_t da810_check_read(void *opaque, uint32_t addr)
{
    Da810Capture *s = opaque;
    for (unsigned i = 0; i < s->count; i++) {
        if (s->words[i].addr == addr) {
            return s->words[i].after;
        }
    }
    return da810_cache_peek(s->source, addr);
}

static bool da810_idle_checks(const Da810 *d)
{
    static Da810Idle cache;
    memset(&cache, 0, sizeof cache);
    Da810Capture memory = {.source = d};
    Da810 q = *d;
    q.cache = NULL;
    q.read = da810_check_read;
    q.write = da810_idle_write;
    q.bus = &memory;
    q.audio_next = q.timer_next = UINT64_MAX;
    Da810 nmi = q;
    nmi.control[2] |= 2;
    nmi.control[4] |= 2;
    if (da810_idle(&nmi, &cache, q.cycles + 1200)) {
        return false;
    }
    for (unsigned turn = 0; turn < 3; turn++) {
        for (int kind = -1; kind < D_FIR0; kind++) {
            Da810Capture ram = memory;
            Da810 fast = q;
            fast.bus = &ram;
            fast.audio_next = q.cycles + 1;
            if (da810_idle(&fast, &cache, q.cycles + 1200)) {
                return false;
            }
            fast.audio_next = UINT64_MAX;
            if (!turn && kind == D_IDLE_WAIT) {
                /* A cache writeback falls inside the last packet of
                 * a 120-cycle block whose duration hint is 117. */
                fast.cache_next = q.cycles + 117;
                if (da810_idle(&fast, &cache, q.cycles + 1200) || fast.cycles != q.cycles) {
                    return false;
                }
                fast.cache_next = 0;
            }
            if (turn == 2 && kind >= 0) {
                Da810Trace *t = &cache.poll[kind];
                uint32_t delta[3] = {0};
                if (!da810_idle_hit(t, &q, delta)) {
                    return false;
                }
                /* A changed instruction fetch invalidates the block. */
                t->code[0].words[7] ^= 1;
                if (da810_idle_hit(t, &q, delta)) {
                    return false;
                }
                t->code[0].words[7] ^= 1;
            }
            if (da810_idle(&fast, &cache, q.cycles + 1) ||
                !da810_idle(&fast, &cache, q.cycles + 1200) || fast.cycles <= q.cycles) {
                return false;
            }
            while (q.cycles < fast.cycles) {
                if (!da810_step(&q)) {
                    return false;
                }
            }
            /* Ignore payloads behind drained queue counts only. */
            fast.bus = q.bus;
            memcpy(fast.targets, q.targets, sizeof q.targets);
            memcpy(fast.load, q.load, sizeof q.load);
            memcpy(fast.transfer, q.transfer, sizeof q.transfer);
            if (memcmp(&fast, &q, sizeof q) || memory.invalid || ram.invalid ||
                memory.count != ram.count) {
                return false;
            }
            for (unsigned i = 0; i < memory.count; i++) {
                if (da810_check_read(&ram, memory.words[i].addr) != memory.words[i].after) {
                    return false;
                }
            }
        }
    }
    /* Run the first real filter loop against test RAM. A changed input
     * sample must revoke the hit even if no instruction changed. */
    if (q.pc != d->pc) {
        return false;
    }
    q.pc = 0xc00e6640;
    q.reg[7] = 0x11812000;
    q.reg[9] = 0x11812100;
    q.reg[39] = 32;
    q.reg[33] = 160;
    da810_idle_write(&memory, q.reg[7], 0x3f800000);
    da810_idle_write(&memory, q.reg[9], 0x3f000000);
    Da810 fast = q;
    if (!da810_idle(&fast, &cache, q.cycles + 200)) {
        return false;
    }
    Da810 reference = q;
    while (reference.cycles < fast.cycles) {
        if (!da810_step(&reference)) {
            return false;
        }
    }
    memcpy(fast.targets, reference.targets, sizeof fast.targets);
    memcpy(fast.load, reference.load, sizeof fast.load);
    memcpy(fast.transfer, reference.transfer, sizeof fast.transfer);
    if (memcmp(&fast, &reference, sizeof fast) || memory.invalid) {
        return false;
    }
    fast = q;
    if (!da810_idle(&fast, &cache, q.cycles + 200)) {
        return false;
    }
    da810_idle_write(&memory, q.reg[7], 0);
    return !da810_idle(&q, &cache, q.cycles + 200);
}
