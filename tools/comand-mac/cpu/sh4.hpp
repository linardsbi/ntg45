// Little-endian SH-4 user-mode interpreter. One guest instruction per step().
//
// Contract:
//  - step() returns false for unsupported/privileged/slot-illegal instructions and
//    leaves pc and all state untouched (delayed stays true if it was a delay slot).
//  - Bus may throw. All bus reads of an instruction happen before any state change,
//    and registers change only after a write succeeds, so a throw leaves CPU state
//    intact. Only SZ=1 FMOV stores do two writes; the first may land before a fault.
//  - Alignment and address checks are the Bus's job (SH-4 faults on misaligned access).
//  - fr[] is always the current front bank and xf[] the back bank; FRCHG and
//    LDS FPSCR swap their contents when FPSCR.FR flips.
#pragma once

#include <cmath>
#include <cstdint>
#include <cstring>
#include <utility>

namespace sh4 {

struct Cpu {
    std::uint32_t r[16] = {};
    std::uint32_t pc = 0, pr = 0, sr = 0, gbr = 0, mach = 0, macl = 0;
    std::uint32_t fpul = 0, fpscr = 0;
    std::uint32_t fr[16] = {}, xf[16] = {};
    bool delayed = false;
    std::uint32_t target = 0;

    static constexpr std::uint32_t T = 1u, S = 2u, Q = 0x100u, M = 0x200u, FD = 0x8000u;
    static constexpr std::uint32_t FPSCR_DN = 1u << 18, FPSCR_PR = 1u << 19,
                                   FPSCR_SZ = 1u << 20, FPSCR_FR = 1u << 21;

    template <class Bus>
    bool step(Bus& bus) {
        return step(bus, bus.read16(pc));
    }

    // For a caller that has already fetched the instruction at pc.
    template <class Bus>
    bool step(Bus& bus, std::uint16_t op) {
        const bool slot = delayed;
        bool branch = false;
        std::uint32_t dest = 0;
        if (!execute(bus, op, slot, branch, dest)) return false;
        if (slot) {
            delayed = false;
            pc = target;
        } else {
            pc += 2;
            if (branch) {
                delayed = true;
                target = dest;
            }
        }
        return true;
    }

private:
    using u8 = std::uint8_t;
    using u16 = std::uint16_t;
    using u32 = std::uint32_t;
    using u64 = std::uint64_t;
    using i8 = std::int8_t;
    using i16 = std::int16_t;
    using i32 = std::int32_t;
    using i64 = std::int64_t;

    static u32 sx8(u32 v) { return static_cast<u32>(static_cast<i32>(static_cast<i8>(v))); }
    static u32 sx16(u32 v) { return static_cast<u32>(static_cast<i32>(static_cast<i16>(v))); }
    static i64 s32(u32 v) { return static_cast<i32>(v); }
    void set_t(bool v) { sr = (sr & ~T) | (v ? T : 0u); }
    u64 mac() const { return (static_cast<u64>(mach) << 32) | macl; }
    void set_mac(u64 v) {
        mach = static_cast<u32>(v >> 32);
        macl = static_cast<u32>(v);
    }
    void set_fpscr(u32 v) {
        v &= 0x003FFFFFu;
        if ((v ^ fpscr) & FPSCR_FR)
            for (int i = 0; i < 16; ++i) std::swap(fr[i], xf[i]);
        fpscr = v;
    }

