/* SPDX-License-Identifier: GPL-2.0-or-later */
/* C674x execution and peripherals for the ECE 13/22.00 DA810 firmware.
 * The caller supplies DSP memory only, independent of the SH-4 address space. */
#include <stdint.h>
#include <string.h>
#include <stdbool.h>
#include "da810_loop.h"

typedef struct {
    uint64_t data;
    uint32_t addr, mask;
    uint8_t size, result;
    bool store, sign;
} Da810Transfer;

/* The issued TR outlives its PaRAM set. Keep one bus beat of read data
 * per outstanding request for the short, unbuffered McASP arrays. */
typedef struct {
    uint32_t addr, irq, words, data[2];
    uint16_t width, column;
    int16_t stride;
    uint8_t ch, ready;
    bool failed;
} Da810DmaRequest;

typedef struct {
    uint64_t deadline;
    uint32_t latch, first, posted[4], prefetched[8];
    unsigned count, head;
    bool valid;
} Da810Hpi;

typedef struct Da810Cache Da810Cache;
typedef struct {
    Da810Cache *cache;
    void (*observe)(void *, uint32_t, uint32_t, unsigned);
    void (*mailbox)(void *, uint32_t);
    uint32_t reg[64], control[32], pc, branch;
    uint64_t cycles, pipeline, due; /* Wall clocks and advancing E stages. */
    bool amr_written;
    uint64_t recent; /* Non-load results written in the preceding cycle. */
    uint64_t psc_done[2][2], pll_done, cache_next;
    int64_t clock_limit;
    unsigned clock_fraction;
    uint16_t pll_divider[7];
    uint8_t syscfg_step;
    struct {
        uint8_t reg, fp_unit;
        uint16_t fp_flags;
        uint32_t value;
    } load[10][8];
    uint8_t queued[10];
    Da810Transfer transfer[3][2];
    uint8_t issued[3];
    uint32_t targets[6];
    uint64_t pending[6];
    Da810Loop loop;
    uint64_t timer_epoch, timer_next, busy_until, branch_until, ts_start, audio_next;
    unsigned timer_phase, timer_pulse;
    uint32_t ifr_writes[2];
    uint64_t saturation; /* Pending SSR flags, one byte per cycle. */
    unsigned interrupts, returns;
    struct {
        Da810DmaRequest request[4];
        uint64_t next;
        uint8_t first, count, pending[6], waiting, normal;
    } dma;
    unsigned frames[6], slot[6], ahclk;
    uint64_t slot_next[6], slot_fraction[6];
    /* Shift registers are distinct from the software-visible XBUF.
     * Callbacks see one right-aligned slot, earliest wire bit first (MSB). */
    uint32_t shift[3][16];
    uint16_t underrun[3];
    bool preload[3], frame_sync[6];
    uint32_t (*rx)(void *, unsigned ch, unsigned pin, unsigned slot);
    void (*tx)(void *, unsigned ch, unsigned pin, unsigned slot, uint32_t word);
    bool ts_enabled;
    Da810Hpi hpi;
    void *bus;
    uint32_t (*read)(void *, uint32_t);
    void (*write)(void *, uint32_t, uint32_t);
} Da810;

#include "da810_rom.h"
static void da810_event(Da810 *d, unsigned event);
#include "da810_gpio.h"
#include "da810_memory.h"
#include "da810_soc.h"
#include "da810_pins.h"
#include "da810_dma.h"
#include "da810_timer.h"
#include "da810_hpi.h"

/* Restore the HPI download state without clearing SRAM or external RAM.
 * The host owns the memory and the connections to the rest of the board. */
static void da810_boot_reset(Da810 *d)
{
    *d = (Da810){ .bus = d->bus, .read = d->read, .write = d->write, .tx = d->tx,
                  .rx = d->rx, .ahclk = d->ahclk, .cache = d->cache, .mailbox = d->mailbox };
    da810_rom_init(d);
    da810_soc_reset(d);
    da810_dma_reset(d);
    da810_reset_mux(d);
    da810_hpi_init(d);
}

static void da810_store(Da810 *d, uint32_t addr, uint32_t value)
{
    addr = da810_cpu_address(addr);
    if (da810_l2_rom(addr)) {
        return;
    }
    if (d->cache && da810_cached(addr)) {
        da810_cache_access(d, addr, value, DA810_STORE);
        if (d->mailbox && (addr == 0x11800400 || addr == 0x11800480)) {
            d->mailbox(d->bus, value);
        }
        return;
    }
    if (d->observe && da810_cached(addr)) {
        d->observe(d->bus, addr, value, DA810_STORE);
    }
    if (da810_soc_write(d, addr, value) || da810_timer_write(d, addr, value)) {
        return;
    }
    if (addr == DA810_HPIC) {
        uint32_t old = d->read(d->bus, addr);
        if (value & DA810_HPI_RESET) {
            d->hpi = (Da810Hpi){0};
        }
        value = (old & ~(DA810_HPI_RESET | (value & DA810_DSPINT))) |
                (value & (DA810_HPI_RESET | DA810_HINT));
    } else if (addr == DA810_HPIAW || addr == DA810_HPIAR) {
        return; /* Read-only to the DSP. */
    }
    if (addr >= 0x01d00000 && addr < 0x01d0c000) {
        da810_mcasp_control(d, addr, value);
        return;
    }
    if (addr == 0x01c00000 || addr == 0x01c00004 || addr == 0x01c00640) {
        return; /* EDMA3CC REVID, CCCFG and CCSTAT */
    }
    if ((addr & ~255u) == 0x01c02200 || (addr & ~255u) == 0x01c01000 ||
        addr == 0x01c00308 || addr == 0x01c00348) {
        da810_dma_control(d, addr, value);
        return;
    }
    d->write(d->bus, addr, value);
}

static void da810_peripherals(Da810 *d)
{
    if (d->pll_done && d->cycles >= d->pll_done) {
        da810_pll_step(d);
    }
    da810_hpi_progress(d);
    if (d->cache_next && d->cycles >= d->cache_next) {
        da810_cache_progress(d);
    }
    if (d->cycles >= d->audio_next) {
        da810_audio(d);
    }
    if (d->cycles >= d->timer_next) {
        da810_timer_advance(d);
    }
}

/* Memory holds the E stages. Timers, timestamp and serial transfers
 * still run. Service edges in order even for a long external fill. */
static void da810_memory_wait(Da810 *d)
{
    while (d->cycles < d->cache->blocked) {
        uint64_t next = d->cache->blocked;
        if (d->audio_next < next) {
            next = d->audio_next;
        }
        if (d->timer_next < next) {
            next = d->timer_next;
        }
        if (d->hpi.deadline && d->hpi.deadline < next) {
            next = d->hpi.deadline;
        }
        if (d->cache_next && d->cache_next < next) {
            next = d->cache_next;
        }
        if (d->pll_done && d->pll_done < next) {
            next = d->pll_done;
        }
        if (next > d->cycles) {
            d->cycles = next;
        }
        da810_peripherals(d);
    }
}

