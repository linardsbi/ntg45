/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run after playback. Check the actual firmware's clock tree and peripheral
 * state, then exercise the register sequences on an isolated scratch bus. */
static uint32_t da810_soc_test_read(void *bus, uint32_t addr)
{
    return ((uint32_t *)bus)[(addr & 0x7fff) / 4];
}

static void da810_soc_test_write(void *bus, uint32_t addr, uint32_t value)
{
    ((uint32_t *)bus)[(addr & 0x7fff) / 4] = value;
}

/* The same 1 µs host interval covers 12 bypass cycles plus 144 PLL
 * cycles in both one large step and many short accesses. Timer0 sees
 * exactly 24 AUXCLK ticks. Exercise debt from a packet overrun too. */
static bool da810_clock_checks(void)
{
    uint32_t regs[8192] = {0};
    for (unsigned step = 1; step <= 1000; step *= 1000) {
        Da810 d = {.bus = regs, .read = da810_soc_test_read, .write = da810_soc_test_write};
        da810_soc_reset(&d);
        da810_reset_mux(&d);
        da810_store(&d, DA810_PLL + 0x110, 23);
        da810_store(&d, DA810_TIMER + 0x24, 5);
        da810_store(&d, DA810_TIMER + 0x18, 24);
        da810_store(&d, DA810_TIMER + 0x20, 0x90);
        /* Independent serial clocks. The external edge falls between
         * processor clocks and the internal edge is exactly 96 ticks. */
        da810_soc_test_write(regs, da810_side(1) + 16, 0x25);
        da810_soc_test_write(regs, da810_side(1) + 20, 0);
        da810_soc_test_write(regs, da810_side(3) + 16, 0x20);
        da810_soc_test_write(regs, da810_side(3) + 20, 0x8002);
        d.audio_next = UINT64_MAX;
        da810_schedule_bits(&d, 1, 32);
        da810_schedule_bits(&d, 3, 32);
        uint64_t phase = d.slot_fraction[1];
        if (!phase || d.slot_next[1] != 272 || d.audio_next != 96) {
            return false;
        }
        for (unsigned ns = 0; ns < 1000; ns += step) {
            da810_advance_ns(&d, step);
            if (d.cycles < 12 && d.clock_limit >= 12) {
                d.cycles = 12;
                da810_store(&d, DA810_PLL + 0x100, 9);
                if (d.timer_next != 156 || da810_data_read(&d, DA810_TIMER + 0x10) != 12 ||
                    d.audio_next != 1020 || d.slot_next[1] != 3133) {
                    return false;
                }
            }
            d.cycles = d.clock_limit;
        }
        if (d.cycles != 156 || d.clock_fraction || d.timer_next != 156) {
            return false;
        }
        da810_timer_advance(&d);
        if (d.timer_next != 456 || !(da810_data_read(&d, DA810_INTC) & 16)) {
            return false;
        }
        d.cycles += 12;
        da810_store(&d, DA810_PLL + 0x100, 8);
        if (d.clock_limit != 167 || d.clock_fraction || d.timer_next != 192 ||
            d.audio_next != 239 || d.slot_next[1] != 415 || d.slot_fraction[1] != phase) {
            return false;
        }
        da810_advance_ns(&d, 1000);
        if (d.clock_limit != 191) {
            return false;
        }
    }
    return true;
}

/* A local HPI read sees dirty DSP data without writing it back. A
 * host write merges into the data line but leaves the program copy
 * intact until software explicitly invalidates it. */
