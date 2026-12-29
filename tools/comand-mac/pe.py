"""Windows CE SH-4 PE files: write ours, and load them as `ce.Module` does the ROM's."""

import struct
from datetime import datetime

import ce
from rom import E32, O32, Rom, Section
from rom import Module as RomModule

SH4, WINDOWS_CE = 0x1A6, 9
CODE, DATA, RDATA, DISCARD = 0x60000020, 0xC0000040, 0x40000040, 0x42000040
EXPORTS, IMPORTS, RELOCATIONS = 0, 1, 5
HIGHLOW, PAGE, LIMIT = 3, 4096, 1 << 20
DISCARDABLE, LIBRARY = 0x02000000, 0x2000
ROM_BASE, ROM_DELTA, ROM_CPU = 0x90000000, 0x200, 0x201A6
# 2026-01-01 as a FILETIME, the date on the synthetic disc.
ROM_TIME = (datetime(2026, 1, 1) - datetime(1601, 1, 1)).days * 86400 * 10**7


def check(ok, what):
    if not ok:
        raise ValueError("PE file: " + what)


def write(base, entry, sections, directories, dll, *, bss=0):
    """Emit a PE32 image. Optionally extend .data with zero-filled space in memory."""
    raw = [len(data) + 511 & ~511 for _, _, data, _ in sections]
    virtual = [len(data) + (bss if name == b".data" else 0) for name, _, data, _ in sections]
    size = max(rva + n + PAGE - 1 & ~(PAGE - 1) for (_, rva, _, _), n in zip(sections, virtual))
    code = sum(n for n, (*_, flags) in zip(raw, sections) if flags & 0x20)
    data_base = next((rva for _, rva, _, flags in sections if flags & 0x40), 0x2000)
    optional = struct.pack(
        "<HBBIIIIII", 0x10B, 8, 0, code, sum(raw) - code, bss, entry, 0x1000, data_base
    )
    optional += struct.pack("<III6H", base, PAGE, 512, 6, 0, 0, 0, 6, 0)
    optional += struct.pack("<IIIIHH", 0, size, 512, 0, WINDOWS_CE, 0)
    optional += struct.pack("<6I", 65536, PAGE, 1 << 20, PAGE, 0, 16)
    for i in range(16):
        optional += struct.pack("<II", *directories.get(i, (0, 0)))
    characteristics = 0x2102 if dll else 0x103
    head = b"MZ".ljust(60, b"\0") + struct.pack("<I4s", 64, b"PE\0\0")
    head += struct.pack("<HHIIIHH", SH4, len(sections), 0, 0, 0, len(optional), characteristics)
    head += optional
    body, at = b"", 512
    for (name, rva, data, flags), length, n in zip(sections, raw, virtual):
        head += struct.pack("<8s6I2HI", name, n, rva, length, at if length else 0, 0, 0, 0, 0, flags)
        body += data.ljust(length, b"\0")
        at += length
    check(len(head) <= 512, "headers exceed one sector")
    return head.ljust(512, b"\0") + body


def import_table(rva, libraries, *, separate=False):
    """[(dll, [ordinal or name])] -> the section bytes and {(dll, symbol): slot rva}."""
    at = descriptors = 20 * (len(libraries) + 1)
    slots, thunks = {}, {}
    for dll, symbols in libraries:
        thunks[dll] = at
        slots.update({(dll, symbol): rva + at + 4 * i for i, symbol in enumerate(symbols)})
        at += 4 * (len(symbols) + 1)
    # CE's file loader stops at a null OriginalFirstThunk. The older
    # synthetic disc format shares one array for lookup and binding.
    delta = at - descriptors if separate else 0
    at += delta
    blob, names = bytearray(at), bytearray()

    def name(text, hint=b""):
        where = rva + at + len(names)
        entry = hint + text.encode("ascii") + b"\0"
        names.extend(entry + bytes(len(entry) & 1))
        return where

    for i, (dll, symbols) in enumerate(libraries):
        words = [s | 1 << 31 if isinstance(s, int) else name(s, b"\0\0") for s in symbols]
        struct.pack_into(f"<{len(words)}I", blob, thunks[dll], *words)
        lookup = rva + thunks[dll] + delta if separate else 0
        struct.pack_into("<5I", blob, 20 * i, lookup, 0, 0, name(dll), rva + thunks[dll])
    if separate:
        blob[descriptors + delta :] = blob[descriptors : descriptors + delta]
    return bytes(blob + names), slots


