/* SPDX-License-Identifier: GPL-2.0-or-later */
/* DA810 boot clocks, power controllers and pin selection. SPRUH92D covers
 * the matching OMAP-L137 register subset, not the board's silicon revision.
 * Time the two GO handshakes at four SYSCLK4 clocks (Table 8-1). This is
 * an approximation of the latency. Both interfaces are polled, so finish
 * transitions on the next access, even if the core skipped an idle loop. */
#define DA810_PSC0 0x01c10000u
#define DA810_PSC1 0x01e27000u
#define DA810_PLL  0x01c11000u
#define DA810_SYS  0x01c14000u
#define DA810_GO_CYCLES 16

/* §§9.2, 9.3.2, 9.6.17. MDSTAT has a fixed one at bit 11. The
 * low two state bits encode running clock and released reset. */
static uint32_t da810_mdstat(unsigned psc, unsigned n, uint32_t ctl)
{
    uint32_t always = psc ? 0x87000000u : 0x1c80; /* Auto sleep/wake only */
    unsigned state = (always >> n) & 1 ? 3 : ctl & 3;
    unsigned local = !psc && n >= 14 ? ctl & 0x100 : 0x100;
    return 0xa00 | local | (state & 1) << 12 | (state & 2) << 9 | state;
}

static uint32_t da810_psc_modules(unsigned psc, unsigned domain)
{
    /* SPRUH92D Table 9-1 leaves PSC0 slot 8 unnamed. HU45 programs
     * MDCTL8 and polls its state at PC 800005fc. Model the latch only. */
    if (psc) {
        return domain ? 0x80000000u : 0x07333ffe;
    }
    return domain ? 0x8000 : 0x7fff;
}

static void da810_psc_step(Da810 *d, uint32_t base, unsigned go)
{
    unsigned psc = base == DA810_PSC1;
    unsigned busy = d->read(d->bus, base + 0x128), previous = busy;
    for (unsigned domain = 0; domain < 2; domain++) {
        unsigned bit = 1u << domain;
        uint64_t *done = &d->psc_done[psc][domain];
        bool finish = *done && d->cycles >= *done;
        bool start = (go & bit) && (!*done || finish);
        if (!finish && !start) {
            continue;
        }
        for (uint32_t m = da810_psc_modules(psc, domain); m; m &= m - 1) {
            unsigned n = __builtin_ctz(m);
            uint32_t ctl = d->read(d->bus, base + 0xa00 + 4 * n);
            uint32_t next = da810_mdstat(psc, n, ctl);
            uint32_t addr = base + 0x800 + 4 * n, old = d->read(d->bus, addr);
            if (old != next) {
                /* STATE 4..63 means in transition (Table 9-22). */
                d->write(d->bus, addr, finish ? next : (old & ~63u) | 4);
            }
        }
        busy = start ? busy | bit : busy & ~bit;
        *done = start ? d->cycles + DA810_GO_CYCLES : 0;
    }
    if (busy != previous) {
        d->write(d->bus, base + 0x128, busy);
    }
}

static void da810_psc_write(Da810 *d, uint32_t base, unsigned off, uint32_t value)
{
    unsigned psc = base == DA810_PSC1;
    da810_psc_step(d, base, off == 0x120 ? value : 0);
    if (off >= 0xa00 && off < 0xa80) {
        unsigned n = (off - 0xa00) / 4;
        unsigned domain = n == (psc ? 31 : 15);
        /* Freeze NEXT while GO is active (§9.3.2 requires waiting). */
        if (d->psc_done[psc][domain] || !(da810_psc_modules(psc, domain) & (1u << n))) {
            return;
        }
        uint32_t mask = !psc && n >= 14 ? 0x80000707u : 0x80000007u;
        d->write(d->bus, base + off, value & mask);
    } else if (off == 0x300 || off == 0x304) {
        /* PD0 is always on and TI does not support powering down PD1. */
        d->write(d->bus, base + off, (value & 0xff0201) | 0xf100);
    }
}

