// The 2DG subset behind scanout.py: its list walk and pixel loops. No screen, record or art
// knowledge.
// Source copies are bit-exact. Blend rounding, polygon edges, line coverage, the
// pattern's bit order and both repeating fills' phase are estimates.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <unordered_map>
#include <vector>

using U = uint32_t;
using B = uint8_t;

// The SDK's indexed 320 × 200 mode uses non-square pixels on a 4:3 display.
extern "C" void scan_indexed(U *dst, const U *palette, const B *pixels) {
    U rgba[256];
    for (int i = 0; i < 256; ++i) {
        U c = palette[i];
        rgba[i] = 0xff000000u | ((c & 255) << 16) | (c & 0xff00) | ((c >> 16) & 255);
    }
    for (int y = 0; y < 480; ++y, dst += 800) {
        const B *row = pixels + 320 * (y * 200 / 480);
        std::fill_n(dst, 80, 0xff000000u);
        for (int x = 0; x < 320; ++x)
            dst[80 + x * 2] = dst[81 + x * 2] = rgba[row[x]];
        std::fill_n(dst + 720, 80, 0xff000000u);
    }
}

// 555 to RGBA bytes.
static U rgb(U v) {
    return 0xff000000u | ((v >> 7) & 248) | ((v << 6) & 0xf800) | ((v << 19) & 0xf80000);
}

// RGBA over the destination at opacity a.
static void mix(U *dst, U src, unsigned a) {
    if (a >= 252) { *dst = src; return; }
    if (!a) return;
    U out = 0xff000000u;
    for (int k = 0; k < 24; k += 8)
        out |= (((src >> k & 255) * a + (*dst >> k & 255) * (255 - a)) / 255) << k;
    *dst = out;
}

// Zero is a source's transparent key.
static void put(U *dst, U v, unsigned a) {
    if (v) mix(dst, rgb(v), a);
}

// Visit the on-screen part of a w by h rectangle at x, y. u and v count from its
// corner, so clipping never moves the source.
template <class Pixel>
static void clipped(U *fb, int fw, int fh, int x, int y, int w, int h, Pixel pixel) {
    for (int v = std::max(0, -y); v < std::min(h, fh - y); ++v)
        for (int u = std::max(0, -x); u < std::min(w, fw - x); ++u)
            pixel(fb + (y + v) * fw + x + u, u, v);
}

