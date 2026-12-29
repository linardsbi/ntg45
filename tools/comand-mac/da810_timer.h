/* SPDX-License-Identifier: GPL-2.0-or-later */
/* DA810 Timer64P0 and C674x interrupt routing. The raw bus stores register
 * values. Only CPU accesses go through the status/command aliases below. */

#define DA810_INTC 0x01800000u
#define DA810_TIMER 0x01c20000u

static void da810_reset_mux(Da810 *d)
{
    /* SPRUFK5A §7.5. Combined outputs 0..3 cannot be their own inputs. */
    for (unsigned i = 0; i < 16; i += 4) {
        d->write(d->bus, DA810_INTC + i, 0);
        d->write(d->bus, DA810_INTC + 0x80 + i, i ? 0 : 15);
        d->write(d->bus, DA810_INTC + 0xc0 + i, UINT32_MAX);
        if (i) {
            d->write(d->bus, DA810_INTC + 0x100 + i, 0x03020100 + i * 0x01010101);
        }
    }
    d->write(d->bus, DA810_INTC + 0x180, 0);
    d->write(d->bus, DA810_INTC + 0x188, 0);
    for (unsigned i = 4; i < 0x80; i += 4) {
        d->write(d->bus, DA810_TIMER + i, 0);
    }
    d->write(d->bus, DA810_TIMER, 0x4472020c);
    d->timer_next = UINT64_MAX;
    d->timer_epoch = d->cycles;
    d->timer_phase = d->timer_pulse = 0;
    d->control[1] = 0x14000100; /* C674x little endian */
    d->control[4] = 1;          /* RESET always enabled */
}

/* Direct hardware events reach the selector even if their EVTFLAG bit is
 * already latched. The first unmasked drop raises INTERR (SPRUFK5A §7.2.3). */
static void da810_select(Da810 *d, unsigned event)
{
    for (unsigned i = 4; i < 16; i += 4) {
        uint32_t mux = d->read(d->bus, DA810_INTC + 0x100 + i);
        for (unsigned j = i; j < i + 4; ++j, mux >>= 8) {
            if ((mux & 127) != event) {
                continue;
            }
            unsigned bit = 1u << j;
            if ((d->control[2] & bit) && !(d->read(d->bus, DA810_INTC + 0x188) & bit) &&
                !d->read(d->bus, DA810_INTC + 0x180)) {
                d->write(d->bus, DA810_INTC + 0x180, (event << 24) | (j << 16) | 1);
                da810_event(d, 96);
            }
            d->control[2] |= bit;
        }
    }
}

/* A combined event is the rising edge of OR(EVTFLAG & ~EVTMASK), not
 * another edge per underlying peripheral. Firmware clears via EVTCLR. */
static void da810_flags(Da810 *d, unsigned group, uint32_t flags, uint32_t mask)
{
    uint32_t addr = DA810_INTC + group * 4;
    uint32_t old = d->read(d->bus, addr) & ~d->read(d->bus, addr + 0x80);
    d->write(d->bus, addr, flags);
    d->write(d->bus, addr + 0x80, mask);
    if (!old && (flags & ~mask)) {
        da810_select(d, group);
    }
}

static void da810_event(Da810 *d, unsigned event)
{
    unsigned group = event / 32;
    uint32_t addr = DA810_INTC + group * 4;
    da810_flags(d, group, d->read(d->bus, addr) | (1u << (event & 31)),
                d->read(d->bus, addr + 0x80));
    da810_select(d, event);
}

static void da810_intc_write(Da810 *d, unsigned addr, uint32_t value)
{
    unsigned group = (addr >> 2) & 3;
    uint32_t base = DA810_INTC + group * 4;
    uint32_t flags = d->read(d->bus, base), mask = d->read(d->bus, base + 0x80);
    switch (addr & 0x1f0) {
    case 0x020: /* EVTSET */
        da810_flags(d, group, flags | (value & (group ? UINT32_MAX : ~15u)), mask);
        break;
    case 0x040: /* EVTCLR */
        da810_flags(d, group, flags & ~value, mask);
        break;
    case 0x080: /* EVTMASK */
        da810_flags(d, group, flags, value | (group ? 0 : 15));
        break;
    case 0x0c0: /* EXPMASK */
        d->write(d->bus, addr, value | (group ? 0 : 15));
        break;
    case 0x100:
        if (group) {
            d->write(d->bus, addr, value & 0x7f7f7f7f);
        }
        break;
    case 0x180:
        if (group == 1 && (value & 1)) {
            d->write(d->bus, DA810_INTC + 0x180, 0);
        } else if (group == 2) {
            d->write(d->bus, addr, value & 0xfff0);
        }
        break;
    }
}

