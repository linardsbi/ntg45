/* SPDX-License-Identifier: GPL-2.0-or-later */
/* C674x software pipeline buffer, SPRUFE8B chapter 7. A row is one
 * cycle of the initiation interval. Each unit joins the row at a
 * particular stage and drops out at the same offset during drain. */
/* A single unconditional .D constant postincrement can reuse its decode
 * until the next SPLOOP. Only its instruction fields are invariant.
 * Even a double word advances by at most 31 * 8 bytes. */
typedef struct {
    uint8_t base, reg, size, delta;
    bool store, sign, aligned;
} Da810Post;

typedef struct {
    uint32_t bits, header;
    uint8_t offset, source; /* 0 none, 1..64 cross-file register, 65 AMR */
} Da810Op;

typedef struct {
    Da810Op op[8];
    uint8_t live;
    Da810Post post;
} Da810Row;

typedef struct {
    Da810Row row[14];
    uint64_t elapsed, drain;
    uint32_t entry;
    unsigned ii, phase, length, delay, stalls;
    unsigned predicate, history;
    unsigned tail, tail_phase;
    bool interrupted, restart;
    bool invert, delayed, while_loop, loaded, use_rilc, reload, outer_fetch;
} Da810Loop;

/* Unit bit order in SPMASK is L1,L2,S1,S2,D1,D2,M1,M2. Loads and stores
 * use the address side, independent of the register receiving the data. */
static unsigned da810_unit(uint32_t x, bool compact)
{
    if (compact) {
        unsigned side = x & 1;
        if ((x & 0x1e) == 0x1e) {
            return 6 + side;
        }
        switch (x & 14) {
        case 0: return side;
        case 2: case 10: return 2 + side;
        case 8: return (x & 1024 ? 0 : 4) + side;
        case 6: case 14: {
            unsigned unit = (x >> 3) & 3;
            return (unit == 0 ? 0 : unit == 1 ? 2 : 4) + side;
        }
        default: return 4 + side;
        }
    }
    unsigned side = (x >> 1) & 1;
    if (x & 4) {
        if (x & 8) {
            return (x >> 28) == 1 ? 4 + side : 5;
        }
        return 4 + ((x >> 7) & 1);
    }
    if ((x & 0x1c) == 0x18) {
        return ((x & 0xf00) == 0xe00 ? 2 : 0) + side;
    }
    if ((x & 0x7c) == 0x40 || (x & 0xc3c) == 0x830) {
        return 4 + side;
    }
    if (!(x & 0x7c) || (x & 0x83c) == 0x30) {
        return 6 + side;
    }
    return 2 + side;
}

/* The stage bits run in the opposite direction from the cycle bits.
 * Wide and compact SPKERNEL have the same six-bit operand (table 3-29). */
static unsigned da810_fetch_delay(unsigned ii, unsigned field)
{
    unsigned stage = 0, bit = 1;
    while (bit < ii) {
        bit <<= 1;
    }
    unsigned cycle = field & (bit - 1);
    for (; bit < 64; bit <<= 1) {
        stage = 2 * stage + !!(field & bit);
    }
    return stage * ii + cycle;
}

static unsigned da810_kernel_field(unsigned half)
{
    /* USPK (figure H-7) places the high bit at bit 0, unlike USPM. */
    return ((half & 1) << 5) | ((half >> 11) & 24) | ((half >> 7) & 7);
}

static bool da810_loop_start(Da810Loop *l, uint32_t *ilc, unsigned ii,
                             bool delayed, bool while_loop, unsigned predicate, bool invert)
{
    if (l->ii || !ii || ii > 14) {
        return false;
    }
    l->ii = ii;
    l->elapsed = l->phase = l->length = l->delay = l->history = 0;
    l->tail = l->tail_phase = 0;
    l->predicate = predicate;
    l->invert = invert;
    l->delayed = delayed;
    l->while_loop = while_loop;
    l->interrupted = false;
    l->loaded = l->use_rilc = l->reload = l->outer_fetch = false;
    l->drain = UINT64_MAX;
    for (unsigned i = 0; i < ii; i++) {
        l->row[i].live = 0;
        l->row[i].post.size = 0;
    }
    if (!delayed && !while_loop) {
        if (*ilc) {
            --*ilc;
        } else {
            l->drain = 0;
        }
    }
    return true;
}

