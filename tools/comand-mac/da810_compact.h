/* SPDX-License-Identifier: GPL-2.0-or-later */
        if (compact) {
            unsigned h = x;
            unsigned side = (h & 1) << 5, high = (header >> 15) & 16;
            unsigned target = side + high + ((h >> 4) & 7);
            unsigned src = side + high + ((h >> 7) & 7);
            uint32_t lhs = r[side + high + (h >> 13)];
            uint32_t rhs = r[src ^ ((h >> 7) & 32)];
            if ((h & 4096) && ((h & 0x1e) == 0x1e || (h & 0x40e) == 0x408 ||
                !(h & 14) || (!(header & 0x8000) && (h & 14) == 10) ||
                (h & 0x47e) == 0x2e || (h & 0x47e) == 0x36)) {
                da810_cross(&cross_reads, record, src ^ 32);
            }
            if ((h & 0x1fff) == 0xc6e) { /* NOP */
                if (clocks < 1 + (h >> 13)) {
                    clocks = 1 + (h >> 13);
                }
            } else if ((h & 0x2c7e) == 0x2c66) {
                continue;
            } else if ((h & 0x3c7e) == 0xc66) { /* SPLOOP(D), including conditional reload */
                start = 1 + ((h >> 7) & 7) + ((h >> 11) & 8);
                delayed = h & 0x8001;
                pred = (h & 0x8000) ? side + 1 : 0;
            } else if ((h & 0x1e) == 0x1e) { /* M3, figure E-5 */
                unsigned op = (h >> 5) & 3;
                unsigned dst = side + high + ((h >> 9) & 6);
                if (!da810_mul16(d, dst, op & 1 ? lhs >> 16 : lhs,
                                 op == 1 || op == 2 ? rhs >> 16 : rhs, header & (1u << 14))) {
                    return false;
                }
            } else if ((h & 0x40e) == 0x408) { /* L2c */
                uint32_t v;
                switch (((h >> 9) & 4) + ((h >> 5) & 3)) {
                case 0: v = lhs & rhs; break;
                case 1: v = lhs | rhs; break;
                case 2: v = lhs ^ rhs; break;
                case 3: v = lhs == rhs; break;
                case 4: v = (int32_t)lhs < (int32_t)rhs; break;
                case 5: v = (int32_t)lhs > (int32_t)rhs; break;
                case 6: v = lhs < rhs; break;
                default: v = lhs > rhs; break;
                }
                dest[count] = side + ((h >> 4) & 1);
                result[count++] = v;
            } else if ((h & 14) == 0) { /* L3, L3i */
                if (h & 1024) {
                    lhs = (h >> 13) - ((h >> 8) & 8);
                    if (!lhs) {
                        lhs = 8;
                    }
                }
                int64_t v = (int32_t)lhs;
                v += (h & 3072) == 2048 ? -(int64_t)(int32_t)rhs : (int32_t)rhs;
                dest[count] = target;
                result[count++] = !(h & 1024) && (header & (1u << 14)) ?
                                  da810_sat32(d, v, side >> 5) : (uint32_t)v;
            } else if (!(header & 0x8000) && (h & 14) == 10) { /* S3, S3i */
                dest[count] = target;
                if (h & 1024) {
                    /* S3i cst3 is non-linear (SPRUFE8B, Fig. F-23). */
                    static const uint8_t shift[] = {16, 1, 2, 3, 4, 5, 6, 8};
                    unsigned n = shift[h >> 13];
                    result[count++] = (h & 2048) ? (uint32_t)((int32_t)rhs >> n) : rhs << n;
                } else if (!(h & 2048) && (header & (1u << 14))) {
                    result[count++] = da810_sat32(d, (int64_t)(int32_t)lhs + (int32_t)rhs,
                                                  2 + (side >> 5));
                } else {
                    result[count++] = (h & 2048) ? lhs - rhs : lhs + rhs;
                }
            } else if ((h & 0x47e) == 0x62) { /* S2ext */
                unsigned width = (h & 2048) ? 8 : 16;
                dest[count] = side + high + (h >> 13);
                result[count++] = (h & 4096) ? r[src] & ((1u << width) - 1) :
                    (uint32_t)(width == 8 ? (int8_t)r[src] : (int16_t)r[src]);
            } else if ((h & 0x47e) == 0x462) { /* S2sh */
                unsigned n = lhs & 63;
                dest[count] = src;
                switch ((h >> 11) & 3) {
                case 0: result[count++] = n >= 32 ? 0 : r[src] << n; break;
                case 1: result[count++] = (int32_t)r[src] >> (n >= 32 ? 31 : n); break;
                case 2: result[count++] = n >= 32 ? 0 : r[src] >> n; break;
                default: return false;
                }
            } else if ((h & 0x1e) == 2 && (h & 96) != 96) {
                unsigned n = ((h >> 8) & 24) + (h >> 13);
                dest[count] = src;
                switch (h & 0x460) {
                case 0x000: dest[count] = side; result[count++] = (r[src] << n) >> 31; break;
                case 0x020: result[count++] = r[src] | (1u << n); break;
                case 0x040: result[count++] = r[src] & ~(1u << n); break;
                case 0x400: result[count++] = r[src] << n; break;
                case 0x420: result[count++] = (int32_t)r[src] >> n; break;
                case 0x440:
                    if (header & (1u << 14)) {
                        return false;
                    }
                    result[count++] = r[src] >> n;
                    break;
                }
            } else if ((h & 0x1e) == 0x12) { /* MVK unsigned byte */
                dest[count] = src;
                result[count++] = ((h >> 3) & 128) | (h & 96) | ((h >> 8) & 24) | (h >> 13);
            } else if ((h & 0x47e) == 0x426) { /* MVK */
                unsigned imm5 = ((h >> 8) & 24) + (h >> 13);
                dest[count] = side + high + ((h >> 7) & 7);
                result[count++] = (int32_t)(imm5 ^ 16) - 16;
            } else if ((h & 0x147e) == 0x1026) { /* LX1c */
                uint32_t v = (h >> 13) & 1;
                dest[count] = side + ((h >> 11) & 1);
                switch (h >> 14) {
                case 0: result[count++] = (int32_t)v < (int32_t)r[src]; break;
                case 1: result[count++] = (int32_t)v > (int32_t)r[src]; break;
                case 2: result[count++] = v < r[src]; break;
                default: result[count++] = v > r[src]; break;
                }
            } else if ((h & 0x1c66) == 0x1866) { /* LSDx1 */
                dest[count] = src;
                switch (h >> 13) {
                case 0: case 1: result[count++] = h >> 13; break;
                case 2: result[count++] = -r[src]; break;
                case 3: result[count++] = r[src] - 1; break;
                case 5: result[count++] = r[src] + 1; break;
                case 6: /* MVC Bn,ILC */
                    if ((h & 0x1e) != 14) {
                        return false;
                    }
                    d->control[13] = r[src | 32];
                    break;
                case 7: result[count++] = r[src] ^ 1; break;
                default: return false;
                }
            } else if ((h & 0x47e) == 0x42e || (h & 0x47e) == 0x436) {
                unsigned imm5 = ((h >> 8) & 24) + (h >> 13);
                dest[count] = src;
                if ((h & 16) && !side) {
                    da810_cross(&cross_reads, record, 47);
                }
                result[count++] = (h & 16) ? r[47] + 4 * imm5 : r[src] + imm5;
            } else if ((h & 0x1c7e) == 0xc76) {
                unsigned delta = 4 * (((h >> 5) & 24) + (h >> 13));
                dest[count] = 47;
                result[count++] = (h & 128) ? r[47] - delta : r[47] + delta;
            } else if ((h & 0x47e) == 0x2e || (h & 0x47e) == 0x36) {
                dest[count] = side + high + (h >> 13);
                result[count++] = (h & 2048) ? lhs - rhs : lhs + rhs;
            } else if ((h & 0x1c66) == 0x866) { /* predicated MVK */
                if (!!r[(h >> 15) * 32] != ((h >> 14) & 1)) {
                    dest[count] = side + high + ((h >> 7) & 7);
                    result[count++] = (h >> 13) & 1;
                }
            } else if ((h & 0x187e) == 0x6e) { /* BNOP Bn */
                if (d->due) {
                    return false;
                }
                if (clocks < 1 + (h >> 13)) {
                    clocks = 1 + (h >> 13);
                }
                d->branch = r[32 + ((h >> 7) & 15)];
                d->due = d->pipeline + 6;
            } else if ((h & 6) == 4) {
                protected_load |= (h & 8) && program && (header & (1u << 20));
                unsigned base = side + 4 + ((h >> 7) & 3);
                unsigned reg = ((h >> 7) & 32) + high + ((h >> 4) & 7);
                unsigned dsz = (header >> 16) & 7;
                unsigned size = 4;
                uint32_t addr = r[base], mask = UINT32_MAX;
                if ((h & 0x8c00) == 0x8c00) { /* stack-relative word */
                    addr = r[47] + 4 * (((h >> 5) & 28) + ((h >> 13) & 3));
                } else {
                    da810_address(&use_amr, record, base);
                    mask = da810_mask(d, base);
                    bool unaligned = false;
                    if (h & 512) {
                        unaligned = dsz == 6;
                        size = dsz == 4 || dsz == 6 ? 4 : (dsz & 2) ? 2 : 1;
                    } else if (dsz >= 4) {
                        size = 8;
                        unaligned = h & 16;
                        reg &= ~1u;
                    }
                    unsigned scale = size == 8 && unaligned ? 1 : size;
                    if (!(h & 1024)) {
                        addr += scale * ((h >> 13) + ((h >> 8) & 8));
                    } else if (!(h & 2048)) {
                        addr += scale * r[side + high + (h >> 13)];
                    } else {
                        unsigned delta = size * (1 + ((h >> 13) & 1));
                        if (record && !(h & 0x4000)) {
                            row->post = (Da810Post){base, reg, size, delta, !(h & 8), dsz & 1, !unaligned};
                        }
                        dest[count] = base;
                        result[count++] = da810_wrap(addr, (h & 0x4000) ? addr - delta : addr + delta, mask);
                        if (h & 0x4000) {
                            addr -= delta;
                        }
                    }
                    addr = da810_wrap(r[base], addr, mask);
                    if (!unaligned) {
                        addr &= ~(size - 1);
                    }
                }
                if (!da810_load_store(d, addr, mask, reg, size, !(h & 8), dsz & 1)) {
                    return false;
                }
            } else if ((h & 0x147e) == 0x26) { /* CMPEQ */
                dest[count] = side + ((h >> 11) & 1);
                result[count++] = r[side + high + ((h >> 7) & 7)] == (h >> 13);
            } else if ((h & 0x26) == 6) { /* MV */
                unsigned ext = (h >> 7) & 24;
                unsigned src = ((h >> 7) & 7) + ((h & 64) ? high : ext);
                dest[count] = side + (h >> 13) + ((h & 64) ? ext : high);
                if (h & 4096) {
                    da810_cross(&cross_reads, record, (side ^ 32) + src);
                }
                result[count++] = r[(side ^ ((h >> 7) & 32)) + src];
            } else if ((h & 0x87f) == 0x77) { /* stack push/pop */
                unsigned reg = ((h >> 7) & 15) + ((h >> 7) & 32);
                unsigned pair = h >> 15, bytes = (4u << pair) * (1 + ((h >> 13) & 1));
                bool pop = h & 0x4000;
                protected_load |= pop && program && (header & (1u << 20));
                uint32_t addr = r[47] + (pop ? bytes : 0);
                dest[count] = 47;
                result[count++] = pop ? addr : addr - bytes;
                if (!da810_load_store(d, addr, UINT32_MAX, reg, 4u << pair, !pop, false)) {
                    return false;
                }
            } else if ((header & 0x8000) && (h & 14) == 10) {
                if ((h & 0x3e) == 0x1a) { /* CALLP */
                    dest[count] = side + 3;
                    link = count++;
                    d->branch = fetch + ((int16_t)h >> 6) * 4;
                    d->due = d->pipeline + 6;
                    clocks = 6;
                } else { /* BNOP, signed 7-bit or unsigned 8-bit offset */
                    bool forward = (h >> 13) >= 6;
                    unsigned n = forward ? 6 : 1 + (h >> 13);
                    if (clocks < n) {
                        clocks = n;
                    }
                    da810_branch_delay(d);
                    if (!(h & 32) || !!r[side] != ((h >> 4) & 1)) {
                        int offset = forward ? (int)((h >> 6) & 255) : (int16_t)(h << 3) >> 9;
                        d->branch = fetch + offset * 2;
                        d->due = d->pipeline + 6;
                    }
                }
            } else {
                return false;
            }
            continue;
        }
