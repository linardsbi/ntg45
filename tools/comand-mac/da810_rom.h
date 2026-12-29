/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Part of the DA810's on-chip L2 ROM, which is absent from DA810FW.IMG.
 * The addresses come from HU45's AAC decoder. Recreate just its lookup
 * tables from AAC-LC definitions. All bitstream parsing, inverse transforms,
 * mixing and sample-rate conversion still run on the emulated DSP. */
#include <math.h>

static void da810_rom_float(Da810 *d, uint32_t addr, float value)
{
    union { float f; uint32_t u; } word = {value};
    d->write(d->bus, addr, word.u);
}

/* AAC windows are symmetric. Store the rising half in single precision.
 * KBD uses a cumulative Kaiser window over n+1 points, including both ends.
 * Sum I0(x) as (x*x/4)^k / (k!)^2, with x at most 6*pi. */
static void da810_rom_windows(Da810 *d, uint32_t sine, uint32_t kbd, unsigned n, unsigned alpha)
{
    const double pi = 3.14159265358979323846;
    double cumulative[1024], total = 0;
    for (unsigned i = 0; i < n; i++) {
        double t = (double)i / n;
        double z = (pi * alpha) * (pi * alpha) * t * (1 - t);
        double sum = 1, term = 1;
        for (unsigned k = 1; term > sum * 1e-16; k++) {
            term *= z / (k * k);
            sum += term;
        }
        total += sum;
        cumulative[i] = total;
        da810_rom_float(d, sine + 4 * i, sin(pi * (i + 0.5) / (2 * n)));
    }
    for (unsigned i = 0; i < n; i++) {
        da810_rom_float(d, kbd + 4 * i, sqrt(cumulative[i] / (total + 1)));
    }
}

/* The firmware decodes the Huffman index. Its ROM maps that index to an
 * ordered pair or quadruple of signed bytes, last coefficient fastest. */
static void da810_rom_book(Da810 *d, uint32_t addr, unsigned width, unsigned radix, int low)
{
    unsigned count = radix * radix;
    if (width == 4) {
        count *= count;
    }
    uint32_t word = 0;
    for (unsigned i = 0; i < count; i++) {
        unsigned value = i;
        for (unsigned j = width; j; j--) {
            uint8_t coefficient = low + (int)(value % radix);
            word |= (uint32_t)coefficient << (8 * ((i * width + j - 1) & 3));
            value /= radix;
        }
        if (width == 4 || (i & 1) || i + 1 == count) {
            d->write(d->bus, addr, word);
            addr += 4;
            word = 0;
        }
    }
}

static void da810_rom_init(Da810 *d)
{
    da810_rom_windows(d, 0x117cf780, 0x117ce780, 1024, 4);
    da810_rom_windows(d, 0x117d1958, 0x117d1758, 128, 6);
    da810_rom_book(d, 0x117d21d8, 4, 3, -1); /* 1, 2 */
    da810_rom_book(d, 0x117d2468, 4, 3, 0);  /* 3, 4 */
    da810_rom_book(d, 0x117d2ba0, 2, 9, -4); /* 5, 6 */
    da810_rom_book(d, 0x117d3000, 2, 8, 0);  /* 7, 8 */
    da810_rom_book(d, 0x117d2080, 2, 13, 0); /* 9, 10 */
    da810_rom_book(d, 0x117d1510, 2, 17, 0); /* 11 */

    /* ISO/IEC 14496-3 AAC scalefactor band boundaries, indexed by the
     * rate descriptors at c015a39c. The decoder reads 16-bit offsets. */
    static const struct {
        uint16_t offset, bands[52];
    } tables[] = {
        {0x33e0, {0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 64,
                  72, 80, 88, 96, 108, 120, 132, 144, 156, 172, 188, 212, 240,
                  276, 320, 384, 448, 512, 576, 640, 704, 768, 832, 896, 960, 1024}},
        {0x3328, {0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 64,
                  72, 80, 88, 100, 112, 124, 140, 156, 172, 192, 216, 240, 268,
                  304, 344, 384, 424, 464, 504, 544, 584, 624, 664, 704, 744, 784,
                  824, 864, 904, 944, 984, 1024}},
        {0x3260, {0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 48, 56, 64, 72, 80,
                  88, 96, 108, 120, 132, 144, 160, 176, 196, 216, 240, 264, 292,
                  320, 352, 384, 416, 448, 480, 512, 544, 576, 608, 640, 672, 704,
                  736, 768, 800, 832, 864, 896, 928, 1024}},
        {0x31f8, {0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 48, 56, 64, 72, 80,
                  88, 96, 108, 120, 132, 144, 160, 176, 196, 216, 240, 264, 292,
                  320, 352, 384, 416, 448, 480, 512, 544, 576, 608, 640, 672, 704,
                  736, 768, 800, 832, 864, 896, 928, 960, 992, 1024}},
        {0x32c8, {0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 52, 60, 68, 76,
                  84, 92, 100, 108, 116, 124, 136, 148, 160, 172, 188, 204, 220,
                  240, 260, 284, 308, 336, 364, 396, 432, 468, 508, 552, 600, 652,
                  704, 768, 832, 896, 960, 1024}},
        {0x3388, {0, 8, 16, 24, 32, 40, 48, 56, 64, 72, 80, 88, 100, 112, 124,
                  136, 148, 160, 172, 184, 196, 212, 228, 244, 260, 280, 300, 320,
                  344, 368, 396, 424, 456, 492, 532, 572, 616, 664, 716, 772, 832,
                  896, 960, 1024}},
        {0x3438, {0, 12, 24, 36, 48, 60, 72, 84, 96, 108, 120, 132, 144, 156,
                  172, 188, 204, 220, 236, 252, 268, 288, 308, 328, 348, 372, 396,
                  420, 448, 476, 508, 544, 580, 620, 664, 712, 764, 820, 880, 944, 1024}},
        {0x35e0, {0, 4, 8, 12, 16, 20, 24, 32, 40, 48, 64, 92, 128}},
        {0x35a0, {0, 4, 8, 12, 16, 20, 28, 36, 44, 56, 68, 80, 96, 112, 128}},
        {0x3560, {0, 4, 8, 12, 16, 20, 24, 28, 36, 44, 52, 64, 76, 92, 108, 128}},
        {0x3540, {0, 4, 8, 12, 16, 20, 24, 28, 32, 40, 48, 60, 72, 88, 108, 128}},
        {0x3580, {0, 4, 8, 12, 16, 20, 24, 28, 36, 44, 52, 60, 72, 88, 108, 128}},
    };
    for (unsigned t = 0; t < sizeof tables / sizeof *tables; t++) {
        const uint16_t *b = tables[t].bands;
        for (unsigned i = 0; i < 52 && (!i || b[i]); i += 2) {
            d->write(d->bus, 0x117d0000 + tables[t].offset + 2 * i, b[i] | ((uint32_t)b[i + 1] << 16));
        }
    }

    /* TNS maximum bands, long and short per sampling frequency index. */
    static const uint8_t tns[] = {
        31, 9, 31, 9, 34, 10, 40, 14, 42, 14, 51, 14,
        46, 14, 46, 14, 42, 14, 42, 14, 42, 14, 39, 14,
    };
    for (unsigned i = 0; i < sizeof tns; i += 4) {
        d->write(d->bus, 0x117d3600 + i,
                 tns[i] | (tns[i + 1] << 8) | (tns[i + 2] << 16) | (tns[i + 3] << 24));
    }
}
