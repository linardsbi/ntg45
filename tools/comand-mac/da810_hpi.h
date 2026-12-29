/* SPDX-License-Identifier: GPL-2.0-or-later */
/* UHPI, SPRUH92D §§23.2.6, 23.3.8–10. The link transfers one halfword
 * per host access. DMA bursts complete synchronously at each threshold,
 * so no second write burst can queue behind a busy port. No HRDY delay. */
enum {
    DA810_BOOTADDR = 0x11800000, /* L2 entry mailbox in HU45 HPI boot mode. */
    DA810_HPIC = 0x01e10030,
    DA810_HPIAW = 0x01e10034,
    DA810_HPIAR = 0x01e10038,
    DA810_HWOB = 1, DA810_DSPINT = 2, DA810_HINT = 4,
    DA810_HPI_FETCH = 16, DA810_HPI_RESET = 128, DA810_DUAL = 512, DA810_READ_SEL = 2048,
};

static void da810_hpi_init(Da810 *d)
{
    /* At the ROM's host download stage the port is enabled, out of
     * reset, and accepting byte addresses. HPIC bits 3 and 6 read one. */
    d->hpi = (Da810Hpi){0};
    d->write(d->bus, DA810_HPIC, 0x48);
    d->write(d->bus, DA810_HPIAW, 0x8000);
    d->write(d->bus, DA810_HPIAR, 0x8000);
    d->write(d->bus, DA810_SYS + 0x180, 0x18000);
}

static void da810_hpi_address(Da810 *d, unsigned select, uint32_t addr, uint32_t control)
{
    if (!(control & DA810_DUAL) || select == DA810_HPIAW) {
        d->write(d->bus, DA810_HPIAW, addr);
    }
    if (!(control & DA810_DUAL) || select == DA810_HPIAR) {
        d->write(d->bus, DA810_HPIAR, addr);
    }
}

static uint32_t da810_hpi_target(Da810 *d, unsigned select, uint32_t control, bool increment)
{
    uint32_t addr = d->read(d->bus, select);
    bool byte = d->read(d->bus, DA810_SYS + 0x180) & (1u << 16);
    if (increment) {
        da810_hpi_address(d, select, addr + (byte ? 4 : 1), control);
    }
    return byte ? addr & ~3u : addr << 2;
}

/* §23.2.6.10.2. Transfer four posted words together. On a flush,
 * complete even a partial burst at its original destination. */
static void da810_hpi_drain(Da810 *d)
{
    Da810Hpi *h = &d->hpi;
    for (unsigned i = 0; i < h->count; i++) {
        da810_master_write(d, h->first + 4 * i, h->posted[i]);
    }
    h->count = 0;
    h->deadline = 0;
}

static inline void da810_hpi_progress(Da810 *d)
{
    if (d->hpi.deadline && d->cycles >= d->hpi.deadline) {
        if (!(d->read(d->bus, DA810_HPIC) & DA810_DUAL)) {
            d->hpi.valid = false;
        }
        da810_hpi_drain(d);
    }
}

/* §23.2.6.10.1. The host sees its own HPIAR, separate from the
 * speculative read pointer. Snapshot two bursts, then replace each
 * group of four as the host consumes its last high/low pair. */
static void da810_hpi_prefetch(Da810 *d, uint32_t addr)
{
    Da810Hpi *h = &d->hpi;
    if (!h->valid) {
        for (unsigned i = 0; i < 8; i++) {
            h->prefetched[i] = da810_master_read(d, addr + 4 * i);
        }
        h->head = 0;
        h->valid = true;
    }
}

/* HPIC is a single 16-bit host register at either halfword select.
 * HINT and DSPINT use opposite set/clear directions on the DSP side. */
static bool da810_hpic(Da810 *d, uint32_t value)
{
    uint32_t old = d->read(d->bus, DA810_HPIC);
    uint32_t next = 0x48 | (old & DA810_HPI_RESET) |
                    (old & DA810_HINT & ~value) | ((old | value) & DA810_DSPINT) |
                    (value & (DA810_HWOB | DA810_DUAL | DA810_READ_SEL)) |
                    ((value & DA810_HWOB) << 8);
    d->write(d->bus, DA810_HPIC, next);
    if ((value & DA810_HPI_FETCH) && !(next & DA810_HPI_RESET)) {
        da810_hpi_prefetch(d, da810_hpi_target(d, DA810_HPIAR, next, false));
    }
    if ((next & ~old) & DA810_DSPINT) {
        da810_event(d, 34);
        return true;
    }
    return false;
}