static void da810_bus_access(Da810 *d, const Da810Transfer *t);

/* SPRUFK5A §3.5.1. Eight 32-bit banks, selected by address bits
 * 4:2. An aligned double word needs both banks of its pair. The ISA
 * reserves both ports for one nonaligned access. Two reads of the
 * same word or two disjoint stores within it can share the bank. */
static inline bool da810_bank_conflict(const Da810Transfer *a, const Da810Transfer *b)
{
    uint32_t left = da810_cpu_address(a->addr), right = da810_cpu_address(b->addr);
    uint32_t diff = left ^ right;
    unsigned banks = a->size == 8 || b->size == 8 ? 0x18 : 0x1c;
    if ((diff & banks) || !da810_cached(left) || !da810_cached(right)) {
        return false;
    }
    if (diff >= 32 || a->store != b->store) {
        return true;
    }
    return a->store && diff < (a->size > b->size ? a->size : b->size);
}

/* Older packets continue through E2..E10 during interrupt entry, so
 * dependencies are resolved before the first instruction of the vector. */
static inline void da810_commit_cycle(Da810 *d, uint64_t writes)
{
    d->cycles++;
    unsigned i = ++d->pipeline % 10;
    unsigned bus = d->pipeline % 3;
    if (d->issued[bus]) {
        Da810Transfer *t = d->transfer[bus];
        da810_bus_access(d, t);
        if (d->issued[bus] == 2) {
            if (da810_bank_conflict(t, t + 1)) {
                da810_peripherals(d);
                d->cycles++;
            }
            da810_bus_access(d, t + 1);
        }
        if (d->cache && d->cache->blocked > d->cycles) {
            da810_memory_wait(d);
        }
        d->issued[bus] = 0;
    }
    da810_control_commit(d, i);
    for (unsigned j = 0; j < d->queued[i]; j++) {
        unsigned reg = d->load[i][j].reg;
        d->reg[reg] = d->load[i][j].value;
        if (d->load[i][j].fp_unit != UINT8_MAX) {
            writes |= UINT64_C(1) << reg;
        }
        if (d->load[i][j].fp_flags) {
            d->control[d->load[i][j].fp_unit] |= (uint32_t)d->load[i][j].fp_flags << ((reg & 32) >> 1);
        }
    }
    d->recent = writes;
    d->amr_written = false;
    d->queued[i] = 0;
}

static void da810_vector_wait(Da810 *d, uint32_t clear)
{
    /* Nine empty E1 cycles on entry (SPRUFE8B figure 5-4). The
     * selected IFR bit clears on cycle eight, two cycles into the
     * bubble. A simultaneous new edge still sets the bit. */
    for (unsigned i = 0; i < 9; i++) {
        if (i == 2) {
            d->control[2] &= ~clear;
        }
        da810_commit_cycle(d, 0);
        da810_peripherals(d);
    }
}

/* SPRUFE8B §§6.2–6.4. Unlike legacy NMI, a hardware exception can
 * annul branch delay slots. Preserve earlier E2..E10 results but
 * discard pending control flow and abort the loop without draining. */
static void da810_exception(Da810 *d, uint32_t flag)
{
    uint32_t context = da810_control_read(d, 26, 0);
    bool nested = context & 0x400;
    d->control[29] |= flag;
    if (nested) { /* Save the second fault separately and use RESET. */
        d->control[6] = d->pc;
        da810_control_write(d, 27, context);
    } else {
        d->control[7] = d->pc;
        d->control[28] = context | 0x10000; /* HWE */
    }
    if (nested || flag == 0x80000000u) {
        d->control[4] &= ~2u; /* NMI or double exception disables NMIE. */
    }
    d->control[26] = (context & 0x14) | 0x400; /* GEE, DBGM, EXC */
    d->control[1] &= ~1u;
    d->loop.ii = d->loop.stalls = d->loop.interrupted = 0;
    memset(d->pending, 0, sizeof d->pending);
    d->due = 0;
    da810_vector_wait(d, 0);
    d->pc = (d->control[5] & ~1023u) + (nested ? 0 : 32);
    d->interrupts++;
}

/* §7.15. Only a genuinely required stall in a replayed instruction
 * raises LBX and MSX. GEE is the sole enable for internal exceptions. */
static inline bool da810_missed_stall(Da810 *d)
{
    if (!(d->control[26] & 4)) {
        return false;
    }
    d->control[31] |= 0x180;
    da810_exception(d, 2); /* IXF */
    return true;
}

static void da810_interrupts(Da810 *d)
{
    da810_peripherals(d);
    if ((d->control[2] & 2) && (d->control[26] & 4)) {
        /* §6.1.1.2. Consume the NMI edge once. NXF itself stays set
         * until cleared through ECR and suppresses repeated edges. */
        d->control[2] &= ~2u;
        if ((d->control[4] & 2) && !(d->control[29] & 0x80000000u)) {
            da810_exception(d, 0x80000000u);
            return;
        }
    }
    uint32_t ready = d->control[2] & d->control[4] & 0xfff2;
    if (!ready || !(d->control[4] & 2) || d->pipeline < d->branch_until) {
        return;
    }
    bool nmi = ready & 2;
    Da810Loop *l = &d->loop;
    if (!nmi) {
        if (!(d->control[1] & 1) || l->stalls) {
            return;
        }
        if (l->ii && !da810_loop_drain(l, &d->control[13])) {
            return;
        }
        if (l->interrupted) {
            d->pc = l->entry;
            d->control[26] |= 0x4000;
        }
    }
    l->interrupted = false;
    unsigned line = __builtin_ctz(ready);
    da810_vector_wait(d, 1u << line);
    if (nmi) {
        /* SPRUFE8B §5.4.7. Preserve GIE and PGIE. NMI aborts the
         * pipeline loop and records that it cannot be resumed. */
        d->control[7] = d->pc;
        d->control[28] = d->control[26] | (d->loop.ii ? 0x4000 : 0);
        d->control[26] = (d->control[26] & 0x15) | 0x200;
        d->control[4] &= ~2u;
        d->loop.ii = d->loop.stalls = 0;
    } else {
        d->control[6] = d->pc;
        d->control[27] = d->control[26] | 1;
        d->control[26] = (d->control[26] & 0x14) | 0x200;
        d->control[1] = (d->control[1] & ~3u) | 2;
    }
    d->pc = (d->control[5] & ~1023u) + line * 32;
    d->interrupts++;
}

/* Even a predicated-off branch excludes interrupts in its delay slots. */
static inline void da810_branch_delay(Da810 *d)
{
    d->branch_until = d->pipeline + 6;
    if (d->busy_until < d->branch_until) {
        d->busy_until = d->branch_until;
    }
}