/* CMP0..7 generate separate events on nonzero TIM12 matches. */
static uint32_t da810_next_match(Da810 *d, uint32_t count, uint32_t period)
{
    uint32_t next = period - count;
    for (unsigned i = 0; i < 8; ++i) {
        uint32_t cmp = d->read(d->bus, DA810_TIMER + 0x60 + 4 * i);
        uint32_t distance = cmp - count;
        if (cmp && distance && distance < next) {
            next = distance;
        }
    }
    return next;
}

/* Advance one half of Timer64P0 in 32-bit unchained mode (SPRUH92D
 * §30.1.5.4.2.2). The period match precedes the reset by one input tick.
 * TIM34 counts the carry of the four-bit prescaler. Return ticks to the
 * next match. The read-only TSTAT output is sampled only on TCR reads. */
static uint64_t da810_counter(Da810 *d, unsigned high, uint64_t ticks,
                              uint32_t *tgcr, uint32_t *tcr)
{
    uint32_t ctl = *tcr >> (high * 16);
    unsigned mode = (ctl >> 6) & 3;
    if (!(*tgcr & (1u << high)) || !mode || (!high && (ctl & 0x300))) {
        return UINT64_MAX;
    }
    unsigned prescale = high ? 1 + ((*tgcr >> 8) & 15) : 1;
    unsigned sub = high ? (*tgcr >> 12) & 15 : 0;
    uint32_t addr = DA810_TIMER + 0x10 + high * 4;
    uint32_t count = d->read(d->bus, addr), period = d->read(d->bus, addr + 8);
    bool plus = *tgcr & 16;
    uint64_t elapsed = (ticks + sub) / prescale;
    sub = (ticks + sub) % prescale;
    if (count == period && (!period || mode == 1)) {
        return UINT64_MAX;
    }
    uint64_t next;
    for (;;) {
        if (count == period) {
            if (!period || mode == 1) {
                sub = 0;
                next = UINT64_MAX;
                break;
            }
            uint32_t reload = mode == 3 ? d->read(d->bus, addr + 0x24) : period;
            if (!elapsed) {
                next = 1ull + (plus && !high ? da810_next_match(d, 0, reload) : reload);
                break;
            }
            --elapsed;
            count = 0;
            if (mode == 3) {
                period = reload;
                d->write(d->bus, addr + 8, period);
            }
            if (!high && (ctl & 8)) {
                *tcr ^= 1;
            }
            continue;
        }
        next = plus && !high ? da810_next_match(d, count, period) : period - count;
        if (elapsed < next) {
            count += elapsed;
            next -= elapsed;
            break;
        }
        count += next;
        elapsed -= next;
        if (plus && !high) {
            for (unsigned i = 0; i < 8; ++i) {
                if (count && count == d->read(d->bus, DA810_TIMER + 0x60 + 4 * i)) {
                    da810_event(d, 78 + i);
                }
            }
        }
        if (count == period) {
            d->write(d->bus, addr + 0x2c, count); /* CAP12 / CAP34 */
            uint32_t enable = 1u << (high * 16);
            uint32_t status = d->read(d->bus, DA810_TIMER + 0x44);
            if (plus) {
                d->write(d->bus, DA810_TIMER + 0x44, status | (enable << 1));
            }
            if (!plus || (status & enable)) {
                da810_event(d, high ? 64 : 4);
            }
            if (!high && !(ctl & 8)) {
                unsigned pulse = 1 + ((ctl >> 4) & 3);
                d->timer_pulse = pulse > elapsed ? pulse - elapsed : 0;
            }
        }
    }
    if (high) {
        *tgcr = (*tgcr & 0xfff) | (sub << 12);
    }
    d->write(d->bus, addr, count);
    return next == UINT64_MAX ? next : next * prescale - sub;
}

/* Model the actual PLL ratio in either direction without rounding each
 * input tick. Most execute packets only compare cycles to timer_next. */
static void da810_timer_sync(Da810 *d, unsigned mult, unsigned div)
{
    uint64_t units = (d->cycles - d->timer_epoch) * div + d->timer_phase;
    uint64_t ticks = units / mult;
    d->timer_epoch = d->cycles;
    d->timer_phase = units % mult;
    d->timer_next = UINT64_MAX;
    uint32_t tgcr = d->read(d->bus, DA810_TIMER + 0x24);
    if ((tgcr & 12) != 4) {
        return;
    }
    d->timer_pulse = d->timer_pulse > ticks ? d->timer_pulse - ticks : 0;
    uint32_t tcr = d->read(d->bus, DA810_TIMER + 0x20);
    uint64_t lo = da810_counter(d, 0, ticks, &tgcr, &tcr);
    uint64_t hi = da810_counter(d, 1, ticks, &tgcr, &tcr);
    if (!(tcr & 8)) {
        tcr = (tcr & ~1u) | (d->timer_pulse != 0);
    }
    d->write(d->bus, DA810_TIMER + 0x20, tcr);
    d->write(d->bus, DA810_TIMER + 0x24, tgcr);
    uint64_t next = lo < hi ? lo : hi;
    if (next != UINT64_MAX) {
        d->timer_next = d->cycles + (next * mult - d->timer_phase + div - 1) / div;
    }
}

