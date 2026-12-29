/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Independent C674x packets with results checked before, at and after
 * writeback. A3:A2, A5:A4 (or B equivalents) -> A7:A6 (or B7:B6). */
static bool da810_float_checks(void)
{
    static const struct {
        uint32_t op;
        uint64_t lhs, rhs, output;
        unsigned unit, mode, flags, first;
    } vectors[] = {
        {0x03100f20, 0, 0xff800001, 0x7fffffff, 19, 0, 0x12, 1}, /* ABSSP SNaN */
        {0x03100f22, 0, 0xff800000, 0x7f800000, 19, 0, 0x20, 1},
        {0x03100f20, 0, 0x80000001, 0, 19, 0, 0x88, 1},
        {0x03148b20, 0, 0xc004000012345678, 0x4004000012345678, 19, 0, 0, 1}, /* ABSDP */
        {0x03100778, 0, UINT32_MAX, 0x41efffffffe00000, 18, 0, 0, 4}, /* INTDPU */
        {0x03100958, 0, 16777217, 0x4b800000, 18, 0, 0x80, 4}, /* INTSP nearest even */
        {0x0310095a, 0, 16777217, 0x4b800001, 18, 2, 0x80, 4}, /* round up */
        {0x03148118, 0, 0xc004000000000000, 0xfffffffd, 18, 3, 0x80, 4}, /* DPINT down */
        {0x03148038, 0, 0xc004000000000000, 0xfffffffe, 18, 3, 0x80, 4}, /* DPTRUNC */
        {0x03100158, 0, 0xffc00001, 0x80000000, 18, 0, 0x12, 4}, /* SPINT negative QNaN */
        {0x03100178, 0, 0x7f800000, 0x7fffffff, 18, 0, 0xc0, 4}, /* SPTRUNC infinity */
        {0x031000a0, 0, 0x80000001, 0x8000000000000000, 19, 0, 0x88, 1}, /* SPDP */
        {0x03148138, 0, 0x7ff0000000000000, 0x7f800000, 18, 0, 0x20, 4}, /* DPSP */
        {0x03104e1a, 0xbf800000, 0x3f800000, 0x80000000, 18, 3, 0, 4}, /* ADDSP .S2 */
        {0x03104218, 0x7f800000, 0xff800000, 0x7fffffff, 18, 0, 0x10, 4},
        {0x03104238, 0x80000000, 0, 0x80000000, 18, 0, 0, 4}, /* SUBSP */
        {0x03104e00, 0x80000000, 0x7f800000, UINT32_MAX, 20, 0, 0x10, 4}, /* MPYSP */
        {0x03104e02, 0xff7fffff, 0x40000000, 0xff7fffff, 20, 1, 0xc0, 4},
        {0x03104e00, 0x00800000, 0x3f000000, 0x00800000, 20, 2, 0x180, 4},
        {0x03104e20, 0x7f800001, 0, 0, 19, 0, 0x201, 1}, /* CMPEQSP unordered */
        {0x03104a60, 0, 0x7ff8000000000001, 0, 19, 0, 0x212, 2}, /* CMPGTDP */
        {0x03104ea0, 0x80000001, 0, 0, 19, 0, 4, 1}, /* CMPLTSP */
        {0x03100f60, 0, 0x80000000, 0xff800000, 19, 0, 0x420, 1}, /* RCPSP -0 */
        {0x03100f60, 0, 0x80000001, 0xff800000, 19, 0, 0x4e8, 1},
        {0x03100f60, 0, 0x7e800001, 0, 19, 0, 0x180, 1},
        {0x03100fa0, 0, 0x4109999a, 0x3eae8000, 19, 0, 0, 1}, /* RSQRSP manual example */
        {0x03148ba0, 0, 0xbff0000000000000, INT64_MAX, 19, 0, 0x10, 1}, /* RSQRDP */
        {0x03148b60, 0, 0x4008000000000000, 0x3fd5500000000000, 19, 0, 0, 1}, /* RCPDP */
        {0x23100f60, 0, 0, 0, 19, 0, 0, 1}, /* [B0] false */
        {0x031045f0, 0x3fc00000, 0xc0000000, 0xc008000000000000, 20, 0, 0, 4}, /* MPYSP2DP */
        {0x031045b0, 0x3f800000, 0x4000000012345678, 0x4000000012345678, 20, 0, 0, 6}, /* MPYSPDP */
        {0x03104700, 0x19823a851df184b3, 0x267d8a730dc92b7a, 0x0010d3e68b5cc3d6,
         20, 1, 0x80, 9}, /* MPYDP truncate with subnormal rounding residual */
        {0x03104700, 0x3ff0000000000001, 0x3ff0000000000001, 0x3ff0000000000002,
         20, 0, 0x80, 9}, /* MPYDP low E9, high E10 */
    };
    uint32_t words[32] = {0};
    const Da810 init = {.bus = words, .read = da810_vector_read, .write = da810_vector_write,
                        .audio_next = UINT64_MAX, .timer_next = UINT64_MAX};
    for (unsigned i = 0; i < sizeof vectors / sizeof *vectors; i++) {
        Da810 d = init;
        words[0] = vectors[i].op;
        unsigned bank = (words[0] & 2) << 4, shift = bank >> 1;
        d.reg[bank + 2] = vectors[i].lhs;
        d.reg[bank + 3] = vectors[i].lhs >> 32;
        d.reg[bank + 4] = vectors[i].rhs;
        d.reg[bank + 5] = vectors[i].rhs >> 32;
        unsigned unit = vectors[i].unit, first = vectors[i].first;
        unsigned mode = vectors[i].mode << (9 + shift);
        da810_control_write(&d, unit, mode | 0xf800f800);
        for (unsigned t = 1; t <= first + 2; t++) {
            uint32_t flags = t < first ? 0 : vectors[i].flags << shift;
            if (!da810_step(&d) || d.control[unit] != (mode | flags) ||
                d.reg[bank + 6] != (t < first ? 0 : (uint32_t)vectors[i].output) ||
                d.reg[bank + 7] != (t <= first ? 0 : vectors[i].output >> 32)) {
                fprintf(stderr, "FP packet %08x cycle %u output %08x:%08x status %08x\n",
                        words[0], t, d.reg[bank + 7], d.reg[bank + 6], d.control[unit]);
                return false;
            }
        }
    }

    /* INTDP A4,A7:A6 then issue ADDDP .S1 and DPSP .L1 together on E5.
     * Only ADDDP reads the high word late, so it sees 3 where DPSP sees 1. */
    Da810 d = init;
    d.reg[3] = 0x40000000;
    d.reg[4] = 3;
    d.reg[7] = 0x3ff00000;
    words[0] = 0x03100738;
    words[1] = 0x00004000; /* NOP 3 */
    words[2] = 0x0408ce59;
    words[3] = 0x051cc138;
    while (d.cycles < 11 && da810_step(&d)) {}
    if (d.cycles != 11 || d.reg[9] != 0x40140000 || d.reg[10] != 0x3f800000) {
        return false;
    }
    /* Concurrent .L and .S adders contribute to the same FADCR lane. */
    d = init;
    d.reg[2] = d.reg[5] = 1;
    d.reg[3] = d.reg[4] = 0x3f800000;
    words[0] = 0x03104219;
    words[1] = 0x03946e18;
    words[2] = 0x00004000; /* NOP 3 */
    if (!da810_until(&d, 12, 4) || d.control[18] != 0x8c || d.control[19]) {
        return false;
    }

    /* CMPGTSP drives [A1] B. The multiply in its first delay slot must
     * complete before the branch, including when NaN suppresses the jump. */
    words[0] = 0x00904e60;
    words[1] = 0x80000510;
    words[2] = 0x03104e00;
    words[3] = 0x00006000; /* NOP 4 */
    for (unsigned nan = 0; nan <= 1; nan++) {
        d = init;
        d.reg[2] = nan ? 0x7fc00000 : 0x40000000;
        d.reg[4] = 0x3f800000;
        if (!da810_until(&d, nan ? 16 : 40, 7) || d.reg[1] == nan ||
            d.reg[6] != (nan ? INT32_MAX : 0x40000000) ||
            d.control[19] != (nan ? 0x211 : 0)) {
            return false;
        }
    }
    return true;
}
