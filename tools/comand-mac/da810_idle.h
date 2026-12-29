/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Shortcuts for the ECE scheduler and recurring audio filters. Addresses
 * select where to try an optimization. Instructions and machine state
 * determine whether it is valid. Never cross a host, DMA or timer deadline. */
#include <string.h>

/* At a drained packet boundary, recognize a scalar increment loop in
 * one fetch packet. Recheck the instructions each time. This is the same
 * C674x decode as da810_compact.h, restricted to stack words and no
 * parallelism. Stop before the next observable event. */
static bool da810_spin(Da810 *d, uint64_t room)
{
    uint32_t pc = d->pc, base = pc & ~31u;
    unsigned pos = (pc & 31) >> 2;
    if ((pc & 3) || pos > 3 || room < 20) {
        return false;
    }
    uint32_t h = da810_fetch(d, base + 28, false);
    /* Three compact pairs under load protection and one wide BNOP. */
    if ((h >> 28) != 14 || !(h & (1u << 20)) ||
        ((h >> (21 + pos)) & 15) != 7 || ((h >> (2 * pos)) & 63)) {
        return false;
    }
    uint32_t w0 = da810_fetch(d, pc, false), w1 = da810_fetch(d, pc + 4, false);
    uint32_t w2 = da810_fetch(d, pc + 8, false), branch = da810_fetch(d, pc + 12, false);
    unsigned load = w0 & 65535, add = w0 >> 16, nop = w1 >> 16, cmp = w2 >> 16;
    /* Decode the loop operands. Both protected loads and the store must
     * use the same SP-relative word and B register. An immediate add of
     * one feeds CMPLTU and a five-slot BNOP conditional on B0. */
    unsigned counter = (load >> 4) & 7, limit = (cmp >> 7) & 7;
    if ((load & 0x9c0e) != 0x9c0c || (w1 & 65535) != (load & ~8u) ||
        (w2 & 65535) != load || (nop & 0x1fff) != 0xc6e ||
        (add & 0xfc0f) != 0x2401 || ((add >> 4) & 7) != counter ||
        ((add >> 7) & 7) != counter || (cmp & 0x1c7f) != 0x0c49 ||
        (cmp >> 13) != counter || !counter || !limit || counter == limit ||
        (branch >> 28) != 2 || (branch & 0x1ffd) != 0x120 ||
        ((branch >> 13) & 7) != 5 || base + ((int32_t)(branch << 4) >> 20) * 2 != pc) {
        return false;
    }
    unsigned bank = 32 + ((h >> 15) & 16);
    uint32_t addr = d->reg[47] + 4 * (((load >> 5) & 28) + ((load >> 13) & 3));
    if ((addr & 0xfffe0003u) != 0x11800000 || (addr & ~31u) == base) {
        return false;
    }
    uint32_t n = da810_cache_peek(d, addr), bound = d->reg[bank + limit];
    unsigned period = 20 + (nop >> 13); /* 5 + 1 + 1 + NOP + 5 + 1 + 6 */
    if (d->cache && (!da810_resident(d, addr) ||
        (d->cache->l1p[(base >> 5) & 1023].base != base && !da810_l2(d, base, false)))) {
        return false;
    }
    if (bound <= n || room < period) {
        return false;
    }
    uint32_t loops = bound - n;
    if (loops > room / period) {
        loops = room / period;
    }
    d->reg[bank + counter] = n + loops;
    bool again = n + loops < bound;
    d->reg[32] = again;
    if (d->cache) {
        da810_fetch(d, pc, true);
        da810_cache_access(d, addr, 0, DA810_READ);
        da810_cache_access(d, addr, n + loops, DA810_STORE);
    } else {
        d->write(d->bus, addr, n + loops);
    }
    if (again || loops > 1) {
        d->branch = pc;
    }
    if (!again) {
        d->pc = pc + (pos == 3 ? 20 : 16);
    }
    d->recent = 0;
    d->pipeline += (uint64_t)loops * period;
    d->cycles += (uint64_t)loops * period;
    /* The final BNOP still blocks interrupts for its five delay slots. */
    d->branch_until = d->busy_until = d->pipeline;
    return true;
}

/* Capture scheduler and filter code at drained boundaries. FFT code
 * also records pending results at its pipeline boundary.
 * RAM is private between host, DMA and timer events.
 * Keep first reads (including all code fetches) and final writes only. */
enum {
    D_IDLE_HEAD, D_IDLE_POLL, D_IDLE_CALL, D_IDLE_WAIT, D_IDLE_TIME,
    D_FIR0, D_FIR1, D_FIR2, D_FIR3, D_EQ, D_FFT, D_SPIN
};

typedef struct {
    uint32_t addr, before, after;
    uint8_t input, result;
    bool store_first, written, data;
} Da810Access;