/* SPRUFE8B §7.13.1. The check is made just after the boundary, so
 * restore the iteration subtracted by the last tick. Finish outstanding
 * stages without fetching the post-kernel instruction or starting new
 * iterations. The interrupt handler saves the number still to be issued. */
static bool da810_loop_drain(Da810Loop *l, uint32_t *ilc)
{
    if (!l->loaded || l->phase || l->elapsed < 4 || l->drain != UINT64_MAX ||
        l->reload || l->tail || l->outer_fetch ||
        (!l->while_loop && *ilc < (l->length - 1) / l->ii)) {
        return false;
    }
    if (!l->while_loop) {
        ++*ilc;
    }
    l->interrupted = true;
    l->drain = l->elapsed;
    if (l->length > l->ii) {
        return false;
    }
    l->ii = 0;
    return true;
}

/* SPLOOPW samples its predicate three cycles before each stage boundary.
 * A conditional counted loop instead samples four cycles before the last
 * kernel boundary, to decide whether another outer iteration is due. */
static void da810_loop_tick(Da810Loop *l, uint32_t *control, bool condition, bool maskr)
{
    uint32_t *ilc = &control[13];
    ++l->elapsed;
    l->history = (l->history << 1) | (condition != l->invert);
    if (l->tail && ++l->tail_phase == l->ii) {
        l->tail_phase = 0;
    }
    if (l->tail) {
        --l->tail;
    }
    if (l->elapsed == l->length) {
        l->outer_fetch = false;
    }
    if (++l->phase == l->ii) {
        l->phase = 0;
        /* A terminating while predicate during interrupt drain resumes
         * at the instruction after the loop instead (§7.10.3). */
        if (l->interrupted && l->while_loop && !(l->history & 8)) {
            l->interrupted = false;
            l->ii = 0;
            return;
        }
        if (l->drain == UINT64_MAX && (!l->delayed || l->elapsed >= 4)) {
            if (l->while_loop) {
                if (l->elapsed >= 4 && !(l->history & 8)) {
                    l->ii = 0; /* SPLOOPW has no epilog. */
                    return;
                }
            } else if (*ilc) {
                --*ilc;
            } else {
                l->drain = l->elapsed;
            }
        }
        /* Even a skipped or single-iteration loop holds PC through the last
         * loading stage when SPKERNEL precedes its boundary (§7.9.5). */
        bool last = l->length && (!l->loaded || l->drain == l->elapsed);
        l->loaded = l->length != 0;
        if (last && l->elapsed >= l->drain && l->predicate && !l->while_loop) {
            l->reload = (l->history & 16) != 0;
        }
    }
    if (!l->loaded || l->elapsed < l->drain) {
        return;
    }
    unsigned remaining = l->length > l->ii ? l->length - l->ii : 0;
    uint64_t drained = l->elapsed - l->drain;
    if (l->reload && (l->use_rilc || maskr)) {
        /* Reload can start off a stage boundary. Continue issuing the old
         * tail from its own row while re-enabling new slots in load order. */
        l->tail = drained < remaining ? remaining - drained : 0;
        l->tail_phase = l->phase;
        l->elapsed = l->phase = 0;
        l->loaded = l->delayed = l->reload = false;
        l->outer_fetch = true;
        l->drain = control[14] ? UINT64_MAX : 0;
        *ilc = control[14] ? control[14] - 1 : 0;
    } else if (!l->reload && drained >= remaining) {
        l->ii = 0;
    }
}