static const uint16_t da810_plldiv[] = {0x118, 0x11c, 0x120, 0x160, 0x164, 0x168, 0x16c};

static unsigned da810_divisor(unsigned reg)
{
    return reg & 0x8000 ? (reg & 31) + 1 : 1;
}

/* SPRUH92D §11.5 and table 21-25. EMB_CLK uses SYSCLK5 or the
 * fixed PLL multiplier tap. Express bus occupancy in CPU clocks.
 * Assume an open page and no refresh or arbitration delays. */
static unsigned da810_emif_cycles(const Da810 *d, unsigned bytes, bool read)
{
    uint32_t cfg = d->read(d->bus, DA810_EMIFB + 8);
    unsigned beats = bytes >> (cfg & 0x4000 ? 1 : 2);
    if (read) {
        beats += (cfg >> 9) & 7;
    }
    unsigned num = da810_divisor(d->pll_divider[4]);
    unsigned den = da810_divisor(d->pll_divider[0]);
    if (d->read(d->bus, DA810_SYS + 0x188) & 1) {
        num = 9;
        den *= 2 * da810_divisor(d->read(d->bus, DA810_PLL + 0x128));
    }
    return (beats * num + den - 1) / den;
}

/* Figure 8-1. Timers and McASP use OSCIN directly via AUXCLK.
 * SYSCLK1 uses the PLL only when released, powered and software-enabled. */
static void da810_active_ratio(const Da810 *d, unsigned *mult, unsigned *div)
{
    *mult = 1;
    *div = da810_divisor(d->pll_divider[0]);
    if ((d->read(d->bus, DA810_PLL + 0x100) & 0x2b) == 9) {
        *mult = (d->read(d->bus, DA810_PLL + 0x110) & 31) + 1;
        *div *= da810_divisor(d->read(d->bus, DA810_PLL + 0x114));
        *div *= da810_divisor(d->read(d->bus, DA810_PLL + 0x128));
    }
}

static void da810_retime(Da810 *d, unsigned old_mult, unsigned old_div);

static void da810_pll_step(Da810 *d)
{
    if (!d->pll_done || d->cycles < d->pll_done) {
        return;
    }
    unsigned mult, div;
    da810_active_ratio(d, &mult, &div);
    unsigned on = 0;
    for (unsigned i = 0; i < 7; i++) {
        d->pll_divider[i] = d->read(d->bus, DA810_PLL + da810_plldiv[i]);
        on |= (d->pll_divider[i] >> 15) << i;
    }
    d->write(d->bus, DA810_PLL + 0x150, on); /* SYSTAT */
    d->write(d->bus, DA810_PLL + 0x144, 0);  /* DCHANGE */
    d->write(d->bus, DA810_PLL + 0x13c, 4);  /* OSC stable, GO completed */
    d->pll_done = 0;
    da810_retime(d, mult, div);
}

static void da810_clock_ratio(Da810 *d, unsigned *mult, unsigned *div)
{
    da810_pll_step(d);
    da810_active_ratio(d, mult, div);
}

/* At 24 MHz a nanosecond spans 24/1000 oscillator ticks. Keep the
 * leftover fraction even for single halfword accesses by hpi.dll. */
static inline void da810_advance_ns(Da810 *d, uint64_t ns)
{
    unsigned mult, div;
    da810_clock_ratio(d, &mult, &div);
    uint64_t ticks = ns * 24 * mult + d->clock_fraction;
    d->clock_limit += (int64_t)(ticks / (1000 * div));
    d->clock_fraction = ticks % (1000 * div);
}