extern "C" {
// A 16-bit source, or one ink when pixels is null, with an optional opacity plane.
void scan_copy(U *fb, int fw, int fh, int x, int y, int w, int h, const B *pixels,
               unsigned ink, const B *opacity, int weight) {
    clipped(fb, fw, fh, x, y, w, h, [&](U *dst, int u, int v) {
        int i = v * w + u;
        put(dst, pixels ? pixels[2 * i] | (pixels[2 * i + 1] << 8) : ink,
            opacity ? opacity[i] : weight);
    });
}

// A repeated 16-bit tile.
void scan_tile(U *fb, int fw, int fh, int x, int y, int w, int h, const B *pixels, int pw,
               int ph, const B *mask = nullptr) {
    clipped(fb, fw, fh, x, y, w, h, [&](U *dst, int u, int v) {
        if (mask && !mask[dst - fb]) return;
        const B *src = pixels + 2 * ((v % ph) * pw + u % pw);
        put(dst, src[0] | (src[1] << 8), 255);
    });
}

// A one-bit plane, or a tile of it, in two colours. The low bit is the leftmost pixel.
void scan_bits(U *fb, int fw, int fh, int x, int y, int w, int h, const B *bits, int pw, int ph,
               unsigned ink, unsigned paper, int weight) {
    clipped(fb, fw, fh, x, y, w, h, [&](U *dst, int u, int v) {
        const B *row = bits + (v % ph) * (pw / 8);
        int i = u % pw;
        put(dst, row[i / 8] >> (i % 8) & 1 ? ink : paper, weight);
    });
}

// One colour, black included, optionally through the stencil.
void scan_fill(U *fb, const B *mask, int pitch, int x0, int y0, int x1, int y1, U color,
               int weight) {
    U ink = rgb(color);
    for (int y = y0; y <= y1; ++y)
        for (int x = x0; x <= x1; ++x)
            if (!mask || mask[y * pitch + x]) mix(fb + y * pitch + x, ink, weight);
}

// Even-odd fill into the stencil. A parcel can have hundreds of vertices.
void scan_polygon(B *mask, int w, int h, int n, const U *points) {
    auto x = [&](int i) { return int(int16_t(points[i] >> 16)); };
    auto y = [&](int i) { return int(int16_t(points[i])); };
    int y0 = h - 1, y1 = 0;
    for (int i = 0; i < n; ++i) {
        y0 = std::min(y0, y(i));
        y1 = std::max(y1, y(i));
    }
    std::vector<double> crossings(n);
    for (int v = std::max(0, y0); v <= std::min(h - 1, y1); ++v) {
        int count = 0;
        for (int a = 0; a < n; ++a) {
            int b = (a + 1) % n;
            if ((y(a) <= v) != (y(b) <= v))
                crossings[count++] = x(a) + double(v - y(a)) * (x(b) - x(a)) / (y(b) - y(a));
        }
        std::sort(crossings.begin(), crossings.begin() + count);
        for (int i = 0; i + 1 < count; i += 2) {
            int lo = std::max(0, int(std::nearbyint(crossings[i])));
            int hi = std::min(w - 1, int(std::nearbyint(crossings[i + 1])));
            for (int u = lo; u <= hi; ++u) mask[v * w + u] ^= 1;
        }
    }
}

void scan_line(U *fb, int w, int h, int n, const U *points, U color) {
    U ink = rgb(color);
    for (int i = 1; i < n; ++i) {
        int x = int16_t(points[i - 1] >> 16), y = int16_t(points[i - 1]);
        int tx = int16_t(points[i] >> 16), ty = int16_t(points[i]);
        int dx = std::abs(tx - x), dy = std::abs(ty - y), e = dx - dy;
        for (;;) {
            if (unsigned(x) < unsigned(w) && unsigned(y) < unsigned(h)) fb[y * w + x] = ink;
            if (x == tx && y == ty) break;
            int k = 2 * e;
            if (k > -dy) { e -= dy; x += x < tx ? 1 : -1; }
            if (k < dx) { e += dx; y += y < ty ? 1 : -1; }
        }
    }
}

// Perspective-correct triangles with a depth test, into a w by h window at x0, y0 of a 16-bit
// surface. A vertex is eight floats: its position, three it does not use here, then u and v. The
// matrix rows give clip X, Y, Z and W, and the viewport an offset and scale for each axis.
// Nearest sampling of RGB565 and RGB555 textures, written as 555. Lighting, filtering, sample rules
// and rounding have no hardware reference. Returns 0, or which input it refuses.
int scan_triangles(const float *src, U count, const float *matrix, const float *viewport,
                   const uint16_t *texture, U dimensions, int kind, int x0, int y0, int w, int h,
                   uint16_t *dst, float *zbuffer) {
    const int tw = dimensions >> 16, th = dimensions & 65535;
    if (!count || count > 65536 || w < 1 || h < 1 || w > 2048 || h > 2048 ||
        !((tw == 32 && th == 32 && kind == 2) || (tw == 256 && th == 256 && kind == 0) ||
          (tw == 64 && th == 32 && kind == 4)))
        return 1;
    auto dot = [](const float *row, const float *p) {
        return double(row[0]) * p[0] + double(row[1]) * p[1] + double(row[2]) * p[2] + row[3];
    };
    struct Vertex {
        double x, y, depth, rw, u, v;
    };
    for (U i = 0; i < count; ++i) {
        Vertex tri[3];
        for (auto &v : tri) {
            for (int j = 0; j < 8; ++j)
                if (!std::isfinite(src[j])) return 2;
            const double clip = dot(matrix + 12, src);
            if (!(clip > 0.00001)) return 3; // through the eye plane
            v.rw = 1 / clip;
            v.x = viewport[0] + dot(matrix, src) * viewport[1] * v.rw - x0;
            v.y = viewport[2] + dot(matrix + 4, src) * viewport[3] * v.rw - y0;
            v.depth = viewport[4] + dot(matrix + 8, src) * viewport[5] * v.rw;
            if (!(std::abs(v.x) < 8192 && std::abs(v.y) < 8192 && v.depth >= 0 && v.depth <= 1))
                return 4;
            if (!(src[6] >= 0 && src[6] <= (kind == 4 ? 65535 : 1) &&
                  src[7] >= 0 && src[7] <= 1)) return 5;
            v.u = src[6] * v.rw;
            v.v = src[7] * v.rw;
            src += 8;
        }
        const Vertex &a = tri[0], &b = tri[1], &c = tri[2];
        const double bx = b.x - a.x, by = b.y - a.y, cx = c.x - a.x, cy = c.y - a.y;
        const double det = bx * cy - cx * by;
        if (std::abs(det) < 1.e-9) continue;
        const int left = std::max(0, int(std::ceil(std::min({a.x, b.x, c.x}))));
        const int right = std::min(w - 1, int(std::floor(std::max({a.x, b.x, c.x}))));
        const int top = std::max(0, int(std::ceil(std::min({a.y, b.y, c.y}))));
        const int bottom = std::min(h - 1, int(std::floor(std::max({a.y, b.y, c.y}))));
        for (int y = top; y <= bottom; ++y)
            for (int x = left; x <= right; ++x) {
                const double b1 = ((x - a.x) * cy - (y - a.y) * cx) / det;
                const double c1 = (bx * (y - a.y) - by * (x - a.x)) / det;
                const double a1 = 1 - b1 - c1;
                if (a1 < -1e-8 || b1 < -1e-8 || c1 < -1e-8) continue;
                const int k = y * w + x;
                const float depth = float(a.depth * a1 + b.depth * b1 + c.depth * c1);
                if (depth >= zbuffer[k]) continue;
                const double q = a.rw * a1 + b.rw * b1 + c.rw * c1;
                const int u = int(tw * ((a.u * a1 + b.u * b1 + c.u * c1) / q));
                const int tx = kind == 4 ? u & (tw - 1) : std::clamp(u, 0, tw - 1);
                const int ty = std::clamp(int(th * ((a.v * a1 + b.v * b1 + c.v * c1) / q)), 0, th - 1);
                const uint16_t texel = texture[ty * tw + tx];
                if ((kind == 0 && !texel) || (kind == 4 && !(texel & 0x7fff))) continue;
                dst[k] = kind == 4 ? texel : uint16_t(((texel >> 1) & 0x7fe0) | (texel & 31));
                zbuffer[k] = depth;
            }
    }
    return 0;
}
}