typedef struct {
    const Da810 *source;
    unsigned kind, variation, count;
    bool invalid;
    unsigned accesses;
    uint32_t recent[32], packets[32], values[96];
    uint16_t order[96];
    uint8_t index[256];
    Da810Access words[152]; /* Largest observed filter uses 147 words. */
} Da810Capture;

typedef struct {
    uint32_t reg[2][64], control[2][32], branch[2], stamp, counter, cmp, upper;
    uint64_t recent[2];
    uint16_t kind, duration, clocks, busy, branch_delay, reads, length;
    uint16_t order[96], accesses, packets;
    Da810PLine code[14];
    struct {
        uint32_t addr, value; /* Aligned address. Low two bits select a delta. */
    } words[80];
} Da810Trace;

/* The four-packet FFT butterfly can enter with a pending branch, two
 * pairs of stores and three cycles of delayed results. Keep only the
 * valid payloads, indexed by remaining latency, never absolute time. */
typedef struct {
    uint8_t queued[3];
    uint8_t load[3][6 * sizeof(((Da810 *)0)->load[0][0])];
    Da810Transfer transfer[2][2];
    bool taken;
} Da810Window;

typedef struct {
    Da810Trace trace;
    Da810Window before, after;
} Da810Butterfly;

typedef struct {
    Da810Trace poll[D_FIR0];
    Da810Trace filter[4][160], eq[6][20];
    Da810Butterfly fft[8][15];
} Da810Idle;

static Da810Access *da810_idle_word(Da810Capture *s, uint32_t addr, bool write)
{
    if (((addr & 0xfffe0003u) != 0x11800000 && (addr & 0xff800003u) != 0xc0000000) ||
        s->invalid || s->count == sizeof s->words / sizeof s->words[0]) {
        s->invalid = true;
        return NULL;
    }
    unsigned h = (addr * 0x9e3779b9u) >> 24;
    while (s->index[h]) {
        Da810Access *a = &s->words[s->index[h] - 1];
        if (a->addr == addr) {
            return a;
        }
        h = (h + 1) & 255;
    }
    Da810Access *a = &s->words[s->count];
    s->index[h] = ++s->count;
    uint32_t v = da810_cache_peek(s->source, addr);
    unsigned input = 0;
    if (s->kind == D_IDLE_TIME && !write) {
        /* Last time and accumulated ticks move together. The iteration
         * count is independent. Check these relations again on every hit. */
        if (addr == 0xc00c2000 || addr == 0xc00c1fa4) {
            input = 1;
        } else if (addr == 0xc00c2004) {
            input = 2;
        }
        v += input && input == s->variation;
    }
    *a = (Da810Access){.addr = addr, .before = v, .after = v,
                       .input = input, .store_first = write};
    return a;
}

static uint32_t da810_idle_read(void *opaque, uint32_t addr)
{
    Da810Capture *s = opaque;
    Da810Access *a = da810_idle_word(s, addr, false);
    if (!a) {
        return 0;
    }
    /* Reject even potential MVC TSCL words in the general poll blocks.
     * The timestamp block and filter blocks check each instruction. */
    uint32_t v = a->after;
    if (s->kind >= D_IDLE_POLL && s->kind <= D_IDLE_WAIT &&
        (((v & 0x1ffc) == 0x3e0 && ((v >> 18) & 31) == 10) ||
         ((v & 0xffc) == 0x3a0 && ((v >> 23) & 31) == 10))) {
        s->invalid = true;
    }
    return v;
}

static void da810_idle_write(void *opaque, uint32_t addr, uint32_t value)
{
    Da810Access *a = da810_idle_word(opaque, addr, true);
    /* Reject self-modification and host mailbox notifications. */
    if ((addr >= 0xc00d0000 && addr < 0xc0320000) ||
        addr == 0x11800400 || addr == 0x11800480) {
        ((Da810Capture *)opaque)->invalid = true;
    }
    if (a) {
        a->after = value;
        a->written = true;
    }
}

/* Keep the order of instruction misses and data traffic through L2.
 * Repeated reads within one resident line cannot change replacement.
 * Fall back for code/data aliases. */