static bool da810_delay(Da810 *d, unsigned reg, uint32_t value, unsigned delay)
{
    /* E10 wraps to the current slot, which was emptied on entry. */
    unsigned slot = (d->pipeline + delay) % 10;
    if (!delay || delay > 10 || d->queued[slot] == 8 || reg >= 64) {
        return false;
    }
    unsigned j = d->queued[slot]++;
    if (d->pipeline + delay > d->busy_until) {
        d->busy_until = d->pipeline + delay;
    }
    d->load[slot][j].reg = reg;
    d->load[slot][j].fp_unit = 0;
    d->load[slot][j].fp_flags = 0;
    d->load[slot][j].value = value;
    return true;
}

/* Each .D unit issues at most one transaction per packet. E1 samples
 * the store operands and updates the pointer. The bus accesses memory
 * in E3, including MMIO, then loads retire in E5 (SPRUFE8B §4.2). */
static bool da810_load_store(Da810 *d, uint32_t addr, uint32_t mask, unsigned reg,
                             unsigned size, bool store, bool sign)
{
    unsigned bus = d->pipeline % 3;
    if (d->issued[bus] >= 2 || reg + (size == 8) >= 64) {
        return false;
    }
    Da810Transfer *t = &d->transfer[bus][d->issued[bus]++];
    t->addr = addr;
    t->mask = mask;
    t->size = size;
    t->store = store;
    t->sign = sign;
    if (store) {
        t->result = 0;
        t->data = d->reg[reg];
        if (size == 8) {
            t->data |= (uint64_t)d->reg[reg + 1] << 32;
        }
        if (d->busy_until < d->pipeline + 3) {
            d->busy_until = d->pipeline + 3;
        }
        return true;
    }
    t->data = 0; /* Loads carry no store payload. */
    t->result = d->queued[(d->pipeline + 5) % 10];
    for (unsigned j = 0; j <= (size == 8); j++) {
        if (!da810_delay(d, reg + j, 0, 5)) {
            return false;
        }
        d->load[(d->pipeline + 5) % 10][t->result + j].fp_unit = UINT8_MAX;
    }
    return true;
}

/* AMR can select either circular block size for A4..A7 and B4..B7.
 * The low BK+1 address bits wrap independently of the block base. */
static uint32_t da810_mask(const Da810 *d, unsigned base)
{
    uint32_t amr = d->control[0];
    if (!amr || (base & 28) != 4) {
        return UINT32_MAX;
    }
    unsigned mode = (amr >> (2 * (base & 3) + ((base & 32) >> 2))) & 3;
    if (mode != 1 && mode != 2) {
        return UINT32_MAX;
    }
    unsigned bk = (amr >> (mode == 1 ? 16 : 21)) & 31;
    return UINT32_MAX >> (31 - bk);
}

static uint32_t da810_wrap(uint32_t base, uint32_t addr, uint32_t mask)
{
    return (base & ~mask) | (addr & mask);
}

/* Both packet formats use the same little-endian data bus. Merge a
 * partial store once per word. Adjacent bytes in nonaligned accesses
 * wrap at the AMR boundary (SPRUFE8B, example 3-6). */
static void da810_bus_access(Da810 *d, const Da810Transfer *t)
{
    uint32_t addr = t->addr, mask = t->mask;
    unsigned size = t->size;
    bool store = t->store;
    unsigned slot = (d->pipeline + 2) % 10;
    if (size >= 4 && !(addr & 3)) {
        for (unsigned j = 0; j < size; j += 4) {
            uint32_t ptr = da810_wrap(addr, addr + j, mask);
            if (store) {
                da810_store(d, ptr, t->data >> (8 * j));
            } else {
                d->load[slot][t->result + j / 4].value = da810_data_read(d, ptr);
            }
        }
        return;
    }
    uint64_t data = store ? t->data : 0;
    for (unsigned i = 0; i < size;) {
        uint32_t ptr = da810_wrap(addr, addr + i, mask);
        unsigned offset = ptr & 3, n = 4 - offset;
        if (n > size - i) {
            n = size - i;
        }
        uint32_t part = UINT32_MAX >> (8 * (4 - n));
        uint32_t word = store && n == 4 ? 0 : store && da810_cached(da810_cpu_address(ptr)) ?
                        da810_cache_peek(d, ptr & ~3u) : da810_data_read(d, ptr & ~3u);
        if (store) {
            word &= ~(part << (8 * offset));
            word |= ((uint32_t)(data >> (8 * i)) & part) << (8 * offset);
            da810_store(d, ptr & ~3u, word);
        } else {
            data |= (uint64_t)((word >> (8 * offset)) & part) << (8 * i);
        }
        i += n;
    }
    if (!store) {
        if (t->sign && size < 4) {
            data = size == 1 ? (int8_t)data : (int16_t)data;
        }
        d->load[slot][t->result].value = data;
        if (size == 8) {
            d->load[slot][t->result + 1].value = data >> 32;
        }
    }
}

static uint32_t da810_sat32(Da810 *d, int64_t n, unsigned unit)
{
    if (n >= INT32_MIN && n <= INT32_MAX) {
        return n;
    }
    da810_saturated(d, unit, 1);
    return n < 0 ? INT32_MIN : INT32_MAX;
}

static bool da810_mul16(Da810 *d, unsigned dst, int16_t m, int16_t n, bool fractional)
{
    uint32_t product = (int32_t)m * n;
    if (fractional) {
        product <<= 1;
        if (product == 0x80000000u) {
            product = INT32_MAX;
            da810_saturated(d, 4 + (dst >> 5), 2);
        }
    }
    return da810_delay(d, dst, product, 2);
}

#include "da810_float.h"

/* Record the operand while loading a loop row. Buffered instructions
 * do not participate in the hardware interlock. They can still trigger
 * a missed-stall exception when a dependency really exists (§7.15.2). */
static inline void da810_cross(uint64_t *reads, Da810Op *op, unsigned reg)
{
    *reads |= UINT64_C(1) << reg;
    if (op) {
        op->source = 1 + reg;
    }
}

static inline void da810_address(bool *used, Da810Op *op, unsigned base)
{
    if ((base & 28) == 4) {
        *used = true;
        if (op) {
            op->source = 65;
        }
    }
}

static inline const Da810Op *da810_replay(const Da810Loop *l, unsigned *replay, unsigned *tail)
{
    while (*replay) {
        const Da810Op *op = &l->row[l->phase].op[__builtin_ctz(*replay)];
        *replay &= *replay - 1;
        if (l->elapsed >= op->offset && l->elapsed - op->offset < l->drain) {
            return op;
        }
    }
    while (*tail) {
        const Da810Op *op = &l->row[l->tail_phase].op[__builtin_ctz(*tail)];
        *tail &= *tail - 1;
        if (op->offset > l->length - l->ii - l->tail) {
            return op;
        }
    }
    return NULL;
}