    template <class Bus>
    bool execute(Bus& bus, u16 op, bool slot, bool& branch, u32& dest) {
        const u32 n = (op >> 8) & 15, m = (op >> 4) & 15;
        const u32 d4 = op & 15, imm = op & 255;
        u32& rn = r[n];
        const u32 rm = r[m];

        // Delayed branch; illegal inside a delay slot.
        auto jump = [&](u32 to) {
            branch = true;
            dest = to;
        };

        switch (op >> 12) {
        case 0x0:
            switch (op & 15) {
            case 0x2:
                if (m != 1) return false;
                rn = gbr;
                return true;
            case 0x3:
                switch (m) {
                case 0x0: {  // BSRF
                    if (slot) return false;
                    const u32 to = pc + 4 + rn;
                    pr = pc + 4;
                    jump(to);
                    return true;
                }
                case 0x2:  // BRAF
                    if (slot) return false;
                    jump(pc + 4 + rn);
                    return true;
                case 0x8:  // PREF (store-queue flush is not modelled)
                    return (rn & 0xFC000000u) != 0xE0000000u;
                case 0x9: case 0xA: case 0xB:  // OCBI/OCBP/OCBWB
                    return true;
                case 0xC:  // MOVCA.L
                    bus.write32(rn, r[0]);
                    return true;
                default: return false;
                }
            case 0x4: bus.write8(rn + r[0], static_cast<u8>(rm)); return true;
            case 0x5: bus.write16(rn + r[0], static_cast<u16>(rm)); return true;
            case 0x6: bus.write32(rn + r[0], rm); return true;
            case 0x7: macl = rn * rm; return true;
            case 0x8:
                switch (op) {
                case 0x0008: set_t(false); return true;
                case 0x0018: set_t(true); return true;
                case 0x0028: mach = macl = 0; return true;
                case 0x0048: sr &= ~S; return true;
                case 0x0058: sr |= S; return true;
                default: return false;
                }
            case 0x9:
                if (op == 0x0009) return true;                              // NOP
                if (op == 0x0019) { sr &= ~(M | Q | T); return true; }      // DIV0U
                if (m == 2) { rn = sr & T; return true; }                   // MOVT
                return false;
            case 0xA:
                switch (m) {
                case 0x0: rn = mach; return true;
                case 0x1: rn = macl; return true;
                case 0x2: rn = pr; return true;
                case 0x5: if (sr & FD) return false; rn = fpul; return true;
                case 0x6: if (sr & FD) return false; rn = fpscr; return true;
                default: return false;
                }
            case 0xB:
                if (op != 0x000B || slot) return false;  // RTS
                jump(pr);
                return true;
            case 0xC: rn = sx8(bus.read8(rm + r[0])); return true;
            case 0xD: rn = sx16(bus.read16(rm + r[0])); return true;
            case 0xE: rn = bus.read32(rm + r[0]); return true;
            case 0xF: {  // MAC.L
                const u32 a = bus.read32(rn);
                const u32 b = bus.read32(n == m ? rn + 4 : rm);
                rn += 4;
                r[m] += 4;
                const i64 product = s32(a) * s32(b);
                const u64 sum = mac() + static_cast<u64>(product);
                if (sr & S) {
                    constexpr i64 hi = 0x00007FFFFFFFFFFFll, lo = -hi - 1;
                    i64 v = static_cast<i64>(sum);
                    const i64 before = static_cast<i64>(mac());
                    if (((before ^ v) & (product ^ v)) < 0) v = product < 0 ? lo : hi;
                    else if (v > hi) v = hi;
                    else if (v < lo) v = lo;
                    set_mac(static_cast<u64>(v));
                } else {
                    set_mac(sum);
                }
                return true;
            }
            default: return false;
            }
        case 0x1: bus.write32(rn + d4 * 4, rm); return true;
        case 0x2:
            switch (op & 15) {
            case 0x0: bus.write8(rn, static_cast<u8>(rm)); return true;
            case 0x1: bus.write16(rn, static_cast<u16>(rm)); return true;
            case 0x2: bus.write32(rn, rm); return true;
            case 0x4: bus.write8(rn - 1, static_cast<u8>(rm)); rn -= 1; return true;
            case 0x5: bus.write16(rn - 2, static_cast<u16>(rm)); rn -= 2; return true;
            case 0x6: bus.write32(rn - 4, rm); rn -= 4; return true;
            case 0x7: {  // DIV0S
                const u32 q = rn >> 31, mm = rm >> 31;
                sr = (sr & ~(Q | M | T)) | (q ? Q : 0) | (mm ? M : 0) | (q ^ mm);
                return true;
            }
            case 0x8: set_t((rn & rm) == 0); return true;
            case 0x9: rn &= rm; return true;
            case 0xA: rn ^= rm; return true;
            case 0xB: rn |= rm; return true;
            case 0xC: {  // CMP/STR
                const u32 x = rn ^ rm;
                set_t(!(x & 0xFF000000u) || !(x & 0x00FF0000u) || !(x & 0x0000FF00u) || !(x & 0xFFu));
                return true;
            }
            case 0xD: rn = (rn >> 16) | (rm << 16); return true;
            case 0xE: macl = (rn & 0xFFFFu) * (rm & 0xFFFFu); return true;
            case 0xF: macl = sx16(rn) * sx16(rm); return true;
            default: return false;
            }
        case 0x3:
            switch (op & 15) {
            case 0x0: set_t(rn == rm); return true;
            case 0x2: set_t(rn >= rm); return true;
            case 0x3: set_t(static_cast<i32>(rn) >= static_cast<i32>(rm)); return true;
            case 0x4: {  // DIV1
                const u32 old_q = (sr & Q) != 0, mm = (sr & M) != 0;
                const u32 msb = rn >> 31;
                const u32 shifted = (rn << 1) | (sr & T);
                const u32 divisor = rm;
                const bool sub = old_q == mm;
                const u32 result = sub ? shifted - divisor : shifted + divisor;
                const u32 carry = sub ? result > shifted : result < shifted;
                const u32 q = msb ^ mm ^ carry;
                rn = result;
                sr = (sr & ~(Q | T)) | (q ? Q : 0) | (q == mm ? T : 0);
                return true;
            }
            case 0x5: set_mac(static_cast<u64>(rn) * rm); return true;
            case 0x6: set_t(rn > rm); return true;
            case 0x7: set_t(static_cast<i32>(rn) > static_cast<i32>(rm)); return true;
            case 0x8: rn -= rm; return true;
            case 0xA: {  // SUBC
                const u64 v = static_cast<u64>(rn) - rm - (sr & T);
                rn = static_cast<u32>(v);
                set_t((v >> 32) != 0);
                return true;
            }
            case 0xB: {  // SUBV
                const i64 v = s32(rn) - s32(rm);
                rn = static_cast<u32>(v);
                set_t(v != s32(rn));
                return true;
            }
            case 0xC: rn += rm; return true;
            case 0xD: set_mac(static_cast<u64>(s32(rn) * s32(rm))); return true;
            case 0xE: {  // ADDC
                const u64 v = static_cast<u64>(rn) + rm + (sr & T);
                rn = static_cast<u32>(v);
                set_t((v >> 32) != 0);
                return true;
            }
            case 0xF: {  // ADDV
                const i64 v = s32(rn) + s32(rm);
                rn = static_cast<u32>(v);
                set_t(v != s32(rn));
                return true;
            }
            default: return false;
            }
        case 0x4:
            switch (op & 15) {
            case 0xC:  // SHAD
            case 0xD: {  // SHLD
                const bool arithmetic = (op & 15) == 0xC;
                const u32 amount = rm & 31;
                if (!(rm >> 31))
                    rn <<= amount;
                else if (amount)
                    rn = arithmetic ? static_cast<u32>(static_cast<i32>(rn) >> (32 - amount))
                                    : rn >> (32 - amount);
                else
                    rn = arithmetic && (rn >> 31) ? 0xFFFFFFFFu : 0u;
                return true;
            }
            case 0xF: {  // MAC.W
                const u32 a = bus.read16(rn);
                const u32 b = bus.read16(n == m ? rn + 2 : rm);
                rn += 2;
                r[m] += 2;
                const i64 product = static_cast<i64>(static_cast<i16>(a)) * static_cast<i16>(b);
                if (sr & S) {
                    i64 v = s32(macl) + product;
                    if (v > 0x7FFFFFFFll) { v = 0x7FFFFFFFll; mach |= 1; }
                    else if (v < -0x80000000ll) { v = -0x80000000ll; mach |= 1; }
                    macl = static_cast<u32>(v);
                } else {
                    set_mac(mac() + static_cast<u64>(product));
                }
                return true;
            }
            default: break;
            }
            return execute4(bus, op, slot, branch, dest);
        case 0x5: rn = bus.read32(rm + d4 * 4); return true;
        case 0x6:
            switch (op & 15) {
            case 0x0: rn = sx8(bus.read8(rm)); return true;
            case 0x1: rn = sx16(bus.read16(rm)); return true;
            case 0x2: rn = bus.read32(rm); return true;
            case 0x3: rn = rm; return true;
            case 0x4: { const u32 v = sx8(bus.read8(rm)); r[m] += 1; rn = v; return true; }
            case 0x5: { const u32 v = sx16(bus.read16(rm)); r[m] += 2; rn = v; return true; }
            case 0x6: { const u32 v = bus.read32(rm); r[m] += 4; rn = v; return true; }
            case 0x7: rn = ~rm; return true;
            case 0x8: rn = (rm & 0xFFFF0000u) | ((rm & 0xFFu) << 8) | ((rm >> 8) & 0xFFu); return true;
            case 0x9: rn = (rm >> 16) | (rm << 16); return true;
            case 0xA: {  // NEGC
                const u64 v = 0ull - rm - (sr & T);
                rn = static_cast<u32>(v);
                set_t((v >> 32) != 0);
                return true;
            }
            case 0xB: rn = 0u - rm; return true;
            case 0xC: rn = rm & 0xFFu; return true;
            case 0xD: rn = rm & 0xFFFFu; return true;
            case 0xE: rn = sx8(rm); return true;
            default: rn = sx16(rm); return true;
            }
        case 0x7: rn += sx8(imm); return true;
        case 0x8:
            switch (n) {
            case 0x0: bus.write8(rm + d4, static_cast<u8>(r[0])); return true;
            case 0x1: bus.write16(rm + d4 * 2, static_cast<u16>(r[0])); return true;
            case 0x4: r[0] = sx8(bus.read8(rm + d4)); return true;
            case 0x5: r[0] = sx16(bus.read16(rm + d4 * 2)); return true;
            case 0x8: set_t(r[0] == sx8(imm)); return true;
            case 0x9:  // BT
            case 0xB:  // BF
                if (slot) return false;
                if (((sr & T) != 0) == (n == 0x9)) pc += 2 + sx8(imm) * 2;  // step() adds 2
                return true;
            case 0xD:  // BT/S
            case 0xF:  // BF/S
                if (slot) return false;
                jump(((sr & T) != 0) == (n == 0xD) ? pc + 4 + sx8(imm) * 2 : pc + 4);
                return true;
            default: return false;
            }
        case 0x9:
            if (slot) return false;
            rn = sx16(bus.read16(pc + 4 + imm * 2));
            return true;
        case 0xA:
        case 0xB: {
            if (slot) return false;
            const u32 disp = (op & 0x800u) ? (op | 0xFFFFF000u) : (op & 0xFFFu);
            const u32 to = pc + 4 + disp * 2;
            if ((op >> 12) == 0xB) pr = pc + 4;
            jump(to);
            return true;
        }
        case 0xC:
            switch (n) {
            case 0x0: bus.write8(gbr + imm, static_cast<u8>(r[0])); return true;
            case 0x1: bus.write16(gbr + imm * 2, static_cast<u16>(r[0])); return true;
            case 0x2: bus.write32(gbr + imm * 4, r[0]); return true;
            case 0x4: r[0] = sx8(bus.read8(gbr + imm)); return true;
            case 0x5: r[0] = sx16(bus.read16(gbr + imm * 2)); return true;
            case 0x6: r[0] = bus.read32(gbr + imm * 4); return true;
            case 0x7:  // MOVA
                if (slot) return false;
                r[0] = (pc & ~3u) + 4 + imm * 4;
                return true;
            case 0x8: set_t((r[0] & imm) == 0); return true;
            case 0x9: r[0] &= imm; return true;
            case 0xA: r[0] ^= imm; return true;
            case 0xB: r[0] |= imm; return true;
            case 0xC: set_t((bus.read8(gbr + r[0]) & imm) == 0); return true;
            case 0xD:
            case 0xE:
            case 0xF: {
                const u32 at = gbr + r[0];
                u32 v = bus.read8(at);
                v = n == 0xD ? v & imm : n == 0xE ? v ^ imm : v | imm;
                bus.write8(at, static_cast<u8>(v));
                return true;
            }
            default: return false;  // TRAPA
            }
        case 0xD:
            if (slot) return false;
            rn = bus.read32((pc & ~3u) + 4 + imm * 4);
            return true;
        case 0xE: rn = sx8(imm); return true;
        default:
            if (sr & FD) return false;
            return fpu(bus, op);
        }
    }