static void da810_log_access(void *opaque, uint32_t addr, uint32_t val, unsigned op)
{
    Da810Capture *s = opaque;
    bool store = op == DA810_STORE;
    Da810Access *a = da810_idle_word(s, addr, store);
    if (!a) {
        return;
    }
    if (op == DA810_FETCH) {
        /* The host may arrive here after an interrupt at any packet.
         * Reject possible MVC of IRP so it can vary freely on a hit.
         * B IRP itself changes returns and fails the capture. */
        uint32_t x = a->before;
        if (((x & 0x7c1ffc) == ((6 << 18) | 0x3e0)) ||
            ((x & 0xf800ffc) == ((6 << 23) | 0x3a0)) ||
            a->data || a->written || x != da810_fetch(s->source, addr, false)) {
            s->invalid = true;
            return;
        }
        /* Fetches inspect the packet's final word first. Record only
         * its first use and require distinct direct-mapped L1P slots. */
        bool seen = a->input == DA810_FETCH;
        a->input = DA810_FETCH;
        if ((addr & 31) != 28 || seen) {
            return;
        }
        unsigned set = (addr >> 10) & 31, bit = 1u << ((addr >> 5) & 31);
        if (s->packets[set] & bit) {
            s->invalid = true;
            return;
        }
        s->packets[set] |= bit;
    } else {
        if (a->input == DA810_FETCH ||
            (store && a->written && s->kind == D_IDLE_TIME)) {
            s->invalid = true;
            return;
        }
        a->data = true;
        uint32_t base = addr & ~63u;
        unsigned set = (addr >> 6) & 31;
        if (!store && s->recent[set] == base) {
            return;
        }
        s->recent[set] = store ? 0 : base;
    }
    if (s->accesses == sizeof s->order / sizeof s->order[0]) {
        s->invalid = true;
        return;
    }
    s->values[s->accesses] = val;
    s->order[s->accesses++] = (unsigned)(a - s->words) * 4 + op;
}

static bool da810_valid_boundary(const Da810 *d)
{
    return !d->due && !d->amr_written && !d->loop.ii && !d->loop.stalls && !d->loop.interrupted &&
           !(d->control[26] & 0x4000) &&
           !d->ifr_writes[0] && !d->ifr_writes[1] && !d->saturation &&
           !(d->control[2] & d->control[4] & 0xfff2);
}

static bool da810_drained(const Da810 *d)
{
    return d->pipeline >= d->busy_until && d->pipeline >= d->branch_until &&
           da810_valid_boundary(d);
}

static bool da810_fft_window(const Da810 *d, Da810Window *w)
{
    uint64_t branch = d->pipeline + 4;
    if (!da810_valid_boundary(d) || d->busy_until != branch ||
        d->branch_until != branch || d->branch != d->pc) {
        return false;
    }
    memset(w, 0, sizeof *w);
    for (unsigned i = 0; i < 6; i++) {
        if (d->pending[i]) {
            if (i != branch % 6 || d->pending[i] != branch || d->targets[i] != d->pc) {
                return false;
            }
            w->taken = true;
        }
    }
    for (unsigned i = 1; i <= 10; i++) {
        unsigned j = (d->pipeline + i) % 10, n = d->queued[j];
        if (!n) {
            continue;
        }
        if (i > 3 || n > 6) {
            return false;
        }
        for (unsigned k = 0; k < n; k++) {
            if (d->load[j][k].reg == 62) {
                return false;
            }
        }
        w->queued[i - 1] = n;
        memcpy(w->load[i - 1], d->load[j], n * sizeof d->load[0][0]);
    }
    if (d->issued[d->pipeline % 3]) {
        return false;
    }
    for (unsigned i = 1; i <= 2; i++) {
        unsigned j = (d->pipeline + i) % 3;
        if (d->issued[j] != 2) {
            return false;
        }
        for (unsigned k = 0; k < 2; k++) {
            const Da810Transfer *t = &d->transfer[j][k];
            if (!t->store || t->size != 4 || (t->addr & 0xff800003u) != 0xc0000000) {
                return false;
            }
        }
        memcpy(w->transfer[i - 1], d->transfer[j], sizeof d->transfer[j]);
    }
    return true;
}

static void da810_fft_restore(Da810 *d, const Da810Window *w)
{
    memset(d->queued, 0, sizeof d->queued);
    memset(d->pending, 0, sizeof d->pending);
    if (w->taken) {
        unsigned j = (d->pipeline + 4) % 6;
        d->pending[j] = d->pipeline + 4;
        d->targets[j] = d->pc;
    }
    for (unsigned i = 1; i <= 3; i++) {
        unsigned j = (d->pipeline + i) % 10;
        d->queued[j] = w->queued[i - 1];
        memcpy(d->load[j], w->load[i - 1], d->queued[j] * sizeof d->load[j][0]);
    }
    d->issued[d->pipeline % 3] = 0;
    for (unsigned i = 1; i <= 2; i++) {
        unsigned j = (d->pipeline + i) % 3;
        d->issued[j] = 2;
        memcpy(d->transfer[j], w->transfer[i - 1], sizeof d->transfer[j]);
    }
}

/* Verify that the filters use neither B30 nor the interrupt return
 * address. Among these instructions only a write to CSR
 * can touch ITSR/NTSR, and it preserves all but their low bit. */
