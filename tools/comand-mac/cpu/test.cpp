// Synthetic hand-authored SH-4 opcodes only.
#include "../bus.cpp"  // includes sh4.hpp

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <initializer_list>
#include <memory>
#include <stdexcept>
#include <vector>

using u8 = std::uint8_t;
using u16 = std::uint16_t;
using u32 = std::uint32_t;
using sh4::Cpu;

static int checks = 0, failures = 0;
#define CHECK(x)                                                       \
    do {                                                               \
        ++checks;                                                      \
        if (!(x)) { ++failures; std::printf("FAIL %d: %s\n", __LINE__, #x); } \
    } while (0)

struct Bus {
    std::vector<u8> ram = std::vector<u8>(0x10000, 0);
    u8* at(u32 a, u32 size) {
        if (a > ram.size() - size || (a & (size - 1))) throw std::runtime_error("fault");
        return &ram[a];
    }
    u8 read8(u32 a) { return *at(a, 1); }
    u16 read16(u32 a) { u16 v; std::memcpy(&v, at(a, 2), 2); return v; }
    u32 read32(u32 a) { u32 v; std::memcpy(&v, at(a, 4), 4); return v; }
    void write8(u32 a, u8 v) { *at(a, 1) = v; }
    void write16(u32 a, u16 v) { std::memcpy(at(a, 2), &v, 2); }
    void write32(u32 a, u32 v) { std::memcpy(at(a, 4), &v, 4); }
};

constexpr u32 rnm(u32 base, u32 n, u32 m) { return base | (n << 8) | (m << 4); }

// Place code at 0x100 and run `steps` instructions; all must be supported.
static void run(Cpu& c, Bus& b, std::initializer_list<u32> code, int steps = -1) {
    u32 a = 0x100;
    for (u32 op : code) { b.write16(a, static_cast<u16>(op)); a += 2; }
    c.pc = 0x100;
    if (steps < 0) steps = static_cast<int>(code.size());
    for (int i = 0; i < steps; ++i) CHECK(c.step(b));
}

// One op with rn = r1, rm = r2.
static Cpu alu(u32 op, u32 a, u32 b, u32 sr = 0) {
    Cpu c; Bus bus;
    c.r[1] = a; c.r[2] = b; c.sr = sr;
    run(c, bus, {rnm(op, 1, 2)});
    return c;
}

static void integer() {
    CHECK(alu(0x300C, 0xFFFFFFFF, 1).r[1] == 0);
    CHECK(alu(0x3002, 0xFFFFFFFF, 1).sr == 1);  // unsigned >=
    CHECK(alu(0x3003, 0xFFFFFFFF, 1).sr == 0);  // signed >=
    CHECK(alu(0x3006, 1, 0x80000000).sr == 0);
    CHECK(alu(0x3007, 1, 0x80000000).sr == 1);
    CHECK(alu(0x3000, 5, 5).sr == 1);
    Cpu c = alu(0x300E, 0xFFFFFFFF, 0, 1);  // ADDC
    CHECK(c.r[1] == 0 && c.sr == 1);
    c = alu(0x300A, 0, 0, 1);  // SUBC
    CHECK(c.r[1] == 0xFFFFFFFF && c.sr == 1);
    c = alu(0x300F, 0x7FFFFFFF, 1);  // ADDV
    CHECK(c.r[1] == 0x80000000 && c.sr == 1);
    c = alu(0x300B, 0x80000000, 1);  // SUBV
    CHECK(c.r[1] == 0x7FFFFFFF && c.sr == 1);
    c = alu(0x600A, 0, 0, 1);  // NEGC
    CHECK(c.r[1] == 0xFFFFFFFF && c.sr == 1);
    CHECK(alu(0x600E, 0, 0x80).r[1] == 0xFFFFFF80);
    CHECK(alu(0x600F, 0, 0x8000).r[1] == 0xFFFF8000);
    CHECK(alu(0x600C, 0, 0x1FF).r[1] == 0xFF);
    CHECK(alu(0x600D, 0, 0xABCD1234).r[1] == 0x1234);
    CHECK(alu(0x6008, 0, 0x11223344).r[1] == 0x11224433);
    CHECK(alu(0x6009, 0, 0x11223344).r[1] == 0x33441122);
    CHECK(alu(0x200D, 0x11223344, 0xAABBCCDD).r[1] == 0xCCDD1122);
    CHECK(alu(0x200C, 0x00AA0000, 0x11AA2222).sr == 1);
    CHECK(alu(0x200C, 0x01010101, 0x02020202).sr == 0);
    CHECK(alu(0x200E, 0xFFFF, 0xFFFF).macl == 0xFFFE0001);
    CHECK(alu(0x200F, 0xFFFF, 2).macl == 0xFFFFFFFE);
    CHECK(alu(0x0007, 0x10000, 0x10001).macl == 0x10000);
    c = alu(0x3005, 0xFFFFFFFF, 0xFFFFFFFF);  // DMULU
    CHECK(c.mach == 0xFFFFFFFE && c.macl == 1);
    c = alu(0x300D, 0xFFFFFFFF, 2);  // DMULS
    CHECK(c.mach == 0xFFFFFFFF && c.macl == 0xFFFFFFFE);
    CHECK(alu(0x400C, 1, 31).r[1] == 0x80000000);
    CHECK(alu(0x400C, 0x80000000, static_cast<u32>(-31)).r[1] == 0xFFFFFFFF);
    CHECK(alu(0x400C, 0x80000000, static_cast<u32>(-32)).r[1] == 0xFFFFFFFF);
    CHECK(alu(0x400D, 0x80000000, static_cast<u32>(-31)).r[1] == 1);
    CHECK(alu(0x400D, 0x80000000, static_cast<u32>(-32)).r[1] == 0);
}

// The standard 32/32 division sequences, driven by the real DIV opcodes.
static void division() {
    const u32 values[] = {1, 2, 3, 7, 100, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0xFFFFFF9C, 12345678};
    for (u32 a : values)
        for (u32 d : values) {
            {   // unsigned: r1 / r0 (quotient in r1, r2 = remainder work)
                Cpu c; Bus b;
                c.r[0] = d; c.r[1] = a;
                b.write16(0x100, 0x0019);  // DIV0U
                for (int i = 0; i < 32; ++i) {
                    b.write16(0x102 + i * 4, rnm(0x4024, 1, 0));      // ROTCL r1
                    b.write16(0x104 + i * 4, rnm(0x3004, 2, 0));      // DIV1 r0,r2
                }
                b.write16(0x182, rnm(0x4024, 1, 0));
                c.pc = 0x100;
                for (int i = 0; i < 66; ++i) CHECK(c.step(b));
                CHECK(c.r[1] == a / d);
            }
            if (a == 0x80000000u && d == 0xFFFFFFFFu) continue;
            {   // signed: r2:r1 / r0, per the SH-4 manual
                Cpu c; Bus b;
                c.r[0] = d; c.r[1] = a;
                std::vector<u32> code = {
                    rnm(0x6003, 3, 1),  // MOV r1,r3
                    rnm(0x4024, 3, 0),  // ROTCL r3
                    rnm(0x300A, 2, 2),  // SUBC r2,r2
                    rnm(0x200A, 3, 3),  // XOR r3,r3
                    rnm(0x300A, 1, 3),  // SUBC r3,r1
                    rnm(0x2007, 2, 0),  // DIV0S r0,r2
                };
                for (int i = 0; i < 32; ++i) {
                    code.push_back(rnm(0x4024, 1, 0));
                    code.push_back(rnm(0x3004, 2, 0));
                }
                code.push_back(rnm(0x4024, 1, 0));  // ROTCL r1
                code.push_back(rnm(0x300E, 1, 3));  // ADDC r3,r1
                u32 at = 0x100;
                for (u32 op : code) { b.write16(at, static_cast<u16>(op)); at += 2; }
                c.pc = 0x100;
                for (std::size_t i = 0; i < code.size(); ++i) CHECK(c.step(b));
                CHECK(static_cast<std::int32_t>(c.r[1]) ==
                      static_cast<std::int32_t>(a) / static_cast<std::int32_t>(d));
            }
        }
}

static void memory_and_branches() {
    {
        Cpu c; Bus b;
        c.r[1] = 0x1000; c.r[2] = 0x80F1F2F3;
        run(c, b, {rnm(0x2006, 1, 2), rnm(0x6006, 3, 1),   // push, pop
                   rnm(0x2000, 1, 2), rnm(0x6000, 4, 1),   // byte
                   rnm(0x2001, 1, 2), rnm(0x6001, 5, 1),   // word
                   rnm(0x1001, 1, 2), rnm(0x5001, 6, 1)});  // disp long
        CHECK(c.r[1] == 0x1000 && c.r[3] == 0x80F1F2F3 && c.r[4] == 0xFFFFFFF3);
        CHECK(c.r[5] == 0xFFFFF2F3 && c.r[6] == 0x80F1F2F3);
    }
    {   // post-increment into itself keeps the loaded value
        Cpu c; Bus b;
        b.write32(0x1000, 42); c.r[1] = 0x1000;
        run(c, b, {rnm(0x6006, 1, 1)});
        CHECK(c.r[1] == 42);
    }
    {   // BSR with delay slot, RTS with delay slot
        Cpu c; Bus b;
        b.write16(0x100, 0xB002);  // BSR 0x108
        b.write16(0x102, 0x7101);  // slot: ADD #1,r1
        b.write16(0x108, 0x000B);  // RTS
        b.write16(0x10A, 0x71FF);  // slot: ADD #-1,r1
        c.pc = 0x100;
        CHECK(c.step(b)); CHECK(c.delayed && c.pc == 0x102 && c.target == 0x108 && c.pr == 0x104);
        CHECK(c.step(b)); CHECK(!c.delayed && c.pc == 0x108 && c.r[1] == 1);
        CHECK(c.step(b)); CHECK(c.step(b)); CHECK(c.pc == 0x104 && c.r[1] == 0);
    }
    {   // JSR @r1 reads r1 before the slot changes it
        Cpu c; Bus b;
        c.r[1] = 0x200;
        run(c, b, {0x410B, 0xE100});
        CHECK(c.pc == 0x200 && c.r[1] == 0 && c.pr == 0x104);
    }
    {
        Cpu c; Bus b;
        run(c, b, {0x8902}, 1); CHECK(c.pc == 0x102);             // BT not taken
        run(c, b, {0x8B02}, 1); CHECK(c.pc == 0x108 && !c.delayed);  // BF taken
        run(c, b, {0x89FE}, 0); c.sr = 1; CHECK(c.step(b)); CHECK(c.pc == 0x100);
        run(c, b, {0x8D7F, 0x0009}); CHECK(c.pc == 0x100 + 4 + 254);  // BT/S taken
        c.sr = 0;
        run(c, b, {0x8D7F, 0x0009}); CHECK(c.pc == 0x104);
        run(c, b, {0xAFFE, 0x0009}); CHECK(c.pc == 0x100);        // BRA self
        c.r[1] = 0x10;
        run(c, b, {0x0123, 0x0009}); CHECK(c.pc == 0x114);        // BRAF
        run(c, b, {0x0103, 0x0009}); CHECK(c.pc == 0x114 && c.pr == 0x104);  // BSRF
    }
    {   // PC-relative loads
        Cpu c; Bus b;
        b.write32(0x108, 0xCAFEF00D);
        run(c, b, {0x0009, 0xD101, 0x9201, 0xC700});
        CHECK(c.r[1] == 0xCAFEF00D && c.r[2] == 0xFFFFCAFE);
        CHECK(c.r[0] == 0x10C - 4);
    }
    {   // PR stack save/restore, GBR
        Cpu c; Bus b;
        c.r[15] = 0x2000; c.pr = 0x1234; c.r[1] = 0x3000; c.r[0] = 7;
        run(c, b, {0x4F22, 0xE000, 0x4F26, 0x411E, 0xC201, 0xC601});
        CHECK(c.pr == 0x1234 && c.r[15] == 0x2000 && c.gbr == 0x3000 && c.r[0] == 0);
    }
    {   // MAC.L and MAC.W, with saturation
        Cpu c; Bus b;
        b.write32(0x1000, 0xFFFFFFFF); b.write32(0x1004, 5);
        c.r[1] = 0x1000;
        run(c, b, {rnm(0x000F, 1, 1)});
        CHECK(c.r[1] == 0x1008 && c.mach == 0xFFFFFFFF && c.macl == 0xFFFFFFFB);
        b.write16(0x1010, 2); b.write16(0x1012, 3);
        c.r[1] = 0x1010; c.r[2] = 0x1012; c.sr = Cpu::S; c.macl = 0x7FFFFFFF; c.mach = 0;
        run(c, b, {rnm(0x400F, 1, 2)});
        CHECK(c.macl == 0x7FFFFFFF && c.mach == 1);
    }
}

static void stops() {
    for (u32 op : {0x002Bu, 0x001Bu, 0x0038u, 0x400Eu, 0x0002u, 0xC301u, 0xFFFDu}) {
        Cpu c; Bus b;
        b.write16(0x100, static_cast<u16>(op)); c.pc = 0x100;
        CHECK(!c.step(b) && c.pc == 0x100);
    }
    for (u32 slot_op : {0xA000u, 0x000Bu, 0x8900u, 0xD000u, 0xC700u}) {
        Cpu c; Bus b;
        b.write16(0x100, 0xA010); b.write16(0x102, static_cast<u16>(slot_op)); c.pc = 0x100;
        CHECK(c.step(b));
        CHECK(!c.step(b) && c.pc == 0x102 && c.delayed);
    }
    {   // a faulting access leaves state untouched
        Cpu c; Bus b;
        c.r[1] = 0x20000; b.write16(0x100, 0x6216); c.pc = 0x100;
        bool threw = false;
        try { c.step(b); } catch (const std::runtime_error&) { threw = true; }
        CHECK(threw && c.pc == 0x100 && c.r[1] == 0x20000 && c.r[2] == 0);
    }
}

static u32 bits(float f) { u32 v; std::memcpy(&v, &f, 4); return v; }

static u32 fop(u32 op, float a, float b, u32 fpscr = 0) {
    Cpu c; Bus bus;
    c.fpscr = fpscr; c.fr[1] = bits(a); c.fr[2] = bits(b);
    run(c, bus, {rnm(op, 1, 2)});
    return c.fr[1];
}

static void fpu() {
    CHECK(fop(0xF000, 1.5f, 2.25f) == bits(3.75f));
    CHECK(fop(0xF001, 1.5f, 2.25f) == bits(-0.75f));
    CHECK(fop(0xF002, -3.f, 4.f) == bits(-12.f));
    CHECK(fop(0xF003, 1.f, 4.f) == bits(0.25f));
    CHECK(fop(0xF003, 1.f, 0.f) == 0x7F800000);
    CHECK(fop(0xF003, 0.f, 0.f) == 0x7FBFFFFF);
    CHECK(fop(0xF003, 2.f, 3.f, 0) == 0x3F2AAAAB);
    CHECK(fop(0xF003, 2.f, 3.f, 1) == 0x3F2AAAAA);
    CHECK(fop(0xF003, -2.f, 3.f, 1) == 0xBF2AAAAA);
    CHECK(fop(0xF001, 1.f, 1e-30f, 1) == 0x3F7FFFFF);
    CHECK(fop(0xF000, 3e38f, 3e38f, 1) == 0x7F7FFFFF);
    Cpu c; Bus b;
    c.fpul = 0xFFFFFFFD;
    run(c, b, {0xF12D, 0xF14D, 0xF13D});  // FLOAT, FNEG, FTRC
    CHECK(c.fpul == 3);
    c.fr[1] = bits(1e20f);
    run(c, b, {0xF13D}); CHECK(c.fpul == 0x7FFFFFFF);
    c.fr[1] = bits(-1e20f);
    run(c, b, {0xF13D}); CHECK(c.fpul == 0x80000000);
    c.fr[0] = bits(2); c.fr[1] = bits(3); c.fr[2] = bits(4);
    run(c, b, {0xF21E}); CHECK(c.fr[2] == bits(10));      // FMAC
    run(c, b, {0xF215}); CHECK((c.sr & 1) == 1);          // FCMP/GT fr1,fr2
    c.r[1] = 0x1000;
    run(c, b, {rnm(0xF00B, 1, 2), rnm(0xF009, 3, 1)});    // fmov push/pop
    CHECK(c.fr[3] == bits(10) && c.r[1] == 0x1000);
    run(c, b, {0xF3FD, rnm(0xF00B, 1, 2), rnm(0xF009, 5, 1), 0xF3FD});  // pair into XD4
    CHECK(c.xf[4] == bits(10) && c.r[1] == 0x1000 && c.fpscr == 0);
    run(c, b, {0xFBFD}); CHECK(c.fr[4] == bits(10) && (c.fpscr & Cpu::FPSCR_FR));
    run(c, b, {0xFBFD}); CHECK(c.xf[4] == bits(10) && c.fpscr == 0);
    // FIPR and FTRV with an identity matrix
    for (int i = 0; i < 16; ++i) c.xf[i] = bits(i % 5 == 0 ? 1.f : 0.f);
    for (int i = 0; i < 4; ++i) c.fr[4 + i] = bits(i + 1.f);
    run(c, b, {0xF5FD}); CHECK(c.fr[4] == bits(1) && c.fr[7] == bits(4));  // FTRV fv4
    run(c, b, {0xF5ED}); CHECK(c.fr[7] == bits(30));                       // FIPR fv4,fv4
    // double precision
    c.fpscr = Cpu::FPSCR_PR; c.fpul = 3;
    run(c, b, {0xF22D});  // FLOAT dr2
    c.fpul = 4;
    run(c, b, {0xF42D, rnm(0xF003, 2, 4), 0xF2BD});  // dr2 = 3/4; FCNVDS
    CHECK(c.fpul == bits(0.75f));
    run(c, b, {0xF4AD, 0xF46D, 0xF43D});  // FCNVSD, FSQRT, FTRC dr4
    CHECK(c.fpul == 0);
    // double 1/3, -1/3 and overflow, nearest against toward-zero
    for (u32 rz : {0u, 1u}) {
        c.fpscr = Cpu::FPSCR_PR | rz;
        c.fpul = 1; run(c, b, {0xF22D});
        c.fpul = 3; run(c, b, {0xF42D, rnm(0xF003, 2, 4)});
        CHECK(c.fr[2] == 0x3FD55555 && c.fr[3] == 0x55555555);
        c.fpul = static_cast<u32>(-3); run(c, b, {0xF42D});
        c.fpul = 2; run(c, b, {0xF22D, rnm(0xF003, 2, 4)});
        CHECK(c.fr[2] == 0xBFE55555 && c.fr[3] == (rz ? 0x55555555u : 0x55555555u));
        c.fr[2] = 0x7FEFFFFF; c.fr[3] = 0xFFFFFFFF;
        run(c, b, {rnm(0xF000, 2, 2)});
        CHECK(c.fr[2] == (rz ? 0x7FEFFFFFu : 0x7FF00000u));
    }
    // The HU45 compiler also emits single-register constants in double mode.
    for (u32 mode : {0u, Cpu::FPSCR_PR}) {
        c.fpscr = mode | Cpu::FPSCR_SZ;
        c.fr[2] = c.fr[3] = c.fr[4] = c.fr[5] = 0xDEADBEEFu;
        run(c, b, {0xF38D, 0xF49D});  // FLDI0 fr3, FLDI1 fr4
        CHECK(c.pc == 0x104 && c.fpscr == (mode | Cpu::FPSCR_SZ));
        CHECK(c.fr[2] == 0xDEADBEEFu && c.fr[3] == 0);
        CHECK(c.fr[4] == bits(1.f) && c.fr[5] == 0xDEADBEEFu);
    }
    // The day/night change on Navi's populated Compass negates FR13 just after LDS.
    c.r[0] = Cpu::FPSCR_PR | Cpu::FPSCR_DN | 1;
    c.fr[12] = bits(1.f); c.fr[13] = bits(3.f); c.fr[14] = bits(-2.f);
    run(c, b, {0x406A, 0xFD4D});  // LDS r0,FPSCR; FNEG fr13
    CHECK(c.fr[12] == bits(1.f) && c.fr[13] == bits(-3.f) && c.fr[14] == bits(-2.f));
    CHECK(c.fpscr == c.r[0] && c.pc == 0x104);
    run(c, b, {0xFC4D});  // FNEG dr12 changes only the high word
    CHECK(c.fr[12] == bits(-1.f) && c.fr[13] == bits(-3.f));
    c.sr = Cpu::FD; c.pc = 0x100; b.write16(0x100, 0xF000);
    CHECK(!c.step(b));
}

// The bridge the Mac runtime loads: page protection, first writes and the fetch loop.
static void machine() {
    constexpr U code = 0x1000, data = 0x4000, ro = 0x6000, out = 1, unmapped = 2, denied = 3,
                fetch = 4;
    const std::unique_ptr<Machine, void (*)(Machine*)> owner(vm_new(), vm_free);
    Machine* m = owner.get();
    CHECK(vm_map(m, code, 0x2000, 2, nullptr) == 0);
    CHECK(vm_map(m, data, 0x2000, 1, nullptr) == 0);
    CHECK(vm_map(m, ro, 0x1000, 0, nullptr) == 0);
    CHECK(vm_map(m, ro, 0x1000, 1, nullptr) != 0);
    auto put = [&](U at, std::initializer_list<u16> ops) {
        for (u16 op : ops) {
            m->transfer(at, reinterpret_cast<Byte*>(&op), 2, 2);
            at += 2;
        }
    };
    u32 word = 0x01020304;
    auto io = [&](U at, U write) { return vm_io(m, at, reinterpret_cast<Byte*>(&word), 4, write); };
    auto run = [&](U at) {
        m->cpu.pc = at;
        m->cpu.delayed = false;
        return vm_run(m, 100);
    };

    // Guest zero fills need no private bytes. Permission checks still span the whole store.
    m->write8(data, 0);
    m->write16(data + 2, 0);
    m->write32(data + 0xFFC, 0);
    CHECK(!m->page(data).own && m->read32(data + 0xFFC) == 0);
    try {
        m->write32(ro - 2, 0);
        CHECK(false);
    } catch (const Fault& f) {
        CHECK(f.address == ro && f.kind == denied);
    }
    m->observe(data, data + 4096);
    m->write32(data, 0);
    CHECK(m->ports->words.size() == 1 && m->ports->words[0] == 0);
    m->unobserve();
    CHECK(io(data + 8, 0) == 0 && word == 0);
    word = 0x01020304;
    CHECK(io(ro, 1) == denied && io(code, 1) == denied && io(0x8000, 0) == unmapped);
    CHECK(io(data + 0x0FFE, 1) == 0);  // across two writable pages
    word = 0;
    CHECK(io(data + 0x0FFE, 0) == 0 && word == 0x01020304);
    m->write16(data + 0xFFE, 0);
    CHECK(m->read32(data + 0xFFE) == 0x01020000);
    CHECK(io(ro, 0) == 0 && word == 0);

    // A branch whose delay slot and target are on the next page, then a stop mid-page.
    put(0x1FFA, {0xE105, 0x0009, 0xA001, 0x7101});  // MOV, NOP, BRA 0x2004, ADD in the slot
    put(0x2004, {0x2212, 0x6322, 0x0009, 0x0009});  // MOV.L r1,@r2; MOV.L @r2,r3
    m->cpu.r[2] = data + 0x20;
    CHECK(vm_stop(m, 0x2008, 1) == 0);
    CHECK(run(0x1FFA) == 0 && m->cpu.pc == 0x2008 && m->cpu.r[3] == 6 && vm_steps(m) == 6);
    CHECK(vm_trace(m, 0) == 0x2006 && vm_trace(m, 2) == 0x2000);

    put(code, {0x0009, 0x0009, 0x0009});
    m->cpu.pc = code;
    CHECK(vm_run(m, 3) == 5 && vm_fault(m) == code + 4 && vm_trace(m, 0) == code + 4);
    CHECK(vm_run(m, 0) == 5 && vm_fault(m) == code + 4 && m->cpu.pc == code + 6);

    put(code, {0x2212, 0x0009});
    m->cpu.r[2] = ro;
    CHECK(run(code) == denied && vm_fault(m) == ro && m->cpu.pc == code);
    put(code, {0x6322});
    m->cpu.r[2] = 0x8000;
    CHECK(run(code) == unmapped && vm_fault(m) == 0x8000 && m->cpu.pc == code);
    CHECK(run(code + 1) == fetch && run(data) == fetch && run(0x8000) == fetch);
    CHECK(run(0x2FFE) == out && m->cpu.pc == 0x2FFE);  // untouched code reads as zero
    put(0x2FFE, {0x0009});
    CHECK(run(0x2FFE) == fetch && vm_fault(m) == 0x3000);  // runs off the mapping

    // Stops are per instruction, may be removed, and hold on unmapped addresses.
    CHECK(vm_stop(m, 0x2008, 0) == 0 && vm_stop(m, 0x200A, 1) == 0);
    m->cpu.r[2] = data + 0x20;
    CHECK(run(0x2004) == 0 && m->cpu.pc == 0x200A);
    CHECK(run(0x200B) == fetch);
    CHECK(vm_stop(m, 0x9000, 1) == 0 && run(0x9000) == 0 && m->cpu.pc == 0x9000);
    CHECK(run(0x9002) == fetch);

    // A call answered here returns to pr and costs no instruction.
    CHECK(vm_native(m, 0x2008, 5, 0) == 0 && vm_stop(m, 0x2008, 1) == 0);
    m->cpu.r[15] = data;
    m->cpu.r[4] = 87;
    m->cpu.pr = 0x200A;
    const auto before = vm_steps(m);
    CHECK(run(0x2008) == 0 && m->cpu.pc == 0x200A && vm_steps(m) == before);
    CHECK(vm_error(m) == 87 && vm_hits(m, 0x2008) == 1);

    // Stops set and cleared after the code has run, and one set before its page is mapped.
    CHECK(vm_stop(m, 0x2008, 0) == 0 && vm_stop(m, 0x200A, 0) == 0);
    put(code, {0x0009, 0x0009, 0x0009, 0x002B});  // ...then an unsupported form
    CHECK(run(code) == 1 && m->cpu.pc == code + 6);
    CHECK(vm_stop(m, code + 4, 1) == 0 && run(code) == 0 && m->cpu.pc == code + 4);
    CHECK(vm_stop(m, code + 4, 0) == 0 && run(code) == 1 && m->cpu.pc == code + 6);
    CHECK(vm_stop(m, 0x8002, 1) == 0 && vm_map(m, 0x8000, 0x1000, 2, nullptr) == 0);
    put(0x8000, {0x0009});
    CHECK(run(0x8000) == 0 && m->cpu.pc == 0x8002);

    // The first store to an untouched page goes the slow way, later ones do not.
    CHECK(vm_map(m, 0xA000, 0x1000, 1, nullptr) == 0);
    put(code, {0x2212, 0x6322, 0x1211, 0x5421, 0x002B});  // store, load, store, load
    m->cpu.r[1] = 0x11223344;
    m->cpu.r[2] = 0xA000;
    CHECK(run(code) == 1 && m->cpu.r[3] == 0x11223344 && m->cpu.r[4] == 0x11223344);

    // Entering a thread sets what it reads: the kernel data and GetTickCount's time.
    CHECK(vm_enter(m, 7, 1234, data + 0x800, 0x5678, 0x42) == 0 && m->thread == 7);
    CHECK(m->read32(data + 0x800) == 0x5678 && m->read32(data + 0x808) == 7 &&
          m->read32(data + 0x80C) == 0x42);
    CHECK(vm_enter(m, 7, 1234, ro, 0x5678, 0x42) == denied);

    // One call runs between the host's registers, here through GetTickCount.
    CHECK(vm_native(m, 0x2008, 8, 0) == 0 && vm_stop(m, 0x2008, 1) == 0 &&
          vm_stop(m, 0x200A, 1) == 0);
    U regs[58];
    vm_regs(m, regs, 0);
    regs[15] = data;
    regs[16] = 0x2008;
    regs[17] = 0x200A;
    const auto start = vm_steps(m);
    CHECK(vm_go(m, regs, start + 1) == 0 && regs[0] == 1234 && regs[16] == 0x200A);
    CHECK(vm_steps(m) == start && vm_hits(m, 0x2008) == 1);
    regs[16] = code;
    put(code, {0x0009, 0x0009, 0x0009});
    CHECK(vm_go(m, regs, start + 2) == 5 && regs[16] == code + 4 && vm_steps(m) == start + 2);
    regs[0] = 99;  // no step is left: the registers stay where they are
    CHECK(vm_go(m, regs, start + 2) == 5 && regs[0] == 99 && m->cpu.r[0] == 1234);
}

// Neighbours of a mapped page stay unmapped, in its group of the lookup tables and in the
// others, and no table's shared empty group is ever written.
template <class T> static bool untouched(const Lookup<T> &table) {
    for (const auto &entry : table.empty->entry)
        if (entry)
            return false;
    return true;
}

static void lookups() {
    const std::unique_ptr<Machine, void (*)(Machine *)> owner(vm_new(), vm_free);
    Machine &m = *owner;
    constexpr U edge = 0x400000, top = 0xFFFFF000; // a group boundary and the last page
    CHECK(vm_map(&m, edge - size, 2 * size, 1, nullptr) == 0 && vm_map(&m, top, size, 1, nullptr) == 0);
    m.write32(edge - 2, 0x01020304); // across the two groups
    m.write8(top, 1);
    CHECK(m.read32(edge - 2) == 0x01020304 && m.read8(top) == 1);
    Byte byte = 1;
    for (U at : {0u, edge - 2 * size, edge + size, 2 * edge - size, 2 * edge, top - size, top - edge}) {
        CHECK(vm_io(&m, at, &byte, 1, 0) == 2 && vm_io(&m, at, &byte, 1, 1) == 2);
        CHECK(!m.mapped(at, 1) && vm_stop(&m, at, 1) == 0 && vm_stop(&m, at, 0) == 0);
    }
    vm_ports(&m, edge - size, edge);
    m.write32(edge, 2);
    vm_ports(&m, 0, 0);
    CHECK(untouched(m.pages) && untouched(m.rd) && untouched(m.wr));
}

// Seeded pages: private copies of the host's bytes, taken at the first use.
namespace fills {

constexpr U start = 0x10000, token = 42;
static Byte source[3 * size + 17];
static U requests = 0;
static bool refuse = false;

static U supply(U id, U base, void *out) {
    ++requests;
    CHECK(id == token && base - start < sizeof(source));
    if (refuse)
        return 0;
    std::memcpy(out, source + (base - start), std::min<size_t>(size, sizeof(source) - (base - start)));
    return 1;
}
static U seed(Machine &m, U flags) {
    return vm_seed(&m, start, 5 * size, flags, sizeof(source), token, supply);
}

static void copies() {
    for (U i = 0; i < sizeof(source); ++i)
        source[i] = Byte(i * 7 + 3);
    requests = 0;
    const std::unique_ptr<Machine, void (*)(Machine *)> one(vm_new(), vm_free), two(vm_new(), vm_free);
    Machine &a = *one, &b = *two;
    CHECK(vm_seed(&a, start + 1, size, 1, size, token, supply) == 6);
    CHECK(vm_seed(&a, start, size, 1, size + 1, token, supply) == 6);
    CHECK(vm_seed(&a, start, size, 1, size, 0, supply) == 6);
    CHECK(vm_seed(&a, start, size, 1, size, token, nullptr) == 6);
    CHECK(vm_seed(&a, start, size, 3, size, token, supply) == 6);
    CHECK(vm_seed(&a, 0xFFFFF000, 2 * size, 1, size, token, supply) == 6);
    CHECK(seed(a, 1) == 0 && seed(b, 1) == 0 && seed(a, 1) == 6);
    CHECK(a.mapped(start, 5 * size) && !a.rd[start >> shift] && !a.wr[start >> shift]);
    CHECK(a.read32(start + 4 * size) == 0 && requests == 0); // past `initial`
    // A first store of zero must not be taken for a store into an untouched page.
    a.write8(start, 0);
    CHECK(requests == 1 && a.read8(start) == 0 && a.read8(start + 1) == source[1]);
    CHECK(b.read8(start) == source[0] && requests == 2 && a.page(start).bytes != b.page(start).bytes);
    a.write32(start + size - 2, 0xDEADBEEF); // across two pages
    CHECK(a.read32(start + size - 2) == 0xDEADBEEF && requests == 3);
    CHECK(a.read8(start + size + 2) == source[size + 2] && b.read8(start + size + 1) == source[size + 1]);
    CHECK(requests == 4);
    // A failed copy leaves the page deferred, to be asked for again.
    Byte byte = 0;
    refuse = true;
    CHECK(vm_io(&a, start + 2 * size, &byte, 1, 0) == 6 && vm_fault(&a) == start + 2 * size);
    CHECK(!a.rd[(start >> shift) + 2] && !a.wr[(start >> shift) + 2]);
    refuse = false;
    CHECK(vm_io(&a, start + 2 * size, &byte, 1, 0) == 0 && byte == source[2 * size]);
    CHECK(a.read8(start + sizeof(source) - 1) == source[sizeof(source) - 1] &&
          a.read8(start + sizeof(source)) == 0);
    std::vector<Byte> all(5 * size);
    CHECK(vm_io(&b, start, all.data(), U(all.size()), 0) == 0 &&
          !std::memcmp(all.data(), source, sizeof(source)) &&
          std::all_of(all.begin() + sizeof(source), all.end(), [](Byte x) { return !x; }));
}

// A store a read-only page refuses copies nothing, not even as the tail of a crossing one,
// which still writes its head.
static void read_only() {
    requests = 0;
    const std::unique_ptr<Machine, void (*)(Machine *)> owner(vm_new(), vm_free);
    Machine &m = *owner;
    CHECK(vm_map(&m, start - size, size, 1, nullptr) == 0 && seed(m, 0) == 0);
    Byte byte = 1;
    CHECK(vm_io(&m, start, &byte, 1, 1) == 3 && vm_fault(&m) == start && requests == 0);
    for (U at : {start, start - 2}) {
        try {
            m.write32(at, 0x11223344);
            CHECK(false);
        } catch (const Fault &f) {
            CHECK(f.address == start && f.kind == 3);
        }
    }
    CHECK(requests == 0 && m.read16(start - 2) == 0x3344);
    CHECK(m.read8(start) == source[0] && requests == 1 && !m.wr[start >> shift]);
}

// A stop set before the first fetch holds, and code runs on across seeded pages.
static void code() {
    for (U i = 0; i + 1 < sizeof(source); i += 2) {
        source[i] = 1; // ADD #1,r0
        source[i + 1] = 0x70;
    }
    requests = 0;
    const std::unique_ptr<Machine, void (*)(Machine *)> owner(vm_new(), vm_free);
    Machine &m = *owner;
    CHECK(seed(m, 2) == 0 && vm_stop(&m, start + 128, 1) == 0 && requests == 0);
    m.cpu.pc = start;
    refuse = true;
    CHECK(vm_run(&m, 100) == 6 && vm_fault(&m) == start && m.cpu.pc == start);
    refuse = false;
    CHECK(vm_run(&m, 100) == 0 && m.cpu.pc == start + 128 && m.cpu.r[0] == 64 && requests == 2);
    CHECK(vm_stop(&m, start + 128, 0) == 0);
    CHECK(vm_run(&m, 3 * size / 2 + 8 - 64) == 5 && m.cpu.pc == start + 3 * size + 16);
    CHECK(requests == 5 && m.cpu.r[0] == 3 * size / 2 + 8);
}

} // namespace fills

// vm_run's predecoded loop against Cpu::step, the reference, for every 16-bit opcode: alone,
// as the last halfword of a page, in the delay slot of seven branches and in a slot on the
// next page. The registers aim at writable, misaligned and page-crossing addresses. The
// first opcodes of each decoded form, in one rotating placement, aim at read-only and
// unmapped ones too: a fault costs an unwind, twice. A quarter of the cases have a stop at
// or just after pc.
namespace sweep {

constexpr U alone = 0x10100, pairs = 0x10200, last = 0x14FFE, crossing = 0x18FFE;
constexpr U rw = 0x20000, ro = 0x22000, hole = 0x23000;
constexpr u16 branches[] = {0x000B, 0x8D02, 0x8F02, 0xA004, 0xB004, 0x420B, 0x432B};

// The reference reads and writes the slow way, so it shares no lookup with vm_run.
struct Slow {
    Machine &m;
    Byte read8(U a) { return m.get_slow<Byte>(a); }
    u16 read16(U a) { return m.get_slow<u16>(a); }
    U read32(U a) { return m.get_slow<U>(a); }
    void write8(U a, Byte v) { m.set_slow(a, v); }
    void write16(U a, u16 v) { m.set_slow(a, v); }
    void write32(U a, U v) { m.set_slow(a, v); }
};

static U reference(Machine &m, U steps) {
    auto &c = m.cpu;
    Slow bus{m};
    try {
        for (U i = 0; i < steps;) {
            const U a = c.pc;
            m.last_address = a;
            const Page *pg = m.pages[a >> shift];
            if ((!pg || !(a & 1)) && m.stops.count(a))
                return 0;
            if (!pg || !pg->execute || (a & 1))
                return 4;
            u16 op;
            std::memcpy(&op, pg->bytes + (a & mask), sizeof(op));
            m.ring[m.total & 63] = a;
            if (!c.step(bus, op))
                return 1;
            ++m.total;
            ++i;
        }
        return 5;
    } catch (Fault f) {
        m.last_address = f.address;
        return f.kind;
    }
}

struct Result {
    U status, fault, total, regs[64], ring[64], wrote;
};

static std::uint32_t seed = 2463534242u;
static U random() {
    seed ^= seed << 13;
    seed ^= seed >> 17;
    seed ^= seed << 5;
    return seed;
}
// Hostile draws add the addresses that fault.
static U address(bool hostile) {
    const U x = random() >> 4;
    switch (random() % (hostile ? 9 : 3)) {
    case 0: return rw + 8 + x % (2 * size - 16);
    case 1: return rw + size - 4 + x % 8;  // across two writable pages
    case 2: return rw + 0x100 + 4 * (x % 16);
    case 3: return ro - 4 + x % 8;         // writable into read-only
    case 4: return ro + x % size;
    case 5: return hole - 4 + x % 8;       // read-only into unmapped
    case 6: return rw - 4 + x % 8;         // unmapped into writable
    case 7: return x % 64;
    default: return random();
    }
}

static void run() {
    const auto start = std::chrono::steady_clock::now();
    const std::unique_ptr<Machine, void (*)(Machine *)> owner(vm_new(), vm_free);
    Machine &m = *owner;
    static Byte pristine[2 * size];
    for (auto &b : pristine) b = static_cast<Byte>(random());
    for (U base : {0x10000u, 0x14000u, 0x18000u}) {
        CHECK(vm_map(&m, base, 2 * size, 2, nullptr) == 0);
        std::vector<u16> nops(size, 0x0009);
        m.transfer(base, reinterpret_cast<Byte *>(nops.data()), 2 * size, 2);
    }
    CHECK(vm_map(&m, rw, 2 * size, 1, pristine) == 0 && vm_map(&m, ro, size, 0, pristine) == 0);
    Byte *first = m.pages[rw >> shift]->own.get(), *second = m.pages[(rw >> shift) + 1]->own.get();
    const Byte *locked = m.pages[ro >> shift]->own.get();

    static Result want, got;
    U statuses[8] = {};
    static Byte written[2 * size];
    std::uint64_t cases = 0, differences = 0;
    // Each run starts from the pristine data pages; only a run that writes pays for them.
    auto dirty = [&] {
        return std::memcmp(first, pristine, size) || std::memcmp(second, pristine + size, size);
    };
    auto restore = [&] {
        std::memcpy(first, pristine, size);
        std::memcpy(second, pristine + size, size);
    };
    auto once = [&](Result &out, const sh4::Cpu &cpu, U count, bool fast) {
        m.cpu = cpu;
        m.total = 0;
        std::memset(m.ring, 0, sizeof m.ring);
        out.status = fast ? vm_run(&m, count) : reference(m, count);
        out.fault = m.last_address;
        out.total = static_cast<U>(m.total);
        vm_regs(&m, out.regs, 0);
        std::memcpy(out.ring, m.ring, sizeof out.ring);
        out.wrote = dirty();
    };
    auto check = [&](u16 op, U at, U count, bool hostile) {
        sh4::Cpu cpu{};
        for (auto &r : cpu.r) r = address(hostile);
        if (!hostile) cpu.r[0] = 4 * (random() % 32); // so @(R0,Rn) reaches memory
        cpu.pc = at;
        // Branches into this page, some to odd addresses.
        cpu.pr = (random() & 1) ? alone + random() % 128 : address(hostile);
        if (!(random() % 4)) cpu.r[2 + random() % 2] = alone + random() % 256;
        cpu.sr = random() & 0x303;
        cpu.gbr = address(hostile);
        cpu.mach = random();
        cpu.macl = random();
        cpu.fpul = random();
        cpu.fpscr = random() & 0x3C0003;
        for (int i = 0; i < 4; ++i) cpu.fr[random() % 16] = random();
        // Every opcode must run at least once outside a delay slot, without a stop.
        const U stop = at == alone || random() % 4 ? 0 : at + 2 * (random() % 3);
        if (stop) vm_stop(&m, stop, 1);
        once(want, cpu, count, false);
        if (want.wrote) {
            std::memcpy(written, first, size);
            std::memcpy(written + size, second, size);
            restore();
        }
        once(got, cpu, count, true);
        bool same = !std::memcmp(&want, &got, sizeof want);
        if (same && got.wrote)
            same = !std::memcmp(written, first, size) && !std::memcmp(written + size, second, size);
        if (got.wrote)
            restore();
        if (stop) vm_stop(&m, stop, 0);
        ++cases;
        ++statuses[want.status];
        if (!same) {
            if (++differences <= 10)
                std::printf("sweep: op %04x at %x: status %u/%u steps %u/%u pc %x/%x fault %x/%x\n",
                            op, at, want.status, got.status, want.total, got.total, want.regs[16],
                            got.regs[16], want.fault, got.fault);
        }
    };

    // How many opcodes of each decoded form have had a hostile placement.
    U aimed[256] = {};
    // Each opcode's placements are written together; a write drops the page's entries.
    u16 near[(pairs - alone) / 2 + 4 * 7];
    for (auto &h : near) h = 0x0009;
    for (U code = 0; code < 0x10000; ++code) {
        u16 op = static_cast<u16>(code);
        near[0] = op;
        for (int i = 0; i < 7; ++i) {
            near[(pairs - alone) / 2 + 4 * i] = branches[i];
            near[(pairs - alone) / 2 + 4 * i + 1] = op;
        }
        u16 over[2] = {branches[random() % 7], op};
        m.transfer(alone, reinterpret_cast<Byte *>(near), sizeof near, 2);
        m.transfer(last, reinterpret_cast<Byte *>(&op), 2, 2);
        m.transfer(crossing, reinterpret_cast<Byte *>(over), 4, 2);
        const auto form = sh4::fast::decode(op, alone).form;
        // The reference answers Slow itself, in many different instructions.
        const U budget = form == sh4::fast::Slow ? 1024 : 48;
        const U hostile = aimed[form]++ < budget ? code % 10 : 10;
        check(op, alone, 1 + random() % 3, hostile == 0);
        check(op, last, 1 + random() % 3, hostile == 1);
        for (U i = 0; i < 7; ++i) check(op, pairs + 8 * i, 2 + random() % 2, hostile == 2 + i);
        check(op, crossing, 2 + random() % 2, hostile == 9);
        if (std::memcmp(locked, pristine, size)) {
            std::printf("sweep: op %04x changed the read-only page\n", op);
            ++differences;
            break;
        }
    }
    CHECK(differences == 0);
    std::printf("status:"); for (U n : statuses) std::printf(" %u", n); std::printf("\n");
    std::printf("sweep: %llu cases, %llu differences, %.2f s\n",
                static_cast<unsigned long long>(cases), static_cast<unsigned long long>(differences),
                std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count());
}

// The sweep runs one opcode at a time. Each pair here runs in short budgets, from a delay
// slot, from either half and with a stop set between the halves after they were decoded.
static void fused() {
    using namespace sh4::fast;
    std::vector<u16> ops[256];
    for (U op = 0; op < 0x10000; ++op)
        ops[decode(static_cast<u16>(op), alone).form].push_back(static_cast<u16>(op));
    const std::unique_ptr<Machine, void (*)(Machine *)> one(vm_new(), vm_free), two(vm_new(), vm_free);
    Machine &want = *one, &got = *two;
    for (Machine *m : {&want, &got}) {
        CHECK(vm_map(m, 0x10000, 2 * size, 2, nullptr) == 0);
        CHECK(vm_map(m, rw, 2 * size, 1, nullptr) == 0 && vm_map(m, ro, size, 0, nullptr) == 0);
    }
    U differences = 0;
    auto check = [&](U count) {
        const U a = reference(want, count), b = vm_run(&got, count);
        U x[64]{}, y[64]{};
        vm_regs(&want, x, 0);
        vm_regs(&got, y, 0);
        bool same = a == b && want.total == got.total && want.last_address == got.last_address &&
                    !std::memcmp(x, y, sizeof x) && !std::memcmp(want.ring, got.ring, sizeof got.ring);
        for (U at = rw; at < rw + 2 * size; at += size)
            same = same && !std::memcmp(want.page(at).bytes, got.page(at).bytes, size);
        if (!same && ++differences <= 10)
            std::printf("pairs: status %u/%u pc %x/%x\n", a, b, x[16], y[16]);
    };
    sh4::Cpu cpu{};
    auto reset = [&](U at) {
        for (Machine *m : {&want, &got}) {
            m->cpu = cpu;
            m->cpu.pc = at;
        }
    };
    auto install = [&](U at, std::vector<u16> code) {
        for (Machine *m : {&want, &got})
            m->transfer(at, reinterpret_cast<Byte *>(code.data()), static_cast<U>(2 * code.size()), 2);
    };
    auto stop = [&](U at, U enable) {
        for (Machine *m : {&want, &got})
            vm_stop(m, at, enable);
    };
    constexpr Form forms[][2] = {
#define SH4_PAIR(A, B) {A, B},
        SH4_PAIRS(SH4_PAIR)
#undef SH4_PAIR
    };
    // Mid-page, the last offset that pairs, and the one whose second half ends the page.
    for (const auto &form : forms)
        for (U at : {alone, 0x10000 + size - 6, 0x10000 + size - 4})
            for (U trial = 0; trial < 8; ++trial) {
                for (auto &r : cpu.r) r = address(trial >= 4);
                if (trial < 4) cpu.r[0] = 4 * (random() % 32);
                cpu.sr = random() & 1;
                cpu.pr = alone + 0x40;
                // BRA to at + 4, with the first half in its slot.
                install(at - 2, {0xA001, ops[form[0]][random() % ops[form[0]].size()],
                                 ops[form[1]][random() % ops[form[1]].size()], 0x0009});
                for (U from : {at - 2, at, at + 2})
                    for (U count = 0; count < 4; ++count) {
                        reset(from);
                        check(count);
                        check(2);
                    }
                CHECK((got.page(at).decoded[(at & mask) >> 1].form > Stop) == (at != 0x10000 + size - 4));
                stop(at + 2, 1);
                for (U from : {at - 2, at}) {
                    reset(from);
                    check(3);
                }
                stop(at + 2, 0);
                reset(at);
                check(2);
            }
    // A warm loop with a store and a slot, across a page end, in uneven budgets.
    for (U at : {alone, 0x10000 + size - 6}) {
        install(at, {0x6212, 0x7201, 0x2122, 0x4310, 0x8FFA, 0x342C});
        cpu = {};
        cpu.r[1] = rw;
        cpu.r[3] = 100;
        reset(at);
        for (U count = 0; count < 40; ++count) check(count);
    }
    CHECK(differences == 0);
}

}  // namespace sweep

static void benchmark() {
    Cpu c; Bus b;
    // loop: load, add, store, DT, BF/S, slot
    const u16 code[] = {0x6212, 0x7201, 0x2122, 0x4310, 0x8FFA, 0x332C, 0xAFFE, 0x0009};
    std::memcpy(&b.ram[0x100], code, sizeof code);
    c.pc = 0x100; c.r[1] = 0x1000; c.r[3] = 0x7FFFFFFF;
    const long steps = 60000000;
    const auto start = std::chrono::steady_clock::now();
    for (long i = 0; i < steps; ++i)
        if (!c.step(b)) std::abort();
    const double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
    std::printf("bench: %.0f M steps/s (r2=%u)\n", steps / s / 1e6, c.r[2]);
    CHECK(steps / s > 1e6);
}

int main() {
    integer();
    division();
    memory_and_branches();
    stops();
    fpu();
    machine();
    lookups();
    fills::copies();
    fills::read_only();
    fills::code();
    sweep::run();
    sweep::fused();
    benchmark();
    std::printf("%d checks, %d failures\n", checks, failures);
    return failures != 0;
}