    // Opcode group 0100nnnn_xxxxxxxx (except SHAD, SHLD, MAC.W).
    template <class Bus>
    bool execute4(Bus& bus, u16 op, bool slot, bool& branch, u32& dest) {
        const u32 n = (op >> 8) & 15;
        u32& rn = r[n];
        const bool fpu_off = (sr & FD) != 0;
        auto store = [&](u32 v) {
            bus.write32(rn - 4, v);
            rn -= 4;
            return true;
        };
        auto load = [&](u32& into) {
            const u32 v = bus.read32(rn);
            rn += 4;
            into = v;
            return true;
        };
        switch (op & 0xFFu) {
        case 0x00: case 0x20: set_t(rn >> 31); rn <<= 1; return true;
        case 0x01: set_t(rn & 1); rn >>= 1; return true;
        case 0x21: set_t(rn & 1); rn = static_cast<u32>(static_cast<i32>(rn) >> 1); return true;
        case 0x10: --rn; set_t(rn == 0); return true;
        case 0x11: set_t(static_cast<i32>(rn) >= 0); return true;
        case 0x15: set_t(static_cast<i32>(rn) > 0); return true;
        case 0x02: return store(mach);
        case 0x12: return store(macl);
        case 0x22: return store(pr);
        case 0x52: return !fpu_off && store(fpul);
        case 0x62: return !fpu_off && store(fpscr);
        case 0x13: return store(gbr);
        case 0x04: { const u32 c = rn >> 31; rn = (rn << 1) | c; set_t(c); return true; }
        case 0x05: { const u32 c = rn & 1; rn = (rn >> 1) | (c << 31); set_t(c); return true; }
        case 0x24: { const u32 c = rn >> 31; rn = (rn << 1) | (sr & T); set_t(c); return true; }
        case 0x25: { const u32 c = rn & 1; rn = (rn >> 1) | ((sr & T) << 31); set_t(c); return true; }
        case 0x06: return load(mach);
        case 0x16: return load(macl);
        case 0x26: return load(pr);
        case 0x56: return !fpu_off && load(fpul);
        case 0x66: {
            if (fpu_off) return false;
            u32 v = 0;
            load(v);
            set_fpscr(v);
            return true;
        }
        case 0x17: return load(gbr);
        case 0x08: rn <<= 2; return true;
        case 0x18: rn <<= 8; return true;
        case 0x28: rn <<= 16; return true;
        case 0x09: rn >>= 2; return true;
        case 0x19: rn >>= 8; return true;
        case 0x29: rn >>= 16; return true;
        case 0x0A: mach = rn; return true;
        case 0x1A: macl = rn; return true;
        case 0x2A: pr = rn; return true;
        case 0x5A: if (fpu_off) return false; fpul = rn; return true;
        case 0x6A: if (fpu_off) return false; set_fpscr(rn); return true;
        case 0x1E: gbr = rn; return true;
        case 0x0B: {  // JSR
            if (slot) return false;
            const u32 to = rn;
            pr = pc + 4;
            branch = true;
            dest = to;
            return true;
        }
        case 0x2B:  // JMP
            if (slot) return false;
            branch = true;
            dest = rn;
            return true;
        case 0x1B: {  // TAS.B
            const u8 v = bus.read8(rn);
            bus.write8(rn, static_cast<u8>(v | 0x80));
            set_t(v == 0);
            return true;
        }
        default: return false;
        }
    }