// The 2DG list walk. Its addresses are emulated ones: memory holds len bytes of them from base,
// and they only become offsets into it after a range check.
namespace {
constexpr int W = 800, H = 480, PACKETS = 12000, DEPTH = 16, SIDE = 1024;
constexpr U JUMP = 0x28000000, CALL = 0x30000000, RETURN = 0x38000000, SYNC = 0x40000000,
            PADDING = 0x08000000,  // one word
            BLIT = 0xA2002800, BLIT_BLEND = 0xA2002802,  // 16-bit source
            BLIT_ALPHA = 0xAA00A902,  // 16-bit source with a per-pixel opacity plane
            BITS = 0xA1002800, BITS_BLEND = 0xA1002802,  // one-bit source
            PATTERN = 0x81002840,       // two colours from a repeating one-bit tile
            TILE = 0x82002840,          // a repeating 16-bit tile
            SURFACE_COPY = 0x82002100,  // an unscaled part of a 16-bit surface
            STRIP = 0xA2002900,  // a pitched source on a colour or opacity plane
            ROP = 0xA0002000,           // a fill with a raster operation
            GLYPH = 0xA8002000,         // one 16-bit ink through an 8-bit coverage plane
            CLEAR_STENCIL = 0xE0002020, POLYGON = 0xD0002038,
            STENCIL = 0x220,  // QUAD's stencil bits
            BLEND = 2,        // QUAD's and POLYLINE's blend bit
            WEIGHT = 0x88, ORIGIN = 0xD4,  // registers; ORIGIN is where a child canvas is
            OPAQUE = 252;

bool is_register(U cmd) {
    return cmd == 0x18000000 || cmd == 0x1800000A || cmd == 0x1800000B || cmd == 0x1800000E;
}
bool is_quad(U cmd) {
    return cmd == 0x80002000 || cmd == 0x80002002 || cmd == 0x80002220 || cmd == 0x80002222;
}
// Packets that only steer the walk or set registers.
bool steers(U cmd) {
    return cmd == PADDING || cmd == JUMP || cmd == CALL || cmd == RETURN || cmd == SYNC ||
           is_register(cmd);
}
// Points inline, or by address.
bool is_polyline(U cmd) { return (cmd & ~BLEND) == 0xB0002000 || (cmd & ~BLEND) == 0xB0002400; }

// scanout.py's REASONS words each refusal, in this order.
enum Reason {
    RAN, SHORT, OUTSIDE, NOT_ALIGNED_QUAD, OFF_SCREEN, NO_ALPHA_FILL, NO_SURFACE_FILL,
    NOT_ALIGNED_PACKET, NESTING, NO_CALL, SYNC_ARGUMENT, REGISTER_COUNT, IN_CHILD, ALPHA_FILL,
    RASTER, IN_ALPHA, IN_SURFACE, SURFACE_FILL, NO_REGISTER, COPY_LAYOUT, SOURCE_SIZE,
    PAST_PITCH, GLYPH_INK, ALPHA_LAYOUT, TILE_PHASE, EMPTY, BIT_PLANE, POLYGON_SIZE,
    POLYLINE_LAYOUT, UNKNOWN, UNTERMINATED
};
struct Refused {
    Reason reason;
};

int x_of(U word) { return int16_t(word >> 16); }
int y_of(U word) { return int16_t(word); }

// Wide road casings and their repeating one-bit centre strokes. Advance the phase even
// outside the canvas. Coverage at joins, the brush shape and dash phase are estimates.
void stroke(U *fb, int w, int h, int n, const U *points, U colors, int size, int opacity,
            const B *pattern = nullptr, int period = 0) {
    double phase = 0;
    const double radius = (size + 1) * 0.5;
    for (int i = 1; i < n; ++i) {
        const int ax = x_of(points[i - 1]), ay = y_of(points[i - 1]);
        const int bx = x_of(points[i]), by = y_of(points[i]);
        const double dx = bx - ax, dy = by - ay, length = std::hypot(dx, dy);
        const int x0 = std::max(0, std::min(ax, bx) - size / 2);
        const int y0 = std::max(0, std::min(ay, by) - size / 2);
        const int x1 = std::min(w - 1, std::max(ax, bx) + size / 2);
        const int y1 = std::min(h - 1, std::max(ay, by) + size / 2);
        for (int y = y0; y <= y1; ++y)
            for (int x = x0; x <= x1; ++x) {
                const double t = length ? std::clamp(((x - ax) * dx + (y - ay) * dy) /
                                                      (length * length), 0., 1.) : 0.;
                const double u = x - ax - t * dx, v = y - ay - t * dy;
                if (u * u + v * v > radius * radius) continue;
                U color = colors >> 16;
                if (pattern) {
                    const int bit = int(phase + t * length) % period;
                    if (!(pattern[bit >> 3] & (1 << (bit & 7)))) color = colors & 65535;
                }
                put(fb + y * w + x, color, opacity);
            }
        phase += length;
    }
}

struct Box {
    int x, y, w, h;
};
Box extents(U xextent, U yextent, U xy) {
    const int left = xextent >> 16, top = yextent >> 16;
    return {x_of(xy) - left, y_of(xy) - top, left + int(xextent & 65535) + 1,
            top + int(yextent & 65535) + 1};
}

struct Walk {
    const B *memory;
    int64_t len, base;
    int64_t *out;  // what a refusal's text names
    std::unordered_map<U, U> regs;
    int ox = 0, oy = 0;  // the child canvas
    std::vector<U> moved;
    std::vector<B> rows;
    int width = W, height = H;
    bool map = false;
    bool visible(const Box &b) {
        return b.x < width && b.y < height && b.x + b.w > 0 && b.y + b.h > 0;
    }
    // The video aperture, looked for only with `exposed`: a fill that keeps the destination, the
    // panel filled with 0x20, then a full-height black fill, all at the top level. Pixels of that
    // last fill keep a zero alpha until a later packet writes them. No kernel reads that alpha,
    // and finish() turns it into `exposed` and restores it.
    B *exposed = nullptr;
    int stage = 0, left = -1, right = -1;  // stage counts those fills, -1 once it is over

