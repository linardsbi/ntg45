/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run after firmware playback. Use the actual configured serial ports,
 * DMA channels, descriptors and interrupt assignments. */
static uint32_t pin_value;
static uint32_t da810_test_pin(void *bus, unsigned ch, unsigned n, unsigned slot)
{
    return pin_value;
}

static void da810_test_beats(Da810 *d, unsigned count)
{
    while (count-- && d->dma.count) {
        d->cycles = d->dma.next;
        da810_audio(d);
    }
}

static bool da810_dma_checks(Da810 *d)
{
    /* A 16-bit slot, both serial orders, rotation, one and sign padding.
     * Wire values start with the first bit transmitted at bit 15. */
    if (da810_format(0x56781234, 0x8074, 0xffff, true) != 0x1234 ||
        da810_format(0x56781234, 0x70, 0xffff, true) != 0x2c48 ||
        da810_format(0x2c48, 0x74, 0xffff, false) != 0x1234 ||
        da810_format(0x1234, 0xa070, 0xffff, false) != 0xffff1234 ||
        da810_format(0x9234, 0xcf70, 0xffff, false) != 0xffff9234 ||
        da810_format(0x1234, 0xcf70, 0xffff, false) != 0x1234) {
        return false;
    }
    /* A disabled channel latches ER but does not touch the buffer.
     * Enabling it consumes the pending slot before another frame arrives. */
    uint32_t rx = read_word(NULL, 0x01c0404c);
    write_word(NULL, 0x01c04048, (2u << 16) | 4);
    write_word(NULL, 0x01c0405c, 2);
    da810_store(d, 0x01c02228, 4);
    write_word(NULL, rx, 1);
    write_word(NULL, rx + 4, 2);
    d->rx = da810_test_pin;
    pin_value = 0x43210000;
    /* RSTAFRM arrives before any data. RDATDLY=1 places the first
     * complete word on bit clock 32 and the second on the next sync. */
    da810_store(d, 0x01d04060, 0);
    da810_store(d, 0x01d04060, 31);
    if (read_word(NULL, 0x01d04080) != 64 || d->slot_next[2] != d->cycles + 9216) {
        return false;
    }
    da810_store(d, 0x01d04080, 64);
    da810_serial_edge(d, 2, false);
    pin_value = 0x12340000; /* Cannot change the sample that already arrived. */
    if ((read_word(NULL, 0x01d04080) & 64) || !(read_word(NULL, 0x01c02200) & 4) ||
        !(read_word(NULL, 0x01d04180) & 32) || read_word(NULL, rx) != 1 ||
        read_word(NULL, 0x01c0404c) != rx) {
        return false;
    }
    da810_store(d, 0x01c02230, 4);
    if (!(read_word(NULL, 0x01d04180) & 32) || read_word(NULL, rx) != 1 ||
        read_word(NULL, 0x01c0404c) != rx + 4) {
        return false; /* Submission advances PaRAM, without touching RBUF. */
    }
    da810_test_beats(d, 1);
    if ((read_word(NULL, 0x01d04180) & 32) || read_word(NULL, rx) != 1) {
        return false; /* The TC has read RBUF but has not written to L2. */
    }
    da810_test_beats(d, 1);
    if ((read_word(NULL, 0x01c02200) & 4) || (read_word(NULL, 0x01d04180) & 32) ||
        read_word(NULL, rx) != 0x43210000 || read_word(NULL, rx + 4) != 2 ||
        read_word(NULL, 0x01c0404c) != rx + 4) {
        return false;
    }
    /* Early completion must survive a PaRAM update. Clearing it before
     * the write reaches the bus must not cause another interrupt. */
    uint32_t opt = read_word(NULL, 0x01c04040);
    write_word(NULL, 0x01c04040, opt | 0x200800);
    da810_serial_edge(d, 2, false);
    write_word(NULL, 0x01c04040, opt);
    if (read_word(NULL, 0x01c02268) != 4 || read_word(NULL, rx + 4) != 2) {
        return false;
    }
    da810_store(d, 0x01c02270, 4);
    da810_test_beats(d, 2);
    if (!(read_word(NULL, 0x01d04080) & 64) || read_word(NULL, rx + 4) != 0x12340000 ||
        read_word(NULL, 0x01c0404c) != rx + 8) {
        return false;
    }
    /* Lose an RX word. A late read gets the replacement, with ROVRN set
     * even after a subsequent read clears RDATA. */
    da810_store(d, 0x01d0408c, 1);
    da810_slot(d, 2);
    pin_value = 0xabcd0000;
    da810_slot(d, 2);
    d->rx = NULL;
    if (da810_mcasp_read(d, 0x01d04280) || !(read_word(NULL, 0x01d04180) & 32) ||
        da810_mcasp_read(d, 0x01d06000) != 0xabcd0000 ||
        (da810_mcasp_read(d, 0x01d04080) & 0x121) != 0x101) {
        return false;
    }
    da810_store(d, 0x01d04080, 1);
    if (da810_mcasp_read(d, 0x01d04080) & 257) {
        return false;
    }

    /* Restart McASP0. XSRCLR primes the serializers before frame sync.
     * The preload and the first shift request two different arrays. */
    da810_store(d, 0x01d000a0, 0);
    uint32_t source = read_word(NULL, 0x01c04024);
    uint32_t linked = read_word(NULL, 0x01c045e4);
    write_word(NULL, 0x01c04028, (2u << 16) | 12);
    write_word(NULL, 0x01c0403c, 1);
    for (unsigned i = 0; i < 6; i++) {
        write_word(NULL, source + 4 * i, i + 1);
    }
    transmitted = 0;
    da810_store(d, 0x01d000a0, 0x700);
    if (transmitted || read_word(NULL, 0x01c04024) != source + 12 ||
        read_word(NULL, 0x01c04028) != ((1u << 16) | 12) || read_word(NULL, 0x01c02268)) {
        return false;
    }
    da810_test_beats(d, 4);
    da810_store(d, 0x01d000a0, 0xf00);
    if (read_word(NULL, 0x01c04024) != linked || read_word(NULL, 0x01c00640) != 0x110 ||
        read_word(NULL, 0x01c02268)) {
        return false; /* Normal completion waits even after PaRAM reload. */
    }
    /* Queue an independent RX transfer while the three TX words are
     * moving. Both completions are pending, and finish in issue order. */
    da810_store(d, 0x01d0408c, 0);
    write_word(NULL, 0x01c04040, opt | 0x200000);
    write_word(NULL, rx + 8, 3);
    d->rx = da810_test_pin;
    da810_slot(d, 2);
    d->rx = NULL;
    if (read_word(NULL, 0x01c00640) != 0x210) {
        return false;
    }
    da810_test_beats(d, 3);
    if (read_word(NULL, 0x01c02268) || (read_word(NULL, 0x01d001a0) & 16) ||
        !(read_word(NULL, 0x01d001a4) & 16)) {
        return false; /* AXR8 has been served but AXR9 is still waiting. */
    }
    da810_test_beats(d, 1);
    if (read_word(NULL, 0x01c00640) != 0x110 || read_word(NULL, 0x01c02268) != 0x2000 ||
        read_word(NULL, rx + 8) != 3 || (read_word(NULL, 0x01d04180) & 32)) {
        return false; /* RBUF was read in parallel, memory write waits. */
    }
    da810_test_beats(d, 1);
    if (read_word(NULL, 0x01c00640) || read_word(NULL, 0x01c02268) != 0x2004 ||
        read_word(NULL, rx + 8) != pin_value) {
        return false;
    }
    da810_store(d, 0x01c02270, 4);
    if (transmitted || d->shift[0][7] != 1 || read_word(NULL, 0x01d0021c) != 4) {
        return false; /* Slot 0 already latched, frame sync still in reset. */
    }
    da810_store(d, 0x01d000a0, 0x1f00);
    /* AXR7..9 carry I2S. The first 44.1 kHz bit arrives 288 MHz /
     * (64 * 44100) cycles after sync, without repeating the preload. */
    if (transmitted || !(read_word(NULL, 0x01d000c0) & 64) || d->slot_next[1] != d->cycles + 102) {
        return false;
    }
    d->cycles = d->slot_next[1];
    da810_audio(d);
    if (transmitted != 3 || d->shift[0][7] != 1 || read_word(NULL, 0x01d0021c) != 4) {
        return false;
    }
    da810_store(d, 0x01d000b8, 2); /* No request for the next (inactive) slot 0. */
    da810_slot(d, 1);
    for (unsigned i = 0; i < 6; i++) {
        if (last_frame[i] != i + 1) {
            return false;
        }
    }
    if (transmitted != 6 || read_word(NULL, 0x01c04024) != linked ||
        read_word(NULL, 0x01c0403c) != 2304 ||
        read_word(NULL, 0x01c02268) != 0x2000 || !(d->control[2] & 256)) {
        return false;
    }
    /* The inactive slot is silent but requests data for the active one.
     * Leave AXR9 for the CPU after DMA fills only AXR7 and AXR8. */
    write_word(NULL, 0x01c04028, (2u << 16) | 8);
    da810_slot(d, 1);
    da810_test_beats(d, 3);
    if ((read_word(NULL, 0x01d0019c) & 16) || (read_word(NULL, 0x01d001a0) & 16) ||
        !(read_word(NULL, 0x01d001a4) & 16) || !(read_word(NULL, 0x01d000c0) & 32)) {
        return false;
    }
    da810_store(d, 0x01d00224, 8); /* XBUSEL selects the DMA port. */
    if (!(read_word(NULL, 0x01d001a4) & 16)) {
        return false;
    }
    da810_store(d, 0x01d02000, 7);
    if (transmitted != 6 || read_word(NULL, 0x01d00224) != 7 ||
        (read_word(NULL, 0x01d001a4) & 16) || (read_word(NULL, 0x01d000c0) & 32)) {
        return false;
    }
    /* Service AXR7 and AXR8 by hand and let AXR9 underrun. Clearing
     * XUNDRN drops the flag but leaves the failed serializer muted. */
    d->tx = NULL;
    da810_store(d, 0x01d000a8, 0x80f8);
    da810_store(d, 0x01d000b8, 3);
    da810_slot(d, 1);
    da810_store(d, 0x01d02000, 5);
    da810_store(d, 0x01d0021c, 1);
    da810_store(d, 0x01d00220, 2);
    da810_slot(d, 1);
    if (d->shift[0][7] != 1 || d->shift[0][8] != 2 || d->shift[0][9] ||
        (read_word(NULL, 0x01d000c0) & 257) != 257) {
        return false;
    }
    da810_store(d, 0x01d000c0, 1);
    for (unsigned i = 7; i <= 9; i++) {
        da810_store(d, 0x01d00200 + i * 4, i);
    }
    da810_slot(d, 1);
    if (d->shift[0][9] || (read_word(NULL, 0x01d000c0) & 257)) {
        return false;
    }
    da810_store(d, 0x01d000a0, 0);
    da810_store(d, 0x01d000a0, 0x700);
    for (unsigned i = 7; i <= 9; i++) {
        da810_store(d, 0x01d00200 + i * 4, i);
    }
    da810_store(d, 0x01d000a0, 0x1f00);
    return d->shift[0][9] == 9 && !(read_word(NULL, 0x01d000c0) & 257);
}
