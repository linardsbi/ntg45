/* SPDX-License-Identifier: GPL-2.0-or-later */
/* SPRUH92D §22. The HU45 firmware switches GP3[2], GP4[8:9] and
 * samples GP2[5,10]. An undriven input reads low on this board model.
 * One register describes a pair of banks, low-numbered bank first. */
#define DA810_GPIO 0x01e26000u

static void da810_gpio_reset(Da810 *d)
{
    d->write(d->bus, DA810_GPIO, 0x44830105);
    d->write(d->bus, DA810_GPIO + 8, 0);
    for (unsigned i = 0; i < 5; i++) {
        uint32_t base = DA810_GPIO + 16 + 40 * i;
        d->write(d->bus, base, i == 4 ? 65535 : UINT32_MAX);
        for (unsigned off = 4; off < 40; off += 4) {
            d->write(d->bus, base + off, 0);
        }
    }
}

static uint32_t da810_gpio_read(Da810 *d, uint32_t addr)
{
    if (addr < DA810_GPIO + 16 || addr >= DA810_GPIO + 216) {
        return d->read(d->bus, addr);
    }
    unsigned off = (addr - DA810_GPIO - 16) % 40;
    uint32_t base = addr - off;
    switch (off) {
    case 8: case 12: return d->read(d->bus, base + 4);
    case 16: {
        uint32_t input = d->read(d->bus, base);
        return (d->read(d->bus, addr) & input) | (d->read(d->bus, base + 4) & ~input);
    }
    case 24: case 32: return d->read(d->bus, addr - 4);
    default: return d->read(d->bus, addr);
    }
}

static void da810_gpio_edges(Da810 *d, uint32_t base, uint32_t old)
{
    uint32_t pins = da810_gpio_read(d, base + 16);
    uint32_t change = (pins ^ old) & ((pins & d->read(d->bus, base + 20)) |
                                      (~pins & d->read(d->bus, base + 28)));
    if (!change) {
        return;
    }
    /* DSP event numbers, Table 3-1. No bank 8 event on this device. */
    static const uint8_t events[] = {65, 41, 49, 52, 54, 59, 62, 72};
    unsigned bank = (base - DA810_GPIO - 16) / 40 * 2;
    uint32_t enabled = d->read(d->bus, DA810_GPIO + 8) >> bank;
    uint32_t flags = d->read(d->bus, base + 36);
    for (unsigned b = 0; b < 2; b++) {
        uint32_t mask = 0xffffu << (16 * b);
        if ((enabled & (1u << b)) && (change & mask)) {
            if (!(flags & mask) && bank + b < sizeof events) {
                da810_event(d, events[bank + b]);
            }
            flags |= change & mask;
        }
    }
    d->write(d->bus, base + 36, flags);
}

static void da810_gpio_write(Da810 *d, uint32_t addr, uint32_t value)
{
    if (addr == DA810_GPIO + 8) {
        d->write(d->bus, addr, value & 0x1ff);
    }
    if (addr < DA810_GPIO + 16 || addr >= DA810_GPIO + 216) {
        return;
    }
    unsigned off = (addr - DA810_GPIO - 16) % 40;
    uint32_t base = addr - off;
    if (base == DA810_GPIO + 176) {
        value &= 0xffff;
    }
    uint32_t old = da810_gpio_read(d, base + 16);
    switch (off) {
    case 8: case 20: case 28: /* SET_DATA, SET_RIS_TRIG, SET_FAL_TRIG */
        addr -= off == 8 ? 4 : 0;
        value |= d->read(d->bus, addr);
        break;
    case 12: case 24: case 32: case 36: /* clear aliases, W1C INTSTAT */
        addr -= off == 12 ? 8 : off == 36 ? 0 : 4;
        value = d->read(d->bus, addr) & ~value;
        break;
    case 16: return; /* IN_DATA */
    }
    d->write(d->bus, addr, value);
    if (off < 16) {
        da810_gpio_edges(d, base, old);
    }
}
