/* SPDX-License-Identifier: GPL-2.0-or-later */
/* DA810 serial audio and EDMA3CC. SPRUH92D chapters 8, 18 and 26.
 * Model the six McASP events and shadow region 1 used by the firmware.
 * The image uses TC0 without the McASP AFIFO. */

static uint32_t da810_port(unsigned ch)
{
    return 0x01d00000 + (ch / 2) * 0x4000;
}

static uint32_t da810_side(unsigned ch)
{
    return da810_port(ch) + (ch & 1 ? 0xa0 : 0x60);
}

static void da810_dma_reset(Da810 *d)
{
    /* A second GPIO reset must not inherit active PaRAM channels, pending
     * interrupts or enabled serializers. PaRAM itself has no reset value.
     * See SPRUH92D §§18.4.2 and 26.1 for the nonzero register defaults. */
    for (unsigned off = 0; off < 0x2800; off += 4) {
        d->write(d->bus, 0x01c00000 + off, 0);
    }
    d->write(d->bus, 0x01c00000, 0x40015300);
    d->write(d->bus, 0x01c00004, 0x213344);
    d->write(d->bus, 0x01c00620, 0x1010);
    for (unsigned ch = 0; ch < 6; ch += 2) {
        uint32_t port = da810_port(ch);
        for (unsigned off = 0; off < 0x2c0; off += 4) {
            d->write(d->bus, port + off, 0);
        }
        d->write(d->bus, port, 0x44300a02);
        d->write(d->bus, port + 0x70, 0x20);
        d->write(d->bus, port + 0x74, 0x8000);
        d->write(d->bus, port + 0xb0, 0x60);
        d->write(d->bus, port + 0xb4, 0x8000);
        d->write(d->bus, port + 0xc4, 383);
        d->write(d->bus, port + 0x1000, 0x44311100);
        d->write(d->bus, port + 0x1010, 0x1004);
        d->write(d->bus, port + 0x1018, 0x1004);
    }
    memset(&d->dma, 0, sizeof d->dma);
    d->audio_next = UINT64_MAX;
}

/* Mirror the accessible global event and interrupt bits into shadow 1.
 * Its interrupt is a pulse on the first pending enabled TCC, not one
 * pulse per channel completion. IEVAL can explicitly repeat the pulse. */
static void da810_dma_bits(Da810 *d, unsigned off, uint32_t value)
{
    d->write(d->bus, 0x01c01000 + off, value);
    value &= d->read(d->bus, 0x01c00348);
    uint32_t old = d->read(d->bus, 0x01c02200 + off);
    d->write(d->bus, 0x01c02200 + off, value);
    if (off == 0x68 || off == 0x50) {
        uint32_t other = d->read(d->bus, off == 0x68 ? 0x01c02250 : 0x01c02268);
        if (!(old & other) && (value & other)) {
            da810_event(d, 8);
        }
    }
}

static void da810_dma_link(Da810 *d, uint32_t param, uint16_t link)
{
    /* Upper two bits are ignored. Both 0x45e0 and 0x05e0 select set 47. */
    unsigned offset = link & 0x3fff;
    for (unsigned i = 0; i < 32; i += 4) {
        uint32_t word = i == 20 ? 0xffff : 0;
        if (offset < 0x1000 && !(offset & 31)) {
            word = d->read(d->bus, 0x01c04000 + offset + i);
        }
        d->write(d->bus, param + i, word);
    }
}

static unsigned da810_mcasp_irq(unsigned flags)
{
    /* The interrupt masks for DMA errors and frame start differ from STAT. */
    return (flags & 0x37) | ((flags & 0x80) >> 4) | ((flags & 0x40) << 1);
}

static void da810_mcasp_status(Da810 *d, uint32_t side, uint32_t flags, bool serviced)
{
    /* XERR/RERR is a read-only summary. Data-ready is consumed by DMA. */
    unsigned enabled = d->read(d->bus, side + 28);
    if ((enabled & da810_mcasp_irq(flags)) &&
        (serviced || !(enabled & da810_mcasp_irq(d->read(d->bus, side + 32))))) {
        da810_event(d, 61);
    }
    flags &= 255;
    d->write(d->bus, side + 32, flags | (flags & 0x87 ? 256 : 0));
}