    // ---- FPU ----
    static float f32(u32 bits) { float f; std::memcpy(&f, &bits, 4); return f; }
    static u32 bits32(float f) { u32 b; std::memcpy(&b, &f, 4); return b; }
    static double f64(u64 bits) { double d; std::memcpy(&d, &bits, 8); return d; }
    static u64 bits64(double d) { u64 b; std::memcpy(&b, &d, 8); return b; }

    bool toward_zero() const { return (fpscr & 3u) == 1u; }
    float in(u32 bits) const {
        if ((fpscr & FPSCR_DN) && !(bits & 0x7F800000u)) bits &= 0x80000000u;
        return f32(bits);
    }
    double in64(u32 i) const {
        u64 bits = (static_cast<u64>(fr[i]) << 32) | fr[i + 1];
        if ((fpscr & FPSCR_DN) && !(bits & 0x7FF0000000000000ull)) bits &= 0x8000000000000000ull;
        return f64(bits);
    }
    // Round the value (v + tail), |tail| below v's last place, into a single.
    u32 out(double v, double tail = 0.0) const {
        if (std::isnan(v)) return 0x7FBFFFFFu;
        if (toward_zero() && tail != 0.0 && std::signbit(tail) != std::signbit(v))
            v = std::nextafter(v, 0.0);
        float f = static_cast<float>(v);
        if (toward_zero() && std::fabs(static_cast<double>(f)) > std::fabs(v))
            f = std::nextafter(f, 0.0f);
        u32 b = bits32(f);
        if ((fpscr & FPSCR_DN) && !(b & 0x7F800000u)) b &= 0x80000000u;
        return b;
    }
    // v is the nearest-rounded double; tail has the sign of (exact - v). overflow
    // marks an infinity produced by finite operands, which truncation caps at DBL_MAX.
    void out64(u32 i, double v, double tail, bool overflow = false) {
        u64 b;
        if (std::isnan(v)) {
            b = 0x7FF7FFFFFFFFFFFFull;
        } else {
            if (toward_zero() &&
                (overflow || (std::isfinite(v) && tail != 0.0 && std::signbit(tail) != std::signbit(v))))
                v = std::nextafter(v, 0.0);
            b = bits64(v);
            if ((fpscr & FPSCR_DN) && !(b & 0x7FF0000000000000ull)) b &= 0x8000000000000000ull;
        }
        fr[i] = static_cast<u32>(b >> 32);
        fr[i + 1] = static_cast<u32>(b);
    }
    static double sum_tail(double a, double b, double s) {
        const double bv = s - a;
        const double t = (a - (s - bv)) + (b - bv);
        return std::isfinite(t) ? t : 0.0;
    }

