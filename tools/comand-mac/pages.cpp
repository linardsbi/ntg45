// Native LZX page decompressor for Windows CE execute-in-place modules.
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <vector>

static uint32_t u24le(const uint8_t *p) {
    return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16);
}
static uint32_t u32le(const uint8_t *p) {
    return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) |
           (uint32_t(p[3]) << 24);
}

struct Stream {
    const uint8_t *b;
    size_t len;
    size_t pos;
    uint64_t value;
    int left;

    Stream(const uint8_t *src, size_t srclen, size_t start = 0)
        : b(src), len(srclen), pos(start), value(0), left(0) {}

    uint32_t read(int n) {
        while (left < n) {
            if (pos + 2 > len)
                throw std::runtime_error("truncated LZX block");
            value = (value << 16) | uint32_t(b[pos]) | (uint32_t(b[pos + 1]) << 8);
            pos += 2;
            left += 16;
        }
        left -= n;
        uint32_t v = uint32_t(value >> left);
        value &= (uint64_t(1) << left) - 1;
        return v;
    }
};

// Canonical Huffman decoder that reads one bit at a time, with a separate symbol table for each length.
struct Decoder {
    struct Level {
        uint32_t first = 0;
        std::vector<int> names;
    };
    std::vector<Level> levels; // indexed 1..max_bits
    int max_bits = 0;

    void build(const int *lengths, int n) {
        max_bits = 0;
        for (int i = 0; i < n; i++)
            if (lengths[i] > max_bits)
                max_bits = lengths[i];
        if (!max_bits)
            return;
        levels.assign(max_bits + 1, Level{});
        uint32_t first = 0;
        for (int b = 1; b <= max_bits; b++) {
            levels[b].first = first;
            for (int i = 0; i < n; i++)
                if (lengths[i] == b)
                    levels[b].names.push_back(i);
            first = (first + uint32_t(levels[b].names.size())) * 2;
            if (first > (2u << b))
                throw std::runtime_error("invalid Huffman tree");
        }
    }

    int symbol(Stream &s) const {
        uint32_t code = 0;
        for (int b = 1; b <= max_bits; b++) {
            code = code * 2 + s.read(1);
            const auto &lvl = levels[b];
            if (code >= lvl.first && code < lvl.first + uint32_t(lvl.names.size()))
                return lvl.names[code - lvl.first];
        }
        throw std::runtime_error("missing Huffman symbol");
    }
};

// Tree lengths are deltas computed modulo 17.
static int mod17(int a, int b) { return ((a - b) % 17 + 17) % 17; }

static void update_tree(Stream &s, int *lengths, int start, int end) {
    int pre[20];
    for (int i = 0; i < 20; i++)
        pre[i] = int(s.read(4));
    Decoder number;
    number.build(pre, 20);
    while (start < end) {
        int t = number.symbol(s);
        int run = 1, n = 0;
        if (t == 17) {
            run = int(s.read(4)) + 4;
            n = 0;
        } else if (t == 18) {
            run = int(s.read(5)) + 20;
            n = 0;
        } else if (t == 19) {
            run = int(s.read(1)) + 4;
            n = mod17(lengths[start], number.symbol(s));
        } else {
            n = mod17(lengths[start], t);
        }
        if (start + run > end)
            throw std::runtime_error("invalid tree run");
        for (int j = 0; j < run; j++)
            lengths[start + j] = n;
        start += run;
    }
}