enum Da810SerialAction { DA810_PENDING, DA810_PRIME, DA810_CLEAR };

static unsigned da810_serializer_count(unsigned ch)
{
    return ch < 2 ? 16 : ch < 4 ? 12 : 4;
}

static unsigned da810_serializers(Da810 *d, unsigned ch, enum Da810SerialAction action)
{
    /* SRCTLn.SRMOD chooses the direction. Each active serializer owns a
     * ready bit until that individual buffer is serviced (Table 26-45). */
    unsigned mask = 0, limit = da810_serializer_count(ch);
    unsigned ready = ch & 1 ? 16 : 32;
    for (unsigned i = 0; i < limit; i++) {
        uint32_t addr = da810_port(ch) + 0x180 + 4 * i;
        unsigned ctrl = d->read(d->bus, addr);
        if ((ctrl & 3) != (ch & 1 ? 1 : 2)) {
            continue;
        }
        if (action != DA810_PENDING) {
            ctrl = (ctrl & 15) | (action == DA810_PRIME ? ready : 0);
            d->write(d->bus, addr, ctrl);
        }
        if (ctrl & ready) {
            mask |= 1u << i;
        }
    }
    return mask;
}

/* The DMA port cycles through active buffers in ascending serializer
 * order. A shorter EDMA array leaves the others available in this slot.
 * The CPU can instead address individual XBUF/RBUF registers. */
static bool da810_mcasp_word(Da810 *d, unsigned ch, uint32_t addr, uint32_t *value)
{
    uint32_t port = da810_port(ch), side = da810_side(ch);
    bool fifo = addr == port + 0x2000;
    if (fifo == !!(d->read(d->bus, side + 8) & 8)) {
        return false; /* RBUSEL/XBUSEL ignores the other port. */
    }
    uint32_t flags = d->read(d->bus, side + 32);
    unsigned pending = da810_serializers(d, ch, DA810_PENDING);
    if (fifo && !pending) {
        da810_mcasp_status(d, side, flags | 0x80, false);
        return false;
    }
    unsigned n = fifo ? __builtin_ctz(pending) : (addr >> 2) & 15;
    if (n >= da810_serializer_count(ch)) {
        return false;
    }
    if (ch & 1) {
        d->write(d->bus, port + 0x200 + 4 * n, *value);
    } else {
        *value = d->read(d->bus, port + 0x280 + 4 * n);
    }
    if (pending & (1u << n)) {
        uint32_t ctrl = port + 0x180 + 4 * n;
        d->write(d->bus, ctrl, d->read(d->bus, ctrl) & 15);
        if (pending == (1u << n)) {
            da810_mcasp_status(d, side, flags & ~32u, false);
        }
    }
    return true;
}

static inline uint32_t da810_mcasp_read(Da810 *d, uint32_t addr)
{
    unsigned offset = addr & 0x3fff;
    if (offset == 0x2000 || (offset >= 0x280 && offset < 0x2c0)) {
        unsigned ch = 2 * ((addr - 0x01d00000) / 0x4000);
        uint32_t value = 0;
        da810_mcasp_word(d, ch, addr, &value);
        return value;
    }
    return d->read(d->bus, addr);
}

static void da810_dma_irq(Da810 *d, uint32_t mask)
{
    da810_dma_bits(d, 0x68, d->read(d->bus, 0x01c01068) | mask);
}

static void da810_dma_status(Da810 *d)
{
    /* CCSTAT.COMPACTV counts normal completion codes still owed by TC0. */
    unsigned active = d->dma.waiting ? 0x10000 : 0;
    active |= d->dma.normal << 8;
    d->write(d->bus, 0x01c00640, active ? active | 16 : 0);
}

/* SYSCLK2 is fixed at half SYSCLK1 (Table 8-1). Schedule bus beats on
 * those edges. This is the no-wait-state limit, with no guessed bridge,
 * arbitration or clock synchronizer delays. */
