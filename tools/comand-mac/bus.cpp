// Interpreter bridge. Guest memory and export addresses are never host pointers.
#include "cpu/decoded.hpp"
#include "cpu/sh4.hpp"
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <memory>
#include <new>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

using U = std::uint32_t;
using Byte = std::uint8_t;
static constexpr U shift = 12, size = 1u << shift, mask = size - 1;
struct Fault {
    U address, kind;
};
// Guest memory costs nothing until written: an untouched page reads as the shared zero page.
static const Byte zeros[size] = {};
// Writes the page at `base` of the host's source `token` to `out`, which is zeroed. Zero
// when it cannot. Only the number crosses, never a pointer to the source.
using Supply = U (*)(U token, U base, void *out);
struct Page {
    const Byte *bytes = zeros;
    std::unique_ptr<Byte[]> own;
    bool write = false, execute = false, port = false;
    U source = 0; // the host's number for the bytes this page takes at its first use
    // One entry per halfword, from the first time the page runs.
    std::unique_ptr<sh4::fast::Decoded[]> decoded;
    Byte *writable() {
        if (!own) {
            own = std::make_unique<Byte[]>(size);
            bytes = own.get();
        }
        return own.get();
    }
};
// CE calls that never wait, answered without leaving vm_run. A declined call stops as
// usual, so the host still raises its errors and schedules contention.
struct Native {
    U op, operand;
    std::uint64_t hits = 0;
};
struct Lock {
    U owner = 0;
    int count = 0;
};
// The stores a device's two write-only ports have taken since the host last drained them.
struct Ports {
    static constexpr size_t cap = 1u << 20;
    U data, commit;
    // Each commit is the number of data words before it, doubled, plus the bit stored.
    std::vector<U> words, commits;
    bool invalid = false; // an access the ports do not have, or more than `cap` of them
    void store(U a, U v, U width) {
        if (width != 4 || words.size() + commits.size() >= cap)
            invalid = true;
        else if (a == data)
            words.push_back(v);
        else if (a == commit && v <= 1)
            commits.push_back(U(words.size() * 2) + v);
        else
            invalid = true;
    }
    void clear() {
        words.clear();
        commits.clear();
        invalid = false;
    }
};
// One entry per 4 KiB of the address space, in groups of 1024. A group is private from the
// first page mapped in it. Until then it is this table's one empty group, never written.
template <class T> struct Lookup {
    static constexpr U bits = 10, count = 1u << bits, groups = 1u << (32 - shift - bits);
    struct Group {
        T entry[count]{};
    };
    std::unique_ptr<Group> empty = std::make_unique<Group>();
    std::unique_ptr<Group *[]> root = std::make_unique<Group *[]>(groups);
    std::vector<std::unique_ptr<Group>> held;
    Lookup() { std::fill_n(root.get(), groups, empty.get()); }
    T &operator[](U i) { return root[i >> bits]->entry[i & (count - 1)]; }
    void ensure(U i) {
        auto &group = root[i >> bits];
        if (group == empty.get()) {
            held.push_back(std::make_unique<Group>());
            group = held.back().get();
        }
    }
};
struct Machine {
    Lookup<Page *> pages;
    // Host pointers by page: loads from any mapped page, stores to writable pages that
    // have their own bytes. They only repeat what `pages` says; a miss takes the slow path.
    // Only a page `pages` holds is ever written, so no empty group is.
    Lookup<const Byte *> rd;
    Lookup<Byte *> wr;
    std::vector<std::unique_ptr<Page>> owned;
    std::unordered_set<U> stops;
    Supply supply = nullptr; // fills the pages that have a `source`
    sh4::Cpu cpu{};
    std::uint64_t total = 0;
    U last_address = 0;
    U ring[64]{};
    std::unordered_map<U, Native> native;
    std::unordered_map<U, Lock> locks; // critical sections by guest address
    U thread = 0;
    U now = 0;                               // the process's time in milliseconds
    U error = 0;                             // the process's last error
    std::unique_ptr<Ports> ports;
    std::unique_ptr<std::uint16_t[]> ctype; // CT_CTYPE1 of the first 256 UTF-16 units
    Machine() = default;
    Machine(const Machine &) = delete;
    Machine &operator=(const Machine &) = delete;
    // The page of a load or, with `writing`, of a store. A read-only page refuses the
    // store before anything is copied into it.
    Page &page(U a, bool writing = false) {
        auto *p = pages[a >> shift];
        if (!p)
            throw Fault{a, 2};
        if (writing && !p->write)
            throw Fault{a, 3};
        if (p->source)
            populate(*p, a);
        return *p;
    }
    // A seeded page takes its own copy before the first access. Until then it is in neither
    // `rd` nor `wr`, and a failure leaves it there.
    __attribute__((noinline)) void populate(Page &p, U a) {
        auto bytes = std::make_unique<Byte[]>(size);
        if (!supply(p.source, a & ~mask, bytes.get()))
            throw Fault{a, 6};
        p.own = std::move(bytes);
        p.bytes = p.own.get();
        p.source = 0;
        backed(p, a);
    }
    // The page's bytes, its own from now on.
    Byte *backed(Page &p, U a) {
        Byte *own = p.writable();
        rd[a >> shift] = own;
        if (p.write && !p.port)
            wr[a >> shift] = own;
        return own;
    }
    // The pages of observed ports stay out of `wr`, so only their stores pay for the look.
    void observe(U data, U commit) {
        if (ports || ((data | commit) & 3) || data >> shift == commit >> shift ||
            !page(data).write || !page(commit).write)
            throw Fault{data, 6};
        ports = std::make_unique<Ports>();
        ports->data = data;
        ports->commit = commit;
        for (U a : {data, commit}) {
            page(a).port = true;
            wr[a >> shift] = nullptr;
        }
    }
    void unobserve() {
        if (!ports)
            return;
        for (U a : {ports->data, ports->commit}) {
            auto &p = page(a);
            p.port = false;
            wr[a >> shift] = p.write ? p.own.get() : nullptr;
        }
        ports.reset();
    }
    // Fills the entry for an even address on an executable page. vm_stop clears it.
    __attribute__((noinline)) void fill(const Page &p, U a, sh4::fast::Decoded &e) {
        using namespace sh4::fast;
        auto decoded = [&](U at) {
            std::uint16_t op;
            std::memcpy(&op, p.bytes + (at & mask), sizeof(op));
            return decode(op, at);
        };
        const U offset = a & mask;
        if (stops.count(a))
            e.form = Stop;
        else if (offset == size - 2)
            e.form = Slow; // the fast loop runs straight on except here, where it checks the page
        else {
            e = decoded(a);
            // Neither half of a pair is a stop or the last halfword of the page.
            if (offset >= size - 4 || stops.count(a + 2))
                return;
            const Decoded next = decoded(a + 2);
            if (const Form both = pair(e.form, next.form); both != Undecoded) {
                e.form = both;
                // The second half keeps an entry of its own, for jumps and split budgets.
                if (auto &own = p.decoded[(offset >> 1) + 1]; own.form == Undecoded)
                    own = next;
            }
        }
    }
    void map(U a, U n, U flags) {
        if (!n || n - 1 > UINT32_MAX - a || n > 64 * 1024 * 1024 || (flags & 3) == 3)
            throw Fault{a, 6};
        for (U idx = a >> shift; idx <= ((a + n - 1) >> shift); ++idx) {
            if (pages[idx])
                throw Fault{idx << shift, 6};
            pages.ensure(idx);
            rd.ensure(idx);
            wr.ensure(idx);
            auto p = std::make_unique<Page>();
            p->write = flags & 1;
            p->execute = flags & 2;
            owned.push_back(std::move(p));
            pages[idx] = owned.back().get();
            rd[idx] = zeros;
        }
    }
    template <typename T> __attribute__((always_inline)) T get(U a) {
        if (const Byte *h = rd[a >> shift]; h && (a & mask) <= size - sizeof(T)) {
            T t;
            std::memcpy(&t, h + (a & mask), sizeof(T));
            return t;
        }
        return get_slow<T>(a);
    }
    template <typename T> __attribute__((noinline)) T get_slow(U a) {
        auto &p = page(a);
        T t{};
        if ((a & mask) + sizeof(T) <= size)
            std::memcpy(&t, &p.bytes[a & mask], sizeof(T));
        else
            for (U i = 0; i < sizeof(T); ++i)
                t |= T(page(a + i).bytes[(a + i) & mask]) << (8 * i);
        return t;
    }
    template <typename T> __attribute__((always_inline)) void set(U a, T t) {
        if (Byte *h = wr[a >> shift]; h && (a & mask) <= size - sizeof(T)) {
            std::memcpy(h + (a & mask), &t, sizeof(T));
            return;
        }
        set_slow(a, t);
    }
    template <typename T> __attribute__((noinline)) void set_slow(U a, T t) {
        auto &p = page(a, true);
        if (p.port)
            ports->store(a, U(t), sizeof(T));
        if ((a & mask) + sizeof(T) <= size) {
            // Large CE banks are cleared by the guest before use. An untouched page
            // already reads as zero. Ports still observe every store.
            if (t || p.bytes != zeros)
                std::memcpy(backed(p, a) + (a & mask), &t, sizeof(T));
        } else
            for (U i = 0; i < sizeof(T); ++i) {
                auto &tail = page(a + i, true);
                if (tail.port)
                    ports->invalid = true;
                backed(tail, a + i)[(a + i) & mask] = Byte(t >> (i * 8));
            }
    }
    bool mapped(U a, U n, bool write = false) {
        if (n - 1 > UINT32_MAX - a)
            return false;
        for (auto *p : {pages[a >> shift], pages[(a + n - 1) >> shift]})
            if (!p || (write && !p->write))
                return false;
        return true;
    }
    bool lock(U a, U me) {
        auto &l = locks[a];
        if (l.owner && l.owner != me)
            return false;
        l.owner = me;
        ++l.count;
        return true;
    }
    bool unlock(U a, U me) {
        auto l = locks.find(a);
        if (l == locks.end() || !l->second.count || l->second.owner != me)
            return false;
        if (!--l->second.count)
            l->second.owner = 0;
        return true;
    }
    bool serve(U at) {
        auto found = native.find(at);
        if (found == native.end() || !mapped(cpu.r[15] + 16, 16)) // the arguments on the stack
            return false;
        auto &call = found->second;
        const U arg = cpu.r[4];
        U result = 0;
        switch (call.op) {
        case 1: // EnterCriticalSection, uncontended
            if (!lock(arg, thread))
                return false;
            result = 1;
            break;
        case 2: // LeaveCriticalSection
            if (!unlock(arg, thread))
                return false;
            break;
        case 3: // InterlockedIncrement or Decrement, by the operand
            if (!mapped(arg, 4, true))
                return false;
            result = get<U>(arg) + call.operand;
            set(arg, result);
            break;
        case 4: // __GetUserKData, from the block at the operand
            if (arg > UINT32_MAX - call.operand || !mapped(call.operand + arg, 4))
                return false;
            result = get<U>(call.operand + arg);
            break;
        case 5: // SetLastError
            error = arg;
            break;
        case 6: // GetStringTypeExW
            if (!string_type())
                return false;
            result = 1;
            break;
        case 7: // MultiByteToWideChar
            if (!widen(result))
                return false;
            break;
        case 8: // GetTickCount
            result = now;
            break;
        default:
            return false;
        }
        ++call.hits;
        cpu.r[0] = result;
        cpu.pc = cpu.pr;
        return true;
    }
    // CT_CTYPE1 of up to 256 units of Latin-1. Anything else is the host's.
    bool string_type() {
        const U kind = cpu.r[5], src = cpu.r[6], n = cpu.r[7], out = get<U>(cpu.r[15] + 16);
        if (!ctype || kind != 1 || n > 256)
            return false;
        if (!n)
            return true;
        const U bytes = 2 * n;
        // Overlapping buffers would change units still to be read.
        if (!mapped(src, bytes) || !mapped(out, bytes, true) || (src < out + bytes && out < src + bytes))
            return false;
        std::uint16_t flags[256];
        for (U i = 0; i < n; ++i) {
            const auto unit = get<std::uint16_t>(src + 2 * i);
            if (unit > 0xFF)
                return false;
            flags[i] = ctype[unit];
        }
        transfer(out, reinterpret_cast<Byte *>(flags), bytes, 1);
        return true;
    }
    // Up to 512 ASCII bytes, which every served code page maps to the same units.
    bool widen(U &result) {
        const U page = cpu.r[4], src = cpu.r[6];
        U n = cpu.r[7];
        const U out = get<U>(cpu.r[15] + 16), cap = get<U>(cpu.r[15] + 20);
        if (page != 0 && page != 932 && page != 1252 && page != 65001)
            return false;
        const bool terminated = n == UINT32_MAX;
        if (!terminated && (n > 512 || (n && !mapped(src, n))))
            return false;
        std::uint16_t wide[512];
        for (U i = 0;; ++i) {
            if (!terminated && i == n)
                break;
            if (terminated && (i == 512 || !mapped(src + i, 1)))
                return false;
            const Byte b = get<Byte>(src + i);
            if (b >= 0x80)
                return false;
            wide[i] = b;
            if (terminated && !b) {
                n = i + 1;
                break;
            }
        }
        if (cap && n) {
            if (n > cap || !mapped(out, 2 * n, true))
                return false;
            transfer(out, reinterpret_cast<Byte *>(wide), 2 * n, 1);
        }
        result = n;
        return true;
    }
    Byte read8(U a) { return get<Byte>(a); }
    std::uint16_t read16(U a) { return get<std::uint16_t>(a); }
    U read32(U a) { return get<U>(a); }
    void write8(U a, Byte v) { set(a, v); }
    void write16(U a, std::uint16_t v) { set(a, v); }
    void write32(U a, U v) { set(a, v); }
    void transfer(U a, Byte *data, U n, U mode) {
        if (n && n - 1 > UINT32_MAX - a)
            throw Fault{a, 6};
        while (n) {
            auto &p = page(a, mode == 1);
            U len = std::min(n, size - (a & mask));
            if (mode == 0)
                std::memcpy(data, p.bytes + (a & mask), len);
            else {
                if (mode == 1 && p.port)
                    ports->invalid = true; // the host must not feed a device's port
                // Zeros over an untouched page, as in an image's zero-filled data, change nothing.
                if (p.own || std::memcmp(data, zeros, len)) {
                    std::memcpy(backed(p, a) + (a & mask), data, len);
                    p.decoded.reset(); // the host may rewrite code it has mapped
                }
            }
            n -= len;
            a += len;
            data += len;
        }
    }
};
extern "C" {
Machine *vm_new() noexcept {
    try {
        return new Machine;
    } catch (...) {
        return nullptr;
    }
}
void vm_free(Machine *m) { delete m; }
U vm_map(Machine *m, U a, U n, U flags, Byte *init) {
    try {
        m->map(a, n, flags);
        if (init)
            m->transfer(a, init, n, 2);
        return 0;
    } catch (...) {
        return 6;
    }
}
// Maps [a, a + n) like vm_map. Each page of its first `initial` bytes takes them from
// `supply` at its first use.
U vm_seed(Machine *m, U a, U n, U flags, U initial, U token, Supply supply) {
    if ((a & mask) || !initial || initial > n || !token || !supply ||
        (m->supply && m->supply != supply))
        return 6;
    try {
        m->map(a, n, flags);
        m->supply = supply;
        for (U idx = a >> shift; idx <= ((a + initial - 1) >> shift); ++idx) {
            m->pages[idx]->source = token;
            m->rd[idx] = nullptr;
        }
        return 0;
    } catch (...) {
        return 6;
    }
}
U vm_io(Machine *m, U a, Byte *bytes, U n, U write) {
    try {
        m->transfer(a, bytes, n, write ? 1 : 0);
        return 0;
    } catch (Fault f) {
        m->last_address = f.address;
        return f.kind;
    } catch (...) {
        return 6;
    }
}
U vm_regs(Machine *m, U *vals, U write) {
    auto &c = m->cpu;
    U i = 0;
    auto reg = [&](auto &v) {
        if (write)
            v = vals[i++];
        else
            vals[i++] = v;
    };
    for (auto &v : c.r)
        reg(v);
    reg(c.pc);
    reg(c.pr);
    reg(c.sr);
    reg(c.gbr);
    reg(c.mach);
    reg(c.macl);
    reg(c.fpul);
    reg(c.fpscr);
    for (auto &v : c.fr)
        reg(v);
    for (auto &v : c.xf)
        reg(v);
    reg(c.delayed);
    reg(c.target);
    return i;
}
U vm_stop(Machine *m, U a, U enable) {
    try {
        if (enable)
            m->stops.insert(a);
        else
            m->stops.erase(a);
        if (auto *p = m->pages[a >> shift]; p && p->decoded) {
            // Decode again, with or without the stop, also a pair that ends here.
            const U i = (a & mask) >> 1;
            p->decoded[i] = {};
            if (i)
                p->decoded[i - 1] = {};
        }
        return 0;
    } catch (...) {
        return 6;
    }
}
// Op 0 returns the address to the host.
U vm_native(Machine *m, U a, U op, U operand) {
    try {
        if (op)
            m->native[a] = {op, operand};
        else
            m->native.erase(a);
        return 0;
    } catch (...) {
        return 6;
    }
}
// Observe the stores to two port registers of mapped pages. Zeros release them.
U vm_ports(Machine *m, U data, U commit) {
    try {
        if (data || commit)
            m->observe(data, commit);
        else
            m->unobserve();
        return 0;
    } catch (...) {
        return 6;
    }
}
// Move the data words, then the commits, to `out` and return their number. With less room than
// that, only return it. -1 after an unsupported access, or without observed ports.
int vm_take(Machine *m, U *out, U cap, U *split) {
    auto *p = m->ports.get();
    if (!p)
        return -1;
    if (p->invalid) {
        p->clear();
        return -1;
    }
    const U n = U(p->words.size() + p->commits.size());
    if (!out || cap < n)
        return int(n);
    *split = U(p->words.size());
    std::copy(p->commits.begin(), p->commits.end(),
              std::copy(p->words.begin(), p->words.end(), out));
    p->clear();
    return int(n);
}
U vm_error(Machine *m) { return m->error; }
void vm_set_error(Machine *m, U value) { m->error = value; }
U vm_ctype(Machine *m, const std::uint16_t *table) {
    try {
        m->ctype = std::make_unique<std::uint16_t[]>(256);
        std::memcpy(m->ctype.get(), table, 512);
        return 0;
    } catch (...) {
        return 6;
    }
}
std::uint64_t vm_hits(Machine *m, U a) {
    auto found = m->native.find(a);
    return found == m->native.end() ? 0 : std::exchange(found->second.hits, 0);
}
// What the next thread to run sees: its id, the time and the kernel data words at `kdata`.
U vm_enter(Machine *m, U id, U now, U kdata, U tls, U pid) {
    m->thread = id;
    m->now = now;
    try {
        m->set<U>(kdata, tls);
        m->set<U>(kdata + 8, id);
        m->set<U>(kdata + 12, pid);
        return 0;
    } catch (Fault f) {
        m->last_address = f.address;
        return f.kind;
    } catch (...) {
        return 6;
    }
}
U vm_lock(Machine *m, U a, U thread) {
    try {
        return m->lock(a, thread);
    } catch (...) {
        return 0;
    }
}
U vm_unlock(Machine *m, U a, U thread) { return m->unlock(a, thread); }
U vm_forget_lock(Machine *m, U a) { return U(m->locks.erase(a)); }
U vm_run(Machine *m, U steps) {
    using namespace sh4::fast;
    auto &c = m->cpu;
    auto &r = c.r;
    // The fast loop keeps the pc and the step count here. Every exit writes them back.
    std::uint64_t total = m->total;
    const std::uint64_t end = total + steps;
    U a = c.pc;
    bool fast = false; // only `a` holds the current pc
    auto leave = [&](U status) {
        if (fast)
            c.pc = a;
        m->total = total;
        return status;
    };
    try {
        while (total < end) {
            a = c.pc;
            m->last_address = a;
            Page *pg = m->pages[a >> shift];
            const bool runs = pg && pg->execute && !(a & 1);
            Decoded *entries = nullptr;
            if (runs) {
                if (!pg->decoded) {
                    if (pg->source)
                        m->populate(*pg, a);
                    pg->decoded = std::make_unique<Decoded[]>(size / 2);
                }
                entries = pg->decoded.get();
                if (entries[(a & mask) >> 1].form == Undecoded)
                    m->fill(*pg, a, entries[(a & mask) >> 1]);
            }
            // A stop holds on any mapped or unmapped address, but not inside an instruction.
            if (runs ? entries[(a & mask) >> 1].form == Stop
                     : (!pg || !(a & 1)) && m->stops.count(a) != 0) {
                if (a == c.pr && m->native.count(a))
                    return leave(4); // this service would return straight to itself
                if (!m->serve(a))
                    return leave(0);
                continue; // a service costs no instruction
            }
            if (!runs)
                return leave(4);
            // Stay on this page. Mappings and stops cannot change during a run, and
            // executable pages are never writable, so the entries stay current.
            const U base = a & ~mask;
            const Byte *const code = pg->bytes;
            fast = true;
            auto set_t = [&](bool t) { c.sr = (c.sr & ~sh4::Cpu::T) | U(t); };
            auto sx8 = [](U v) { return U(std::int32_t(std::int8_t(v))); };
            auto sx16 = [](U v) { return U(std::int32_t(std::int16_t(v))); };
            auto branch = [&](U to) {
                c.delayed = true;
                c.target = to;
            };
            enum Path { Next, Delay, Redirect, Reference };
            // The one implementation of each form, specialized by inlining where the form is
            // known. Every load and store comes before the register changes, so a fault
            // leaves none.
            auto run = [&](Form form, Decoded in) __attribute__((always_inline)) -> Path {
                const U n = in.nm >> 4, k = in.nm & 15, imm = U(std::int32_t(in.imm));
                switch (form) {
                case Mov: r[n] = r[k]; break;
                case AddI: r[n] += imm; break;
                case MovI: r[n] = imm; break;
                case Add: r[n] += r[k]; break;
                case Sub: r[n] -= r[k]; break;
                case And: r[n] &= r[k]; break;
                case Or: r[n] |= r[k]; break;
                case Xor: r[n] ^= r[k]; break;
                case Tst: set_t((r[n] & r[k]) == 0); break;
                case LdlD: r[n] = m->get<U>(r[k] + imm); break;
                case Ldl: r[n] = m->get<U>(r[k]); break;
                case LdlInc: { const U v = m->get<U>(r[k]); r[k] += 4; r[n] = v; } break;
                case Ldb: r[n] = sx8(m->get<Byte>(r[k])); break;
                case Ldw: r[n] = sx16(m->get<std::uint16_t>(r[k])); break;
                case LdbInc: { const U v = sx8(m->get<Byte>(r[k])); r[k] += 1; r[n] = v; } break;
                case LdwInc: { const U v = sx16(m->get<std::uint16_t>(r[k])); r[k] += 2; r[n] = v; } break;
                case LdbR0D: r[0] = sx8(m->get<Byte>(r[k] + imm)); break;
                case LdwR0D: r[0] = sx16(m->get<std::uint16_t>(r[k] + imm)); break;
                case LdlR0: r[n] = m->get<U>(r[k] + r[0]); break;
                case LdbR0: r[n] = sx8(m->get<Byte>(r[k] + r[0])); break;
                case StlD: m->set<U>(r[n] + imm, r[k]); break;
                case Stl: m->set<U>(r[n], r[k]); break;
                case Stb: m->set<Byte>(r[n], Byte(r[k])); break;
                case Stw: m->set<std::uint16_t>(r[n], std::uint16_t(r[k])); break;
                case StlDec: m->set<U>(r[n] - 4, r[k]); r[n] -= 4; break;
                case StbR0D: m->set<Byte>(r[k] + imm, Byte(r[0])); break;
                case StwR0D: m->set<std::uint16_t>(r[k] + imm, std::uint16_t(r[0])); break;
                case StlR0: m->set<U>(r[n] + r[0], r[k]); break;
                case StbR0: m->set<Byte>(r[n] + r[0], Byte(r[k])); break;
                case CmpEq: set_t(r[n] == r[k]); break;
                case CmpHs: set_t(r[n] >= r[k]); break;
                case CmpGe: set_t(std::int32_t(r[n]) >= std::int32_t(r[k])); break;
                case CmpHi: set_t(r[n] > r[k]); break;
                case CmpGt: set_t(std::int32_t(r[n]) > std::int32_t(r[k])); break;
                case CmpEqI: set_t(r[0] == imm); break;
                case TstI: set_t((r[0] & imm) == 0); break;
                case AndI: r[0] &= imm; break;
                case OrI: r[0] |= imm; break;
                case Dt: --r[n]; set_t(r[n] == 0); break;
                case ExtuB: r[n] = r[k] & 0xFF; break;
                case ExtuW: r[n] = r[k] & 0xFFFF; break;
                case ExtsB: r[n] = sx8(r[k]); break;
                case ExtsW: r[n] = sx16(r[k]); break;
                case Neg: r[n] = 0u - r[k]; break;
                case Not: r[n] = ~r[k]; break;
                case Shll: set_t(r[n] >> 31); r[n] <<= 1; break;
                case Shlr: set_t(r[n] & 1); r[n] >>= 1; break;
                case Shar: set_t(r[n] & 1); r[n] = U(std::int32_t(r[n]) >> 1); break;
                case Shll2: r[n] <<= 2; break;
                case Shll8: r[n] <<= 8; break;
                case Shll16: r[n] <<= 16; break;
                case Shlr2: r[n] >>= 2; break;
                case Shlr8: r[n] >>= 8; break;
                case Shlr16: r[n] >>= 16; break;
                case Nop: break;
                case StsPr: r[n] = c.pr; break;
                case StsLPr: m->set<U>(r[n] - 4, c.pr); r[n] -= 4; break;
                case LdsLPr: { const U v = m->get<U>(r[n]); r[n] += 4; c.pr = v; } break;
                case LdlPc: r[n] = m->get<U>(a + imm); break;
                case LdwPc: r[n] = sx16(m->get<std::uint16_t>(a + imm)); break;
                case Bt: if (c.sr & sh4::Cpu::T) { a += imm; return Redirect; } break;
                case Bf: if (!(c.sr & sh4::Cpu::T)) { a += imm; return Redirect; } break;
                case Bts: branch((c.sr & sh4::Cpu::T) ? a + imm : a + 4); return Delay;
                case Bfs: branch((c.sr & sh4::Cpu::T) ? a + 4 : a + imm); return Delay;
                case Bra: branch(a + imm); return Delay;
                case Bsr: c.pr = a + 4; branch(a + imm); return Delay;
                case Rts: branch(c.pr); return Delay;
                case Jsr: { const U to = r[n]; c.pr = a + 4; branch(to); } return Delay;
                case Jmp: branch(r[n]); return Delay;
                default: return Reference;
                }
                return Next;
            };
            auto trace = [&] { m->ring[total & 63] = a; };
            // Straight-line code goes to the next entry without looking at the page. A delay
            // slot moves the limit to stop after one instruction.
            std::uint64_t limit = c.delayed ? total + 1 : end;
            for (;;) {
                const Decoded e = entries[(a - base) >> 1];
                Path path = Reference;
                switch (e.form) {
                // The pc and the count move on between the halves, so a budget, a finished
                // delay slot and a fault leave what two single steps would.
#define SH4_PAIR(A, B)                                                            \
    case Pair_##A##_##B:                                                          \
        static_assert(A < LdlPc, "the first half runs straight on, also in a slot"); \
        trace();                                                                  \
        run(A, e);                                                                \
        a += 2;                                                                   \
        if (++total == limit)                                                     \
            goto retire;                                                          \
        trace();                                                                  \
        path = run(B, entries[(a - base) >> 1]);                                  \
        break;
                    SH4_PAIRS(SH4_PAIR)
#undef SH4_PAIR
#define SH4_SINGLE(F)                                                             \
    case F:                                                                       \
        trace();                                                                  \
        if (!slot_illegal(F) || !c.delayed)                                       \
            path = run(F, e);                                                     \
        break;
                    SH4_FORMS(SH4_SINGLE)
#undef SH4_SINGLE
                case Slow: trace(); break;
                case Undecoded:
                case Stop: goto page;
                }
                if (path == Delay)
                    goto delay;
                if (path == Redirect)
                    goto redirected;
                if (path == Reference) { // also slot-illegal forms
                    std::uint16_t op;
                    std::memcpy(&op, code + (a & mask), sizeof(op));
                    m->last_address = a;
                    c.pc = a;
                    if (!c.step(*m, op))
                        return leave(1);
                    a = c.pc; // step() has finished any slot
                    goto redirected;
                }
                a += 2;
                if (++total != limit)
                    continue;
            retire:
                if (!c.delayed)
                    break;
                c.delayed = false;
                a = c.target;
                goto moved;
            delay:
                a += 2;
            redirected:
                ++total;
            moved:
                // A branch may leave the page or land on an odd address.
                if (total == end || (a & (~mask | 1)) != base)
                    break;
                limit = c.delayed ? total + 1 : end;
            }
        page:
            c.pc = a;
            fast = false;
        }
        // A budget stop reports the last executed instruction, even within a fast block.
        if (steps)
            m->last_address = m->ring[(total - 1) & 63];
        return leave(5);
    } catch (Fault f) {
        m->last_address = f.address;
        return leave(f.kind);
    } catch (...) {
        return leave(6);
    }
}
// One guest run up to the step `end`: load the registers, run, store them. With no step
// left, both sides keep their registers.
U vm_go(Machine *m, U *regs, std::uint64_t end) {
    if (m->total >= end)
        return 5;
    vm_regs(m, regs, 1);
    const U status = vm_run(m, U(end - m->total));
    vm_regs(m, regs, 0);
    return status;
}
U vm_fault(Machine *m) { return m->last_address; }
std::uint64_t vm_steps(Machine *m) { return m->total; }
U vm_trace(Machine *m, U i) {
    return i < 64 && i < m->total ? m->ring[(m->total - 1 - i) & 63] : 0;
}
}