static void decompress_lzx(const uint8_t *src, size_t srclen, uint8_t *out, size_t length) {
    Stream bits(src, srclen);
    uint32_t transform = bits.read(1) ? bits.read(32) : 0;

    size_t out_pos = 0;
    uint32_t last[3] = {1, 1, 1};
    constexpr int ml_size = 256 + 8 * 32; // 32 distance slots per CE page
    std::vector<int> ml(ml_size, 0);
    std::vector<int> ll(249, 0);

    while (out_pos < length) {
        int kind = int(bits.read(3));
        uint32_t block_size = bits.read(24);
        size_t end = out_pos + block_size;

        if (!block_size || end > length || (kind != 1 && kind != 2 && kind != 3))
            throw std::runtime_error("invalid block");

        if (kind == 3) {
            // Uncompressed block: align to 16-bit boundary, read LRU, copy data.
            if (bits.left == 0)
                bits.read(16);
            bits.left = 0;
            bits.value = 0;
            if (bits.pos + 12 > srclen)
                throw std::runtime_error("truncated uncompressed block");
            last[0] = u32le(src + bits.pos);
            last[1] = u32le(src + bits.pos + 4);
            last[2] = u32le(src + bits.pos + 8);
            bits.pos += 12;
            if (bits.pos + block_size > srclen)
                throw std::runtime_error("truncated uncompressed data");
            std::memcpy(out + out_pos, src + bits.pos, block_size);
            bits.pos += block_size + (block_size % 2);
            out_pos = end;
            continue;
        }

        Decoder aligned;
        if (kind == 2) {
            int alens[8];
            for (int i = 0; i < 8; i++)
                alens[i] = int(bits.read(3));
            aligned.build(alens, 8);
        }

        update_tree(bits, ml.data(), 0, 256);
        update_tree(bits, ml.data(), 256, ml_size);
        update_tree(bits, ll.data(), 0, 249);

        Decoder main_dec, extra_dec;
        main_dec.build(ml.data(), ml_size);
        extra_dec.build(ll.data(), 249);

        while (out_pos < end) {
            int sym = main_dec.symbol(bits);
            if (sym < 256) {
                out[out_pos++] = uint8_t(sym);
                continue;
            }
            int slot = (sym - 256) / 8;
            int n = (sym - 256) % 8 + 2;
            if (n == 9)
                n += extra_dec.symbol(bits);

            uint32_t dist;
            if (slot < 3) {
                dist = last[slot];
                last[slot] = last[0];
                last[0] = dist;
            } else {
                int width = slot / 2 - 1;
                dist = uint32_t((2 + (slot & 1)) << width) - 2;
                if (kind == 2 && width >= 3) {
                    dist += uint32_t(bits.read(width - 3)) << 3;
                    dist += uint32_t(aligned.symbol(bits));
                } else {
                    dist += bits.read(width);
                }
                last[2] = last[1];
                last[1] = last[0];
                last[0] = dist;
            }

            if (dist == 0 || dist > out_pos || out_pos + size_t(n) > end)
                throw std::runtime_error("invalid match");

            size_t copy_from = out_pos - dist;
            if (size_t(n) <= dist) {
                std::memcpy(out + out_pos, out + copy_from, n);
            } else {
                // Overlapping run: repeat pattern
                for (int j = 0; j < n; j++)
                    out[out_pos + j] = out[copy_from + j % dist];
            }
            out_pos += n;
        }
    }

    // E8 call-address fixup transform.
    if (transform && length > 10) {
        size_t ix = 0;
        while (ix + 10 < length) {
            if (out[ix] == 0xE8u) {
                int32_t x;
                std::memcpy(&x, out + ix + 1, 4);
                if (x >= -int32_t(ix) && int64_t(x) < transform) {
                    uint32_t fixed = x >= 0 ? uint32_t(x) - uint32_t(ix) : uint32_t(x) + transform;
                    std::memcpy(out + ix + 1, &fixed, 4);
                }
                ix += 5;
            } else {
                ix += 1;
            }
        }
    }
}

// Expand into a buffer sized from the 24-bit length in the CE page table.
extern "C" int ce_expand(const uint8_t *src, size_t srclen, uint8_t *out, size_t length) {
    try {
        if (srclen < 3 || u24le(src) != length)
            return 1;
        uint32_t pages = (length + 4095) / 4096;
        size_t pos = size_t(pages + 1) * 3;
        if (pos > srclen)
            return 1;

        size_t out_pos = 0;
        for (uint32_t i = 1; i <= pages; i++) {
            uint32_t nextpos = u24le(src + i * 3);
            if (nextpos < pos || nextpos > srclen)
                return 1;
            size_t wanted = std::min(size_t(4096), size_t(length) - out_pos);
            size_t page_size = nextpos - pos;

            if (page_size == wanted) {
                std::memcpy(out + out_pos, src + pos, wanted);
            } else if (page_size == 0) {
                std::memset(out + out_pos, 0, wanted);
            } else {
                const uint8_t *page = src + pos;
                if (page_size < 16)
                    return 1;
                uint32_t h = u32le(page);
                uint32_t total = u32le(page + 4);
                uint32_t packed = u32le(page + 8);
                uint32_t unpacked = u32le(page + 12);
                if (h != 16 || total != uint32_t(wanted) || packed != page_size - 16 ||
                    unpacked != total)
                    return 1;
                decompress_lzx(page + 16, packed, out + out_pos, wanted);
            }
            out_pos += wanted;
            pos = nextpos;
        }
        return out_pos == length ? 0 : 1;
    } catch (const std::exception &) {
        return 1;
    }
}