static const unsigned da810_predicate[] = {0, 32, 33, 34, 1, 2, 0};

static bool da810_loop_hazard(const Da810 *d, unsigned replay, unsigned tail)
{
    const Da810Op *op;
    while ((op = da810_replay(&d->loop, &replay, &tail))) {
        if (!op->source || (op->source == 65 ? !d->amr_written :
            !(d->recent & (UINT64_C(1) << (op->source - 1))))) {
            continue;
        }
        unsigned p = op->bits >> 29;
        if (!p || p == 7 || !!d->reg[da810_predicate[p]] != ((op->bits >> 28) & 1)) {
            return true;
        }
    }
    return false;
}

/* Issue exactly one row. Sample the source before updating the address,
 * then retire older transfers and delayed results on the normal schedule. */
static __attribute__((noinline)) bool da810_loop_transfer(Da810 *d, const Da810Post *op,
                                                          bool condition)
{
    uint32_t *r = d->reg;
    Da810Loop *l = &d->loop;
    uint64_t writes = 0;
    if (op) {
        unsigned base = op->base, size = op->size;
        uint32_t mask = da810_mask(d, base), addr = r[base];
        uint32_t ptr = op->aligned ? addr & -size : addr;
        if (!da810_load_store(d, ptr, mask, op->reg, size, op->store, op->sign)) {
            return false;
        }
        r[base] = da810_wrap(addr, addr + op->delta, mask);
        writes = UINT64_C(1) << base;
    }
    da810_loop_tick(l, d->control, condition, false);
    da810_commit_cycle(d, writes);
    return true;
}

/* One execute packet. Sources see the original register file, including
 * across parallel operations. Branches have five delay slots, LDW four. */