    u32 to_int(double v) const {  // FTRC
        if (std::isnan(v)) return 0x80000000u;
        if (v >= 2147483648.0) return 0x7FFFFFFFu;
        if (v <= -2147483648.0) return 0x80000000u;
        return static_cast<u32>(static_cast<i32>(v));
    }

    // SZ=1 register pair: even index is DRn (front bank), odd is XDn (back bank).
    u32* pair(u32 i) { return (i & 1) ? &xf[i & 14] : &fr[i]; }

    template <class Bus>
    bool fmov_load(Bus& bus, u32 n, u32 at) {
        if (fpscr & FPSCR_SZ) {
            const u32 lo = bus.read32(at), hi = bus.read32(at + 4);
            u32* p = pair(n);
            p[0] = lo;
            p[1] = hi;
        } else {
            fr[n] = bus.read32(at);
        }
        return true;
    }
    // SZ=1 stores are two 32-bit writes; a fault on the second leaves the first written.
    template <class Bus>
    void fmov_store(Bus& bus, u32 m, u32 at) {
        if (fpscr & FPSCR_SZ) {
            const u32* p = pair(m);
            bus.write32(at, p[0]);
            bus.write32(at + 4, p[1]);
        } else {
            bus.write32(at, fr[m]);
        }
    }

