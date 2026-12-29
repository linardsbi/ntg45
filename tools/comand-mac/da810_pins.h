/* SPDX-License-Identifier: GPL-2.0-or-later */
/* HU45 routes AXR0[7..9] out and AXR1/2[0] in, AXR1/2[1] out.
 * The DSP drives frame sync and bit clock for each. Only McASP0 has
 * an external high clock. PINMUX gates outputs only (SPRUH92D §§11.5.11,
 * 26.0.21.1.5, 26.0.21.6). DMA can run with disconnected pins. */
static bool da810_serial_connected(Da810 *d, unsigned ch, unsigned n)
{
    unsigned unit = ch / 2, tx = ch & 1;
    if (unit > 2 || (unit ? n != tx : (!tx || n < 7 || n > 9)) ||
        (da810_soc_read(d, DA810_PSC1 + 0x81c + 4 * unit) & 63) != 3) {
        return false;
    }
    uint32_t port = 0x01d00000 + 0x4000 * unit;
    bool x = tx || !(d->read(d->bus, port + 0xb0) & 64); /* Synchronous RX */
    uint32_t side = port + (x ? 0xa0 : 0x60);
    uint32_t clocks = 5u << (x ? 26 : 29); /* ACLK and AFS */
    uint32_t data = 1u << n;
    bool external = !(d->read(d->bus, side + 20) & 0x8000);
    uint32_t pins = clocks | data | (external ? 1u << 27 : 0);
    if ((external ? unit != 0 : !(d->read(d->bus, DA810_PLL + 0x14c) & 1)) || /* CKSTAT.AUXEN */
        !(d->read(d->bus, side + 16) & 32) ||
        !(d->read(d->bus, side + 12) & 2) ||
        (d->read(d->bus, port + 0x10) & pins) ||
        (d->read(d->bus, port + 0x14) & pins) != (clocks | (tx ? data : 0)) ||
        (d->read(d->bus, port + 0x180 + 4 * n) & 3) != (tx ? 1 : 2)) {
        return false;
    }

    uint32_t mux11 = d->read(d->bus, DA810_SYS + 0x14c);
    if (!unit) {
        return (d->read(d->bus, DA810_SYS + 0x144) & 0xff000) == 0x11000 &&
               ((mux11 >> (4 * (n - 7))) & 15) == (n == 9 ? 2 : 1);
    }
    if (unit == 1) {
        uint32_t mux12 = d->read(d->bus, DA810_SYS + 0x150);
        return (!tx || (mux12 & 0xf00000) == 0x100000) &&
               (x ? (mux11 & 0xff000000) == 0x11000000 : (mux12 & 0xff0) == 0x110);
    }
    uint32_t mux10 = d->read(d->bus, DA810_SYS + 0x148);
    return (!tx || (mux10 & 0xf00000) == 0x400000) &&
           (x ? (mux10 & 0x0f000f00) == 0x04000400 : (mux10 & 0xf00000f0) == 0x40000040);
}