    [[noreturn]] void refuse(Reason reason, int64_t a = 0, int64_t b = 0, int64_t c = 0,
                             int64_t d = 0, int64_t e = 0) {
        const int64_t named[] = {a, b, c, d, e};
        std::memcpy(out, named, sizeof named);
        throw Refused{reason};
    }
    // The n bytes at address p.
    const B *data(int64_t p, int64_t n) {
        // DTD's 18 MiB asset bank mixes 29-bit list pointers with full texture addresses.
        if ((base == 0x18000000 || base == 0x1a000000) && p >= 0x58000000 && p < 0x5b200000)
            p -= 0x40000000;
        const int64_t at = p - base;
        if (at < 0 || n < 0) refuse(OUTSIDE, p, n);
        if (n > len || at > len - n) refuse(SHORT, p, n);
        return memory + at;
    }
    template <int N> std::array<U, N> words(int64_t p) {
        std::array<U, N> v;
        std::memcpy(v.data(), data(p, 4 * N), 4 * N);
        return v;
    }
    U word(int64_t p) { return words<1>(p)[0]; }
    U reg(U r) {
        const auto found = regs.find(r);
        if (found == regs.end()) refuse(NO_REGISTER, r);
        return found->second;
    }
    int weight(bool blend) {
        const auto found = regs.find(WEIGHT);
        return !blend || found == regs.end() ? OPAQUE : found->second & 255;
    }
    void sized(int64_t w, int64_t h) {
        if (!(0 < w && w <= SIDE && 0 < h && h <= SIDE)) refuse(SOURCE_SIZE, w, h);
    }
    // An axis-aligned quad's four vertices.
    Box corners(const U *v) {
        const U a = v[0], b = v[1], d = v[2], e = v[3];
        if (x_of(a) != x_of(e) || x_of(b) != x_of(d) || y_of(a) != y_of(b) || y_of(d) != y_of(e))
            refuse(NOT_ALIGNED_QUAD);
        return {x_of(a), y_of(a), x_of(d) - x_of(a) + 1, y_of(d) - y_of(a) + 1};
    }
    // n packed vertices at p, moved from the child canvas to the panel.
    const U *points(int64_t p, int n) {
        const B *raw = data(p, 4 * int64_t(n));
        moved.resize(n);
        std::memcpy(moved.data(), raw, 4 * size_t(n));
        if (ox || oy)
            for (U &v : moved) v = U((x_of(v) + ox) & 65535) << 16 | U((y_of(v) + oy) & 65535);
        return moved.data();
    }

