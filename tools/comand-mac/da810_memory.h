/* SPDX-License-Identifier: GPL-2.0-or-later */
/* HU45 selects 16-bit SDR SDRAM, four banks, CAS 3. SPRUH92D §21.4.
 * Refresh and page selection are not timed. */
#define DA810_EMIFB 0xb0000000u
#define DA810_CACHE 0x01840000u
#define DA810_MAR   0x01848000u

#include "da810_cache.h"

static void da810_memory_reset(Da810 *d)
{
    da810_cache_reset(d);
    d->write(d->bus, DA810_EMIFB, 0x4033131f);
    d->write(d->bus, DA810_EMIFB + 8, 0x10620);
    d->write(d->bus, DA810_EMIFB + 12, 0x4e2);
    d->write(d->bus, DA810_EMIFB + 16, 0x14d93a90);
    d->write(d->bus, DA810_EMIFB + 20, 0x700a0007);
    d->write(d->bus, DA810_CACHE, 0);
    d->write(d->bus, DA810_CACHE + 32, 7);
    d->write(d->bus, DA810_CACHE + 64, 7);
    for (unsigned i = 0; i < 256; i++) {
        d->write(d->bus, DA810_MAR + 4 * i, i == 0);
    }
}

static void da810_emifb_write(Da810 *d, uint32_t addr, uint32_t value)
{
    uint32_t cfg = d->read(d->bus, DA810_EMIFB + 8);
    switch (addr - DA810_EMIFB) {
    case 8: {
        /* Change the boot fields on a falling edge of BOOT_UNLOCK.
         * CAS latency is only writable in a TIMUNLOCK write. */
        uint32_t mask = 0x80c077;
        if ((cfg & ~value) & 0x800000) {
            mask |= 0x6010000;
        }
        if (value & 0x8000) {
            mask |= 0xe00;
        }
        value = (value & mask) | (cfg & ~mask);
        break;
    }
    case 12:
        value &= 0xc080ffff;
        if ((value & 65535) < 256) {
            value = (value & ~65535u) | (d->read(d->bus, DA810_EMIFB + 16) >> 25) * 2;
        }
        break;
    case 16: case 20:
        if (!(cfg & 0x8000)) {
            return;
        }
        value &= addr == DA810_EMIFB + 16 ? 0xfffffff8 : 0x787f001f;
        break;
    default:
        return; /* Includes writes to REVID used as a completion fence. */
    }
    d->write(d->bus, addr, value);
}

/* SPRUFK5A §§2.6.3, 3.4, 4.3.7 and 4.4. */
static void da810_cache_write(Da810 *d, uint32_t addr, uint32_t value)
{
    if (addr >= DA810_MAR && addr < DA810_MAR + 1024) {
        if (addr >= DA810_MAR + 64) {
            if (d->cache) {
                d->cache->permit[(addr - DA810_MAR) / 4] = value & 1;
            }
            d->write(d->bus, addr, value & 1);
        }
        return;
    }
    /* BAR/WC writes wait for the previous range to complete. */
    while (d->cache_next) {
        if (d->cycles >= d->cache_next) {
            da810_cache_progress(d);
            continue;
        }
        if (d->cache->blocked < d->cache_next) {
            d->cache->blocked = d->cache_next;
        }
        da810_memory_wait(d);
    }
    da810_cache_command(d, addr, value);
    switch (addr - DA810_CACHE) {
    case 0x24: case 0x44:
        value = (value & 1) | ((d->read(d->bus, addr) & 1) << 16);
        break;
    case 0: value &= 15; break;
    case 32: case 64: value &= 7; break;
    case 0x4004: case 0x4014: case 0x401c: case 0x4024:
    case 0x4034: case 0x4044: case 0x404c:
        value = d->cache_next ? value & 65535 : 0;
        break;
    case 0x5000: case 0x5004: case 0x5008: case 0x5028:
    case 0x5040: case 0x5044: case 0x5048:
        value = 0;
        break;
    }
    d->write(d->bus, addr, value);
}