static void da810_timer_advance(Da810 *d)
{
    unsigned mult, div;
    da810_clock_ratio(d, &mult, &div);
    da810_timer_sync(d, mult, div);
}

/* PLLCTL can switch the processor from the oscillator to the PLL
 * partway through a host time slice. Only unspent time changes rate.
 * A packet that crossed the deadline carries a small negative balance. */
static void da810_retime(Da810 *d, unsigned old_mult, unsigned old_div)
{
    unsigned mult, div;
    da810_active_ratio(d, &mult, &div);
    if (old_mult == mult && old_div == div) {
        return;
    }
    if (d->clock_limit || d->clock_fraction) {
        int64_t left = (int64_t)d->clock_limit - (int64_t)d->cycles;
        int64_t units = (left * 1000 * old_div + d->clock_fraction) * mult / old_mult;
        int64_t fraction = units % (1000 * div);
        if (fraction < 0) {
            fraction += 1000 * div;
        }
        d->clock_limit = (int64_t)d->cycles + (units - fraction) / (1000 * div);
        d->clock_fraction = fraction;
    }

    /* Timer0 continues on AUXCLK. Close the old interval before
     * scheduling its next event with the new ratio. */
    da810_timer_sync(d, old_mult, old_div);
    d->timer_phase = d->timer_phase * mult / old_mult;
    da810_timer_sync(d, mult, div);
    da810_serial_retime(d, old_mult, old_div, mult, div);
}

static bool da810_timer_write(Da810 *d, uint32_t addr, uint32_t value)
{
    if ((addr & ~511u) == DA810_INTC) {
        da810_intc_write(d, addr, value);
        return true;
    }
    if ((addr & ~127u) != DA810_TIMER) {
        return false;
    }
    da810_timer_advance(d);
    uint32_t old = d->read(d->bus, addr);
    /* SPRUH92D §30.1.5.5.2. The active half only accepts changes to
     * enable/reset. Period changes during operation go through RELn. */
    uint32_t ctrl = d->read(d->bus, DA810_TIMER + 0x20);
    uint32_t glob = d->read(d->bus, DA810_TIMER + 0x24);
    bool lo = (glob & 1) && (ctrl & 0xc0);
    bool hi = (glob & 2) && (ctrl & 0xc00000);
    switch (addr - DA810_TIMER) {
    case 0x10: case 0x14: case 0x18: case 0x1c:
        if ((addr & 4) ? hi : lo) {
            return true;
        }
        break;
    case 0: case 0x3c: case 0x40:
        return true; /* REVID, CAP12, CAP34 */
    case 0x20:
        value = (value & 0x04c03ffe) | (old & 1);
        if (lo) {
            value = (value & ~0x3f3fu) | (old & 0x3f3f);
        }
        if (hi) {
            value = (value & ~0x04000000u) | (old & 0x04000000);
        }
        break;
    case 0x24:
        value = lo || hi ? (old & ~3u) | (value & 3) : value & 0xff1f;
        break;
    case 0x44: /* INTCTLSTAT: enables are writable, flags clear on one. */
        value = (value & 0x00050005) | (old & ~value & 0x000a000a);
        break;
    }
    d->write(d->bus, addr, value);
    da810_timer_advance(d);
    return true;
}

static uint32_t da810_data_read(Da810 *d, uint32_t addr)
{
    addr = da810_cpu_address(addr);
    if (d->cache && da810_cached(addr)) {
        return da810_cache_access(d, addr, 0, DA810_READ);
    }
    if (d->observe && da810_cached(addr)) {
        d->observe(d->bus, addr, 0, DA810_READ);
    }
    if (addr >= 0x01d00000 && addr < 0x01d0c000) {
        return da810_mcasp_read(d, addr);
    }
    if ((addr & ~127u) == DA810_TIMER) {
        da810_timer_advance(d);
        unsigned high = (addr >> 2) & 1;
        if ((addr & ~4u) == DA810_TIMER + 0x10 &&
            (d->read(d->bus, DA810_TIMER + 0x24) & 28) == 20) {
            uint32_t ctl = d->read(d->bus, DA810_TIMER + 0x20) >> (16 * high);
            if (ctl & 0x400) {
                uint32_t count = d->read(d->bus, addr);
                d->write(d->bus, addr + 0x2c, count);
                d->write(d->bus, addr, 0);
                if ((ctl & 0xc0) == 0xc0) {
                    d->write(d->bus, addr + 8, d->read(d->bus, addr + 0x24));
                }
                da810_timer_advance(d);
                return count;
            }
        }
    } else if ((addr & ~0x4fu) == DA810_INTC + 0xa0) {
        /* MEVTFLAG / MEXPFLAG reflect their masks without a second latch. */
        return d->read(d->bus, DA810_INTC + (addr & 12)) & ~d->read(d->bus, addr - 0x20);
    }
    return da810_soc_read(d, addr);
}