    // One drawing packet, before it runs.
    void watch(U cmd, bool nested, int64_t pc) {
        if (nested || ox || oy || cmd != (stage ? 0x80002000 : ROP)) {
            stage = -1;
        } else if (!stage) {
            stage = word(pc + 4) == 0xAA ? 1 : -1;
        } else {
            const auto v = words<5>(pc + 4);
            const Box b = corners(&v[1]);
            if (stage == 1 && v[0] == 0x20 && !b.x && !b.y && b.w == width && b.h == height) {
                stage = 2;
            } else if (stage == 2 && !v[0] && !b.y && b.h == height && b.x >= 0 && b.w > 0 &&
                       b.x + b.w <= width) {
                left = b.x, right = b.x + b.w, stage = 3;  // open() once the fill has run
            } else {
                stage = -1;
            }
        }
    }
    void open(U *fb) {
        for (int y = 0; y < height; ++y)
            for (int x = left; x < right; ++x) reinterpret_cast<B *>(fb + y * width + x)[3] = 0;
        stage = -1;
    }
    void finish(U *fb) {
        if (left < 0) return;
        std::memset(exposed, 255, size_t(width) * height);
        for (int y = 0; y < height; ++y)
            for (int x = left; x < right; ++x) {
                B &a = reinterpret_cast<B *>(fb + y * width + x)[3];
                if (!a) exposed[y * width + x] = 0, a = 255;
            }
    }