static void da810_pll_write(Da810 *d, uint32_t addr, uint32_t value)
{
    da810_pll_step(d);
    if (d->read(d->bus, DA810_SYS + 0x17c) & 16) {
        return; /* CFGCHIP0.PLL_MASTER_LOCK */
    }
    switch (addr - DA810_PLL) {
    case 0x100: value = (value & 0x13b) | 0xc0; break; /* PLLCTL */
    case 0x110: value &= 31; break; /* PLLM */
    case 0x114: case 0x128: value &= 0x801f; break; /* PREDIV and POSTDIV */
    case 0x138: /* PLLCMD.GOSET is write-zero-to-clear. */
        value &= 1;
        if (value && !d->pll_done) {
            d->pll_done = d->cycles + DA810_GO_CYCLES;
            d->write(d->bus, DA810_PLL + 0x13c, 5);
        }
        break;
    case 0x140: value &= 127; break; /* ALNCTL */
    case 0x148:
        value &= 3;
        d->write(d->bus, DA810_PLL + 0x14c, value);
        break;
    default:
        /* SYSCLK ratios read back immediately. The actual clock waits
         * for PLLCMD.GOSET and PLLSTAT.GOSTAT (§8.2.2.3). */
        for (unsigned i = 0; i < 7 && !d->pll_done; i++) {
            if (addr == DA810_PLL + da810_plldiv[i]) {
                uint32_t change = d->read(d->bus, DA810_PLL + 0x144) & ~(1u << i);
                value &= 0x801f;
                if ((value ^ d->pll_divider[i]) & 31) {
                    change |= 1u << i;
                }
                d->write(d->bus, DA810_PLL + 0x144, change);
                d->write(d->bus, addr, value);
                return;
            }
        }
        return;
    }
    unsigned mult, div;
    da810_active_ratio(d, &mult, &div);
    d->write(d->bus, addr, value);
    da810_retime(d, mult, div);
}

/* Public TI register commands, SPRUH92D §§11.2.1, 11.5.5. */
#define DA810_KICK0 0x83e70b13u
#define DA810_KICK1 0x95a4f1e0u

static void da810_sys_write(Da810 *d, uint32_t addr, uint32_t value)
{
    unsigned off = addr - DA810_SYS;
    if (d->control[26] & 0xc0) {
        return; /* TSR.CXM, SPRUFE8B §2.9.15 */
    }
    if (off == 0x38) {
        d->syscfg_step = value == DA810_KICK0 ? (d->syscfg_step == 2 ? 2 : 1) : 0;
    } else if (off == 0x3c) {
        d->syscfg_step = d->syscfg_step && value == DA810_KICK1 ? 2 : 0;
    } else if (d->syscfg_step != 2) {
        return;
    } else if (off >= 0x120 && off <= 0x16c) {
        /* PINMUX0..19 select outputs only. Inputs remain connected
         * (§11.5.11). Only the low nibble of PINMUX19 has a pin. */
        if (off == 0x16c) {
            value &= 15;
        }
    } else if (off == 0x170) {
        value |= 0xe400ed80; /* SUSPSRC reserved bits */
    } else if (off == 0x17c) {
        value &= 31; /* CFGCHIP0 */
    } else if (off == 0x180) {
        value &= 0xffffcfff; /* CFGCHIP1 including HPI and AMUTESEL */
    } else if (off == 0x188) {
        value = (value & 7) | 0xff00; /* CFGCHIP3 EMIF clocks */
    } else {
        return;
    }
    d->write(d->bus, addr, value);
}

