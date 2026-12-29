"""Read a Windows CE ROM region into fields and regenerate it from an empty buffer.

Every header, table and pointer is rebuilt from parsed fields. Section, page and file contents,
the 64-byte boot prefix and compressed bytes are carried unchanged.
"""

import re
import struct

HEADER = "<21I"
COPY = "<4I"
MODULE = "<8I"
FILE = "<7I"
E32 = "<HHIIHHIIIII18IH"
O32 = "<6I"
COMPRESSED = 0x2000
NONZERO = re.compile(rb"[^\0]")  # searches a mapping in place, which has no count()


def _header(blob, start):
    """(delta, header fields) if a region begins at start, else None."""
    if start < 0 or len(blob) - start < 84 or blob[start + 64 : start + 68] != b"ECEC":
        return None
    address, delta = struct.unpack_from("<II", blob, start + 68)
    if delta > len(blob) - start - 84 or address < delta or (address - delta) & 4095:
        return None
    header = struct.unpack_from(HEADER, blob, start + delta)
    base, limit, count = header[2:5]
    if base != address - delta or not 0 < count < 1000 or base >= limit:
        return None
    return (delta, header) if start + limit - base <= len(blob) else None


def regions(blob, origin=0):
    """Yield the start offset of every ROM region in the payload that begins at `origin`."""
    at = origin + 63  # a region's marker follows its boot prefix
    while True:
        at = blob.find(b"ECEC", at + 1)
        if at < 0:
            return
        if _header(blob, at - 64):
            yield at - 64


class Directory:
    """Table of contents shared by the launcher and full media verification."""

    def __init__(self, blob, start):
        found = _header(blob, start)
        if not found:
            raise ValueError(f"no CE ROM region at {start:#x}")
        self.delta, self.header = found
        self.base, limit = self.header[2:4]
        self.size = limit - self.base
        self.blob, self.start = blob, start
        self.data = memoryview(blob)[start : start + self.size]
        self.cpu = self.header[17] & 0xFFFF

    def take(self, ptr, n):
        at = ptr - self.base
        if not 0 <= at <= self.size - n:
            raise ValueError(f"pointer {ptr:08x} length {n:x} is outside the region")
        return self.data[at : at + n]

    def fields(self, layout, ptr):
        return struct.unpack(layout, self.take(ptr, struct.calcsize(layout)))

    def entries(self, kind):
        at = self.base + self.delta + 84
        if kind == MODULE:
            count, key = self.header[4], 4
        else:
            at += self.header[4] * 32
            count, key = self.header[12], 5
        for i in range(count):
            row = self.fields(kind, at + struct.calcsize(kind) * i)
            ptr = row[key]
            self.take(ptr, 1)
            offset = self.start + ptr - self.base
            end = self.blob.find(b"\0", offset, min(offset + 260, self.start + self.size))
            if end < 0:
                raise ValueError(f"unterminated name at {ptr:08x}")
            yield bytes(self.blob[offset:end]), row


class Section:
    """One o32 entry. data is set for stored sections, pages and tail for compressed ones."""

    def __init__(self, vsize, rva, psize, ptr, real, flags, data=b"", pages=None, tail=b""):
        self.vsize, self.rva, self.psize, self.ptr = vsize, rva, psize, ptr
        self.real, self.flags = real, flags
        self.data, self.pages, self.tail = data, pages, tail

    @property
    def compressed(self):
        return bool(self.flags & COMPRESSED)

    def stored(self):
        """The bytes this section occupies in the region."""
        if not self.psize:
            return b""
        if not self.ptr:
            raise ValueError(f"null pointer for stored section at rva {self.rva:x}")
        if not self.compressed:
            # The linker packs other records into the rounding above vsize.
            if len(self.data) != min(self.psize, self.vsize):
                raise ValueError(f"section at rva {self.rva:x}: content size")
            return self.data
        offset = 3 * (len(self.pages[1]) + 1)
        table = [self.pages[0].to_bytes(3, "little")]
        for page in self.pages[1]:
            offset += len(page)
            table.append(offset.to_bytes(3, "little"))
        out = b"".join(table + list(self.pages[1])) + self.tail
        if len(out) != self.psize:
            raise ValueError(f"section at rva {self.rva:x}: compressed size")
        return out


class Module:
    """info is (attributes, time low, time high, file size); e32 the fields of the PE header."""

    def __init__(self, info, name, name_ptr, pe_ptr, e32, objects_ptr, load, sections):
        self.info, self.raw_name, self.name_ptr = info, name, name_ptr
        self.pe_ptr, self.e32, self.objects_ptr, self.load = pe_ptr, e32, objects_ptr, load
        self.sections = sections

    @property
    def name(self):
        return self.raw_name.decode("latin-1")


class File:
    """info is (attributes, time low, time high); data is the stored, possibly compressed, body."""

    def __init__(self, info, size, name, name_ptr, ptr, data):
        self.info, self.size, self.raw_name, self.name_ptr = info, size, name, name_ptr
        self.ptr, self.data = ptr, data

    @property
    def name(self):
        return self.raw_name.decode("latin-1")