    void run(U start, U end, bool alpha, int64_t surface, U *fb, B *mask,
             decltype(&scan_copy) copy) {
        std::vector<int64_t> stack;
        int fills = 0, solid_h = 0;
        U solid_color = 0;
        bool solid = false;  // an offscreen list's fill
        int64_t pc = start;
        // A 1600x1280 map canvas can call many more sublists than the
        // 800x480 menu (15,756 packets at the 200 m scale in central Riga).
        const int limit = map ? 65536 : PACKETS;
        for (int packet = 0; packet < limit; ++packet) {
            if (pc == int64_t(end) && stack.empty()) {
                if (alpha && fills != 1) refuse(NO_ALPHA_FILL);
                if (surface) {
                    if (!solid) refuse(NO_SURFACE_FILL);
                    out[0] = solid_h;
                    out[1] = solid_color;
                }
                return;
            }
            if (pc & 3) refuse(NOT_ALIGNED_PACKET, pc);
            const U cmd = word(pc);
            if (exposed && stage >= 0 && !steers(cmd)) watch(cmd, !stack.empty(), pc);
            if (cmd == PADDING) {
                pc += 4;
            } else if (cmd == JUMP) {
                pc = word(pc + 4);
            } else if (cmd == CALL) {
                if (int(stack.size()) == DEPTH) refuse(NESTING);
                stack.push_back(pc + 8);
                pc = word(pc + 4);
            } else if (cmd == RETURN) {
                if (stack.empty()) refuse(NO_CALL);
                pc = stack.back();
                stack.pop_back();
            } else if (cmd == SYNC) {
                // Zero, or the origin register to draw in a child canvas.
                const U arg = word(pc + 4);
                const auto origin = regs.find(ORIGIN);
                if (!map && arg && (origin == regs.end() || arg != origin->second)) refuse(SYNC_ARGUMENT);
                ox = x_of(arg), oy = y_of(arg);
                pc += 8;
            } else if (is_register(cmd)) {
                const U arg = word(pc + 4), extra = arg >> 16, first = arg & 65535;
                if (extra > 255) refuse(REGISTER_COUNT);
                const B *values = data(pc + 8, 4 * int64_t(extra + 1));
                for (U i = 0; i <= extra; ++i)
                    std::memcpy(&regs[first + 4 * i], values + 4 * i, 4);
                pc += 12 + 4 * extra;
            } else if (!map && (ox || oy) && !(is_quad(cmd) || cmd == CLEAR_STENCIL || cmd == POLYGON ||
                                       is_polyline(cmd))) {
                // Only these have been seen in a child canvas.
                refuse(IN_CHILD, cmd);
            } else if (cmd == ROP) {
                const auto [rop, color, ex, ey, xy] = words<5>(pc + 4);
                const Box b = extents(ex, ey, xy);
                if (alpha) {
                    const bool whole = b.x <= 0 && b.y <= 0 && b.x + b.w >= width && b.y + b.h >= height;
                    if (rop != 0xCC || color != (color & 255) * 0x101 || !whole)
                        refuse(ALPHA_FILL);
                    std::memset(mask, color & 255, size_t(width) * height);
                    ++fills;
                } else if (rop != 0xAA) {  // keeps the destination
                    refuse(RASTER, rop);
                }
                pc += 24;
            } else if (cmd == STRIP || (map && cmd == 0xA2002100)) {
                // The compass comes in five-row strips, one set for each plane.
                const auto [rop, source, ex, ey, xy] = words<5>(pc + 4);
                const Box b = extents(ex, ey, xy);
                const int sx = x_of(source), sy = y_of(source);
                const int64_t pitch = reg(0x58);
                if (rop != 0xcc || pitch > 2048 || sx < 0 || sx + b.w > pitch ||
                    sy < 0 || sy + b.h > 2048)
                    refuse(COPY_LAYOUT);
                const int bytes = alpha ? 1 : 2;
                const int64_t at = reg(0x4C) + bytes * (pitch * sy + sx);
                const int x = b.x + ox, y = b.y + oy;
                for (int i = 0; i < b.h; ++i) {
                    const B *row = data(at + bytes * pitch * i, bytes * b.w);
                    if (map) {
                        copy(fb, width, height, x, y + i, b.w, 1, row, 0, nullptr, OPAQUE);
                    } else if (!alpha) {
                        // RGB555 bit 15 selects the companion opacity plane.
                        // Leave that pixel's RGBA alpha clear until the DU flip.
                        // An opaque menu drawn later replaces both colour and tag.
                        clipped(fb, width, height, x, y + i, b.w, 1, [&](U *dst, int u, int) {
                            const U v = row[2 * u] | (row[2 * u + 1] << 8);
                            if (v) *dst = rgb(v) & (v & 0x8000 ? 0x00ffffff : 0xffffffff);
                        });
                    } else if (y + i >= 0 && y + i < height) {
                        const int l = std::max(0, x), r = std::min(width, x + b.w);
                        if (r > l) std::memcpy(mask + (y + i) * width + l, row + (l - x), r - l);
                    }
                }
                pc += 24;
            } else if (alpha) {
                refuse(IN_ALPHA, cmd);
            } else if (surface) {
                if (cmd != 0x80002000 || solid) refuse(IN_SURFACE, cmd);
                const auto v = words<5>(pc + 4);
                const Box b = corners(&v[1]);
                const int x = b.x + ox, y = b.y + oy;
                if (x || y || b.w != surface || !(0 < b.h && b.h <= SIDE) || v[0] > 65535)
                    refuse(SURFACE_FILL, b.w, b.h, x, y, surface);
                solid = true, solid_h = b.h, solid_color = v[0];
                pc += 24;
            } else if (cmd == SURFACE_COPY || cmd == 0x82002900) {
                const auto v = words<7>(pc + 4);
                const U source = v[0], extent = v[1], phase = v[2];
                const Box b = corners(&v[3]);
                const int sx = x_of(source), sy = y_of(source);
                const int64_t pitch = reg(0x58);
                if (phase || b.w != x_of(extent) || b.h != y_of(extent) || b.w <= 0 ||
                    b.h <= 0 || std::min(sx, sy) < 0)
                    refuse(COPY_LAYOUT);
                sized(pitch, int64_t(sy) + b.h);
                if (sx + b.w > pitch) refuse(PAST_PITCH);
                pc += 32;
                if (!visible(b)) continue;
                const int64_t at = reg(0x4C) + 2 * (pitch * sy + sx);
                rows.resize(size_t(2) * b.w * b.h);  // at most SIDE by SIDE, by the checks above
                for (int i = 0; i < b.h; ++i)
                    std::memcpy(&rows[size_t(2) * b.w * i], data(at + 2 * pitch * i, 2 * b.w),
                                size_t(2) * b.w);
                copy(fb, width, height, b.x, b.y, b.w, b.h, rows.data(), 0, nullptr, OPAQUE);
            } else if (cmd == BLIT || cmd == BLIT_BLEND || cmd == BLIT_ALPHA || cmd == GLYPH) {
                const auto [arg, src, ex, ey, xy] = words<5>(pc + 4);
                Box b = extents(ex, ey, xy);
                b.x += ox, b.y += oy;
                sized(b.w, b.h);
                pc += 24;
                if (!visible(b)) continue;
                const int64_t area = int64_t(b.w) * b.h;
                const B *pixels = nullptr, *coverage = nullptr;
                U ink = 0;
                if (cmd == GLYPH) {
                    if (arg > 65535) refuse(GLYPH_INK, arg);
                    ink = arg, coverage = data(src, area);
                } else if (cmd == BLIT_ALPHA) {
                    if (arg || src || U(b.w) != reg(0x58) || U(b.w) != reg(0x68))
                        refuse(ALPHA_LAYOUT);
                    pixels = data(reg(0x4C), 2 * area);
                    coverage = data(reg(0x64), area);
                } else {
                    if (arg != 0xCC) refuse(RASTER, arg);
                    pixels = data(src, 2 * area);
                }
                copy(fb, width, height, b.x, b.y, b.w, b.h, pixels, ink, coverage,
                     weight(cmd == BLIT_BLEND));
            } else if (map && cmd == 0x82002800) {
                const auto v = words<7>(pc + 4);
                const Box b = corners(&v[3]);
                const int w = v[1] >> 16, h = v[1] & 65535;
                sized(w, h);
                const int dx = b.w < 1 ? -1 : 1, dy = b.h < 1 ? -1 : 1;
                if (v[2] || b.w - 1 != dx * (w - 1) || b.h - 1 != dy * (h - 1))
                    refuse(COPY_LAYOUT);
                const B *pixels = data(v[0], 2 * w * h);
                for (int j = 0; j < h; ++j) {
                    const int y = b.y + oy + j * dy;
                    if (y < 0 || y >= height) continue;
                    for (int i = 0; i < w; ++i) {
                        const int x = b.x + ox + i * dx;
                        if (x < 0 || x >= width) continue;
                        const B *texel = pixels + 2 * (j * w + i);
                        put(fb + y * width + x, texel[0] | (texel[1] << 8), OPAQUE);
                    }
                }
                pc += 32;
            } else if (cmd == BITS || cmd == BITS_BLEND || cmd == PATTERN || cmd == TILE ||
                       (map && cmd == (TILE | STENCIL))) {
                U colors = 0, src;
                Box b;
                int pw, ph;
                if (cmd == BITS || cmd == BITS_BLEND) {
                    const auto v = words<6>(pc + 4);
                    if (v[0] != 0xCC) refuse(RASTER, v[0]);
                    colors = v[1], src = v[2];
                    b = extents(v[3], v[4], v[5]);
                    pw = b.w, ph = b.h;
                    pc += 28;
                } else {
                    // A pattern has its two colours first.
                    const int n = cmd == PATTERN ? 8 : 7;
                    std::array<U, 8> v{};
                    std::memcpy(&v[8 - n], data(pc + 4, 4 * n), 4 * n);
                    colors = v[0], src = v[1];
                    const U tile = v[2], phase = v[3];
                    if (phase) refuse(TILE_PHASE);
                    b = corners(&v[4]);
                    pw = tile >> 16, ph = tile & 65535;
                    if (b.w <= 0 || b.h <= 0) refuse(EMPTY, b.w, b.h);
                    pc += 4 + 4 * n;
                }
                sized(pw, ph);
                b.x += ox, b.y += oy;
                const bool tile = cmd == TILE || cmd == (TILE | STENCIL);
                if (!tile && pw % 8) refuse(BIT_PLANE, pw, ph);
                if (!visible(b)) continue;
                if (tile)
                    scan_tile(fb, width, height, b.x, b.y, b.w, b.h, data(src, 2 * int64_t(pw) * ph), pw,
                              ph, (cmd & STENCIL) ? mask : nullptr);
                else
                    scan_bits(fb, width, height, b.x, b.y, b.w, b.h, data(src, int64_t(pw / 8) * ph), pw,
                              ph, colors >> 16, colors & 65535, weight(cmd == BITS_BLEND));
            } else if (is_quad(cmd)) {
                const auto v = words<5>(pc + 4);
                Box b = corners(&v[1]);
                b.x += ox, b.y += oy;
                // The device clips fills. The guest draws bars past the screen edge.
                const int x0 = std::max(b.x, 0), y0 = std::max(b.y, 0);
                const int x1 = std::min(b.x + b.w, width) - 1, y1 = std::min(b.y + b.h, height) - 1;
                if (x0 <= x1 && y0 <= y1)
                    scan_fill(fb, cmd & STENCIL ? mask : nullptr, width, x0, y0, x1, y1, v[0],
                              weight(cmd & BLEND));
                if (stage == 3) open(fb);
                pc += 24;
            } else if (cmd == CLEAR_STENCIL) {
                const U *p = points(pc + 4, 2);
                const int x0 = x_of(p[0]), y0 = y_of(p[0]);
                const int w = x_of(p[1]) - x0 + 1, h = y_of(p[1]) - y0 + 1;
                if (w <= 0 || h <= 0 || (!map && (w > width - x0 || h > height - y0 ||
                                                     x0 < 0 || y0 < 0)))
                    refuse(OFF_SCREEN, x0, y0, w, h);
                const int left = std::max(0, x0), right = std::min(width, x0 + w);
                if (right > left)
                    for (int y = std::max(0, y0); y < std::min(y0 + h, height); ++y)
                        std::memset(mask + y * width + left, 0, right - left);
                pc += 12;
            } else if (cmd == POLYGON) {
                const int n = word(pc + 4) & 65535;
                if (n < 3) refuse(POLYGON_SIZE, n);
                scan_polygon(mask, width, height, n, points(pc + 16, n));
                pc += 16 + 4 * n;
            } else if (map && (cmd & ~BLEND) == 0xB1002840) {
                const auto [colors, src, tile, count, size] = words<5>(pc + 4);
                const int period = tile >> 16;
                if (!(count && count <= 65535 && period && period <= SIDE && (tile & 65535) == 1 &&
                      size <= 64)) refuse(POLYLINE_LAYOUT);
                stroke(fb, width, height, count, points(pc + 24, count), colors, size,
                       weight(cmd & BLEND), data(src, (period + 7) / 8), period);
                pc += 24 + 4 * count;
            } else if (map && cmd == 0xB3002402) {
                // Edges of the tiled polygon reference the same vertices as its stencil.
                const auto [info, source] = words<2>(pc + 4);
                const int n = info & 65535;
                if (!n) refuse(POLYLINE_LAYOUT);
                stroke(fb, width, height, n, points(source, n), info, 0, weight(true));
                pc += 12;
            } else if (is_polyline(cmd)) {
                const auto [info, line_width] = words<2>(pc + 4);
                const int n = info & 65535;
                if (!n || line_width > 64 ||
                    (!map && (line_width || weight(cmd & BLEND) != OPAQUE)))
                    refuse(POLYLINE_LAYOUT);
                const bool by_address = (cmd & ~BLEND) == 0xB0002400;
                const int64_t at = by_address ? word(pc + 12) : pc + 12;
                if (line_width || weight(cmd & BLEND) != OPAQUE)
                    stroke(fb, width, height, n, points(at, n), info, line_width, weight(cmd & BLEND));
                else
                    scan_line(fb, width, height, n, points(at, n), info >> 16);
                pc += by_address ? 16 : 12 + 4 * n;
            } else {
                refuse(UNKNOWN, cmd, pc);
            }
        }
        refuse(UNTERMINATED);
    }
};
}  // namespace