static bool da810_filter_packet(const Da810 *q)
{
    uint32_t pc = q->pc;
    for (unsigned i = 0; i < 8; i++) {
        if (pc < 0xc00d0000 || pc >= 0xc0320000) {
            return false;
        }
        uint32_t header = q->read(q->bus, (pc & ~31u) + 28);
        uint32_t x = q->read(q->bus, pc & ~3u);
        bool packed = (header >> 28) == 14;
        if (packed && (header & (1u << (21 + ((pc & 31) >> 2))))) {
            uint32_t h = (x >> ((pc & 2) * 8)) & 65535;
            if ((h & 0x1fff) != 0xc6e && (h & 6) != 4 &&
                (h & 14) != 0 && (h & 0x1c66) != 0x46) {
                return false;
            }
            if (!((header >> ((pc & 31) >> 1)) & 1)) {
                return true;
            }
            pc += (pc & 31) == 26 ? 6 : 2;
            continue;
        }
        if (pc & 3) {
            return false;
        }
        pc += packed && (pc & 31) == 24 ? 8 : 4;
        unsigned op = x & 0x7c, f = x & 0xffc;
        unsigned dst = (x >> 23) & 31, b = (x >> 18) & 31, a = (x >> 13) & 31;
        /* For a direct branch these fields hold a displacement. */
        if ((x >> 28) == 1 || (op != 0x10 &&
            (dst == 30 || b == 30 || (a == 30 && f != 0xf58)))) {
            return false;
        }
        bool allowed =
            !(x & ~0x1e001u) || op == 0x10 || op == 0x28 || op == 0x68 ||
            f == 0x078 || f == 0x058 || f == 0x1a0 || f == 0x1e0 || f == 0x940 || f == 0x9c0 ||
            f == 0xf58 || f == 0xe00 || f == 0x218 || f == 0x238 || f == 0x8f8 ||
            f == 0x2b8 || f == 0x840 || f == 0xc00 ||
            f == 0x358 || f == 0xfd8 || (x & 0x17c) == 0x64 ||
            (((x & 0x17c) == 0x124 || (x & 0x17c) == 0x164 || (x & 0x17c) == 0x174) && dst < 30) ||
            (x & 0x17c) == 0x74 || ((x & 0x1ffc) == 0x3e0 && b == 1) ||
            (f == 0x3a0 && dst == 1);
        if (!allowed) {
            return false;
        }
        if (!(x & 1)) {
            return true;
        }
    }
    return false;
}

/* In a scalar stretch, all changes in an input register, the running
 * timestamp or the sample count must propagate linearly modulo 2^32.
 * Certify this on the recorded path: reject nonlinear instructions,
 * variable addresses, varying predicates and partial stores. Retain the
 * one unsigned time comparison as a guard. */
