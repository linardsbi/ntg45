/* SPDX-License-Identifier: GPL-2.0-or-later */
/* C674x floating point, SPRUFE8B §§2.10, 4.2.7–15 and the individual
 * instruction descriptions. Keep the host rounding mode unchanged. */
#include <math.h>

enum {
    DA810_FADCR = 18, DA810_FAUCR = 19, DA810_FMCR = 20,
    DA810_NAN1 = 1, DA810_NAN2 = 2, DA810_DEN1 = 4, DA810_DEN2 = 8,
    DA810_INVAL = 16, DA810_INFO = 32, DA810_OVER = 64, DA810_INEX = 128,
    DA810_UNDER = 256, DA810_UNORD = 512, DA810_DIV0 = 1024,
};

typedef union { float f; uint32_t bits; } Da810Single;
typedef union { double f; uint64_t bits; } Da810Double;

static uint64_t da810_fp_bits(double x, bool dp)
{
    return dp ? (Da810Double){.f = x}.bits : (Da810Single){.f = (float)x}.bits;
}

/* DP arithmetic and compares read low words on E1, upper words on E2
 * (E3 for MPYDP src1). Forward pending writes without publishing them to
 * E1 readers, including the other operations in this packet. */
static uint64_t da810_fp_pair(const Da810 *d, unsigned lo, unsigned ahead)
{
    uint32_t high = d->reg[lo + 1];
    for (unsigned i = 1; i <= ahead; i++) {
        unsigned slot = (d->pipeline + i) % 10;
        for (unsigned j = 0; j < d->queued[slot]; j++) {
            if (d->load[slot][j].reg == lo + 1) {
                high = d->load[slot][j].value;
            }
        }
    }
    return ((uint64_t)high << 32) | d->reg[lo];
}

/* Classify before widening. The host can quiet an SNaN on conversion.
 * Flush a denormal input to signed zero but retain its source flag. */
static double da810_fp_arg(uint64_t bits, bool dp, unsigned src, unsigned *flags)
{
    uint64_t sign = dp ? 1ull << 63 : 1ull << 31;
    uint64_t mag = bits & (sign - 1);
    uint64_t min = dp ? 1ull << 52 : 1ull << 23;
    if (mag && mag < min) {
        *flags |= DA810_DEN1 << src;
        return bits & sign ? -0.0 : 0.0;
    }
    if (mag > sign - min) {
        *flags |= DA810_NAN1 << src;
        if (!(mag & (min >> 1))) {
            *flags |= DA810_INVAL;
        }
        return bits & sign ? -NAN : NAN;
    }
    return dp ? (Da810Double){.bits = bits}.f : (Da810Single){.bits = bits}.f;
}

/* Round a finite operation. The host computes nearest-even. 'error' is
 * exact minus rounded, sufficient for a one-ULP directed correction.
 * A tiny result is flushed to zero or directed to the smallest normal. */
static uint64_t da810_fp_round(double value, double error, bool dp, unsigned mode, unsigned *flags)
{
    bool negative = signbit(value);
    uint64_t sign = dp ? 1ull << 63 : 1ull << 31;
    uint64_t min = dp ? 1ull << 52 : 1ull << 23;
    uint64_t prefix = negative ? sign : 0;
    bool outward = mode == (negative ? 3 : 2);
    if (fabs(value) > (dp ? 0x1.fffffffffffffp1023 : 0x1.fffffep127)) {
        *flags |= DA810_OVER | DA810_INEX;
        bool clamp = mode ? !outward : !dp && fabs(value) < 0x1.ffffffp127;
        return prefix | (sign - min - clamp);
    }
    double normal = dp ? 0x1p-1022 : 0x1p-126;
    if ((value && fabs(value) < normal) ||
        (fabs(value) == normal && (negative ? error > 0 : error < 0))) {
        *flags |= DA810_UNDER | DA810_INEX;
        return prefix | (outward ? min : 0);
    }
    uint64_t bits = da810_fp_bits(value, dp);
    if (!dp) {
        double rounded = (Da810Single){.bits = bits}.f;
        if (value != rounded) {
            error = value - rounded;
        }
    }
    if (error != 0) {
        *flags |= DA810_INEX;
        bool magnitude_too_small = negative ? error < 0 : error > 0;
        if (mode && magnitude_too_small == outward) {
            bits = outward ? bits + 1 : bits - 1;
        }
    }
    return bits;
}