def export_table(rva, dll, exports):
    """{name: target rva} -> the section bytes. Ordinals count from one in the given order."""
    n = len(exports)
    functions, names, ordinals = 40, 40 + 4 * n, 40 + 8 * n
    blob = bytearray(ordinals + 2 * n)

    def string(text):
        where = rva + len(blob)
        blob.extend(text.encode("ascii") + b"\0")
        return where

    own = string(dll)
    struct.pack_into(
        "<8x2H6I", blob, 0, 0, 0, own, 1, n, n, rva + functions, rva + names
    )
    struct.pack_into("<I", blob, 36, rva + ordinals)
    struct.pack_into(f"<{n}I", blob, functions, *exports.values())
    for i, (symbol, index) in enumerate(sorted((s, i) for i, s in enumerate(exports))):
        struct.pack_into("<I", blob, names + 4 * i, string(symbol))
        struct.pack_into("<H", blob, ordinals + 2 * i, index)
    return bytes(blob)


def relocation_table(rvas):
    out = b""
    for page in sorted({r & ~(PAGE - 1) for r in rvas}):
        words = [HIGHLOW << 12 | r - page for r in rvas if r & ~(PAGE - 1) == page]
        words += [0] * (len(words) & 1)
        out += struct.pack(f"<II{len(words)}H", page, 8 + 2 * len(words), *words)
    return out


class Module(ce.Module):
    """The fields of `ce.Module`, read from a file and placed at `base`."""

    def __init__(self, raw, name, base=None):
        self.name = name
        try:
            self._load(raw, base)
        except struct.error:
            raise ValueError("PE file: truncated") from None

    def _load(self, raw, base):
        def read(form, at):
            return struct.unpack_from("<" + form, raw, at)

        check(raw[:2] == b"MZ", "not a PE file")
        nt = read("I", 60)[0]
        check(raw[nt : nt + 4] == b"PE\0\0", "signature")
        cpu, count, _, _, _, optional_size, characteristics = read("HHIIIHH", nt + 4)
        check(cpu == SH4, f"CPU {cpu:#x} is not SH-4")
        optional = nt + 24
        check(optional_size == 224 and read("H", optional)[0] == 0x10B, "optional header")
        check(read("H", optional + 68)[0] == WINDOWS_CE, "subsystem is not Windows CE")
        entry, preferred = read("I", optional + 16)[0], read("I", optional + 28)[0]
        image_size = read("I", optional + 56)[0]
        check(0 < count <= 16 and image_size <= LIMIT, "image size")
        self.characteristics, self.stack = characteristics, read("I", optional + 72)[0]
        self.image_size, self.file_size = image_size, len(raw)
        self.base = preferred if base is None else base
        check(self.base % 0x10000 == 0 and self.base < 0x80000000, "load address")
        sections, end = [], PAGE
        self.headers = []  # (rva, stored size, flags) of each section
        for i in range(count):
            at = optional + optional_size + 40 * i
            size, rva, stored, pointer = read("4I", at + 8)
            flags = read("I", at + 36)[0]
            check(rva % PAGE == 0 and end <= rva and 0 < size <= image_size - rva, "section range")
            check(pointer + stored <= len(raw), "truncated section")
            data = raw[pointer : pointer + min(size, stored)].ljust(size, b"\0")
            sections.append((self.base + rva, data, (flags >> 31) | ((flags >> 28) & 2)))
            self.headers.append((rva, stored, flags))
            end = rva + size
        self.sections = sections
        self.entry = self.base + entry
        check(
            not entry
            or any(m & 2 and 0 <= self.entry - a < len(d) for a, d, m in sections),
            "entry point",
        )
        directories = self.directories = [read("II", optional + 96 + 8 * i) for i in range(16)]
        self._relocate(*directories[RELOCATIONS], self.base - preferred)
        self.tables(directories[EXPORTS][0], *directories[IMPORTS])

    def _relocate(self, at, size, delta):
        check(size or not delta, "cannot be relocated")
        sections = [(a, bytearray(d), m) for a, d, m in self.sections]
        end = at + size
        while at < end:
            page, length = struct.unpack("<II", self.get(at, 8))
            check(8 <= length <= end - at and not length % 4, "relocation block")
            for (word,) in struct.iter_unpack("<H", self.get(at + 8, length - 8)):
                if not word >> 12:
                    continue
                check(word >> 12 == HIGHLOW, "unknown relocation type")
                target = self.base + page + (word & (PAGE - 1))
                for start, data, _ in sections:
                    if 0 <= target - start <= len(data) - 4:
                        value = struct.unpack_from("<I", data, target - start)[0]
                        struct.pack_into("<I", data, target - start, value + delta & 0xFFFFFFFF)
                        break
                else:
                    check(False, "relocation outside a section")
            at += length
        self.sections = [(a, bytes(d), m) for a, d, m in sections]


