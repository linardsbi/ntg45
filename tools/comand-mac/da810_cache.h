/* SPDX-License-Identifier: GPL-2.0-or-later */
/* C674x memory hierarchy. SPRUFK5A §§2.4–6, 3.3, 4.3.2–8, 4.4.
 * HPI and EDMA see external backing RAM and can snoop L1D transfers
 * involving local L2 RAM. Program fetches never snoop L1D. Only the documented port
 * bandwidth is modelled, without arbitration or speculative fetch. */
#include <string.h>
typedef struct {
    uint32_t base, words[16];
    bool dirty;
} Da810DLine;
typedef struct {
    uint32_t base, words[32];
    bool dirty;
    uint64_t stamp;
} Da810L2Line;
typedef struct {
    uint32_t base, words[8];
} Da810PLine;
typedef struct {
    uint32_t reg, start, bytes, offset;
    uint32_t dst, words[32];
    unsigned op, level, count;
} Da810Block;

struct Da810Cache {
    Da810Block block;
    Da810PLine l1p[1024];
    unsigned np;
    bool freezep;
    Da810DLine l1[256][2];
    Da810L2Line l2[512][4];
    uint64_t stamp;
    uint64_t blocked, external, writes[4], issued;
    uint32_t last;
    unsigned head;
    unsigned n1, n2;
    uint8_t victim[256];
    bool permit[256], freeze1, freeze2;
};

/* The DSP can address its L2 through both windows. Keep cache tags
 * and backing storage in the global window used by UHPI and EDMA.
 * Model the C6747 map (SPRS377F table 3-4). */
static inline uint32_t da810_cpu_address(uint32_t addr)
{
    return addr - 0x00700000u < 0x140000u ? addr + 0x11000000u : addr;
}

static inline bool da810_l2_rom(uint32_t addr)
{
    return (addr >> 20) == 0x117;
}

/* Shared RAM, EMIFB and the DSP's L2 RAM/ROM ports. Only cache lines
 * outside the megamodule pass through L2 allocation and MAR checks. */
static inline bool da810_local(uint32_t addr)
{
    return addr - 0x11700000u < 0x140000u;
}

static inline bool da810_cached(uint32_t addr)
{
    return da810_local(addr) || (addr >> 17) == 0x4000 || (addr >> 29) == 6;
}

static Da810DLine *da810_resident(const Da810 *d, uint32_t addr)
{
    Da810Cache *c = d->cache;
    if (c && c->n1) {
        Da810DLine *ways = c->l1[(addr >> 6) & (c->n1 - 1)];
        uint32_t base = addr & ~63u;
        Da810DLine *line = ways + (ways[0].base != base);
        if (line->base == base) {
            return line;
        }
    }
    return NULL;
}

static Da810DLine *da810_snoop(const Da810 *d, uint32_t addr)
{
    return (addr >> 18) == (0x11800000 >> 18) ? da810_resident(d, addr) : NULL;
}

/* SPRUFK5A Table 4-9. A master reads dirty data without eviction or
 * writeback. Its writes update both RAM and any valid L1D copy. Neither
 * operation changes LRU, valid or dirty state, or invalidates L1P. */
static uint32_t da810_master_read(const Da810 *d, uint32_t addr)
{
    Da810DLine *l = da810_snoop(d, addr);
    return l && l->dirty ? l->words[(addr >> 2) & 15] : d->read(d->bus, addr);
}

static void da810_master_write(Da810 *d, uint32_t addr, uint32_t val)
{
    if (da810_l2_rom(addr)) {
        return;
    }
    Da810DLine *l = da810_snoop(d, addr);
    if (l) {
        l->words[(addr >> 2) & 15] = val;
    }
    d->write(d->bus, addr, val);
}

static void da810_cache_reset(Da810 *d)
{
    /* A board reset clears the CPU's event deadline before it gets here.
     * The in-flight command still owns its word count in bus memory. */
    if (d->cache && d->cache->block.reg) {
        d->write(d->bus, d->cache->block.reg, 0);
    }
    d->cache_next = 0;
    if (d->cache) {
        memset(d->cache, 0, sizeof *d->cache);
        d->cache->n1 = 256;
        d->cache->np = 1024;
    }
}