static bool da810_step(Da810 *d)
{
    da810_interrupts(d);
    uint32_t *r = d->reg, pc = d->pc, x, result[16];
    Da810Loop *l = &d->loop;
    Da810Row *row = NULL;
    unsigned replay = 0, tail = 0;
    bool protected_load = false, parallel = !l->stalls && !l->interrupted;
    bool restart = false, condition = false;
    if (__builtin_expect(l->ii, 0)) {
        row = &l->row[l->phase];
        replay = row->live;
        if (l->tail) {
            tail = l->row[l->tail_phase].live;
        }
        condition = l->predicate && r[l->predicate - 1];
        parallel &= !l->length || l->outer_fetch ||
                    (l->loaded && l->elapsed >= l->drain && l->elapsed - l->drain >= l->delay);
        /* Between load and drain every live unit is active. Empty rows
         * and lone postincrements have no cross-file dependencies.
         * Leave AMR hazards and branch delay slots to the full packet. */
        if (!parallel && l->loaded && !l->stalls && !l->tail && l->elapsed < l->drain &&
            !d->amr_written && !d->due && d->pipeline >= d->branch_until) {
            const Da810Post *op = &row->post;
            if (!replay || (op->size && !(replay & (replay - 1)))) {
                return da810_loop_transfer(d, replay ? op : NULL, condition);
            }
        }
    } else {
        restart = (d->control[26] & 0x4000) && d->pipeline >= d->branch_until;
    }
    unsigned mask = 0, start = 0, pred = 0, kernel = 0;
    bool delayed = false, invert = false, while_loop = false, maskr = false;
    unsigned dest[16], count = 0, clocks = 1, units = 0, link = 16;
    uint64_t cross_reads = 0;
    bool use_amr = false, write_amr = false;
    bool preflight = (replay || tail) && (d->recent || d->amr_written);
    while (parallel || replay || tail) {
        Da810Op *record = NULL;
        uint32_t fetch = pc & ~31u, header;
        bool compact, packed;
        bool program = parallel;
        if (program) {
            if (pc & 1) {
                return false;
            }
            x = da810_instruction(d, pc, &header);
            packed = (header >> 28) == 14;
            compact = packed && (header & (1u << (21 + ((pc & 31) >> 2))));
            if (compact) {
                x = (x >> ((pc & 2) * 8)) & 65535;
                parallel = (header >> ((pc & 31) >> 1)) & 1;
                pc += 2;
            } else {
                if (pc & 2) {
                    return false;
                }
                parallel = x & 1;
                pc += 4;
            }
            if (packed && (pc & 31) == 28) {
                pc += 4;
            }
            if (restart) {
                /* Restart the SPLOOP packet without repeating the
                 * parallel setup (which may write ILC or do I/O). */
                bool setup = compact ? (x & 0x3c7e) == 0xc66 :
                             (x & 0x087fdffc) == 0x38000 || (x & 0x087ffffc) == 0x3e000;
                if (!setup) {
                    continue;
                }
            }
            if (row) {
                /* SPMASK inhibits buffered units this cycle. The parallel
                 * unbuffered instructions for these units run exactly once. */
                if (compact ? (x & 0x2c7e) == 0x2c66 : (x & 0xfc03dffc) == 0x30000) {
                    maskr = x & (compact ? 0x1000 : 0x2000);
                    mask = compact ? (x & 1) | ((x >> 6) & 14) | ((x >> 10) & 48) :
                                     (x >> 18) & 255;
                    if (!l->restart || l->length) {
                        replay &= ~mask;
                        tail &= ~mask;
                    }
                    continue;
                }
                if (!l->length && !compact && (x & ~3u) == 0x36000) { /* SPKERNELR */
                    l->use_rilc = true;
                    kernel = 1;
                    continue;
                }
                if (!l->length && (compact ? (x & 0x3c7e) == 0x1c66 :
                                             (x & 0xf03ffffc) == 0x34000)) {
                    kernel = 1 + (compact ? da810_kernel_field(x) : (x >> 22) & 63);
                    continue;
                }
                bool bnop_label = compact ? (header & 0x8000) && (x & 14) == 10 && (x & 0x3e) != 0x1a :
                                            (x & 0x1ffc) == 0x120;
                if (!l->length && bnop_label) {
                    /* BNOP label is never buffered. On restart, retain
                     * only its NOP cycles and allow the buffered units. */
                    if (l->restart) {
                        unsigned n = compact ? (x >> 13) >= 6 ? 6 : 1 + (x >> 13) :
                                              1 + ((x >> 13) & 7);
                        clocks = clocks > n ? clocks : n;
                        continue;
                    }
                } else if (!l->length && !(compact ? (x & 0x1fff) == 0xc6e : !(x & ~0x1e003u))) {
                    unsigned unit = da810_unit(x, compact);
                    if (l->restart && (mask & (1u << unit))) {
                        continue;
                    }
                    if (!(mask & (1u << unit))) {
                        if (!l->drain) {
                            continue;
                        }
                        if (row->live & (1u << unit)) {
                            return false;
                        }
                        record = &row->op[unit];
                        *record = (Da810Op){x, compact ? header : 0, l->elapsed, 0};
                        row->live |= 1u << unit;
                    }
                }
            }
        }
        /* SPMASK, if present, must be first. Check all remaining
         * buffered units before any unit issues a delayed result. */
        if (preflight) {
            preflight = false;
            if (da810_loop_hazard(d, replay, tail)) {
                return da810_missed_stall(d);
            }
        }
        if (!program) {
            const Da810Op *op = da810_replay(l, &replay, &tail);
            if (!op) {
                break;
            }
            x = op->bits;
            header = op->header;
            packed = compact = header != 0;
        }
        if (++units > 8) {
            return false;
        }
#include "da810_compact.h"
        if (!(x & ~0x1e001u)) {
            unsigned delay = 1 + ((x >> 13) & 15);
            if (clocks < delay) {
                clocks = delay;
            }
            continue;
        }
        /* A registers occupy 0..31, B registers 32..63. The X bit
         * selects the opposite file for a cross-path source. */
        unsigned p = x >> 29, bank = (x & 2) << 4;
        unsigned dst = bank + ((x >> 23) & 31);
        unsigned a = (x >> 13) & 31, b = (x >> 18) & 31;
        unsigned op = x & 0x7c;
        if ((x >> 28) == 1) { /* Unconditional special encodings. */
            if (op == 0x10) { /* CALLP */
                dest[count] = bank + 3;
                link = count++;
                d->branch = fetch + ((int32_t)(x << 4) >> 11) * 4;
                d->due = d->pipeline + 6;
                clocks = 6;
                continue;
            }
            if ((x & 0x1c) == 0x1c && (x & 0x60)) {
                /* ADDAB/H/W with a long displacement from DP or SP. */
                unsigned scale = ((x >> 5) & 3) - 1;
                if (!bank) {
                    da810_cross(&cross_reads, record, 46 + ((x >> 7) & 1));
                }
                dest[count] = dst;
                result[count++] = r[46 + ((x >> 7) & 1)] + (((x >> 8) & 32767) << scale);
                continue;
            }
            if ((x & ~1u) == 0x10006000) { /* RINT */
                da810_rint(d);
                continue;
            }
            if ((x & ~1u) == 0x10004000) { /* DINT */
                da810_dint(d);
                continue;
            }
            return false;
        }
        if (p == 7) {
            return false;
        }
        bool annulled = p && !!r[da810_predicate[p]] == ((x >> 28) & 1);
        if ((x & 4) != 0) {
            unsigned base = ((x & 128) >> 2) + b, mode = (x >> 9) & 15;
            /* Bits 6..4 select the access. Only short displacements use
             * bit 8 as an opcode extension. A zero size is reserved. */
            unsigned type = (x >> 4) & 7;
            if (x & 8) { /* Long displacement from DP or SP. */
                base = 46 + ((x >> 7) & 1);
                mode = 1;
                a = (x >> 8) & 32767;
            } else {
                type |= (x >> 5) & 8;
            }
            static const struct {
                uint8_t bytes;
                bool store, unaligned, sign;
            } access[16] = {
                {2}, {1}, {1, .sign = true}, {1, .store = true},
                {2, .sign = true}, {2, .store = true}, {4}, {4, .store = true},
                [10] = {8, .unaligned = true}, {4, .unaligned = true},
                {8, .store = true}, {4, .store = true, .unaligned = true},
                {8}, {8, .store = true, .unaligned = true}
            };
            unsigned size = access[type].bytes;
            if (!size) {
                return false;
            }
            bool store = access[type].store, aligned = !access[type].unaligned;
            protected_load |= !store && program && packed && (header & (1u << 20));
            /* PROT adds the NOPs at fetch, even when the predicate
             * suppresses the transfer and pointer update (§3.10). */
            if (program || !annulled) {
                da810_address(&use_amr, record, base);
            }
            if (annulled) {
                continue;
            }
            unsigned stride = size == 8 && !aligned && !(x & 0x800000) ? 1 : size;
            uint32_t addr = r[base], delta = stride * (mode & 4 ? r[(base & 32) + a] : a);
            if (size == 8) {
                dst &= ~1u;
            }
            if (record && !p && mode == 11) { /* *base++[ucst5] */
                row->post = (Da810Post){base, dst, size, delta, store, access[type].sign, aligned};
            }
            mode &= ~4u; /* Register and constant offsets share all six update modes. */
            if (mode == 2 || mode == 3) {
                return false;
            }
            uint32_t mask = da810_mask(d, base);
            uint32_t next = da810_wrap(addr, (mode & 1) ? addr + delta : addr - delta, mask);
            if (mode & 8) {
                dest[count] = base;
                result[count++] = next;
            }
            if (!(mode & 2)) {
                addr = next; /* Only post-update uses the original address. */
            }
            if (aligned) {
                addr &= ~(size - 1);
            }
            if (!da810_load_store(d, addr, mask, dst, size, store, access[type].sign)) {
                return false;
            }
            continue;
        }
        /* These register forms need no control, address or loop decoding.
         * Bit 12 always selects src2's file here. The other forms below
         * can use it for an immediate or to cross src1 instead. */
        enum { D_OTHER, D_ADD, D_SUB, D_ADDI, D_MVK, D_ORI, D_GT, D_SUBC, D_FLOAT };
        static const uint8_t ordinary[1024] = {
            [0x1e0 >> 2] = D_ADD, [0xab0 >> 2] = D_ADD, [0x078 >> 2] = D_ADD,
            [0xb30 >> 2] = D_SUB, [0x0f8 >> 2] = D_SUB,
            [0x058 >> 2] = D_ADDI, [0x1a0 >> 2] = D_ADDI, [0xaf0 >> 2] = D_ADDI,
            [0x040 >> 2] = D_MVK,
            [0x6a0 >> 2] = D_ORI, [0x8f0 >> 2] = D_ORI, [0xfd8 >> 2] = D_ORI,
            [0x8f8 >> 2] = D_GT,
            [0x978 >> 2] = D_SUBC,
            [0xe00 >> 2] = D_FLOAT, [0x218 >> 2] = D_FLOAT, [0x238 >> 2] = D_FLOAT,
            [0xe18 >> 2] = D_FLOAT, [0xe38 >> 2] = D_FLOAT, [0x700 >> 2] = D_FLOAT,
        };
        unsigned kind = ordinary[(x >> 2) & 1023];
        if (kind) {
            unsigned src = (bank ^ ((x >> 7) & 32)) + b;
            if ((x & 0x1000) && (program || !annulled)) {
                da810_cross(&cross_reads, record, src);
            }
            if (annulled) {
                continue;
            }
            uint32_t v, left = r[bank + a], right = r[src], imm = (int32_t)(a ^ 16) - 16;
            switch (kind) {
            case D_ADD: v = left + right; break;
            case D_SUB: v = left - right; break;
            case D_ADDI: v = right + imm; break;
            case D_MVK: v = imm; break;
            case D_ORI: v = right | imm; break;
            case D_GT: v = (int32_t)left > (int32_t)right; break;
            case D_SUBC: v = left < right ? left << 1 : ((left - right) << 1) | 1; break;
            default: /* D_FLOAT */
                if (!da810_float(d, x, dst)) {
                    return false;
                }
                continue;
            }
            dest[count] = dst;
            result[count++] = v;
            continue;
        }
        if ((x & 0x087fdffc) == 0x38000 || (p && (x & 0x087ffffc) == 0x3e000)) {
            if (!d->due && !d->pending[(d->pipeline + 1) % 6]) {
                start = 1 + ((x >> 23) & 15);
                while_loop = (x & 0x4000) != 0;
                delayed = x & 0x2000;
                pred = p ? da810_predicate[p] + 1 : 0;
                invert = x & (1u << 28);
            }
            continue;
        }
        if ((x & 0xfc03dffc) == 0x30000) {
            continue; /* SPMASK outside of a loop is a NOP. */
        }
        if ((x & 0x1ffc) == 0x120 || (x & 0xf830ffc) == 0x800360) {
            clocks = 1 + (a & 7);
        }
        bool returning = (x & 0x0ffbfffe) == 0x1800e2;
        uint32_t left = r[bank + a], right = r[(bank ^ ((x >> 7) & 32)) + b];
        uint32_t imm = (int32_t)(a ^ 16) - 16;
        uint32_t k = (int16_t)(x >> 7), value;
        /* Bit 12 selects the opposite register file on register forms.
         * Long displacements, immediate shifts and direct branches use
         * that bit as part of their constant. */
        if ((x & 0x1000) && (x & 0x1ffc) != 0x1020 &&
            op != 0x10 && op != 0x28 && op != 0x68 &&
            op != 0x50 && (x & 0x3c) != 8 && (x & 0x187c) != 0x1840) {
            unsigned reg = b;
            switch (x & 0xffc) {
            case 0x2f8: case 0x3f8: case 0x438: case 0x538: case 0x7f8:
            case 0xa38: case 0xab8: case 0x8b8: case 0xbb8: case 0x9b8:
            case 0x2b8: case 0x3b8:
                reg = a;
                break;
            }
            if (program || !annulled) {
                da810_cross(&cross_reads, record, (bank ^ 32) + reg);
            }
        }
        if ((x & 0x187c) == 0x1840 && (program || !annulled)) {
            da810_address(&use_amr, record, bank + b);
        }
        if (annulled) {
            if (returning || op == 0x10 || (x & 0xeffc) == 0x360 ||
                (x & 0x1ffc) == 0x1020 || (x & 0x1ffc) == 0x120 ||
                (x & 0xf830ffc) == 0x800360) {
                da810_branch_delay(d);
            }
            continue;
        }
        if ((x & 0x1ffc) == 0x1020) { /* BDEC */
            da810_branch_delay(d);
            if ((int32_t)r[dst] >= 0) {
                d->branch = fetch + ((int32_t)(x << 9) >> 22) * 4;
                d->due = d->pipeline + 6;
                dest[count] = dst;
                result[count++] = r[dst] - 1;
            }
            continue;
        }
        if (returning) { /* B IRP / B NRP */
            bool nrp = x & 0x40000;
            d->branch = d->control[nrp ? 7 : 6];
            d->due = d->pipeline + 6;
            /* HWE and IB describe the fault, not the resumed task. */
            d->control[26] = (d->control[nrp ? 28 : 27] & 0x46df) | (d->control[26] & 4);
            d->control[1] = (d->control[1] & ~1u) | (d->control[26] & 1);
            if (nrp) {
                d->control[4] |= 2;
            }
            d->returns++;
            continue;
        }
        if ((x & 0x1ffc) == 0x3e0) { /* MVC from control register */
            dest[count] = dst;
            result[count++] = da810_control_read(d, b, fetch);
            continue;
        }
        if ((x & 0xffc) == 0x3a0) {
            write_amr = !(dst & 31);
            da810_control_write(d, dst & 31, right);
            continue;
        }
        if ((x & 0x1ffc) == 0x120 || (x & 0xf830ffc) == 0x800360) {
            d->branch = (x & 0x1ffc) == 0x120 ? fetch + ((int32_t)(x << 4) >> 20) * (packed ? 2 : 4) : right;
            d->due = d->pipeline + 6;
            continue;
        }
        if ((x & 0x1ffc) == 0x160) {
            clocks = 1 + (a & 7);
            dest[count] = dst;
            result[count++] = fetch + ((int32_t)(x << 9) >> 25) * 4;
            continue;
        }
        if (op == 0x10 || (x & 0xeffc) == 0x360) {
            if (d->due) {
                return false;
            }
            d->branch = op == 0x10 ? fetch +
                ((int32_t)(x << 4) >> 11) * 4 : right;
            d->due = d->pipeline + 6;
            continue;
        }
        /* MVK, MVKH and ADDK carry a signed 16-bit constant. */
        if ((x & 0x187c) == 0x1840) { /* Scaled address arithmetic */
            unsigned scale = (x >> 9) & 3;
            uint32_t delta = (x & (scale == 3 ? 128 : 256) ? a : left) << scale;
            uint32_t base = r[bank + b];
            value = da810_wrap(base, base + ((scale != 3 && (x & 128)) ? -delta : delta),
                               da810_mask(d, bank + b));
        } else if (op == 0x28) {
            value = k;
        } else if (op == 0x68) {
            value = (r[dst] & 65535) | (k << 16);
        } else if (op == 0x50) {
            value = r[dst] + k;
        } else if ((x & 0x3c) == 8) {
            unsigned end = (x >> 8) & 31;
            uint32_t mask = (~0u << a) & (~0u >> (31 - end));
            uint32_t src = r[bank + b];
            switch (x & 0xfc) {
            case 0x08: value = (src << a) >> end; break;
            case 0x48: value = (int32_t)(src << a) >> end; break;
            case 0x88: value = src | mask; break;
            case 0xc8: value = src & ~mask; break;
            default: return false;
            }
        } else if ((x & 0x3fc) == 0x100) { /* SMPY, SMPYH, SMPYHL, SMPYLH */
            if (!da810_mul16(d, dst, (x & 0x800) ? left : left >> 16,
                            (x & 0x400) ? right : right >> 16, true)) {
                return false;
            }
            continue;
        } else if ((x & 0xfc) == 0x80 || (x & 0xffc) == 0xc00 || (x & 0xffc) == 0xf00) {
            /* MPY(H/L)(H/L) and the two immediate forms. */
            unsigned m = (x & 0x800) ? (uint16_t)left : left >> 16;
            unsigned n = (x & 0x400) ? (uint16_t)right : right >> 16;
            m = !(x & 128) ? imm : (x & 512) ? m : (uint32_t)(int16_t)m;
            n = (x & 256) ? n : (uint32_t)(int16_t)n;
            if (!da810_delay(d, dst, m * n, 2)) {
                return false;
            }
            continue;
        } else {
            /* L, D and S unit forms used by the bootstrap. */
            switch (x & 0xffc) {
            case 0xc78: { /* NORM */
                uint32_t bits = (int32_t)right < 0 ? ~right : right;
                value = bits ? __builtin_clz(bits) - 1 : 31;
                break;
            }
            case 0xae0: value = (right << ((left >> 5) & 31)) >> (left & 31); break;
            case 0xbe0: value = (int32_t)(right << ((left >> 5) & 31)) >> (left & 31); break;
            case 0xcb0: { /* SPACK2 */
                int32_t hi = left, lo = right;
                hi = hi > INT16_MAX ? INT16_MAX : hi < INT16_MIN ? INT16_MIN : hi;
                lo = lo > INT16_MAX ? INT16_MAX : lo < INT16_MIN ? INT16_MIN : lo;
                value = ((uint32_t)hi << 16) | (uint16_t)lo;
                break;
            }
            case 0xde0: value = (int32_t)right >> ((left & 32) ? 31 : left & 31); break;
            case 0x358:
                if (!a) { /* ABS */
                    value = (int32_t)right < 0 ?
                            da810_sat32(d, -(int64_t)(int32_t)right, bank >> 5) : right;
                    break;
                }
                if (a != 5) {
                    return false;
                }
                value = (int32_t)(b ^ 16) - 16;
                break;
            case 0x9f0: case 0x7a0: value = imm & right; break;
            case 0x9a0: value = right >> a; break;
            case 0x258: case 0x278: case 0x820: { /* SADD */
                int64_t m = (int32_t)((x & 0xffc) == 0x258 ? imm : left);
                value = da810_sat32(d, m + (int32_t)right, (bank >> 5) + ((x & 0x800) ? 2 : 0));
                break;
            }
            case 0x3f8: /* SSUB with src1 on the cross path */
                left = r[(bank ^ ((x >> 7) & 32)) + a];
                right = r[bank + b];
                /* fall through */
            case 0x1d8: case 0x1f8: {
                int64_t m = (int32_t)((x & 0xffc) == 0x1d8 ? imm : left);
                value = da810_sat32(d, m - (int32_t)right, bank >> 5);
                break;
            }
            case 0x8a0: case 0x8e0: { /* SSHL */
                unsigned n = (x & 64) ? left & 63 : a;
                value = da810_sat32(d, (int32_t)right * (1ll << (n > 32 ? 32 : n)), 2 + (bank >> 5));
                break;
            }
            case 0x840: value = left + right; break;
            case 0x2f8: value = r[(bank ^ ((x >> 7) & 32)) + a] - r[bank + b]; break;
            case 0x940: value = r[bank + b] + a; break;
            case 0x9c0: value = r[bank + b] - a; break;
            case 0x9f8: value = left > right; break;
            case 0x5a0: case 0x0d8: value = imm - right; break;
            case 0x018: case 0xff0: value = (left << 16) | (right & 65535); break;
            case 0xd18: /* PACKL4 */
                value = ((left & 0xff0000) << 8) | ((left & 255) << 16) |
                        ((right & 0xff0000) >> 8) | (right & 255);
                break;
            case 0x570: case 0x630: case 0x670: case 0xa00: case 0xb00: {
                /* MPYLI, MPY32U, MPY32US, MPY32 and MPY32SU. Extend each
                 * operand independently before forming the 64-bit product. */
                unsigned code = x & 0xffc;
                uint64_t m = code == 0x570 ? (uint64_t)(int16_t)left :
                             code == 0x630 || code == 0x670 ? left : (uint64_t)(int32_t)left;
                uint64_t n = code == 0x630 || code == 0xb00 ? right : (uint64_t)(int32_t)right;
                uint64_t product = m * n;
                if ((dst & 1) || !da810_delay(d, dst, product, 4) ||
                    !da810_delay(d, dst + 1, product >> 32, 4)) {
                    return false;
                }
                continue;
            }
            case 0xd58: case 0xd78: /* LMBD */
                value = ((x & 32 ? left : a) & 1) ? right : ~right;
                value = value ? __builtin_clz(value) : 32;
                break;
            case 0x438: case 0x538: case 0x478: case 0x4f8: case 0x578: case 0x5f8: case 0x7f8: { /* ADDU/SUBU into a 40-bit pair */
                if (dst & 1) {
                    return false;
                }
                uint64_t wide = (uint64_t)left + right;
                if ((x & 0xefc) == 0x438) {
                    unsigned hi = (bank + b) | 1;
                    wide = ((uint64_t)r[hi] << 32) | r[hi - 1];
                    left = r[(bank ^ ((x >> 7) & 32)) + a];
                    wide += (x & 0x100) ? (uint64_t)left : (uint64_t)(int32_t)left;
                } else if ((x & 0xffc) == 0x4f8) {
                    wide = (int64_t)(int32_t)left - (int32_t)right;
                } else if ((x & 0xffc) == 0x478) {
                    wide = (int64_t)(int32_t)left + (int32_t)right;
                } else if ((x & 0xffc) == 0x7f8) {
                    wide = (uint64_t)r[(bank ^ ((x >> 7) & 32)) + a] - r[bank + b];
                } else if ((x & 0xffc) == 0x5f8) {
                    wide = (uint64_t)left - right;
                }
                dest[count] = dst + 1;
                result[count++] = (wide >> 32) & 255;
                value = wide;
                break;
            }
            case 0x398: value = (left & 0xffff0000) | (right & 65535); break;
            case 0x200: case 0x800: /* MPYI, MPY32 */
                if (!da810_delay(d, dst, left * right, (x & 0x800) ? 4 : 9)) {
                    return false;
                }
                continue;
            case 0xa38: case 0xab8: case 0x8b8:
            case 0xbb8: case 0x9b8:
                imm = r[(bank ^ ((x >> 7) & 32)) + a];
                /* fall through */
            case 0xa18: case 0x898: case 0xa98: case 0x498:
            case 0x418: case 0xb98: case 0x998:
            case 0xc20: case 0xc60: case 0xd20: case 0xd60:
            case 0x920: case 0x960: case 0x718: case 0x818: { /* 40-bit signed pairs */
                unsigned code = x & 0xffc;
                uint64_t bits = ((uint64_t)(r[bank + (b | 1)] & 255) << 32) | r[bank + (b & ~1u)];
                int64_t n = (int64_t)(bits << 24) >> 24;
                if (code == 0x818) { /* SAT */
                    if (a || (b & 1)) {
                        return false;
                    }
                    value = da810_sat32(d, n, bank >> 5);
                    break;
                }
                if (code >= 0x898 && code < 0xc00 && (code & 0x18)) {
                    if (!(code & 32) && (code & 256)) {
                        imm = a; /* Unsigned comparison uses ucst4. */
                    }
                    switch (code & ~32u) {
                    case 0xa18: value = (int32_t)imm == n; break;
                    case 0x898: value = (int32_t)imm > n; break;
                    case 0xa98: value = (int32_t)imm < n; break;
                    case 0x998: value = imm > bits; break;
                    case 0xb98: value = imm < bits; break;
                    default: return false;
                    }
                    break;
                }
                if (dst & 1) {
                    return false;
                }
                uint64_t wide;
                if (code == 0x718) { /* ABS */
                    if (a || (b & 1)) {
                        return false;
                    }
                    wide = n < 0 ? -n : n;
                    if (wide == (1ull << 39)) {
                        --wide;
                        da810_saturated(d, bank >> 5, 1);
                    }
                } else {
                    unsigned shift = (code & 64) ? left & 63 : a;
                    wide = code == 0x418 ? (uint64_t)((int32_t)imm + n) :
                           code == 0x498 ? (uint64_t)((int32_t)imm - n) :
                           (code & 0xf00) == 0xc00 ? bits << shift :
                           (code & 0xf00) == 0xd00 ? (uint64_t)(n >> shift) : bits >> shift;
                }
                dest[count] = dst + 1;
                result[count++] = (wide >> 32) & 255;
                value = wide;
                break;
            }
            case 0x4a0: case 0x4e0: { /* SHL xuint to ulong */
                if (dst & 1) {
                    return false;
                }
                unsigned shift = (x & 64) ? left & 63 : a;
                uint64_t wide = (uint64_t)right << shift;
                dest[count] = dst + 1;
                result[count++] = (wide >> 32) & 255;
                value = wide;
                break;
            }
            case 0x620: case 0x660: { /* SHR2, SHRU2 */
                unsigned n = a > 15 ? 15 : a;
                if (x & 64) {
                    value = a > 15 ? 0 : (right >> a) & (0x00010001u * (65535u >> a));
                } else {
                    value = ((uint32_t)((int32_t)right >> n) & 0xffff0000) |
                            (uint16_t)((int16_t)right >> n);
                }
                break;
            }
            case 0x9d8: value = a > right; break;
            case 0x0f0: /* MVD */
                if (a != 26 || !da810_delay(d, dst, right, 4)) {
                    return false;
                }
                continue;
            case 0x7b0: /* ROTL */
                if (!da810_delay(d, dst, (right << a) | (right >> ((32 - a) & 31)), 2)) {
                    return false;
                }
                continue;
            case 0xbf8: value = left < right; break;
            case 0xf58: value = imm & right; break;
            case 0x7e0: case 0x9b0: case 0xf78: value = left & right; break;
            case 0x6e0: case 0x8b0: case 0xff8: value = left | right; break;
            case 0x2a0: case 0xbf0: case 0xdd8: value = imm ^ right; break;
            case 0x830: case 0xdb0: case 0xf98: value = left & ~right; break;
            case 0x2e0: case 0xbb0: case 0xdf8: value = left ^ right; break;
            case 0x8c0: case 0xd70: value = right - left; break;
            case 0xda0: value = (int32_t)right >> a; break;
            case 0x9e0: value = (left & 63) < 32 ? right >> (left & 31) : 0; break;
            case 0x5e0: value = left - right; break;
            case 0xa58: value = imm == right; break;
            case 0xa78: value = left == right; break;
            case 0x8d8: value = (int32_t)imm > (int32_t)right; break;
            case 0xad8: value = (int32_t)imm < (int32_t)right; break;
            case 0xaf8: value = (int32_t)left < (int32_t)right; break;
            case 0xbd8: value = a < right; break;
            case 0xca0: value = right << a; break;
            case 0xce0: value = (left & 63) < 32 ? right << (left & 31) : 0; break;
            default:
                if (!da810_float(d, x, dst)) {
                    return false;
                }
                continue;
            }
        }
        dest[count] = dst;
        result[count++] = value;
    }
    if (row) {
        if (!l->length && l->elapsed >= 48) {
            return false;
        }
        if (kernel) {
            l->length = l->elapsed + 1;
            l->delay = da810_fetch_delay(l->ii, kernel - 1);
        }
        da810_loop_tick(l, d->control, condition, maskr);
    }
    if (start) {
        if (!da810_loop_start(l, &d->control[13], start, delayed && !restart, while_loop, pred, invert)) {
            return false;
        }
        l->entry = d->pc;
        l->restart = restart;
        d->control[26] &= ~0x4000u;
    } else if (restart) {
        return false; /* Corrupt return context, no SPLOOP at IRP. */
    }
    if (link < count) {
        result[link] = pc; /* CALLP returns after the entire packet. */
    }
    /* SPRUFE8B §3.8.4. The entire execute packet waits one clock
     * for a newly produced cross-file operand. Hold all E phases, but
     * keep timer, timestamp and serial clocks running. */
    if ((cross_reads & d->recent) || (use_amr && d->amr_written)) {
        d->cycles++;
        da810_peripherals(d);
    }
    uint64_t writes = 0;
    for (unsigned i = 0; i < count; i++) {
        writes |= UINT64_C(1) << dest[i];
        r[dest[i]] = result[i];
    }
    if (d->due) {
        da810_branch_delay(d);
        d->targets[d->due % 6] = d->branch;
        d->pending[d->due % 6] = d->due;
        d->due = 0;
    }
    if (protected_load && clocks < 5) {
        clocks = 5;
    }
    if (l->stalls) {
        l->stalls--;
    }
    if (l->ii && clocks > 1) {
        /* A multicycle NOP suspends program fetch, not the loop buffer. */
        l->stalls = clocks - 1;
        clocks = 1;
    }
    uint64_t before = d->pipeline;
    while (clocks--) {
        da810_commit_cycle(d, writes);
        /* A multicycle NOP holds fetch. An event inside its delay
         * slots must reach RAM before the next pending bus access.
         * Arbitrate interrupts only at the next packet boundary. */
        if (clocks) {
            da810_peripherals(d);
        }
        writes = 0;
        if (d->pending[d->pipeline % 6] == d->pipeline) {
            pc = d->targets[d->pipeline % 6];
            d->pending[d->pipeline % 6] = 0;
            clocks = 0; /* A taken branch terminates a multicycle NOP. */
            if (l->ii) {
                if (l->outer_fetch) {
                    l->outer_fetch = false; /* Hold the target PC until the next epilog. */
                } else {
                    l->ii = 0;
                    l->stalls = 0;
                }
            }
        }
    }
    d->amr_written = write_amr && d->pipeline == before + 1;
    d->pc = pc;
    return true;
}

#include "da810_idle.h"