static void da810_soc_reset(Da810 *d)
{
    da810_gpio_reset(d);
    da810_memory_reset(d);
    /* SPRUH92D Tables 9-1 and 9-2. The CPU starts after ROM HPI boot,
     * so PSC1 HPI is already clocked and DSP local reset released. */
    for (unsigned psc = 0; psc < 2; psc++) {
        uint32_t base = psc ? DA810_PSC1 : DA810_PSC0;
        uint32_t enabled = psc ? 0x87000010u : 0x9cc0;
        d->write(d->bus, base, 0x44823a00);
        d->write(d->bus, base + 0x128, 0);
        for (unsigned domain = 0; domain < 2; domain++) {
            d->psc_done[psc][domain] = 0;
            d->write(d->bus, base + 0x200 + 4 * domain, 0x301);
            d->write(d->bus, base + 0x300 + 4 * domain, 0x1ff101);
            for (uint32_t m = da810_psc_modules(psc, domain); m; m &= m - 1) {
                unsigned n = __builtin_ctz(m);
                uint32_t ctl = enabled & (1u << n) ? 3 : 0;
                if (!psc && n == 15) {
                    ctl |= 0x100;
                }
                d->write(d->bus, base + 0xa00 + 4 * n, ctl);
                d->write(d->bus, base + 0x800 + 4 * n, da810_mdstat(psc, n, ctl));
            }
        }
    }

    /* §§8.4 and 11.5. OSC is stable at ROM handoff. No device ID
     * was read by this release, so use the manual's reference revision. */
    static const struct { uint32_t addr, value; } reset[] = {
        {DA810_PLL, 0x44813c00}, {DA810_PLL + 0xe4, 1}, {DA810_PLL + 0x100, 0xf2},
        {DA810_PLL + 0x110, 0x13}, {DA810_PLL + 0x114, 0x8000}, {DA810_PLL + 0x128, 0x8001},
        {DA810_PLL + 0x138, 0}, {DA810_PLL + 0x13c, 4}, {DA810_PLL + 0x140, 127},
        {DA810_PLL + 0x144, 0}, {DA810_PLL + 0x148, 3}, {DA810_PLL + 0x14c, 3},
        {DA810_PLL + 0x150, 127}, {DA810_SYS, 0x4e840102}, {DA810_SYS + 0x18, 0x0b7df02f},
        {DA810_SYS + 0x24, 4}, {DA810_SYS + 0x38, 0}, {DA810_SYS + 0x3c, 0},
        {DA810_SYS + 0x170, UINT32_MAX}, {DA810_SYS + 0x17c, 0},
        {DA810_SYS + 0x180, 0x8000}, {DA810_SYS + 0x188, 0xff00},
    };
    for (unsigned i = 0; i < sizeof reset / sizeof *reset; i++) {
        d->write(d->bus, reset[i].addr, reset[i].value);
    }
    static const uint8_t ratios[] = {1, 2, 3, 4, 3, 1, 6};
    for (unsigned i = 0; i < 7; i++) {
        d->pll_divider[i] = 0x8000 + ratios[i] - 1;
        d->write(d->bus, DA810_PLL + da810_plldiv[i], d->pll_divider[i]);
    }
    d->pll_done = d->syscfg_step = 0;
    for (unsigned i = 0; i < 20; i++) {
        d->write(d->bus, DA810_SYS + 0x120 + 4 * i, 0);
    }
}

static bool da810_soc_write(Da810 *d, uint32_t addr, uint32_t value)
{
    uint32_t base = addr & ~4095u;
    if (base == DA810_PSC0 || base == DA810_PSC1) {
        da810_psc_write(d, base, addr - base, value);
    } else if (base == DA810_PLL) {
        da810_pll_write(d, addr, value);
    } else if (base == DA810_GPIO) {
        da810_gpio_write(d, addr, value);
    } else if (base == DA810_EMIFB) {
        da810_emifb_write(d, addr, value);
    } else if ((addr & ~65535u) == DA810_CACHE) {
        da810_cache_write(d, addr, value);
    } else if (base == DA810_SYS) {
        da810_sys_write(d, addr, value);
    } else {
        return false;
    }
    return true;
}

static uint32_t da810_soc_read(Da810 *d, uint32_t addr)
{
    uint32_t base = addr & ~4095u;
    if (base == DA810_PSC0 || base == DA810_PSC1) {
        da810_psc_step(d, base, 0);
    } else if (base == DA810_PLL) {
        da810_pll_step(d);
    } else if (base == DA810_GPIO) {
        return da810_gpio_read(d, addr);
    }
    return d->read(d->bus, addr);
}
