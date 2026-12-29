/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Disturb one pin or clock at a time in the live firmware configuration. */
static bool da810_pins_checks(Da810 *d)
{
    static const struct {
        unsigned ch, n, addr, bit;
        bool connected;
    } cases[] = {
        {1, 7, DA810_PLL + 0x14c, 0, true},  /* External AHCLKX0 */
        {1, 7, DA810_SYS + 0x144, 8, true},  /* AHCLKX0 input */
        {1, 7, 0x01d00014, 27, false},
        {1, 7, DA810_SYS + 0x14c, 0, false},
        {1, 8, DA810_SYS + 0x14c, 4, false},
        {1, 9, DA810_SYS + 0x14c, 9, false},
        {2, 0, DA810_PLL + 0x14c, 0, false}, /* Internal AUXCLK */
        {2, 0, DA810_SYS + 0x150, 16, true}, /* AXR1[0] input */
        {2, 0, DA810_SYS + 0x150, 4, false},
        {2, 0, 0x01d04010, 0, false},
        {2, 0, 0x01d04014, 0, false},
        {3, 1, DA810_SYS + 0x150, 20, false},
        {3, 1, DA810_SYS + 0x14c, 28, false},
        {3, 1, 0x01d04184, 0, false},
        {4, 0, DA810_SYS + 0x14c, 18, true}, /* AXR2[0] input */
        {4, 0, DA810_SYS + 0x148, 6, false},
        {4, 0, 0x01d08074, 15, false},
        {5, 1, DA810_SYS + 0x148, 22, false},
        {5, 1, DA810_SYS + 0x148, 10, false},
        {5, 1, DA810_PSC1 + 0x824, 0, false},
    };
    for (unsigned i = 0; i < sizeof cases / sizeof *cases; i++) {
        unsigned ch = cases[i].ch, n = cases[i].n, addr = cases[i].addr;
        uint32_t old = d->read(d->bus, addr);
        d->write(d->bus, addr, old ^ (1u << cases[i].bit));
        bool connected = da810_serial_connected(d, ch, n);
        d->write(d->bus, addr, old);
        if (connected != cases[i].connected || !da810_serial_connected(d, ch, n)) {
            return false;
        }
    }
    return true;
}