def load_words(base, modules):
    """The load word of each module in a region at `base`, as one DVD lays out all 4,864 of its
    modules: the first is the base, each next one follows the previous image by a page."""
    for module in modules:
        yield base
        base += module.e32[7] + PAGE


def rom(modules, placed=True):
    """A CE 6 ROM region holding modules already placed at their run addresses.

    "XIP" names the layout of module records that `ce.Module` parses. Nothing executes from the
    region's own addresses, and there is no kernel to boot. Discardable sections are left out.
    `placed=False` leaves the load words zero, as in our earlier test discs.
    """

    def align(at, step):
        return at + step - 1 & ~(step - 1)

    # Names and headers follow the table of contents. Each section body starts a page.
    at, records = ROM_BASE + ROM_DELTA + 84 + 32 * len(modules), []
    for m in modules:
        kept = [(h, s) for h, s in zip(m.headers, m.sections) if not h[2] & DISCARDABLE]
        name_ptr = at
        pe_ptr = align(name_ptr + len(m.name) + 1, 4)
        objects_ptr = align(pe_ptr + struct.calcsize(E32), 4)
        at = align(objects_ptr + struct.calcsize(O32) * len(kept), 4)
        records.append((m, kept, name_ptr, pe_ptr, objects_ptr))
    at, entries = align(at, PAGE), []
    for m, kept, name_ptr, pe_ptr, objects_ptr in records:
        sections = []
        for (rva, stored, flags), (address, data, _) in kept:
            # An uncompressed section holds the smaller of its stored and virtual sizes.
            sections.append(Section(len(data), rva, stored, at, address, flags, data[:stored]))
            at = align(at + len(data), PAGE)
        units = [0] * 18  # nine (rva, size) pairs: exports, imports, then fixups sixth
        units[0:2], units[2:4] = m.directories[EXPORTS], m.directories[IMPORTS]
        units[10:12] = m.directories[RELOCATIONS]
        e32 = (len(kept), m.characteristics, m.entry - m.base, m.base, 6, 0, m.stack)
        e32 += (m.image_size, 0, 0, 0, *units, WINDOWS_CE)
        info = (7, ROM_TIME & 0xFFFFFFFF, ROM_TIME >> 32, m.file_size)
        name = m.name.encode("ascii")
        entries.append(
            RomModule(info, name, name_ptr, pe_ptr, e32, objects_ptr, 0, sections)
        )
    if placed:
        for entry, load in zip(entries, load_words(ROM_BASE, entries)):
            entry.load = load
    header = [0] * 21
    header[17] = ROM_CPU
    # Inferred from one DVD: the high halves of dllfirst and dlllast bound the DLLs below
    # 2 GiB, rounded out to 64 KiB. The low halves bound those from 0xC0000000, we have none.
    dlls = [m for m in modules if m.characteristics & LIBRARY]
    if dlls:
        header[0] = min(m.base for m in dlls) & ~0xFFFF
        header[1] = align(max(m.base + m.image_size for m in dlls), 0x10000)
    return Rom(ROM_BASE, at - ROM_BASE, ROM_DELTA, bytes(64), header, [], entries, [])


def resolve(modules, image):
    """Refuse a missing library or export now, rather than at the first call."""
    for module in modules:
        for _, dll, symbol in module.imports:
            check(dll in image.directory, f"missing library {dll}")
            library = image.module(dll)
            exports = library.exports if isinstance(symbol, int) else library.names
            check(symbol in exports, f"missing export {dll}!{symbol}")