static bool da810_snoop_checks(Da810 *d)
{
    uint32_t addr = 0x1181f000, local = 0x0081f000;
    uint32_t rom = 0x117cf780, first = da810_data_read(d, rom);
    da810_store(d, rom - 0x11000000, 0);
    da810_store(d, rom, 0);
    da810_master_write(d, rom, 0);
    if (!first || da810_data_read(d, 0x007cf780) != first ||
        da810_data_read(d, rom) != first || da810_master_read(d, rom) != first) {
        return false;
    }
    da810_store(d, DA810_CACHE + 0x5004, 1);
    host_word(d, 8, addr);
    host_word(d, 4, 11);
    host_word(d, 4, 12);
    host_word(d, 8, addr); /* Force out the two posted writes. */
    if (da810_fetch(d, local, true) != 11 || da810_data_read(d, local) != 11) {
        return false;
    }
    da810_store(d, local, 22);
    da810_store(d, addr + 4, 23);
    host_word(d, 8, addr);
    if (host_data(d) != 22 || d->read(d->bus, addr) != 11) {
        return false;
    }
    host_word(d, 8, addr);
    host_word(d, 12, 33);
    if (d->read(d->bus, addr) != 33 || da810_data_read(d, addr) != 33 ||
        da810_data_read(d, addr + 4) != 23 || da810_fetch(d, addr, true) != 11) {
        return false;
    }
    da810_store(d, DA810_CACHE + 0x4020, local + 4);
    da810_store(d, DA810_CACHE + 0x4024, 1);
    if (da810_fetch(d, addr, true) != 33 || da810_fetch(d, addr + 4, true) != 12) {
        return false;
    }
    da810_store(d, DA810_CACHE + 0x5004, 1);
    return da810_fetch(d, addr + 4, true) == 23;
}

/* Emulate a cold fetch, an L2 hit, a posted burst and two writebacks.
 * Follow the words through the same memory port the DMA masters see. */
static bool da810_port_checks(void)
{
    static Da810Cache c;
    uint32_t regs[8192] = {0};
    Da810 d = {.cache = &c, .bus = regs, .read = da810_soc_test_read,
               .write = da810_soc_test_write, .audio_next = UINT64_MAX};
    da810_soc_reset(&d);
    da810_reset_mux(&d);
    uint32_t addr = 0xc0005200, bar = DA810_CACHE + 0x4000;
    da810_store(&d, DA810_CACHE, 3);
    da810_store(&d, DA810_MAR + 0xc0 * 4, 1);
    d.pll_divider[4] = 0x8005;
    da810_store(&d, DA810_EMIFB + 8, 0x81c620);
    if (da810_emif_cycles(&d, 128, true) != 402 || da810_emif_cycles(&d, 128, false) != 384) {
        return false;
    }
    uint32_t h;
    da810_instruction(&d, addr, &h);
    da810_instruction(&d, addr + 32, &h);
    da810_data_read(&d, addr);
    da810_memory_wait(&d);
    if (d.cycles != 406 || d.pipeline || !da810_resident(&d, addr)) {
        return false;
    }
    da810_data_read(&d, addr + 4);
    da810_store(&d, addr, 17);
    da810_store(&d, addr + 128, 23);
    da810_memory_wait(&d);
    if (d.cycles != 406 || da810_master_read(&d, addr) || da810_master_read(&d, addr + 128)) {
        return false;
    }
    /* A read miss waits until the posted store has reached L2. */
    if (da810_data_read(&d, addr + 128) != 23) {
        return false;
    }
    da810_memory_wait(&d);
    if (d.cycles != 812 || d.pipeline) {
        return false;
    }
    da810_store(&d, bar, addr + 4);
    da810_store(&d, bar + 4, 32);
    if (d.cache_next != 1196 || !da810_data_read(&d, bar + 4) || da810_master_read(&d, addr)) {
        return false;
    }
    d.cycles = d.cache_next;
    da810_peripherals(&d);
    if (d.cache_next != 1580 || da810_master_read(&d, addr) != 17 ||
        da810_master_read(&d, addr + 128) || !da810_data_read(&d, bar + 4)) {
        return false;
    }
    da810_store(&d, bar, addr);
    if (d.cycles != 1580 || d.cache_next || da810_master_read(&d, addr + 128) != 23 ||
        da810_data_read(&d, bar + 4)) {
        return false;
    }
    /* Four independent local stores fit, a fifth must wait two
     * CPU clocks. Two adjacent halves in the same quad can merge. */
    da810_store(&d, 0x11806000, 3);
    da810_store(&d, 0x11806004, 5);
    for (unsigned i = 1; i < 4; i++) {
        da810_store(&d, 0x11806000 + 16 * i, i);
    }
    da810_memory_wait(&d);
    if (d.cycles != 1580) {
        return false;
    }
    da810_store(&d, 0x11806040, 4);
    da810_memory_wait(&d);
    if (d.cycles != 1582 || d.pipeline) {
        return false;
    }
    /* A reset in the middle of a writeback must clear the busy count
     * without publishing the unsent line into the retained SDRAM. */
    da810_store(&d, addr, 26);
    da810_store(&d, bar + 4, 1);
    if (!d.cache_next || !da810_data_read(&d, bar + 4)) {
        return false;
    }
    da810_boot_reset(&d);
    return !d.cache_next && !da810_data_read(&d, bar + 4) &&
           da810_master_read(&d, addr) == 17;
}