class Rom:
    def __init__(self, base, size, delta, boot, header, copies, modules, files, start=0):
        self.base, self.size, self.delta, self.start = base, size, delta, start
        self.boot, self.header = boot, list(header)
        self.copies, self.modules, self.files = copies, modules, files

    @property
    def end(self):
        return self.start + self.size

    @property
    def cpu(self):
        return self.header[17] & 0xFFFF

    def offset(self, ptr):
        """Offset in the region of a ROM pointer."""
        return ptr - self.base

    def module(self, name):
        name = name.lower()
        for module in self.modules:
            if module.name.lower() == name:
                return module
        raise KeyError(name)

    def locate(self, module, rva):
        """(section, region offset); the offset is None inside compressed content."""
        for section in self.module(module).sections:
            if section.rva <= rva < section.rva + section.vsize:
                inside = rva - section.rva
                if section.compressed or inside >= len(section.data):
                    return section, None
                return section, self.offset(section.ptr) + inside
        raise ValueError(f"{module}: no section holds rva {rva:x}")

    @classmethod
    def read(cls, blob, start):
        toc = Directory(blob, start)
        base, size, delta, header = toc.base, toc.size, toc.delta, toc.header
        fields, take = toc.fields, toc.take

        def section(values):
            item = Section(*values)
            if not item.psize:
                return item
            if not item.compressed:
                item.data = take(item.ptr, min(item.psize, item.vsize))
                return item
            raw = take(item.ptr, item.psize)
            length = int.from_bytes(raw[:3], "little")
            count = (length + 4095) // 4096
            table = 3 * (count + 1)
            if len(raw) < 3 or length > item.vsize or table > len(raw):
                raise ValueError(f"truncated page table at {item.ptr:08x}")
            ends = [table]
            ends += [int.from_bytes(raw[3 * i : 3 * i + 3], "little") for i in range(1, count + 1)]
            if any(a > b for a, b in zip(ends, ends[1:])) or ends[-1] > len(raw):
                raise ValueError(f"invalid page table at {item.ptr:08x}")
            item.pages = length, [raw[a:b] for a, b in zip(ends, ends[1:])]
            item.tail = raw[ends[-1] :]
            return item

        modules = []
        for raw, row in toc.entries(MODULE):
            *info, name, pe, objects, load = row
            e32 = fields(E32, pe)
            sections = [section(fields(O32, objects + 24 * j)) for j in range(e32[0])]
            modules.append(Module(tuple(info), raw, name, pe, e32, objects, load, sections))
        entries = []
        for raw, row in toc.entries(FILE):
            *info, length, stored, name, ptr = row
            data = take(ptr, stored) if stored else b""
            entries.append(File(tuple(info), length, raw, name, ptr, data))
        copies = [fields(COPY, header[9] + 16 * i) for i in range(header[8])]
        rom = cls(base, size, delta, take(base, 64), header, copies, modules, entries, start)

        # A byte nobody claims would be lost on emit, so it must be zero.
        done = 0
        for at, data in rom._layout():
            if stray := NONZERO.search(blob, start + done, start + at):
                where = stray.start() - start
                raise ValueError(f"unclaimed nonzero byte at region offset {where:#x}")
            done = at + len(data)
        return rom

    def _layout(self):
        """Checked, ordered records with a final marker for any trailing zero fill."""
        records = {}

        def put(ptr, data):
            if not data:
                return
            at = ptr - self.base
            if at < 0 or at + len(data) > self.size:
                raise ValueError(f"record at {ptr:08x} is outside the region")
            # Names and contents may be shared, but only as identical records.
            if records.setdefault(at, data) != data:
                raise ValueError(f"overlap at region offset {at:#x}")

        head = self.base + self.delta
        header = list(self.header)
        header[2], header[3] = self.base, self.base + self.size
        header[4], header[8], header[12] = len(self.modules), len(self.copies), len(self.files)
        put(self.base, self.boot)
        put(self.base + 64, b"ECEC" + struct.pack("<II", head, self.delta))
        put(head, struct.pack(HEADER, *header))
        put(header[9], b"".join(struct.pack(COPY, *entry) for entry in self.copies))
        at = head + 84
        for m in self.modules:
            put(at, struct.pack(MODULE, *m.info, m.name_ptr, m.pe_ptr, m.objects_ptr, m.load))
            at += 32
            put(m.name_ptr, m.raw_name + b"\0")
            put(m.pe_ptr, struct.pack(E32, *m.e32))
            put(
                m.objects_ptr,
                b"".join(
                    struct.pack(O32, s.vsize, s.rva, s.psize, s.ptr, s.real, s.flags)
                    for s in m.sections
                ),
            )
            for s in m.sections:
                put(s.ptr, s.stored())
        for f in self.files:
            put(at, struct.pack(FILE, *f.info, f.size, len(f.data), f.name_ptr, f.ptr))
            at += 28
            put(f.name_ptr, f.raw_name + b"\0")
            put(f.ptr, f.data)

        done = 0
        for offset, data in sorted(records.items()):
            if offset < done:
                raise ValueError(f"overlap at region offset {offset:#x}")
            yield offset, data
            done = offset + len(data)
        yield self.size, b""

    def parts(self):
        """The region in order: the checked records and the zero fill between them."""
        end = 0
        for at, data in self._layout():
            if at > end:
                yield bytes(at - end)
            yield data
            end = at + len(data)

    def emit(self):
        # Join the checked records once. A mutable output and its final copy
        # would both be resident while rebuilding the largest (62 MB) region.
        return b"".join(self.parts())