static uint32_t da810_fp_integer(double x, unsigned mode, unsigned *flags)
{
    if (isnan(x)) {
        *flags |= DA810_INVAL;
        return signbit(x) ? INT32_MIN : INT32_MAX;
    }
    if (x > INT32_MAX || x < INT32_MIN) {
        *flags |= DA810_INEX | DA810_OVER;
        return x < 0 ? INT32_MIN : INT32_MAX;
    }
    double v = mode == 0 ? nearbyint(x) : mode == 1 ? trunc(x) : mode == 2 ? ceil(x) : floor(x);
    if (v != x || (*flags & DA810_DEN2)) {
        *flags |= DA810_INEX;
    }
    return (int32_t)v;
}

/* TI specifies an eight-bit seed, not the silicon lookup table. Quantize
 * to eight fraction bits. Newton refinement runs in the DSP firmware. */
static uint64_t da810_fp_seed(double x, bool dp, bool root, unsigned *flags)
{
    uint64_t sign = dp ? 1ull << 63 : 1ull << 31;
    if (isnan(x) || (root && x < 0)) {
        if (x < 0) {
            *flags |= DA810_INVAL;
        }
        return sign - 1;
    }
    if (!x) {
        *flags |= DA810_DIV0;
        if (*flags & DA810_DEN2) {
            *flags |= DA810_INEX | (root ? 0 : DA810_INFO | DA810_OVER);
        } else {
            *flags |= DA810_INFO;
        }
        return da810_fp_bits(copysign(INFINITY, x), dp);
    }
    if (isinf(x)) {
        return signbit(x) ? sign : 0;
    }
    if (!root && fabs(x) > (dp ? 0x1p1022 : 0x1p126)) {
        *flags |= DA810_UNDER | DA810_INEX;
        return signbit(x) ? sign : 0;
    }
    Da810Double approx = {.f = 1.0 / (root ? sqrt(x) : x)};
    approx.bits &= ~((1ull << 44) - 1);
    return da810_fp_bits(approx.f, dp);
}

static uint64_t da810_fp_binary(double u, double v, bool mul, bool dp, unsigned mode, unsigned *flags)
{
    bool negative = mul && (signbit(u) != signbit(v));
    uint64_t sign = dp ? 1ull << 63 : 1ull << 31;
    if (!isfinite(u) || !isfinite(v)) {
        if (!isnan(u) && !isnan(v)) {
            if (mul ? u && v : u != -v) {
                *flags |= DA810_INFO;
                return da810_fp_bits(mul ? u * v : u + v, dp);
            }
            *flags |= DA810_INVAL;
        }
        return (sign - 1) | (negative ? sign : 0);
    }
    if ((*flags & (DA810_DEN1 | DA810_DEN2)) &&
        (!mul || u || v || (*flags & (DA810_DEN1 | DA810_DEN2)) == (DA810_DEN1 | DA810_DEN2))) {
        *flags |= DA810_INEX;
    }
    double value, error;
    if (mul) {
        value = u * v;
        if (value == 0 && u && v) {
            *flags |= DA810_UNDER | DA810_INEX;
            return (negative ? sign : 0) | (mode == (negative ? 3 : 2) ? 1ull << 52 : 0);
        }
        error = 0;
        if (dp && isfinite(value)) {
            /* For tiny normal products the residual could itself underflow.
             * Scale the operands of the fused subtraction. Only its sign matters. */
            error = fabs(value) < 0x1p-968 ? fma(u * 0x1p64, v, -value * 0x1p64) :
                                              fma(u, v, -value);
        }
    } else {
        value = u + v;
        if (value == 0 && signbit(u) != signbit(v)) {
            return mode == 3 ? sign : 0;
        }
        error = fabs(u) >= fabs(v) ? (u - value) + v : (v - value) + u;
    }
    return da810_fp_round(value, error, dp, mode, flags);
}

/* Warnings become visible with the first output word. Reuse its write
 * slot, so a false predicate or an unissued instruction sets no flags. */
