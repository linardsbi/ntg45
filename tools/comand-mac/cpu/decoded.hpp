// Predecoded form of the common SH-4 instructions, for a fast loop beside Cpu::step.
//
// Cpu::step is the reference: everything not listed here decodes to Slow and runs there.
// An entry depends only on its halfword and address, so it stays valid while both do. A pair's
// form also depends on the next halfword, so its owner drops it with either.
#pragma once

#include <cstdint>

namespace sh4::fast {

// The forms that run in the fast loop. Every form from LdlPc on is illegal in a delay slot.
#define SH4_FORMS(X) \
    X(Mov) X(AddI) X(MovI) X(Add) X(Sub) X(And) X(Or) X(Xor) X(Tst) \
    X(LdlD) X(Ldl) X(LdlInc) X(Ldb) X(Ldw) X(LdbInc) X(LdwInc) X(LdbR0D) X(LdwR0D) X(LdlR0) X(LdbR0) \
    X(StlD) X(Stl) X(Stb) X(Stw) X(StlDec) X(StbR0D) X(StwR0D) X(StlR0) X(StbR0) \
    X(CmpEq) X(CmpHs) X(CmpGe) X(CmpHi) X(CmpGt) X(CmpEqI) X(TstI) X(AndI) X(OrI) X(Dt) \
    X(ExtuB) X(ExtuW) X(ExtsB) X(ExtsW) X(Neg) X(Not) \
    X(Shll) X(Shlr) X(Shar) X(Shll2) X(Shll8) X(Shll16) X(Shlr2) X(Shlr8) X(Shlr16) \
    X(Nop) X(StsPr) X(StsLPr) X(LdsLPr) \
    X(LdlPc) X(LdwPc) \
    X(Bt) X(Bf) X(Bts) X(Bfs) X(Bra) X(Bsr) X(Rts) X(Jsr) X(Jmp)

// Frequent neighbours that dispatch once. Forms only, never registers, constants or addresses.
// The first of a pair must run straight on and be legal in a delay slot.
#define SH4_PAIRS(X) \
    X(Mov,Add) X(Mov,LdlD) X(Mov,Ldl) X(Mov,LdlR0) X(Mov,StbR0) X(Mov,LdlPc) X(Mov,Mov) \
    X(AddI,StlD) X(AddI,LdlD) X(AddI,Stl) X(AddI,AddI) X(LdlD,Mov) X(LdlD,AddI) \
    X(LdlD,CmpGe) X(LdlD,LdlD) X(LdlD,Tst) X(LdlD,Dt) X(LdlD,Shll2) X(LdlD,Ldl) \
    X(Ldl,Ldl) X(Ldl,AddI) X(Ldl,CmpGe) X(Ldl,Stl) X(Ldl,LdlR0) X(Ldl,Mov) X(StlD,StlD) \
    X(StlD,Ldb) X(LdlInc,LdlInc) X(StlDec,StlDec) X(Shll2,Mov) X(Shll2,LdlD) \
    X(Shll2,Add) X(Add,Ldl) X(Add,LdlR0) X(Add,Add) X(LdlR0,CmpGe) X(LdlR0,Mov) \
    X(Ldb,ExtuB) X(Shll,Add) X(Stw,AddI) X(StbR0,Ldl) X(Stl,LdlD) X(ExtuB,LdlPc) \
    X(CmpGe,Bt) X(CmpGe,Bf) X(CmpGe,Bts) X(CmpGe,Bfs) X(Tst,Bt) X(Tst,Bf) X(Tst,Bts) \
    X(Tst,Bfs) X(Dt,Bt) X(Dt,Bf) X(Dt,Bts) X(Dt,Bfs) X(CmpEq,Bt) X(CmpEq,Bf) \
    X(CmpEq,Bts) X(CmpEq,Bfs) X(CmpGt,Bt) X(CmpGt,Bf) X(CmpGt,Bts) X(CmpGt,Bfs) \
    X(CmpHi,Bt) X(CmpHi,Bf) X(CmpHi,Bts) X(CmpHi,Bfs) X(CmpHs,Bt) X(CmpHs,Bf) \
    X(CmpHs,Bts) X(CmpHs,Bfs) X(CmpEqI,Bt) X(CmpEqI,Bf) X(CmpEqI,Bts) X(CmpEqI,Bfs)

enum Form : std::uint8_t {
    Undecoded = 0, Slow,
#define SH4_FORM(F) F,
    SH4_FORMS(SH4_FORM)
#undef SH4_FORM
    Stop,  // the host answers this address; set by the owner of the entries, never by decode()
#define SH4_PAIR(A, B) Pair_##A##_##B,
    SH4_PAIRS(SH4_PAIR)  // set by the owner of the entries, never by decode()
#undef SH4_PAIR
};

struct Decoded {
    Form form = Undecoded;
    std::uint8_t nm = 0;   // Rn in the high four bits, Rm in the low
    std::int16_t imm = 0;  // immediate, scaled displacement, or target minus pc
};

constexpr bool slot_illegal(Form f) { return f >= LdlPc; }  // for the forms of decode()

// The pair that starts with `first` and goes on with `second`, or Undecoded.
inline Form pair(Form first, Form second) {
    switch (first << 8 | second) {
#define SH4_PAIR(A, B) case A << 8 | B: return Pair_##A##_##B;
        SH4_PAIRS(SH4_PAIR)
#undef SH4_PAIR
        default: return Undecoded;
    }
}

inline Decoded decode(std::uint16_t op, std::uint32_t pc) {
    const std::uint32_t n = (op >> 8) & 15, m = (op >> 4) & 15, lo = op & 15, imm = op & 255;
    const std::uint32_t simm = static_cast<std::uint32_t>(static_cast<std::int8_t>(imm));
    Decoded d{Slow, static_cast<std::uint8_t>(n << 4 | m), 0};
    auto set = [&](Form f, std::uint32_t v = 0) {
        d.form = f;
        d.imm = static_cast<std::int16_t>(v);
    };
    switch (op >> 12) {
    case 0x0:
        if (op == 0x0009) set(Nop);
        else if (op == 0x000B) set(Rts);
        else if (lo == 0xA && m == 2) set(StsPr);
        else if (lo == 0xE) set(LdlR0);
        else if (lo == 0xC) set(LdbR0);
        else if (lo == 0x6) set(StlR0);
        else if (lo == 0x4) set(StbR0);
        break;
    case 0x1: set(StlD, lo * 4); break;
    case 0x2: {
        static constexpr Form t[16] = {Stb, Stw, Stl, Slow, Slow, Slow, StlDec, Slow,
                                       Tst, And, Xor, Or,   Slow, Slow, Slow,   Slow};
        set(t[lo]);
        break;
    }
    case 0x3: {
        static constexpr Form t[16] = {CmpEq, Slow, CmpHs, CmpGe, Slow, Slow, CmpHi, CmpGt,
                                       Sub,   Slow, Slow,  Slow,  Add,  Slow, Slow,  Slow};
        set(t[lo]);
        break;
    }
    case 0x4:
        switch (op & 0xFF) {
        case 0x10: set(Dt); break;
        case 0x00: set(Shll); break;
        case 0x01: set(Shlr); break;
        case 0x21: set(Shar); break;
        case 0x08: set(Shll2); break;
        case 0x18: set(Shll8); break;
        case 0x28: set(Shll16); break;
        case 0x09: set(Shlr2); break;
        case 0x19: set(Shlr8); break;
        case 0x29: set(Shlr16); break;
        case 0x22: set(StsLPr); break;
        case 0x26: set(LdsLPr); break;
        case 0x0B: set(Jsr); break;
        case 0x2B: set(Jmp); break;
        }
        break;
    case 0x5: set(LdlD, lo * 4); break;
    case 0x6: {
        static constexpr Form t[16] = {Ldb,  Ldw,  Ldl,  Mov, LdbInc, LdwInc, LdlInc, Not,
                                       Slow, Slow, Slow, Neg, ExtuB,  ExtuW,  ExtsB,  ExtsW};
        set(t[lo]);
        break;
    }
    case 0x7: set(AddI, simm); break;
    case 0x8:  // here n selects the form and m is the register
        switch (n) {
        case 0x0: set(StbR0D, lo); break;
        case 0x1: set(StwR0D, lo * 2); break;
        case 0x4: set(LdbR0D, lo); break;
        case 0x5: set(LdwR0D, lo * 2); break;
        case 0x8: set(CmpEqI, simm); break;
        case 0x9: set(Bt, 4 + simm * 2); break;
        case 0xB: set(Bf, 4 + simm * 2); break;
        case 0xD: set(Bts, 4 + simm * 2); break;
        case 0xF: set(Bfs, 4 + simm * 2); break;
        }
        break;
    case 0x9: set(LdwPc, 4 + imm * 2); break;
    case 0xA:
    case 0xB: {
        const std::uint32_t disp = (op & 0x800u) ? (op | 0xFFFFF000u) : (op & 0xFFFu);
        set((op >> 12) == 0xA ? Bra : Bsr, 4 + disp * 2);
        break;
    }
    case 0xC:
        if (n == 0x8) set(TstI, imm);
        else if (n == 0x9) set(AndI, imm);
        else if (n == 0xB) set(OrI, imm);
        break;
    case 0xD: set(LdlPc, (pc & ~3u) + 4 + imm * 4 - pc); break;
    case 0xE: set(MovI, simm); break;
    }
    return d;
}

}  // namespace sh4::fast