static bool da810_affine(Da810Trace *s, Da810 *q, Da810 *p)
{
    uint32_t pc = q->pc;
    bool more;
    if (pc != p->pc) {
        return false;
    }
#define FIXED(i) (q->reg[(i)] == p->reg[(i)])
    unsigned units = 0;
    do {
        if (++units > 8) {
            return false;
        }
        uint32_t base = pc & ~31u;
        if (pc < 0xc00d0000 || pc >= 0xc0320000) {
            return false;
        }
        uint32_t header = q->read(q->bus, base + 28);
        uint32_t x = q->read(q->bus, pc & ~3u);
        if (header != p->read(p->bus, base + 28) || x != p->read(p->bus, pc & ~3u)) {
            return false;
        }
        bool packed = (header >> 28) == 14;
        if (packed && (header & (1u << (21 + ((pc & 31) >> 2))))) {
            uint32_t h = (x >> ((pc & 2) * 8)) & 65535;
            unsigned side = (h & 1) << 5, bank = side + ((header >> 15) & 16);
            more = (header >> ((pc & 31) >> 1)) & 1;
            pc += 2;
            if ((h & 0x1fff) == 0xc6e || (h & 30) == 0x12 || (h & 0x47e) == 0x426 ||
                (h & 0x1c7e) == 0x1046 ||
                ((h & 14) == 0 && ((h & 1024) || !(header & (1u << 14))))) {
                /* NOP, ADD/SUB, MVK or MV */
            } else if ((h & 0x40e) == 0x408) {
                unsigned a = bank + (h >> 13);
                unsigned b = (bank + ((h >> 7) & 7)) ^ ((h >> 7) & 32);
                if (!FIXED(a) || !FIXED(b)) {
                    if ((h & 0x1c6e) != 0x1c68 || !FIXED(a) ||
                        s->kind != D_IDLE_TIME || ((Da810Capture *)p->bus)->variation != 1 ||
                        s->upper || q->reg[b] == UINT32_MAX ||
                        p->reg[b] != q->reg[b] + 1 || q->reg[a] <= p->reg[b]) {
                        return false;
                    }
                    s->upper = q->reg[a];
                    s->cmp = q->reg[b];
                }
            } else if ((h & 6) == 4) {
                if ((h & 0x8c00) == 0x8c00 ? !FIXED(47) :
                    ((h & 0x600) || ((header >> 16) & 7) >= 4 ||
                     !FIXED(side + 4 + ((h >> 7) & 3)))) {
                    return false;
                }
            } else if ((h & 0x87f) == 0x77) {
                if (!FIXED(47)) {
                    return false;
                }
            } else if ((header & 0x8000) && (h & 14) == 10) {
                if (!FIXED(side)) {
                    return false;
                }
            } else {
                return false;
            }
        } else {
            unsigned side = (x & 2) << 4, reg = side + ((x >> 23) & 31);
            unsigned b = (x >> 18) & 31, src = (side ^ ((x >> 7) & 32)) + b;
            unsigned op = x & 0x7c;
            more = x & 1;
            pc += 4;
            if ((x & 0xf000007c) == 0x10000010 || !(x & ~0x1e001u)) {
                /* CALLP, NOP */
            } else if ((x & 0x1ffc) == 0x120) {
                if (x >> 29 != 1 || !FIXED(32)) {
                    return false;
                }
            } else if (x >> 28) {
                return false;
            } else if (op == 0x10 || op == 0x28 || (x & 0xffc) == 0x2f8 ||
                       (x & 0xffc) == 0x058 || (x & 0x3effc) == 0xfd8) {
                /* Relative branch, MVK, SUB, ADDK, OR 0 */
            } else if (op == 0x68) {
                if (!FIXED(reg)) {
                    return false;
                }
            } else if ((x & 0x1ffc) == 0x3e0) {
                if (s->kind != D_IDLE_TIME || b != 10 || pc != 0xc0120e44 ||
                    q->pc != 0xc0120e40) {
                    return false;
                }
            } else if ((x & 0xf830ffc) == 0x800360 || (x & 0xffc) == 0x3a0) {
                if (!FIXED(src) || ((x & 0xffc) == 0x3a0 && reg != 33)) {
                    return false;
                }
            } else if ((x & 0x17c) == 0x64 || (x & 0x17c) == 0x74 ||
                       ((x & 0x17c) == 4 && s->kind == D_IDLE_HEAD)) {
                /* A halfword load may only see invariant memory. */
                if ((x & 0x17c) == 4) {
                    Da810Capture *l = q->bus, *r = p->bus;
                    if (l->count != r->count) {
                        return false;
                    }
                    for (unsigned i = 0; i < l->count; i++) {
                        if (l->words[i].after != r->words[i].after) {
                            return false;
                        }
                    }
                }
                if ((x & 0x808) || !FIXED(((x >> 2) & 32) + b)) {
                    return false;
                }
            } else {
                return false;
            }
        }
        if (packed && (pc & 31) == 28) {
            pc += 4;
        }
    } while (more);
#undef FIXED
    return true;
}

static const uint32_t da810_idle_end[] = {
    0xc0125f74, 0xc0145080, 0xc0145148, 0xc0120e40, 0xc0145248,
    0xc00e6698, 0xc00e6bb8, 0xc00e6e7c, 0xc00e7008, 0xc00dbe14, 0xc0316680
};

/* Run the real interpreter over a private copy. The scheduler has just
 * two variable stretches. Run one companion per independent input, with
 * that input incremented, to follow its coefficient through the actual
 * parallel packets and delayed loads. da810_affine checks every step. */