static void da810_transfer(Da810 *d, unsigned ch, uint64_t at)
{
    uint32_t port = da810_port(ch), side = da810_side(ch);
    uint32_t bit = 1u << ch, param = 0x01c04000 + 32 * ch;
    uint32_t opt = d->read(d->bus, param), counts = d->read(d->bus, param + 8);
    uint32_t c = d->read(d->bus, param + 28) & 65535;
    uint32_t link = d->read(d->bus, param + 20);
    uint32_t a = counts & 65535, b = counts >> 16;
    bool tx = ch & 1, ab = opt & 4, end = ab || b == 1;
    bool empty = !a || !b || !c, last = empty || (end && c == 1);

    if (d->dma.waiting && memchr(d->dma.pending, ch, d->dma.waiting)) {
        /* A second event before submission is missed (§18.2.4.1). */
        da810_dma_bits(d, 0, d->read(d->bus, 0x01c01000) | bit);
        d->write(d->bus, 0x01c00300, d->read(d->bus, 0x01c00300) | bit);
        return;
    }
    if (d->read(d->bus, 0x01c01038) & bit) {
        return;
    }
    unsigned tcc = (opt >> 12) & 63;
    uint32_t irq = tcc < 32 && (opt & (1u << (last ? 20 : 21))) ? 1u << tcc : 0;
    if (!counts && !c) {
        /* NULL consumes the event and blocks the channel until SECR. */
        da810_dma_bits(d, 0x38, d->read(d->bus, 0x01c01038) | bit);
        d->write(d->bus, 0x01c00300, d->read(d->bus, 0x01c00300) | bit);
    } else if (!empty) {
        uint32_t src = d->read(d->bus, param + 4), dst = d->read(d->bus, param + 12);
        uint32_t stride = d->read(d->bus, param + 16);
        uint32_t addr = tx ? src : dst;
        unsigned width = a / 4, words = width * (ab ? b : 1);
        uint32_t flags = d->read(d->bus, side + 32);
        /* The McASP data port requires a 32-bit FIFO access per serializer.
         * Its address stays fixed while EDMA walks the memory endpoint. */
        if ((tx ? dst : src) != port + 0x2000 || (opt & 3) != (tx ? 2 : 1) ||
            ((opt >> 8) & 7) != 2 || (a & 3) || (addr & 3)) {
            da810_mcasp_status(d, side, flags | 0x80, false);
            return;
        }
        /* Four TC0 destination entries (Table 18-63). A waiting event
         * retains ER/SER, with at most one per McASP direction. */
        if (d->dma.count == 4) {
            da810_dma_bits(d, 0, d->read(d->bus, 0x01c01000) | bit);
            da810_dma_bits(d, 0x38, d->read(d->bus, 0x01c01038) | bit);
            d->dma.pending[d->dma.waiting++] = ch;
            da810_dma_status(d);
            return;
        }
        unsigned tail = (d->dma.first + d->dma.count) & 3;
        d->dma.request[tail] = (Da810DmaRequest){
            .addr = addr, .ch = ch, .words = words, .width = width,
            .stride = tx ? (int16_t)stride : (int16_t)(stride >> 16),
        };
        if (++d->dma.count == 1) {
            d->dma.next = (at | 1) + 1;
            if (d->dma.next < d->audio_next) {
                d->audio_next = d->dma.next;
            }
        }
        if (irq && !(opt & 0x800)) {
            d->dma.request[tail].irq = irq;
            d->dma.normal++;
            da810_dma_status(d);
            irq = 0;
        }
        if (!(opt & 8) && !last) {
            /* Table 18-3. A sync adds CIDX to the last array, AB sync to
             * the first. Only the A case uses BCNTRLD at a frame end. */
            if (end) {
                stride = d->read(d->bus, param + 24);
                d->write(d->bus, param + 28, c - 1);
            }
            d->write(d->bus, param + 4, src + (int16_t)stride);
            d->write(d->bus, param + 12, dst + (int16_t)(stride >> 16));
            if (!ab) {
                d->write(d->bus, param + 8, a | ((end ? link >> 16 : b - 1) << 16));
            }
        }
    }
    if (last && !(opt & 8)) {
        da810_dma_link(d, param, link);
    }
    if (irq) {
        da810_dma_irq(d, irq); /* TCCMODE=1 or dummy/null (§18.2.5). */
    }
}