/* Exercise the same external MAR and L2 commands as the live DSP. A
 * cache miss on a store allocates in L2. A later load promotes the line
 * to L1D, so a host must not see the updated value before writeback. */
static bool da810_cache_checks(Da810 *d)
{
    uint32_t addr = 0xc1000000, reg = DA810_CACHE + 0x4000;
    if (!d->cache || d->cache->n1 != 256 || d->cache->n2 != 256) {
        return false;
    }
    da810_store(d, addr, 11);
    if (da810_data_read(d, addr) != 11) {
        return false;
    }
    da810_store(d, addr, 22);
    da810_store(d, reg, addr + 4);
    da810_store(d, reg + 4, 0xffe1); /* Invalid L2 count does nothing. */
    host_word(d, 8, addr);
    if (host_data(d) || da810_data_read(d, addr) != 22) {
        return false;
    }
    da810_store(d, reg + 4, 1); /* One overlapping word covers the line. */
    if (!d->cache_next || !da810_data_read(d, reg + 4) || da810_master_read(d, addr)) {
        return false;
    }
    d->cache->blocked = d->cache_next;
    da810_memory_wait(d);
    host_word(d, 8, addr);
    if (host_data(d) != 22 || da810_data_read(d, reg + 4)) {
        return false;
    }
    host_word(d, 8, addr);
    host_word(d, 12, 33);
    if (da810_data_read(d, addr) != 22) {
        return false;
    }
    da810_store(d, reg + 16, addr);
    da810_store(d, reg + 20, 1); /* Discard clean copies after host refill. */
    return da810_data_read(d, addr) == 33 && da810_snoop_checks(d);
}

static bool da810_memory_checks(Da810 *d)
{
    if (da810_data_read(d, DA810_EMIFB) != 0x4033131f ||
        da810_data_read(d, DA810_EMIFB + 8) != 0x814620 ||
        da810_data_read(d, DA810_EMIFB + 12) != 0x80000326 ||
        da810_data_read(d, DA810_EMIFB + 16) != 0x064910c8 ||
        da810_data_read(d, DA810_EMIFB + 20) != 0x70030002 ||
        da810_data_read(d, DA810_CACHE) != 3 ||
        da810_data_read(d, DA810_CACHE + 32) != 4 ||
        da810_data_read(d, DA810_CACHE + 64) != 4) {
        return false;
    }
    for (unsigned i = 0; i < 256; i++) {
        /* Firmware enables caching for 0x80, 0xc0 and 0xc1. */
        bool expected = !i || i == 0x80 || i == 0xc0 || i == 0xc1;
        if (da810_data_read(d, DA810_MAR + 4 * i) != expected) {
            return false;
        }
    }
    if (!da810_cache_checks(d)) {
        return false;
    }
    da810_store(d, DA810_EMIFB + 16, 0); /* TIMUNLOCK is clear */
    da810_store(d, DA810_EMIFB + 8, 0);
    da810_store(d, DA810_EMIFB + 8, 0x10000); /* BOOT_UNLOCK is now clear */
    da810_store(d, DA810_MAR, 0);
    da810_store(d, DA810_MAR + 4, 1);
    return da810_data_read(d, DA810_EMIFB + 8) == 0x600 &&
           da810_data_read(d, DA810_EMIFB + 16) == 0x064910c8 &&
           da810_data_read(d, DA810_MAR) == 1 && !da810_data_read(d, DA810_MAR + 4);
}