static unsigned da810_emif_cycles(const Da810 *d, unsigned bytes, bool read);

/* At most one data beat per EMB_CLK. Keep a dirty victim off the
 * CPU's critical path until another request needs the bus. */
static void da810_external(const Da810 *d, unsigned bytes, bool read)
{
    Da810Cache *c = d->cache;
    uint64_t start = c->blocked > d->cycles ? c->blocked : d->cycles;
    if (c->external < start) {
        c->external = start;
    }
    c->external += da810_emif_cycles(d, bytes, read);
    if (read) {
        c->blocked = c->external;
    }
}

/* SPRUFK5A §§3.5.2–3 and 4.2.1.3. Four posted writes. L2 can
 * accept one request per two CPU clocks. A read miss drains the
 * queue. Only adjacent local SRAM stores can merge across cycles. */
static void da810_post(const Da810 *d, uint32_t addr)
{
    Da810Cache *c = d->cache;
    uint64_t last = c->writes[(c->head + 3) & 3];
    uint64_t now = d->cycles > c->blocked ? d->cycles : c->blocked;
    if (last > now && (addr ^ c->last) < 16 &&
        (now == c->issued || (now == c->issued + 1 && da810_local(addr) && last - now >= 2))) {
        return;
    }
    if (c->writes[c->head] > now) {
        now = c->blocked = c->writes[c->head];
    }
    c->issued = now;
    c->last = addr;
    uint64_t ready = (last > now ? last : now) + 2;
    c->writes[c->head] = ready > c->external ? ready : c->external;
    c->head = (c->head + 1) & 3;
}

static void da810_writeback_2(const Da810 *d, Da810L2Line *l)
{
    if (l->dirty) {
        if (l->base >> 28 == 12) {
            da810_external(d, 128, false);
        }
        for (unsigned i = 0; i < 32; i++) {
            d->write(d->bus, l->base + i * 4, l->words[i]);
        }
        l->dirty = false;
    }
}

static Da810L2Line *da810_l2(const Da810 *d, uint32_t addr, bool demand)
{
    Da810Cache *c = d->cache;
    if (!c->n2 || da810_local(addr)) {
        return NULL;
    }
    uint32_t base = addr & ~127u;
    Da810L2Line *ways = c->l2[(addr >> 7) & (c->n2 - 1)];
    Da810L2Line *victim = ways;
    for (unsigned i = 0; i < 4; i++) {
        if (ways[i].base == base) {
            if (demand && !c->freeze2) {
                ways[i].stamp = ++c->stamp;
            }
            return &ways[i];
        }
        if (!ways[i].base || (victim->base && ways[i].stamp < victim->stamp)) {
            victim = &ways[i];
        }
    }
    if (!demand || c->freeze2 || !c->permit[addr >> 24]) {
        return NULL;
    }
    da810_writeback_2(d, victim);
    if (addr >> 28 == 12) {
        da810_external(d, 128, true);
    }
    victim->base = base;
    victim->stamp = ++c->stamp;
    for (unsigned i = 0; i < 32; i++) {
        victim->words[i] = d->read(d->bus, base + i * 4);
    }
    return victim;
}

/* L1D victim traffic neither allocates nor updates LRU in L2. */
static void da810_writeback_1(const Da810 *d, Da810DLine *l)
{
    if (l->dirty) {
        Da810L2Line *lower = da810_l2(d, l->base, false);
        if (lower) {
            memcpy(lower->words + ((l->base >> 2) & 16), l->words, sizeof l->words);
            lower->dirty = true;
        } else {
            if (l->base >> 28 == 12) {
                da810_external(d, 64, false);
            }
            for (unsigned i = 0; i < 16; i++) {
                d->write(d->bus, l->base + i * 4, l->words[i]);
            }
        }
        l->dirty = false;
    }
}

enum { DA810_PEEK, DA810_READ, DA810_STORE, DA810_FETCH };