static uint32_t da810_dma_address(Da810DmaRequest *r)
{
    uint32_t addr = r->addr + 4 * r->column;
    if (++r->column == r->width) {
        r->addr += r->stride;
        r->column = 0;
    }
    return addr;
}

/* Figure 4-1, §§18.2.11–12 and 26.0.21.3.2. The McASP data port takes
 * one 32-bit word per access. A 64-bit memory read can feed two such
 * writes. The next request can read during the previous one's writes,
 * but only the oldest request writes and retires. */
static void da810_dma_tick(Da810 *d)
{
    Da810DmaRequest *r = &d->dma.request[d->dma.first];
    if (r->ready) {
        if (r->ch & 1) {
            r->failed = !da810_mcasp_word(d, r->ch, da810_port(r->ch) + 0x2000, r->data);
        } else {
            da810_master_write(d, da810_dma_address(r), r->data[0]);
        }
        r->data[0] = r->data[1];
        r->ready--;
    }
    if (r->failed || (!r->words && !r->ready)) {
        d->dma.first = (d->dma.first + 1) & 3;
        d->dma.count--;
        if (r->irq) {
            d->dma.normal--;
            da810_dma_status(d);
            if (!r->failed) {
                da810_dma_irq(d, r->irq);
            }
        }
        if (d->dma.waiting) {
            unsigned ch = d->dma.pending[0], mask = ~(1u << ch);
            memmove(d->dma.pending, d->dma.pending + 1, --d->dma.waiting);
            da810_dma_bits(d, 0, d->read(d->bus, 0x01c01000) & mask);
            da810_dma_bits(d, 0x38, d->read(d->bus, 0x01c01038) & mask);
            da810_dma_status(d);
            da810_transfer(d, ch, d->dma.next);
        }
    }
    for (unsigned n = 0; n < d->dma.count; n++) {
        r = &d->dma.request[(d->dma.first + n) & 3];
        if (!r->words) {
            continue;
        }
        if (r->ch & 1) {
            if (r->ready == 2) {
                break;
            }
            uint32_t addr = da810_dma_address(r);
            r->data[r->ready++] = da810_master_read(d, addr);
            r->words--;
            if (r->ready == 1 && !(addr & 4) && r->column && r->words) {
                r->data[r->ready++] = da810_master_read(d, da810_dma_address(r));
                r->words--;
            }
        } else if (!r->ready) {
            if (da810_mcasp_word(d, r->ch, da810_port(r->ch) + 0x2000, r->data)) {
                r->ready = 1;
                r->words--;
            } else {
                r->failed = true;
                r->words = 0;
            }
        }
        break;
    }
    d->dma.next += 2;
}

static void da810_dma_control(Da810 *d, uint32_t addr, uint32_t value)
{
    if (addr == 0x01c00308) { /* EMCR */
        d->write(d->bus, 0x01c00300, d->read(d->bus, 0x01c00300) & ~value);
        return;
    }
    if (addr == 0x01c00348) { /* DRAE1 */
        d->write(d->bus, addr, value);
        static const unsigned offsets[] = {0, 0x20, 0x38, 0x50, 0x68};
        for (unsigned i = 0; i < 5; i++) {
            da810_dma_bits(d, offsets[i], d->read(d->bus, 0x01c01000 + offsets[i]));
        }
        return;
    }
    unsigned off = addr & 255;
    if (off == 0x78) {
        if ((value & 1) && (d->read(d->bus, 0x01c02250) & d->read(d->bus, 0x01c02268))) {
            da810_event(d, 8);
        }
        return;
    }
    if (addr >= 0x01c02200) {
        value &= d->read(d->bus, 0x01c00348);
    }
    switch (off) {
    case 0x08: case 0x28: case 0x40: case 0x58: case 0x70:
        da810_dma_bits(d, off - 8, d->read(d->bus, 0x01c01000 + off - 8) & ~value);
        return;
    case 0x30: case 0x60:
        da810_dma_bits(d, off - 16, d->read(d->bus, 0x01c01000 + off - 16) | value);
        if (off == 0x60) {
            return;
        }
        value &= d->read(d->bus, 0x01c01000) & ~d->read(d->bus, 0x01c01038);
        break;
    case 0x10: /* ESR manual events ignore EER. */
        break;
    default:
        return; /* ER, EER, SER, IER, IPR are read only. */
    }
    value &= 63;
    if (value) {
        da810_dma_bits(d, 0, d->read(d->bus, 0x01c01000) & ~value);
        for (; value; value &= value - 1) {
            da810_transfer(d, __builtin_ctz(value), d->cycles);
        }
    }
}