static bool da810_gpio_checks(Da810 *d)
{
    uint32_t base = DA810_GPIO + 0x38, pin = 1u << 18;
    if (da810_data_read(d, base) != ~pin || da810_data_read(d, base + 16) != pin ||
        da810_data_read(d, DA810_GPIO + 0x60) != 0xfffffcff ||
        da810_data_read(d, DA810_GPIO + 0x70) != 0x200) {
        return false;
    }
    da810_store(d, DA810_GPIO + 8, 8);
    da810_store(d, base + 28, pin);
    da810_store(d, base + 12, pin);
    if (da810_data_read(d, base + 8) || da810_data_read(d, base + 36) != pin ||
        !(da810_data_read(d, DA810_INTC + 4) & (1u << (52 - 32)))) {
        return false;
    }
    da810_store(d, base + 36, pin);
    da810_store(d, base + 32, pin);
    da810_store(d, base + 8, pin);
    da810_store(d, base + 16, 0x20); /* CPU cannot drive GP2[5]. */
    if (da810_data_read(d, base + 16) != pin || da810_data_read(d, base + 36)) {
        return false;
    }
    d->write(d->bus, base + 16, 0x400);
    return da810_data_read(d, base + 16) == (pin | 0x400);
}

static bool da810_soc_checks(Da810 *fw)
{
    unsigned mult, div;
    da810_clock_ratio(fw, &mult, &div);
    if (mult != 24 || div != 2 ||
        da810_data_read(fw, DA810_PLL + 0x13c) != 4 ||
        fw->pll_divider[2] != 0x8002 || fw->pll_divider[4] != 0x8005 || fw->pll_divider[6] != 0x8007 ||
        da810_data_read(fw, DA810_SYS + 0x16c) != 2 || /* HPI ready */
        da810_data_read(fw, DA810_SYS + 0x180) != 0x18000 || /* HPI byte addressing */
        da810_data_read(fw, DA810_SYS + 0x188) != 0xff06) {
        return false;
    }
    /* PSC0 EDMA and slot 8, PSC1 McASP0..2. */
    if (da810_data_read(fw, DA810_PSC0 + 0x800) != 0x1f03 ||
        da810_data_read(fw, DA810_PSC0 + 0x820) != 0x1f03) {
        return false;
    }
    for (unsigned n = 7; n <= 9; n++) {
        if (da810_data_read(fw, DA810_PSC1 + 0x800 + 4 * n) != 0x1f03) {
            return false;
        }
    }

    if (!da810_clock_checks() || !da810_port_checks() || !da810_pins_checks(fw) ||
        !da810_gpio_checks(fw) || !da810_memory_checks(fw)) {
        return false;
    }

    /* The PSC, PLL and system control pages occupy different offsets. */
    uint32_t regs[8192] = {0};
    Da810 d = { .bus = regs, .read = da810_soc_test_read, .write = da810_soc_test_write };
    da810_soc_reset(&d);
    da810_store(&d, DA810_SYS + 0x3c, DA810_KICK1);
    da810_store(&d, DA810_SYS + 0x38, DA810_KICK0);
    da810_store(&d, DA810_SYS + 0x120, 1);
    if (da810_data_read(&d, DA810_SYS + 0x120)) {
        return false;
    }
    da810_store(&d, DA810_SYS + 0x3c, DA810_KICK1);
    da810_store(&d, DA810_SYS + 0x120, 2);
    da810_store(&d, DA810_SYS + 0x24, 0);
    da810_store(&d, DA810_SYS + 0x17c, 16);
    da810_store(&d, DA810_PLL + 0x110, 31);
    if (da810_data_read(&d, DA810_PLL + 0x110) != 19 || da810_data_read(&d, DA810_SYS + 0x24) != 4) {
        return false;
    }
    da810_store(&d, DA810_SYS + 0x17c, 0);
    da810_store(&d, DA810_SYS + 0x38, 0);
    da810_store(&d, DA810_SYS + 0x120, 4);
    if (da810_data_read(&d, DA810_SYS + 0x120) != 2) {
        return false;
    }

    /* Stage SYSCLK1 divide-by-two. Neither RATIO nor GOSET on its own
     * changes the live ratio. GOSET write-zero cannot abort alignment. */
    da810_store(&d, DA810_PLL + 0x110, 23);
    da810_store(&d, DA810_PLL + 0x118, 0x8001);
    da810_store(&d, DA810_PLL + 0x100, 8);
    da810_clock_ratio(&d, &mult, &div);
    if (mult != 1 || div != 1 || da810_data_read(&d, DA810_PLL + 0x144) != 1) {
        return false;
    }
    da810_store(&d, DA810_PLL + 0x100, 9);
    da810_store(&d, DA810_PLL + 0x138, 1);
    da810_store(&d, DA810_PLL + 0x138, 0);
    d.cycles += DA810_GO_CYCLES - 1;
    da810_clock_ratio(&d, &mult, &div);
    if (mult != 24 || div != 2 || da810_data_read(&d, DA810_PLL + 0x13c) != 5) {
        return false;
    }
    d.cycles++;
    da810_clock_ratio(&d, &mult, &div);
    if (mult != 24 || div != 4 || da810_data_read(&d, DA810_PLL + 0x13c) != 4 ||
        da810_data_read(&d, DA810_PLL + 0x144)) {
        return false;
    }

    /* A GO applies only to its own domain and PSC. One GO can clock
     * several modules. PTSTAT and MDSTAT are read-only during a change. */
    da810_store(&d, DA810_PSC0 + 0xa00, 3);
    da810_store(&d, DA810_PSC1 + 0xa1c, 3);
    da810_store(&d, DA810_PSC1 + 0xa20, 1);
    da810_store(&d, DA810_PSC1 + 0x120, 2);
    d.cycles += DA810_GO_CYCLES;
    if (da810_data_read(&d, DA810_PSC1 + 0x81c) != 0xb00) {
        return false;
    }
    da810_store(&d, DA810_PSC1 + 0x120, 1);
    da810_store(&d, DA810_PSC1 + 0x128, 0);
    da810_store(&d, DA810_PSC1 + 0x81c, 3);
    if (da810_data_read(&d, DA810_PSC1 + 0x128) != 1 ||
        (da810_data_read(&d, DA810_PSC1 + 0x81c) & 63) < 4) {
        return false;
    }
    d.cycles += DA810_GO_CYCLES;
    if (da810_data_read(&d, DA810_PSC1 + 0x128) ||
        da810_data_read(&d, DA810_PSC1 + 0x81c) != 0x1f03 ||
        da810_data_read(&d, DA810_PSC1 + 0x820) != 0x1b01 ||
        da810_data_read(&d, DA810_PSC0 + 0x800) != 0xb00) {
        return false;
    }
    da810_store(&d, DA810_PSC0 + 0x120, 1);
    da810_soc_reset(&d);
    d.cycles += DA810_GO_CYCLES;
    return !da810_data_read(&d, DA810_PSC0 + 0x128) &&
           da810_data_read(&d, DA810_PSC0 + 0x800) == 0xb00 &&
           da810_data_read(&d, DA810_PSC1 + 0x81c) == 0xb00 &&
           da810_data_read(&d, DA810_PLL + 0x118) == 0x8000;
}