/* Keep the shadow DSPs off the hot dispatcher's stack. */
static __attribute__((noinline)) bool da810_idle_observe(Da810Trace *s, const Da810 *d,
                                                         uint64_t limit, unsigned kind,
                                                         Da810Window *output)
{
    Da810 q[3];
    Da810Capture v[3];
    unsigned runs = kind == D_IDLE_TIME ? 3 : kind == D_IDLE_HEAD ? 2 : 1;
    if (kind == D_IDLE_TIME && (!d->ts_enabled || !d->ts_start || d->ts_start > d->cycles)) {
        return false;
    }
    *s = (Da810Trace){.kind = kind};
    for (unsigned j = 0; j < runs; j++) {
        v[j] = (Da810Capture){.source = d, .kind = kind, .variation = j};
        q[j] = *d;
        q[j].cache = NULL;
        /* The caller caps limit at the first device edge. A single
         * packet can overrun it before we reject this trace. Never
         * service the real devices on a cacheless shadow in between. */
        q[j].cache_next = q[j].hpi.deadline = q[j].pll_done = 0;
        q[j].timer_next = q[j].audio_next = UINT64_MAX;
        q[j].observe = da810_log_access;
        q[j].read = da810_idle_read;
        q[j].write = da810_idle_write;
        q[j].rx = NULL;
        q[j].tx = NULL;
        q[j].mailbox = NULL;
        q[j].bus = &v[j];
    }
    if (kind == D_IDLE_TIME) {
        q[1].ts_start--;
        s->stamp = d->cycles - d->ts_start;
        s->counter = da810_cache_peek(d, 0xc00c2004);
    } else if (kind == D_IDLE_HEAD) {
        q[1].reg[3]++; /* Previous timestamp. Check it is overwritten. */
    }
    while (q->cycles == d->cycles || q->pc != da810_idle_end[kind] || (kind == D_FIR0 && !da810_drained(q)) ||
           (kind == D_FFT && q->pipeline - d->pipeline < 32) ||
           (kind == D_EQ && q->cycles - d->cycles < 304)) {
        if (q->cycles >= limit || q->cycles - d->cycles > 360 ||
            (kind >= D_FIR0 && !da810_filter_packet(q))) {
            return false;
        }
        for (unsigned j = 1; j < runs; j++) {
            if (!da810_affine(s, q, &q[j])) {
                return false;
            }
        }
        for (unsigned j = 0; j < runs; j++) {
            if (!da810_step(&q[j]) || v[j].invalid || q[j].loop.ii ||
                q[j].returns != d->returns || q[j].interrupts != d->interrupts) {
                return false;
            }
        }
    }
    if (kind == D_FFT) {
        if (q->pipeline - d->pipeline != 32 || !da810_fft_window(q, output)) {
            return false;
        }
    } else if (!da810_drained(q)) {
        return false;
    }
    if (q->cycles > limit || q->busy_until <= d->pipeline ||
        q->timer_next != UINT64_MAX || q->audio_next != UINT64_MAX ||
        (kind == D_IDLE_TIME && (!s->upper || q[1].reg[3] != q->reg[3] + 1))) {
        return false;
    }
    for (unsigned j = 1; j < runs; j++) {
        if (q->pc != q[j].pc || q->cycles != q[j].cycles || q->pipeline != q[j].pipeline || q->branch != q[j].branch ||
            q->busy_until != q[j].busy_until || q->branch_until != q[j].branch_until ||
            v->count != v[j].count ||
            memcmp(q->control, q[j].control, sizeof q->control)) {
            return false;
        }
        if (kind == D_IDLE_TIME && j == 1) {
            q[j].reg[3]--;
        }
        if (memcmp(q->reg, q[j].reg, sizeof q->reg)) {
            return false;
        }
        for (unsigned i = 0; i < v->count; i++) {
            Da810Access *a = &v->words[i], *b = &v[j].words[i];
            if (a->addr != b->addr || (a->after != b->after &&
                (!a->written || a->result || a->after + 1 != b->after || kind != D_IDLE_TIME))) {
                return false;
            }
            if (a->after != b->after) {
                a->result = j;
            }
        }
    }
    uint8_t map[152];
    for (unsigned output = 0; output < 2; output++) {
        for (unsigned i = 0; i < v->count; i++) {
            const Da810Access *a = &v->words[i];
            if (a->input == DA810_FETCH) {
                if (!output && (a->addr & 31) == 28) {
                    if (s->packets == sizeof s->code / sizeof s->code[0]) {
                        return false;
                    }
                    map[i] = s->packets;
                    Da810PLine *p = &s->code[s->packets++];
                    p->base = a->addr & ~31u;
                    for (unsigned j = 0; j < 8; j++) {
                        p->words[j] = da810_fetch(d, p->base + 4 * j, false);
                    }
                }
                continue;
            }
            if (output ? !a->written : a->store_first) {
                continue;
            }
            if (s->length == sizeof s->words / sizeof s->words[0]) {
                return false;
            }
            map[i] = s->length;
            s->words[s->length].addr = a->addr | (output ? a->result : a->input);
            s->words[s->length++].value = output ? a->after : a->before;
        }
        if (!output) {
            s->reads = s->length;
        }
    }
    unsigned space = sizeof s->words / sizeof s->words[0];
    s->accesses = v->accesses;
    for (unsigned i = 0; i < s->accesses; i++) {
        unsigned item = v->order[i];
        unsigned n = map[item / 4];
        /* Preserve the value of stores followed by another store to
         * the same word. A write miss can publish them to backing RAM. */
        if ((item & 3) == DA810_STORE && s->words[n].value != v->values[i]) {
            if (space <= s->length) {
                return false;
            }
            s->words[--space].addr = s->words[n].addr;
            s->words[space].value = v->values[i];
            n = space;
        }
        s->order[i] = 4 * n + (item & 3);
    }
    memcpy(s->reg[0], d->reg, sizeof d->reg);
    memcpy(s->reg[1], q->reg, sizeof q->reg);
    memcpy(s->control[0], d->control, sizeof d->control);
    memcpy(s->control[1], q->control, sizeof q->control);
    s->branch[0] = d->branch;
    s->branch[1] = q->branch;
    s->duration = q->cycles - d->cycles;
    s->recent[0] = d->recent;
    s->recent[1] = q->recent;
    s->clocks = q->pipeline - d->pipeline;
    s->busy = q->busy_until - d->pipeline;
    if (q->branch_until > d->pipeline) {
        s->branch_delay = q->branch_until - d->pipeline;
    }
    return true;
}