/* SPRUFE8B §§2.8, 2.9.14, 5.2. CSR.GIE and TSR.GIE are physically
 * one bit, as are CSR.PGIE and ITSR.GIE. Reading TSCL snapshots TSCH. */
static uint32_t da810_control_read(Da810 *d, unsigned reg, uint32_t fetch)
{
    switch (reg) {
    case 5: {
        uint32_t pending = d->control[2] & d->control[4] & 0xfff2;
        return d->control[5] | (pending ? __builtin_ctz(pending) << 5 : 0);
    }
    case 10: {
        uint64_t stamp = d->ts_enabled && d->cycles >= d->ts_start ? d->cycles - d->ts_start : 0;
        d->control[11] = stamp >> 32;
        return stamp;
    }
    case 16:
        return fetch;
    case 26:
        return d->control[26] | (d->loop.ii ? 0x4000 : 0) |
               (d->pipeline < d->branch_until ? 0x8000 : 0);
    default:
        return d->control[reg];
    }
}

static void da810_control_write(Da810 *d, unsigned reg, uint32_t value)
{
    switch (reg) {
    case 0:
        value &= 0x03ffffff; /* AMR */
        break;
    case 1:
        value = (d->control[1] & (0xffff0100 | (value & 0x200))) | (value & 0xfc03);
        d->control[26] = (d->control[26] & ~1u) | (value & 1);
        d->control[27] = (d->control[27] & ~1u) | ((value >> 1) & 1);
        break;
    case 2: case 3: /* ISR / ICR affect IFR after one delay slot. */
        d->ifr_writes[d->pipeline & 1] |= (value & 0xfff0) << (reg == 2 ? 16 : 0);
        return;
    case 4:
        value = 1 | (value & 0xfff2) | (d->control[4] & 2);
        break;
    case 5:
        value &= ~1023u;
        break;
    case 10:
        if (!d->ts_enabled) {
            d->ts_enabled = true;
            d->ts_start = d->cycles + 1;
        }
        return;
    case 11:
        return;
    case 18: case 19: case 20: /* FADCR, FAUCR, FMCR */
        value &= 0x07ff07ff;
        break;
    case 21:
        value &= 0x3f;
        break;
    case 26:
        /* TSR.GEE can only be set, EXC can only be cleared (§2.9.15). */
        value = (value & 0x1f) | (d->control[26] & (0x2c4 | (value & 0x400)));
        d->control[1] = (d->control[1] & ~1u) | (value & 1);
        break;
    case 27:
        value &= 0xc6df;
        d->control[1] = (d->control[1] & ~2u) | ((value & 1) << 1);
        break;
    case 28:
        value &= 0x1c6df;
        break;
    case 29: /* EFR read / ECR write-one-to-clear, SPRUFE8B §2.9.4 */
        d->control[29] &= ~value;
        return;
    case 31: /* IERR is read/write, independent of EFR. */
        value &= 0x1ff;
        break;
    }
    d->control[reg] = value;
}

/* The SAT bit and per-unit flags latch one cycle after the result. */
static void da810_saturated(Da810 *d, unsigned unit, unsigned latency)
{
    d->saturation |= 1ull << (8 * latency + unit);
}

static void da810_control_commit(Da810 *d, unsigned slot)
{
    if (d->saturation & 63) {
        d->control[1] |= 0x200;
        d->control[21] |= d->saturation & 63;
    }
    d->saturation >>= 8;
    uint32_t pending = d->ifr_writes[slot & 1];
    if (pending) {
        d->control[2] = (d->control[2] & ~(pending & 65535)) | (pending >> 16);
        d->ifr_writes[slot & 1] = 0;
    }
}

static void da810_dint(Da810 *d)
{
    d->control[26] = (d->control[26] & ~3u) | ((d->control[1] & 1) << 1);
    d->control[1] &= ~1u;
}

static void da810_rint(Da810 *d)
{
    unsigned saved = (d->control[26] >> 1) & 1;
    d->control[26] = (d->control[26] & ~3u) | saved;
    d->control[1] = (d->control[1] & ~1u) | saved;
}