static bool da810_float(Da810 *d, uint32_t x, unsigned dst)
{
    unsigned bank = dst & 32, op = x & 0xffc, cross = (x >> 7) & 32;
    unsigned a = bank + ((x >> 13) & 31), b = (bank ^ cross) + ((x >> 18) & 31);
    unsigned unit = DA810_FADCR, flags = 0, first = 4;
    unsigned shift = (bank >> 1) + 9;
    unsigned mode = (d->control[unit] >> shift) & 3;
    uint64_t result;
    bool dp = false;
    switch (op) {
    case 0x938: case 0x958: case 0x738: case 0x778: { /* INTSP[U], INTDP[U] */
        if (a != bank) {
            return false;
        }
        double n = op == 0x938 || op == 0x778 ? (double)d->reg[b] : (int32_t)d->reg[b];
        dp = op == 0x738 || op == 0x778;
        result = da810_fp_round(n, 0, dp, mode, &flags);
        break;
    }
    case 0x038: case 0x118: case 0x138: /* DPTRUNC, DPINT, DPSP */
    case 0x158: case 0x178: case 0x0a0: /* SPINT, SPTRUNC, SPDP */
    case 0xb20: case 0xb60: case 0xba0: /* ABSDP, RCPDP, RSQRDP */
    case 0xf20: case 0xf60: case 0xfa0: { /* ABSSP, RCPSP, RSQRSP */
        bool pair = op == 0x038 || op == 0x118 || op == 0x138 || (op >> 8) == 11;
        if (pair ? (a & 1) || b != a + 1 : a != bank) {
            return false;
        }
        double n = da810_fp_arg(pair ? da810_fp_pair(d, a, 0) : d->reg[b], pair, 1, &flags);
        if (op == 0x038 || op == 0x118 || op == 0x158 || op == 0x178) {
            result = da810_fp_integer(n, op == 0x038 || op == 0x178 ? 1 : mode, &flags);
            break;
        }
        if (op != 0x138) {
            unit = DA810_FAUCR;
            first = 1;
            dp = pair || op == 0x0a0;
        }
        if (op == 0xf60 || op == 0xfa0 || op == 0xb60 || op == 0xba0) {
            result = da810_fp_seed(n, dp, op & 128, &flags);
        } else if (isnan(n)) {
            result = dp ? INT64_MAX : INT32_MAX;
        } else {
            if (flags & DA810_DEN2) {
                flags |= DA810_INEX;
            }
            if (op == 0xb20 || op == 0xf20) {
                n = fabs(n);
            }
            if (isinf(n)) {
                flags |= DA810_INFO;
                result = da810_fp_bits(n, dp);
            } else {
                result = da810_fp_round(n, 0, dp, mode, &flags);
            }
        }
        break;
    }
    case 0xa20: case 0xa60: case 0xaa0: /* CMPEQ/GT/LTDP */
    case 0xe20: case 0xe60: case 0xea0: /* CMPEQ/GT/LTSP */
    case 0x318: case 0x338: case 0x3b8: case 0xe58: case 0xe78: case 0xef8: /* ADD/SUBDP */
    case 0x218: case 0x238: case 0x2b8: case 0xe18: case 0xe38: case 0xeb8: /* ADD/SUBSP */
    case 0x700: case 0xe00: case 0x5b0: case 0x5f0: { /* MPYDP, MPYSP, MPYSPDP, MPYSP2DP */
        unsigned group = op >> 8;
        bool compare = (op & 0xb3c) == 0xa20;
        bool mul = group == 5 || op == 0x700 || op == 0xe00;
        bool pair = group == 3 || group == 7 || group == 10 ||
                    op == 0xe58 || op == 0xe78 || op == 0xef8;
        bool pair2 = pair || op == 0x5b0;
        if ((pair && (a & 1)) || (pair2 && (b & 1))) {
            return false;
        }
        if (op == 0x2b8 || op == 0x3b8) {
            a ^= cross;
            b ^= cross;
        }
        double u = da810_fp_arg(pair ? da810_fp_pair(d, a, op == 0x700 ? 2 : 1) : d->reg[a], pair, 0, &flags);
        double v = da810_fp_arg(pair2 ? da810_fp_pair(d, b, 1) : d->reg[b], pair2, 1, &flags);
        if (compare) {
            unit = DA810_FAUCR;
            first = pair ? 2 : 1;
            unsigned cmp = (op >> 6) & 3;
            if (flags & (DA810_NAN1 | DA810_NAN2)) {
                flags = (flags & ~DA810_INVAL) | DA810_UNORD | (cmp ? DA810_INVAL : 0);
                result = 0;
            } else {
                result = cmp == 0 ? u == v : cmp == 1 ? u > v : u < v;
            }
            break;
        }
        if (mul) {
            unit = DA810_FMCR;
            mode = (d->control[unit] >> shift) & 3;
        } else if (op == 0xeb8 || op == 0xef8) {
            /* .S cross-path subtraction reverses the encoded sources.
             * Warning bits still refer to the encoded source order. */
            u = -u;
        } else if (op & 32) {
            v = -v;
        }
        dp = pair2 || op == 0x5f0;
        first = op == 0x700 ? 9 : pair2 ? 6 : 4;
        result = da810_fp_binary(u, v, mul, dp, mode, &flags);
        break;
    }
    default:
        return false;
    }
    if ((dp && (dst & 1)) || !da810_delay(d, dst, result, first)) {
        return false;
    }
    if (flags) {
        unsigned slot = (d->pipeline + first) % 10;
        unsigned index = d->queued[slot] - 1;
        d->load[slot][index].fp_unit = unit;
        d->load[slot][index].fp_flags = flags;
    }
    return !dp || da810_delay(d, dst + 1, result >> 32, first + 1);
}