extern "C" {
// Run the list from start to end into fb and mask, which only a colour list clears first.
// alpha draws opacity into mask. surface is the pitch of an offscreen list, whose fill's
// height and colour come back in out. Returns 0, or the Reason it stopped, with what that names
// in out's five places. copy stands in for scan_copy, for a check that watches the copies.
// A colour list with exposed, W*H bytes, also looks for the video aperture: out gets its left
// and right, or -1, and with one exposed gets 0 where it stays uncovered and 255 elsewhere.
int scan_list(const B *memory, int64_t len, U base, U start, U end, int alpha, int64_t surface,
              U *fb, B *mask, int64_t *out, decltype(&scan_copy) copy, B *exposed) {
    if (!alpha && !surface) {
        std::memset(fb, 0, size_t(W) * H * 4);
        std::memset(mask, 0, size_t(W) * H);
    }
    Walk walk{memory, len, base, out, {}, 0, 0, {}, {}};
    walk.exposed = alpha || surface ? nullptr : exposed;
    try {
        walk.run(start, end, alpha, surface, fb, mask, copy ? copy : scan_copy);
    } catch (const Refused &refused) {
        walk.finish(fb);
        return refused.reason;
    }
    walk.finish(fb);
    if (walk.exposed) out[0] = walk.left, out[1] = walk.right;
    return RAN;
}

// Map lists draw into the graphics RAM seen by the next 2DG copy.
// Keep the same list walker and pixel kernels as the menu layer.
int scan_map(B *memory, int64_t len, U base, U start, U end, U target,
             int width, int height, U *fb, B *mask, int64_t *out) {
    if (width <= 0 || width > 1600 || height <= 0 || height > 1280 ||
        target < base || (target & 1) || target - base + int64_t(width) * height * 2 > len)
        return OUTSIDE;
    auto *pixels = reinterpret_cast<uint16_t *>(memory + (target - base));
    for (int i = 0; i < width * height; ++i) fb[i] = rgb(pixels[i]);
    Walk walk{memory, len, base, out, {}, 0, 0, {}, {}};
    walk.width = width;
    walk.height = height;
    walk.map = true;
    try {
        walk.run(start, end, false, 0, fb, mask, scan_copy);
    } catch (const Refused &refused) {
        return refused.reason;
    }
    for (int i = 0; i < width * height; ++i) {
        U v = fb[i];
        pixels[i] = uint16_t(((v & 248) << 7) | ((v & 0xf800) >> 6) | ((v & 0xf80000) >> 19));
    }
    return RAN;
}
}

// Layer 4 lies behind the menu. The ECE application clears the map opening
// to zero and uses 0x20 for opaque near-black pixels in the controls.
extern "C" void scan_compose(U *dst, const U *menu, const uint16_t *layer, int stride,
                             const B *opacity) {
    for (int y = 0; y < H; ++y)
        for (int x = 0; x < W; ++x) {
            U ink = menu[y * W + x];
            U pixel = rgb(layer[y * stride + x]);
            // The compass strips are inset. Pixel zero retains the layer's
            // uniform alpha fill, also used to fade the controls while panning.
            if (ink & 0x00ffffff)
                mix(&pixel, ink, ink >> 24 ? opacity[0] : opacity[y * W + x]);
            dst[y * W + x] = pixel;
        }
}