static bool da810_idle_hit(const Da810Trace *s, const Da810 *d, uint32_t delta[3])
{
    if (!s->duration || d->branch != s->branch[0] || d->recent != s->recent[0]) {
        return false;
    }
    const uint32_t *r = s->reg[0], *c = s->control[0];
    if (s->kind >= D_FIR0) {
        if (memcmp(r, d->reg, 62 * sizeof *r) || r[63] != d->reg[63] ||
            memcmp(c, d->control, 6 * sizeof *c) ||
            memcmp(c + 7, d->control + 7, 20 * sizeof *c) ||
            ((c[27] ^ d->control[27]) & 1) ||
            memcmp(c + 28, d->control + 28, 4 * sizeof *c)) {
            return false;
        }
    } else if (memcmp(c, d->control, 6 * sizeof *c) ||
               memcmp(c + 7, d->control + 7, 25 * sizeof *c) ||
               (s->kind == D_IDLE_HEAD ? (memcmp(r, d->reg, 3 * sizeof *r) ||
                memcmp(r + 4, d->reg + 4, 60 * sizeof *r)) : memcmp(r, d->reg, sizeof d->reg))) {
        return false;
    }
    if (s->kind == D_IDLE_TIME) {
        uint64_t ts = d->cycles - d->ts_start;
        if (!d->ts_enabled || d->cycles < d->ts_start || (ts >> 32) != s->control[1][11]) {
            return false;
        }
        delta[1] = (uint32_t)ts - s->stamp;
        delta[2] = da810_cache_peek(d, 0xc00c2004) - s->counter;
        if (s->cmp + delta[1] >= s->upper) {
            return false;
        }
    }
    for (unsigned i = 0; i < s->reads; i++) {
        uint32_t addr = s->words[i].addr;
        if (s->words[i].value + delta[addr & 3] != da810_cache_peek(d, addr & ~3u)) {
            return false;
        }
    }
    for (unsigned i = 0; i < s->packets; i++) {
        const Da810PLine *p = &s->code[i];
        const Da810PLine *q = d->cache ? &d->cache->l1p[(p->base >> 5) & 1023] : NULL;
        if (q && q->base == p->base) {
            if (memcmp(q->words, p->words, sizeof p->words)) {
                return false;
            }
        } else {
            for (unsigned j = 0; j < 8; j++) {
                if (da810_fetch(d, p->base + 4 * j, false) != p->words[j]) {
                    return false;
                }
            }
        }
    }
    return true;
}

/* Initialize s to zero once per DSP. False leaves the guest unchanged,
 * so the caller can execute its normal da810_step. */