static uint32_t da810_clock_side(const Da810 *d, unsigned ch)
{
    uint32_t side = da810_side(ch);
    if (!(ch & 1) && !(d->read(d->bus, side + 0x50) & 64)) {
        side += 0x40; /* Synchronous RX takes the transmit clock. */
    }
    return side;
}

static unsigned da810_high_clock(const Da810 *d, unsigned high)
{
    return high & 0x8000 ? 1 : d->ahclk ? d->ahclk : 16934400;
}

/* On a SYSCLK1 change, keep the time to the next bit edge in the
 * source clock domain, including the fractional part of a core cycle. */
static void da810_serial_retime(Da810 *d, unsigned old_mult, unsigned old_div,
                                unsigned mult, unsigned div)
{
    d->audio_next = d->dma.count ? d->dma.next : UINT64_MAX;
    for (unsigned ch = 0; ch < 6; ch++) {
        if (!d->slot_next[ch]) {
            continue;
        }
        if (d->slot_next[ch] >= d->cycles) {
            uint32_t high = d->read(d->bus, da810_clock_side(d, ch) + 20);
            uint64_t scale = da810_high_clock(d, high);
            uint64_t ticks = (d->slot_next[ch] - d->cycles) * old_div * scale + d->slot_fraction[ch];
            ticks = ticks * mult / old_mult;
            d->slot_next[ch] = d->cycles + ticks / (div * scale);
            d->slot_fraction[ch] = ticks % (div * scale);
        }
        if (d->slot_next[ch] < d->audio_next) {
            d->audio_next = d->slot_next[ch];
        }
    }
}

/* Advance to the next serial edge using programmed dividers, preserving
 * fractional core cycles across slots. No external bit clock is attached.
 * McASP0 uses an external AHCLKX. Assume 384 × 44.1 kHz unless the
 * board supplies a frequency. The other ports use AUXCLK. */
static void da810_schedule_bits(Da810 *d, unsigned ch, unsigned bits)
{
    uint32_t side = da810_clock_side(d, ch);
    uint32_t bitclk = d->read(d->bus, side + 16), high = d->read(d->bus, side + 20);
    if (!(bitclk & 32)) {
        d->slot_next[ch] = 0;
        return;
    }
    unsigned mult, div;
    da810_clock_ratio(d, &mult, &div);
    uint64_t ticks = mult * bits * ((bitclk & 31) + 1);
    uint64_t base = (uint64_t)div * da810_high_clock(d, high);
    ticks *= high & 0x8000 ? (high & 4095) + 1 : 24000000;
    ticks += d->slot_fraction[ch];
    d->slot_fraction[ch] = ticks % base;
    uint64_t delay = ticks / base;
    d->slot_next[ch] += delay ? delay : 1;
    if (d->slot_next[ch] < d->audio_next) {
        d->audio_next = d->slot_next[ch];
    }
}

/* SPRUH92D §26.0.21.4. XMASK precedes rotation, RMASK follows it.
 * The wire representation includes all the slot's pad bits. */