/* SPRUFK5A §2.4 and §4.3.7.3. L1P is direct mapped. A program line
 * may be allocated even with MAR.PC clear, unlike a data line. */
static inline uint32_t da810_fetch(const Da810 *d, uint32_t addr, bool demand)
{
    addr = da810_cpu_address(addr);
    Da810Cache *c = d->cache;
    if (!c || !da810_cached(addr)) {
        if (demand && d->observe) {
            d->observe(d->bus, addr, 0, DA810_FETCH);
        }
        return d->read(d->bus, addr);
    }
    uint32_t base = addr & ~31u;
    Da810PLine *p = &c->l1p[(addr >> 5) & (c->np - 1) & 1023];
    if (c->np && p->base == base) {
        return p->words[(addr >> 2) & 7];
    }
    Da810L2Line *l = da810_l2(d, addr, demand);
    if (demand && !l && addr >> 28 == 12) {
        da810_external(d, 32, true);
    }
    if (!demand || !c->np || c->freezep) {
        return l ? l->words[(addr >> 2) & 31] : d->read(d->bus, addr);
    }
    p->base = base;
    if (l) {
        memcpy(p->words, l->words + ((addr >> 2) & 24), sizeof p->words);
    } else {
        for (unsigned i = 0; i < 8; i++) {
            p->words[i] = d->read(d->bus, base + i * 4);
        }
    }
    return p->words[(addr >> 2) & 7];
}

/* Both halves of a compact instruction and the packet header live
 * on the same L1P line. Hits have no replacement state to update. */
static void da810_memory_wait(Da810 *d);

static inline uint32_t da810_instruction(Da810 *d, uint32_t pc, uint32_t *header)
{
    Da810Cache *c = d->cache;
    uint32_t base = pc & ~31u;
    if (c && c->np) {
        const Da810PLine *p = &c->l1p[(pc >> 5) & (c->np - 1) & 1023];
        if (p->base == base && base) {
            *header = p->words[7];
            return p->words[(pc >> 2) & 7];
        }
    }
    *header = da810_fetch(d, base + 28, true);
    uint32_t value = da810_fetch(d, pc & ~3u, true);
    if (c && c->blocked > d->cycles) {
        da810_memory_wait(d);
    }
    return value;
}

static void da810_pinvalidate(Da810Cache *c, uint32_t base, uint64_t bytes)
{
    base = da810_cpu_address(base);
    for (unsigned i = 0; i < c->np; i++) {
        if (c->l1p[i].base - (base & ~31u) < bytes + (base & 31)) {
            c->l1p[i].base = 0;
        }
    }
}

/* PEEK is for emulator guards and merging partial writes, never allocates
 * or changes LRU. L1D allocates only on reads, L2 on both loads and stores. */
static inline uint32_t da810_cache_access(const Da810 *d, uint32_t addr, uint32_t val, unsigned op)
{
    Da810Cache *c = d->cache;
    Da810DLine *fill = NULL;
    if (c->n1) {
        unsigned index = (addr >> 6) & (c->n1 - 1);
        Da810DLine *ways = c->l1[index];
        uint32_t base = addr & ~63u;
        unsigned hit = ways[0].base != base;
        if (ways[hit].base == base) {
            if (op && !c->freeze1) {
                c->victim[index] = hit ^ 1;
            }
            unsigned i = (addr >> 2) & 15;
            if (op == DA810_STORE) {
                ways[hit].words[i] = val;
                ways[hit].dirty = true;
            }
            return ways[hit].words[i];
        }
        if (op == DA810_READ && !c->freeze1) {
            unsigned way = !ways[0].base ? 0 : !ways[1].base ? 1 : c->victim[index];
            da810_writeback_1(d, &ways[way]);
            if (c->permit[addr >> 24] || da810_local(addr)) {
                c->victim[index] = way ^ 1;
                fill = &ways[way];
                fill->base = base;
            }
        }
    }
    if (op == DA810_READ) {
        uint64_t drain = c->writes[(c->head + 3) & 3];
        if (drain > c->blocked) {
            c->blocked = drain;
        }
    }
    uint64_t before = c->blocked;
    Da810L2Line *l = da810_l2(d, addr, op != DA810_PEEK);
    if (op && !l && addr >> 28 == 12) {
        da810_external(d, fill ? 64 : 4, op == DA810_READ);
    }
    if (op == DA810_STORE) {
        c->blocked = before;
        da810_post(d, addr);
    } else if (op == DA810_READ && (fill || l || da810_local(addr))) {
        if (c->blocked < d->cycles) {
            c->blocked = d->cycles;
        }
        c->blocked += fill ? 4 : 2;
    }
    if (fill) {
        if (l) {
            memcpy(fill->words, l->words + ((addr >> 2) & 16), sizeof fill->words);
        } else {
            for (unsigned i = 0; i < 16; i++) {
                fill->words[i] = d->read(d->bus, fill->base + i * 4);
            }
        }
        return fill->words[(addr >> 2) & 15];
    }
    if (l) {
        unsigned i = (addr >> 2) & 31;
        if (op == DA810_STORE) {
            l->words[i] = val;
            l->dirty = true;
        }
        return l->words[i];
    }
    if (op == DA810_STORE) {
        d->write(d->bus, addr, val);
        return val;
    }
    return d->read(d->bus, addr);
}