    template <class Bus>
    bool fpu(Bus& bus, u16 op) {
        const u32 n = (op >> 8) & 15, m = (op >> 4) & 15;
        const bool dbl = (fpscr & FPSCR_PR) != 0;
        const u32 size = (fpscr & FPSCR_SZ) ? 8 : 4;
        switch (op & 15) {
        case 0x0: case 0x1: case 0x2: case 0x3: {
            if (dbl) {
                if ((n | m) & 1) return false;
                const double a = in64(n), b = in64(m);
                double v, tail;
                switch (op & 15) {
                case 0x0: v = a + b; tail = sum_tail(a, b, v); break;
                case 0x1: v = a - b; tail = sum_tail(a, -b, v); break;
                case 0x2: v = a * b; tail = std::fma(a, b, -v); break;
                default:
                    v = a / b;
                    tail = std::fma(-v, b, a) * (std::signbit(b) ? -1.0 : 1.0);
                    break;
                }
                const bool overflow = std::isinf(v) && std::isfinite(a) && std::isfinite(b) &&
                                      !((op & 15) == 3 && b == 0.0);
                out64(n, v, tail, overflow);
                return true;
            }
            const double a = in(fr[n]), b = in(fr[m]);
            double v, tail = 0.0;
            switch (op & 15) {
            case 0x0: v = a + b; tail = sum_tail(a, b, v); break;
            case 0x1: v = a - b; tail = sum_tail(a, -b, v); break;
            case 0x2: v = a * b; break;  // exact in double
            default:
                v = a / b;
                if (std::isfinite(v) && std::isfinite(b)) {
                    const double rest = std::fma(-v, b, a);
                    tail = b < 0 ? -rest : rest;
                }
                break;
            }
            fr[n] = out(v, tail);
            return true;
        }
        case 0x4: case 0x5: {
            double a, b;
            if (dbl) {
                if ((n | m) & 1) return false;
                a = in64(n);
                b = in64(m);
            } else {
                a = in(fr[n]);
                b = in(fr[m]);
            }
            set_t((op & 15) == 4 ? a == b : a > b);
            return true;
        }
        case 0x6: return fmov_load(bus, n, r[m] + r[0]);
        case 0x7: fmov_store(bus, m, r[n] + r[0]); return true;
        case 0x8: return fmov_load(bus, n, r[m]);
        case 0x9: fmov_load(bus, n, r[m]); r[m] += size; return true;
        case 0xA: fmov_store(bus, m, r[n]); return true;
        case 0xB: fmov_store(bus, m, r[n] - size); r[n] -= size; return true;
        case 0xC:
            if (fpscr & FPSCR_SZ) {
                const u32* from = pair(m);
                u32* to = pair(n);
                to[0] = from[0];
                to[1] = from[1];
            } else {
                fr[n] = fr[m];
            }
            return true;
        case 0xD: return fpu_unary(op);
        case 0xE: {  // FMAC
            if (dbl) return false;
            const double product = static_cast<double>(in(fr[0])) * in(fr[m]);
            const double add = in(fr[n]);
            const double v = product + add;
            fr[n] = out(v, sum_tail(product, add, v));
            return true;
        }
        default: return false;
        }
    }