static uint32_t da810_pad(uint32_t word, uint32_t fmt, uint32_t mask)
{
    unsigned pad = (fmt >> 13) & 3;
    bool ones = pad == 1 || (pad == 2 && ((word >> ((fmt >> 8) & 31)) & 1));
    return (word & mask) | (ones ? ~mask : 0);
}

static uint32_t da810_reverse(uint32_t x)
{
    x = ((x & 0x55555555) << 1) | ((x >> 1) & 0x55555555);
    x = ((x & 0x33333333) << 2) | ((x >> 2) & 0x33333333);
    x = ((x & 0x0f0f0f0f) << 4) | ((x >> 4) & 0x0f0f0f0f);
    return __builtin_bswap32(x);
}

static uint32_t da810_format(uint32_t word, uint32_t fmt, uint32_t mask, bool tx)
{
    unsigned unused = 30 - 2 * ((fmt >> 4) & 15);
    unsigned rotate = 4 * (fmt & 7);
    if (tx) {
        word = da810_pad(word, fmt, mask);
    } else {
        word &= UINT32_MAX >> unused;
        if (!(fmt & 0x8000)) {
            word = da810_reverse(word);
        }
    }
    word = (word >> rotate) | (word << ((32 - rotate) & 31));
    if (tx) {
        return ((fmt & 0x8000) ? word : da810_reverse(word)) >> unused;
    }
    return da810_pad(word, fmt, mask);
}

/* RX samples arrive on the serial clock, even with EDMA disabled.
 * A late reader gets the most recent complete word and an overrun. */
static void da810_receive(Da810 *d, unsigned ch, unsigned slot, unsigned active)
{
    uint32_t port = da810_port(ch);
    unsigned fmt = d->read(d->bus, port + 0x68), mask = d->read(d->bus, port + 0x64);
    unsigned loop = d->read(d->bus, port + 0x4c);
    for (; active; active &= active - 1) {
        unsigned n = __builtin_ctz(active);
        uint32_t word = 0;
        if ((loop & 13) == 5 && (n & 1) == ((loop >> 1) & 1) &&
            !(d->read(d->bus, port + 0xb0) & 64)) {
            word = d->shift[ch / 2][n ^ 1];
        } else if (d->rx && da810_serial_connected(d, ch, n)) {
            word = d->rx(d->bus, ch, n, slot);
        }
        d->write(d->bus, port + 0x280 + 4 * n, da810_format(word, fmt, mask, false));
    }
}

static void da810_request_slot(Da810 *d, unsigned ch, unsigned slot, unsigned flags)
{
    uint32_t side = da810_side(ch);
    unsigned active = da810_serializers(d, ch, DA810_PRIME);
    if (!active) {
        return;
    }
    if (!(ch & 1)) {
        da810_receive(d, ch, slot, active);
    }
    da810_mcasp_status(d, side, flags | 32, false);
    if ((flags & 32) || (d->read(d->bus, side + 8) & 8) || (d->read(d->bus, side + 44) & 1)) {
        return;
    }
    uint32_t bit = 1u << ch;
    if (d->read(d->bus, 0x01c01020) & bit) {
        /* A long CPU instruction may have crossed this serial edge. */
        uint64_t at = d->slot_next[ch];
        da810_transfer(d, ch, at && at < d->cycles ? at : d->cycles);
    } else {
        /* ER captures even a disabled event. EESR later releases it. */
        da810_dma_bits(d, 0, d->read(d->bus, 0x01c01000) | bit);
    }
}

static bool da810_load_tx(Da810 *d, unsigned ch)
{
    unsigned unit = ch / 2;
    uint32_t port = da810_port(ch);
    unsigned fmt = d->read(d->bus, port + 0xa8), mask = d->read(d->bus, port + 0xa4);
    bool missed = false;
    for (unsigned n = 0; n < da810_serializer_count(ch); n++) {
        unsigned ctrl = d->read(d->bus, port + 0x180 + 4 * n);
        if ((ctrl & 3) != 1) {
            continue;
        }
        if (ctrl & 16) {
            d->underrun[unit] |= 1u << n;
            missed = true;
        }
        /* TDM shifts zeros after underrun until the serializer is reset. */
        uint32_t raw = d->read(d->bus, port + 0x200 + 4 * n);
        d->shift[unit][n] = d->underrun[unit] & (1u << n) ? 0 : da810_format(raw, fmt, mask, true);
    }
    return missed;
}