static bool da810_idle(Da810 *d, Da810Idle *s, uint64_t limit)
{
    unsigned kind;
    switch (d->pc) {
    case 0xc0145248: kind = D_SPIN; break;
    case 0xc0145258: kind = D_IDLE_HEAD; break;
    case 0xc0125f74: kind = D_IDLE_POLL; break;
    case 0xc0145080: kind = D_IDLE_CALL; break;
    case 0xc0145148: kind = D_IDLE_WAIT; break;
    case 0xc0120e40:
        /* Interrupt handlers reuse this function with a different
         * return path. They cannot reach the end of our idle block. */
        if (d->control[26] & 0x200) {
            return false;
        }
        kind = D_IDLE_TIME;
        break;
    case 0xc00e6640: kind = D_FIR0; break;
    case 0xc00e6aa8: kind = D_FIR1; break;
    case 0xc00e6e7c: kind = D_FIR2; break;
    case 0xc00e7018: kind = D_FIR3; break;
    case 0xc00dbe14: kind = D_EQ; break;
    case 0xc0316680:
        /* Try eight four-packet iterations, A2 in 120,112,...,8. */
        if (!d->reg[2] || d->reg[2] > 120 || (d->reg[2] & 7)) {
            return false;
        }
        kind = D_FFT;
        break;
    default: return false;
    }
    if (kind != D_FFT && !da810_drained(d)) {
        return false;
    }
    if (d->pll_done && d->pll_done < limit) {
        limit = d->pll_done;
    }
    if (d->hpi.deadline && d->hpi.deadline < limit) {
        limit = d->hpi.deadline;
    }
    if (d->cache_next && d->cache_next < limit) {
        limit = d->cache_next;
    }
    if (d->audio_next < limit) {
        limit = d->audio_next;
    }
    if (d->timer_next < limit) {
        limit = d->timer_next;
    }
    if (limit <= d->cycles) {
        return false;
    }
    uint64_t room = limit - d->cycles;
    if (d->cache && (!d->cache->n1 || d->cache->np != 1024 || !d->cache->permit[0xc0] ||
                     d->cache->freeze1 || d->cache->freezep)) {
        return false;
    }
    if (kind == D_SPIN) {
        return da810_spin(d, room);
    }
    Da810Trace *t;
    Da810Butterfly *fft = NULL;
    Da810Window input;
    if (kind == D_FFT) {
        /* The stride halves between FFT stages. The key is only a
         * hint. Compare every live input again, including E3 stores. */
        unsigned stride = d->reg[10];
        if (stride < 8 || stride > 1024 || (stride & (stride - 1)) ||
            room < 32 || !da810_fft_window(d, &input) || !input.taken) {
            return false;
        }
        fft = &s->fft[__builtin_ctz(stride) - 3][d->reg[2] / 8 - 1];
        t = &fft->trace;
    } else if (kind == D_EQ) {
        /* Eight 38-cycle iterations per trace. The three 44-byte filter
         * states operate on two 640-byte buffers. Leave the exit alone. */
        unsigned n = d->reg[38];
        if ((n & 7) || n >= 152) {
            return false;
        }
        unsigned section = (d->reg[37] / 44) % 3, bank = (d->reg[39] / 640) % 2;
        t = &s->eq[section * 2 + bank][n / 8];
    } else if (kind >= D_FIR0) {
        /* Four filters make one pass over 160 samples each. Index by
         * their loop counters. A collision simply misses the full check. */
        static const unsigned phase[] = {33, 44, 44, 34};
        unsigned f = kind - D_FIR0;
        uint32_t n = d->reg[phase[f]];
        t = &s->filter[f][(kind == D_FIR1 ? n / 4 : n) % 160];
    } else {
        t = &s->poll[kind];
    }
    /* Observed durations are hints only. Check actual recorded cycles
     * against the deadline both during capture and before every hit. */
    static const unsigned expected[] = {71, 110, 116, 117, 143, 142, 46, 58, 51, 304, 32};
    if (room < (t->duration ? t->duration : expected[kind])) {
        return false;
    }
    uint32_t delta[3] = {0};
    if (!da810_idle_hit(t, d, delta) || (fft && memcmp(&input, &fft->before, sizeof input))) {
        /* Refresh when sticky floating-point flags or rounding modes
         * change. Avoid recording new data for every playback sample. */
        if ((kind >= D_FIR0 && t->duration &&
             !memcmp(t->control[0] + 18, d->control + 18, 3 * sizeof(uint32_t))) ||
            !da810_idle_observe(t, d, limit, kind, fft ? &fft->after : NULL)) {
            return false;
        }
        if (fft) {
            fft->before = input;
        }
        delta[1] = delta[2] = 0;
    }
    if (d->cache) {
        /* The capture records issue and bank stalls. Memory misses
         * depend on current tags and must use the ordinary pipeline. */
        for (unsigned i = 0; i < t->packets; i++) {
            uint32_t base = t->code[i].base;
            if (d->cache->l1p[(base >> 5) & 1023].base != base && !da810_l2(d, base, false)) {
                return false;
            }
        }
        for (unsigned i = 0; i < t->length; i++) {
            if (!da810_resident(d, t->words[i].addr)) {
                return false;
            }
        }
        for (unsigned i = 0; i < t->accesses; i++) {
            unsigned ref = t->order[i], n = ref / 4;
            if ((ref & 3) == DA810_FETCH) {
                uint32_t base = t->code[n].base;
                if (d->cache->l1p[(base >> 5) & 1023].base != base) {
                    da810_fetch(d, base, true);
                }
            } else {
                uint32_t addr = t->words[n].addr;
                da810_cache_access(d, addr & ~3u, t->words[n].value + delta[addr & 3], ref & 3);
            }
        }
    } else {
        for (unsigned i = t->reads; i < t->length; i++) {
            uint32_t addr = t->words[i].addr;
            d->write(d->bus, addr & ~3u, t->words[i].value + delta[addr & 3]);
        }
    }
    uint32_t b30 = d->reg[62], irp = d->control[6], ntsr = d->control[27];
    memcpy(d->reg, t->reg[1], sizeof d->reg);
    memcpy(d->control, t->control[1], sizeof d->control);
    d->control[6] = irp;
    if (kind >= D_FIR0) {
        d->reg[62] = b30;
        d->control[27] = (ntsr & ~1u) | (d->control[27] & 1);
    }
    d->reg[3] += delta[1];
    d->pc = da810_idle_end[kind];
    d->branch = t->branch[1];
    if (t->branch_delay) {
        d->branch_until = d->pipeline + t->branch_delay;
    }
    d->cycles += t->duration;
    d->recent = t->recent[1];
    d->busy_until = d->pipeline + t->busy;
    d->pipeline += t->clocks;
    if (fft) {
        da810_fft_restore(d, &fft->after);
    }
    return true;
}