static uint16_t da810_host_read(Da810 *d, unsigned off)
{
    da810_hpi_progress(d);
    if (!(d->read(d->bus, DA810_SYS + 0x180) & 0x8000)) {
        return 0;
    }
    uint32_t control = d->read(d->bus, DA810_HPIC);
    if (off < 4) {
        return control;
    }
    if (control & DA810_HPI_RESET) {
        return 0;
    }
    Da810Hpi *h = &d->hpi;
    if (!(off & 2)) {
        if (off == 8) {
            unsigned select = (control & DA810_DUAL) && !(control & DA810_READ_SEL) ?
                              DA810_HPIAW : DA810_HPIAR;
            h->latch = d->read(d->bus, select);
        } else {
            uint32_t addr = da810_hpi_target(d, DA810_HPIAR, control, false);
            if (!(control & DA810_DUAL) && h->count) {
                da810_hpi_drain(d);
                h->valid = false;
            }
            if (off == 4) {
                da810_hpi_prefetch(d, addr);
                h->latch = h->prefetched[h->head];
            } else {
                h->valid = false;
                h->latch = da810_master_read(d, addr);
            }
        }
    } else if (off == 6) {
        uint32_t addr = da810_hpi_target(d, DA810_HPIAR, control, true);
        h->head = (h->head + 1) & 7;
        /* addr is the just-consumed word. Four unread words precede
         * the refill, which replaces the four retired slots. */
        if (!(h->head & 3)) {
            for (unsigned i = 0; i < 4; i++) {
                h->prefetched[(h->head ^ 4) + i] = da810_master_read(d, addr + 20 + 4 * i);
            }
        }
    }
    bool low = !!(control & DA810_HWOB) != !!(off & 2);
    return low ? h->latch : h->latch >> 16;
}

/* A rising DSPINT is the ROM handoff during boot, then an ordinary IRQ. */
static bool da810_host_write(Da810 *d, unsigned off, uint16_t half)
{
    da810_hpi_progress(d);
    if (!(d->read(d->bus, DA810_SYS + 0x180) & 0x8000)) {
        return false;
    }
    if (off < 4) {
        return da810_hpic(d, half);
    }
    uint32_t control = d->read(d->bus, DA810_HPIC);
    if (control & DA810_HPI_RESET) {
        return false;
    }
    if (!(off & 2)) {
        /* §23.2.6.10.3. A shared-address turnaround flushes both
         * directions. In dual mode HPIA selects just one FIFO. */
        bool shared = !(control & DA810_DUAL);
        if (shared || (off == 8 && (control & DA810_READ_SEL))) {
            d->hpi.valid = false;
        }
        if (off == 12 || (off == 8 && (shared || !(control & DA810_READ_SEL)))) {
            da810_hpi_drain(d);
        }
        d->hpi.latch = half;
        return false;
    }
    uint32_t word = control & DA810_HWOB ? (uint32_t)half << 16 | d->hpi.latch :
                                           d->hpi.latch << 16 | half;
    if (off == 10) {
        unsigned select = control & DA810_READ_SEL ? DA810_HPIAR : DA810_HPIAW;
        da810_hpi_address(d, select, word, control);
    } else {
        uint32_t addr = da810_hpi_target(d, DA810_HPIAW, control, off == 6);
        if (off == 6) {
            Da810Hpi *h = &d->hpi;
            if (!h->count) {
                h->first = addr;
            }
            h->posted[h->count++] = word;
            if (h->count == 4) {
                da810_hpi_drain(d);
            } else {
                /* The timeout counter restarts on each word. Use HPI's
                 * SYSCLK2 (Table 7-2, fixed at half the DSP clock). */
                h->deadline = d->cycles + 160 * 2;
            }
        } else {
            da810_master_write(d, addr, word);
        }
    }
    return false;
}