static void da810_slot(Da810 *d, unsigned ch)
{
    uint32_t side = da810_side(ch);
    unsigned slots = (d->read(d->bus, side + 12) >> 7) & 511;
    if (slots < 2 || slots > 32) {
        return; /* Only TDM ports are wired. */
    }
    unsigned slot = d->slot[ch], next = (slot + 1) % slots;
    d->slot[ch] = next;
    d->write(d->bus, side + 36, slot);
    if (!next) {
        d->frames[ch]++;
    }
    uint32_t mask = d->read(d->bus, side + 24);
    unsigned flags = d->read(d->bus, side + 32);
    flags = (flags & ~8u) | ((slot & 1) << 3) | (!next ? 16 : 0);
    if (ch & 1) {
        /* AXEVT for slot N occurs in N-1 even if N-1 is inactive. */
        bool loaded = d->preload[ch / 2];
        d->preload[ch / 2] = false;
        if (mask & (1u << slot)) {
            if (!loaded && da810_load_tx(d, ch)) {
                flags |= 1;
            }
            if (d->tx) {
                for (unsigned n = 0; n < da810_serializer_count(ch); n++) {
                    if (da810_serial_connected(d, ch, n)) {
                        d->tx(d->bus, ch, n, slot, d->shift[ch / 2][n]);
                    }
                }
            }
        }
        if (!loaded && (mask & (1u << next))) {
            da810_request_slot(d, ch, next, flags);
            return;
        }
    } else if (mask & (1u << slot)) {
        da810_request_slot(d, ch, slot, flags | !!da810_serializers(d, ch, DA810_PENDING));
        return;
    }
    da810_mcasp_status(d, side, flags, false);
}

/* SPRUH92D Tables 26-23 and 26-35, Figures 26-25/26. Frame sync
 * precedes the first I2S bit by one clock. TX shifts at the first
 * bit, RX becomes ready on the last. Keep the two edges distinct
 * without stepping the clock once per bit. */
static void da810_serial_edge(Da810 *d, unsigned ch, bool start)
{
    uint32_t side = da810_side(ch);
    unsigned fmt = d->read(d->bus, side + 8);
    unsigned ssz = (fmt >> 4) & 15, delay = (fmt >> 16) & 3;
    unsigned slots = (d->read(d->bus, side + 12) >> 7) & 511;
    if (ssz < 3 || !(ssz & 1) || delay == 3 || slots < 2 || slots > 32) {
        d->slot_next[ch] = 0;
        return;
    }
    unsigned bits = 2 * (ssz + 1);
    bool tx = ch & 1;
    /* With RDATDLY=1 or 2 the previous frame's final bit arrives
     * on or just after frame sync. There is no such word at startup. */
    unsigned sync_slot = !tx && delay ? slots - 1 : 0;
    unsigned offset = tx ? delay : (bits + delay - 1) % bits;
    if (start || d->frame_sync[ch]) {
        d->frame_sync[ch] = false;
        da810_mcasp_status(d, side, d->read(d->bus, side + 32) | 64, false);
        unsigned first = start && !tx ? bits + delay - 1 : offset;
        if (first) {
            da810_schedule_bits(d, ch, first);
            return;
        }
    }
    da810_slot(d, ch);
    d->frame_sync[ch] = d->slot[ch] == sync_slot;
    da810_schedule_bits(d, ch, d->frame_sync[ch] ? bits - offset : bits);
}