enum { DA810_WB = 1, DA810_INV = 2, DA810_WBI = 3 };

/* Block ranges include whole overlapping cache lines. L1D is serviced
 * first so that L2 writeback also publishes newer data held in L1D. */
static void da810_clean(Da810 *d, unsigned level, unsigned op, uint32_t base, uint64_t bytes)
{
    Da810Cache *c = d->cache;
    if (level & 1) {
        uint32_t start = base & ~63u;
        for (unsigned i = 0; i < c->n1; i++) {
            for (unsigned j = 0; j < 2; j++) {
                Da810DLine *l = &c->l1[i][j];
                if (l->base && l->base - start < bytes + (base & 63)) {
                    if (op & DA810_WB) {
                        da810_writeback_1(d, l);
                    }
                    if (op & DA810_INV) {
                        l->base = 0;
                        l->dirty = false;
                    }
                }
            }
        }
    }
    if (level == 3 && (op & DA810_INV)) {
        da810_pinvalidate(c, base, bytes);
    }
    if (level & 2) {
        uint32_t start = base & ~127u;
        for (unsigned i = 0; i < c->n2; i++) {
            for (unsigned j = 0; j < 4; j++) {
                Da810L2Line *l = &c->l2[i][j];
                if (l->base && l->base - start < bytes + (base & 127)) {
                    if (op & DA810_WB) {
                        da810_writeback_2(d, l);
                    }
                    if (op & DA810_INV) {
                        l->base = 0;
                        l->dirty = false;
                    }
                }
            }
        }
    }
}

/* SPRUFK5A §4.3.6. Walk a block once in address order, cleaning
 * overlapping L1D lines before their parent L2 lines. Cache tags that
 * need no external transfer are examined together. Retire each dirty
 * line at the end of its bus transfer, keeping WC set until the last. */
static void da810_cache_progress(Da810 *d)
{
    Da810Cache *c = d->cache;
    Da810Block *b = &c->block;
    for (unsigned i = 0; i < b->count; i++) {
        d->write(d->bus, b->dst + i * 4, b->words[i]);
    }
    b->count = 0;
    while (b->offset < b->bytes) {
        uint32_t addr = b->start + b->offset;
        uint32_t base = addr & ~127u;
        Da810L2Line *l = b->level == 3 ? da810_l2(d, base, false) : NULL;
        /* Both halves may be in L1D, even if L2 has evicted this line. */
        while (b->offset < b->bytes && ((b->start + b->offset) & ~127u) == base) {
            addr = (b->start + b->offset) & ~63u;
            b->offset += 64 - ((b->start + b->offset) & 63);
            Da810DLine *a = da810_resident(d, addr);
            if (!a) {
                continue;
            }
            if ((b->op & DA810_WB) && a->dirty) {
                if (addr >> 28 == 12 && !da810_l2(d, addr, false)) {
                    b->dst = addr;
                    b->count = 16;
                    memcpy(b->words, a->words, sizeof a->words);
                    a->dirty = false;
                } else {
                    da810_writeback_1(d, a);
                }
            }
            if (b->op & DA810_INV) {
                a->base = 0;
                a->dirty = false;
            }
            if (b->count) {
                break;
            }
        }
        if (l) {
            if ((b->op & DA810_WB) && l->dirty && base >> 28 == 12) {
                b->dst = base;
                b->count = 32;
                memcpy(b->words, l->words, sizeof l->words);
                l->dirty = false;
            } else if (b->op & DA810_WB) {
                da810_writeback_2(d, l);
            }
            if (b->op & DA810_INV) {
                l->base = 0;
                l->dirty = false;
            }
        }
        if (b->count) {
            da810_external(d, b->count * 4, false);
            d->cache_next = c->external;
            return;
        }
    }
    d->cache_next = 0;
    d->write(d->bus, b->reg, 0);
    b->reg = 0;
}