    bool fpu_unary(u16 op) {
        const u32 n = (op >> 8) & 15, kind = (op >> 4) & 15;
        const bool dbl = (fpscr & FPSCR_PR) != 0;
        switch (kind) {
        case 0x0: fr[n] = fpul; return true;  // FSTS
        case 0x1: fpul = fr[n]; return true;  // FLDS
        case 0x2: {                           // FLOAT
            const double v = static_cast<i32>(fpul);
            if (!dbl) { fr[n] = out(v); return true; }
            if (n & 1) return false;
            out64(n, v, 0.0);
            return true;
        }
        case 0x3:  // FTRC
            if (dbl && (n & 1)) return false;
            fpul = to_int(dbl ? in64(n) : static_cast<double>(in(fr[n])));
            return true;
        // FNEG flips the same bit in FRn and the high word of DRn. Navi also
        // selects an odd FR here with PR set, outside the documented DR encoding.
        case 0x4: fr[n] ^= 0x80000000u; return true;
        case 0x5: if (dbl && (n & 1)) return false; fr[n] &= 0x7FFFFFFFu; return true;
        case 0x6: {  // FSQRT
            if (dbl && (n & 1)) return false;
            const double a = dbl ? in64(n) : static_cast<double>(in(fr[n]));
            const double v = std::sqrt(a);
            const double tail = std::isfinite(v) ? std::fma(-v, v, a) : 0.0;
            if (dbl) out64(n, v, tail);
            else fr[n] = out(v, tail);
            return true;
        }
        // Compatibility with Navi's floating-point setup. The manual specifies only
        // PR=0. Navi also loads a constant before clearing PR after a conversion.
        // Keep the write to one FR register in either mode, leaving FPSCR alone.
        case 0x8: fr[n] = 0; return true;            // FLDI0
        case 0x9: fr[n] = 0x3F800000u; return true;  // FLDI1
        case 0xA:  // FCNVSD
            if (!dbl || (n & 1)) return false;
            out64(n, static_cast<double>(in(fpul)), 0.0);
            return true;
        case 0xB:  // FCNVDS
            if (!dbl || (n & 1)) return false;
            fpul = out(in64(n));
            return true;
        case 0xE: {  // FIPR FVm,FVn
            if (dbl) return false;
            const u32 vn = (n >> 2) * 4, vm = (n & 3) * 4;
            double sum = 0.0;
            for (u32 i = 0; i < 4; ++i) sum += static_cast<double>(in(fr[vn + i])) * in(fr[vm + i]);
            fr[vn + 3] = out(sum);
            return true;
        }
        case 0xF:
            if (dbl) return false;
            if (op == 0xF3FD) { fpscr ^= FPSCR_SZ; return true; }  // FSCHG
            if (op == 0xFBFD) { set_fpscr(fpscr ^ FPSCR_FR); return true; }  // FRCHG
            if ((n & 3) == 1) {  // FTRV XMTRX,FVn
                const u32 vn = (n >> 2) * 4;
                u32 result[4];
                for (u32 row = 0; row < 4; ++row) {
                    double sum = 0.0;
                    for (u32 col = 0; col < 4; ++col)
                        sum += static_cast<double>(in(xf[row + col * 4])) * in(fr[vn + col]);
                    result[row] = out(sum);
                }
                for (u32 i = 0; i < 4; ++i) fr[vn + i] = result[i];
                return true;
            }
            return false;  // FSCA
        default: return false;  // FSRRA and reserved
        }
    }
};

}  // namespace sh4