static void da810_mcasp_control(Da810 *d, uint32_t addr, uint32_t value)
{
    uint32_t port = addr & ~0x3fffu;
    unsigned offset = addr & 0x3fff;
    if (offset == 0x44 || offset == 0x60 || offset == 0xa0) {
        /* GBLCTL and the two direction-selective aliases share one latch. */
        unsigned mask = offset == 0x44 ? 0x1f1f : offset == 0xa0 ? 0x1f00 : 31;
        uint32_t old = d->read(d->bus, port + 0x44);
        unsigned next = (old & ~mask) | (value & mask);
        d->write(d->bus, port + 0x44, next);
        for (unsigned tx = 0; tx < 2; tx++) {
            unsigned ch = (port - 0x01d00000) / 0x2000 + tx;
            unsigned run = 31u << (tx * 8);
            d->write(d->bus, da810_side(ch), next & run);
            if ((old ^ next) & run) {
                d->slot_next[ch] = d->slot_fraction[ch] = 0;
                if (!(next & (8u << (tx * 8)))) {
                    d->slot[ch] = 0;
                    if (tx) {
                        d->preload[ch / 2] = false;
                    }
                }
                if (!(next & (4u << (tx * 8)))) {
                    d->slot[ch] = 0;
                    da810_serializers(d, ch, DA810_CLEAR);
                    d->write(d->bus, da810_side(ch) + 32, 0);
                    d->write(d->bus, da810_side(ch) + 36, tx ? 383 : 0);
                    if (tx) {
                        d->preload[ch / 2] = false;
                        d->underrun[ch / 2] = 0;
                        memset(d->shift[ch / 2], 0, sizeof d->shift[0]);
                    }
                } else if (tx && !(old & 0x400) && (d->read(d->bus, port + 0xb8) & 1)) {
                    /* XSRCLR allows preloading before the first frame sync. */
                    da810_request_slot(d, ch, 0, 0);
                }
                /* XSMRST transfers slot 0 to XRSR immediately. XFRST
                 * later releases that word onto the wire (Table 26-17). */
                if (tx && (next & 0xc00) == 0xc00 && (old & 0xc00) != 0xc00 &&
                    (d->read(d->bus, port + 0xb8) & 1)) {
                    unsigned flags = d->read(d->bus, port + 0xc0);
                    d->preload[ch / 2] = true;
                    if (da810_load_tx(d, ch)) {
                        flags |= 1;
                    }
                    if (d->read(d->bus, port + 0xb8) & 2) {
                        da810_request_slot(d, ch, 1, flags);
                    } else {
                        da810_mcasp_status(d, port + 0xa0, flags, false);
                    }
                }
                if ((next & run) == run) {
                    d->slot_next[ch] = d->cycles;
                    da810_serial_edge(d, ch, true);
                }
            }
        }
    } else if (offset >= 0x180 && offset < 0x1c0) {
        unsigned old = d->read(d->bus, addr);
        unsigned ready = (old & 3) == (value & 3) ? old & 48 : 0;
        d->write(d->bus, addr, ready | (value & 15));
    } else if (offset == 0x2000 || (offset >= 0x200 && offset < 0x240)) {
        unsigned ch = (port - 0x01d00000) / 0x2000 + 1;
        da810_mcasp_word(d, ch, addr, &value);
    } else if (offset == 0x80 || offset == 0xc0) {
        da810_mcasp_status(d, addr - 32, d->read(d->bus, addr) & ~(value & 0xf7), true);
    } else {
        d->write(d->bus, addr, value);
    }
}

static void da810_audio(Da810 *d)
{
    /* Process overdue requests in time order. Only simultaneous events
     * use DMA channel number priority (SPRUH92D §18.2.13.1). */
    while (d->audio_next <= d->cycles) {
        uint64_t due = d->audio_next;
        if (d->dma.count && d->dma.next <= due) {
            da810_dma_tick(d);
        }
        d->audio_next = d->dma.count ? d->dma.next : UINT64_MAX;
        for (unsigned ch = 0; ch < 6; ch++) {
            if (d->slot_next[ch] && d->slot_next[ch] <= due) {
                da810_serial_edge(d, ch, false);
            }
            if (d->slot_next[ch] && d->slot_next[ch] < d->audio_next) {
                d->audio_next = d->slot_next[ch];
            }
        }
    }
}