static void da810_cache_command(Da810 *d, uint32_t addr, uint32_t val)
{
    Da810Cache *c = d->cache;
    if (!c) {
        return;
    }
    uint64_t all = UINT64_C(1) << 32;
    unsigned op, level = 1;
    switch (addr - DA810_CACHE) {
    case 0: case 32: case 64: {
        unsigned mode = val & 7;
        unsigned n = mode ? 16u << (mode > 4 ? 4 : mode) : 0;
        if (addr == DA810_CACHE) {
            if (val & 512) {
                da810_pinvalidate(c, 0, all);
            }
            if (val & 256) {
                da810_clean(d, 1, DA810_INV, 0, all);
            }
            if (c->n2 != n * 2) {
                da810_clean(d, 2, DA810_WBI, 0, all);
                c->n2 = n * 2;
            }
            c->freeze2 = val & 8;
        } else if (addr == DA810_CACHE + 32) {
            if (c->np != n * 4) {
                da810_pinvalidate(c, 0, all);
                c->np = n * 4;
            }
        } else if (c->n1 != n) {
            da810_clean(d, 1, DA810_WBI, 0, all);
            c->n1 = n;
        }
        return;
    }
    case 0x24: c->freezep = val & 1; return;
    case 0x4024:
        if (val & 65535) {
            da810_pinvalidate(c, d->read(d->bus, addr - 4), (val & 65535) * 4);
        }
        return;
    case 0x5028:
        if (val & 1) {
            da810_pinvalidate(c, 0, all);
        }
        return;
    case 0x44: c->freeze1 = val & 1; return;
    case 0x4004: level = 3; op = DA810_WB; break;
    case 0x4014: level = 3; op = DA810_WBI; break;
    case 0x401c: level = 3; op = DA810_INV; break;
    case 0x4034: op = DA810_WBI; break;
    case 0x4044: op = DA810_WB; break;
    case 0x404c: op = DA810_INV; break;
    case 0x5000: case 0x5004: case 0x5008:
    case 0x5040: case 0x5044: case 0x5048:
        if (val & 1) {
            static const unsigned actions[3] = {DA810_WB, DA810_WBI, DA810_INV};
            da810_clean(d, addr & 64 ? 1 : 3, actions[(addr >> 2) & 3], 0, all);
        }
        return;
    default: return;
    }
    unsigned count = val & 65535;
    if (count && (level == 1 || count <= 0xffe0)) {
        uint32_t base = da810_cpu_address(d->read(d->bus, addr - 4));
        if (level == 3 && (op & DA810_INV)) {
            da810_pinvalidate(c, base, count * 4);
        }
        c->block = (Da810Block){.reg = addr, .start = base, .bytes = count * 4,
                                .level = level, .op = op};
        da810_cache_progress(d);
    }
}

static inline uint32_t da810_cache_peek(const Da810 *d, uint32_t addr)
{
    addr = da810_cpu_address(addr);
    return d->cache && da810_cached(addr) ?
        da810_cache_access(d, addr, 0, DA810_PEEK) : d->read(d->bus, addr);
}
