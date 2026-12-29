"""Round-trip the DVD's two directory trees. Only the test image carries new files."""

import mmap
import os
import struct
from dataclasses import dataclass

SECTOR = 2048
PRIMARY, JOLIET, END = 16, 17, 18
HIDDEN, DIRECTORY = 1, 2
LIMIT = 16 << 20  # largest metadata prefix or directory accepted


def check(ok, what):
    if not ok:
        raise ValueError("Disc image: " + what)


def both(code, value):
    return struct.pack("<" + code, value) + struct.pack(">" + code, value)


def agreed(blob, at, code, what):
    size = struct.calcsize(code)
    little = struct.unpack_from("<" + code, blob, at)[0]
    check(
        little == struct.unpack_from(">" + code, blob, at + size)[0], what + " byte orders differ"
    )
    return little


def sectors(size):
    return (size + SECTOR - 1) // SECTOR


@dataclass
class Record:
    extent: int
    size: int
    date: bytes
    flags: int
    volume: int
    name: bytes
    system_use: bytes = b""

    def emit(self):
        pad = bytes(~len(self.name) & 1)
        tail = self.name + pad + self.system_use
        return (
            bytes([33 + len(tail), 0])
            + both("I", self.extent)
            + both("I", self.size)
            + self.date
            + bytes([self.flags, 0, 0])
            + both("H", self.volume)
            + bytes([len(self.name)])
            + tail
        )

    @classmethod
    def read(cls, raw):
        check(len(raw) >= 34 and raw[0] == len(raw), "record length")
        name_end = 33 + raw[32]
        check(raw[32] and name_end + (~raw[32] & 1) <= len(raw), "record name length")
        check(not (raw[1] or raw[26] or raw[27]), "extended attributes or interleave")
        check(raw[25] & ~(HIDDEN | DIRECTORY) == 0, "unsupported file flags")
        return cls(
            agreed(raw, 2, "I", "record extent"),
            agreed(raw, 10, "I", "record size"),
            raw[18:25],
            raw[25],
            agreed(raw, 28, "H", "record volume"),
            raw[33:name_end],
            raw[name_end + (~raw[32] & 1) :],
        )


def emit_directory(records):
    """Pack records in order; none crosses a sector boundary."""
    out = bytearray()
    for record in records:
        raw = record.emit()
        if len(out) % SECTOR + len(raw) > SECTOR:
            out += bytes(-len(out) % SECTOR)
        out += raw
    return bytes(out) + bytes(-len(out) % SECTOR)


def emit_path_table(directories, order):
    """Breadth-first table of a tree's {extent: records}; order is "<" or ">"."""
    root = next(iter(directories))
    queue = [(root, 1, b"\0")]
    for number, (extent, _, _) in enumerate(queue, 1):
        check(len(queue) <= len(directories), "directory tree")
        queue += [
            (r.extent, number, r.name) for r in directories[extent][2:] if r.flags & DIRECTORY
        ]
    check(len(queue) <= 0xFFFF, "too many directories")
    return b"".join(
        bytes([len(name), 0])
        + struct.pack(order + "IH", extent, parent)
        + name
        + bytes(len(name) & 1)
        for extent, parent, name in queue
    )


@dataclass
class Tree:
    directories: dict  # extent -> records, root first, parents before children
    path_tables: list  # (sector, byte order)
    path_table_size: int
    files: dict  # path -> (extent, size)


def read_at(file, offset, size):
    file.seek(offset)
    blob = file.read(size)
    check(len(blob) == size, f"truncated at {offset}")
    return blob


def read_tree(file, descriptor, volume, encoding):
    check(agreed(descriptor, 128, "H", "block size") == SECTOR, "block size")
    table_size = agreed(descriptor, 132, "I", "path table size")
    check(0 < table_size <= LIMIT, "path table size")
    tables = []
    for at, order in ((140, "<"), (144, "<"), (148, ">"), (152, ">")):
        sector = struct.unpack_from(order + "I", descriptor, at)[0]
        if sector:
            check(END < sector < volume, "path table location")
            tables.append((sector, order))
    check({order for _, order in tables} == {"<", ">"}, "missing path table")

    root = Record.read(descriptor[156:190])
    directories, files, total = {}, {}, 0
    queue = [(root, root.extent, "")]
    for entry, parent, path in queue:
        check(entry.flags & DIRECTORY, "root is not a directory")
        check(entry.extent not in directories, "directory reached twice")
        total += entry.size
        check(entry.size and entry.size % SECTOR == 0 and total <= LIMIT, "directory size")
        check(END < entry.extent <= volume - sectors(entry.size), "directory outside the volume")
        blob = read_at(file, entry.extent * SECTOR, entry.size)
        records, at = [], 0
        while at < len(blob):
            length = blob[at]
            if not length:
                at += SECTOR - at % SECTOR
                continue
            check(at % SECTOR + length <= SECTOR, "record crosses a sector")
            records.append(Record.read(blob[at : at + length]))
            at += length
        check([r.name for r in records[:2]] == [b"\0", b"\1"], "missing . and ..")
        check((records[0].extent, records[0].size) == (entry.extent, entry.size), ". disagrees")
        up = directories[parent] if directories else records
        check((records[1].extent, records[1].size) == (parent, up[0].size), ".. disagrees")
        directories[entry.extent] = records
        for record in records[2:]:
            check(record.name not in (b"\0", b"\1"), "repeated . or ..")
            try:
                name = record.name.decode(encoding)
            except UnicodeDecodeError:
                raise ValueError("Disc image: undecodable name") from None
            if record.flags & DIRECTORY:
                queue.append((record, entry.extent, path + name + "/"))
            else:
                name = name.removesuffix(";1")
                check(name and ";" not in name, "unsupported file version")
                name = path + name
                check(name not in files, "duplicate name " + name)
                files[name] = (record.extent, record.size)
    return Tree(directories, tables, table_size, files)


@dataclass
class Disc:
    files: dict  # Joliet path -> (byte offset, byte length)
    size: int  # physical image length
    padding: int  # zero bytes after file bodies
    descriptors: bytes  # sectors 16..18, carried
    trailer: bytes  # sector 19 when nothing claims it (the writing tool's mark), carried
    trees: list
    original: bytes  # the metadata prefix as read, only for comparison

    @classmethod
    def read(cls, file):
        size = file.seek(0, os.SEEK_END)
        check(size % SECTOR == 0 and size > (END + 1) * SECTOR, "physical length")
        volume = size // SECTOR
        head = read_at(file, PRIMARY * SECTOR, 3 * SECTOR)
        primary, joliet, end = (head[i * SECTOR : (i + 1) * SECTOR] for i in range(3))
        for blob, kind in ((primary, 1), (joliet, 2), (end, 255)):
            check(blob[:7] == bytes([kind]) + b"CD001\1", "volume descriptors")
        check(joliet[88:91] in (b"%/@", b"%/C", b"%/E"), "not Joliet")
        for blob in (primary, joliet):
            check(agreed(blob, 80, "I", "volume size") == volume, "volume size is not the length")
        trees = [
            read_tree(file, primary, volume, "ascii"),
            read_tree(file, joliet, volume, "utf-16-be"),
        ]

        # A file must refer to the same bytes whichever directory the loader uses.
        # The primary view on this DVD capitalises all the Joliet names.
        primary_files = {name.upper(): span for name, span in trees[1].files.items()}
        check(
            len(primary_files) == len(trees[1].files) and trees[0].files == primary_files,
            "trees list different files or extents",
        )
        check(len(trees[0].directories) == len(trees[1].directories), "tree directory counts")
        spans = sorted(trees[1].files.values())
        check(spans and all(size for _, size in spans), "empty file or volume")
        start = spans[0][0]
        check(END < start and start * SECTOR <= LIMIT, "metadata prefix size")
        next_sector, padding = start, 0
        for extent, length in spans:
            check(extent == next_sector, "file extents overlap or leave a gap")
            next_sector += sectors(length)
            check(next_sector <= volume, "file outside the image")
            slack = -length % SECTOR
            if slack:
                blob = read_at(file, extent * SECTOR + length, slack)
                check(not any(blob), f"nonzero padding after sector {extent}")
                padding += slack
        check(next_sector == volume, "unclaimed sectors after the last file")

        original = read_at(file, 0, start * SECTOR)
        claimed = {s for tree in trees for s, _ in tree.path_tables}
        claimed.update(e for tree in trees for e in tree.directories)
        trailer = b""
        if start > END + 1 and END + 1 not in claimed:
            trailer = original[(END + 1) * SECTOR : (END + 2) * SECTOR]
        files = {name: (e * SECTOR, n) for name, (e, n) in trees[1].files.items()}
        return cls(files, size, padding, head, trailer, trees, original)

    @classmethod
    def extent(cls, file, name):
        """(byte offset, length) of one file, once the whole image has been checked."""
        span = cls.read(file).files.get(name)
        check(span, "missing " + name)
        return span

    def emit(self):
        """The metadata prefix rebuilt from zeros; refuses any difference from the image."""
        out = bytearray(len(self.original))
        used = set()

        def put(sector, blob):
            span = range(sector, sector + sectors(len(blob)))
            check(span.stop * SECTOR <= len(out), "metadata overlaps file data")
            check(used.isdisjoint(span), f"metadata overlaps at sector {sector}")
            used.update(span)
            out[sector * SECTOR : sector * SECTOR + len(blob)] = blob

        put(PRIMARY, self.descriptors)
        if self.trailer:
            put(END + 1, self.trailer)
        for tree in self.trees:
            for extent, records in tree.directories.items():
                blob = emit_directory(records)
                check(len(blob) == records[0].size, f"directory {extent} length")
                put(extent, blob)
            shared = {}
            for sector, order in tree.path_tables:
                if sector not in shared:
                    shared[sector] = order
                    blob = emit_path_table(tree.directories, order)
                    check(len(blob) == tree.path_table_size, "path table length")
                    put(sector, blob)
                check(shared[sector] == order, "path tables of both byte orders share a sector")
        if out != self.original:
            at = next(i for i, (a, b) in enumerate(zip(out, self.original)) if a != b)
            raise ValueError(f"Disc image: rebuilt metadata differs at byte {at}")
        return bytes(out)


def map_extent(file, offset, size):
    """Map one disc extent read-only. Its first byte may lie inside the first page."""
    origin = offset % mmap.ALLOCATIONGRANULARITY
    mapping = mmap.mmap(
        file.fileno(), origin + size, access=mmap.ACCESS_READ, offset=offset - origin
    )
    return mapping, origin


def map_file(path, name):
    """One file of the image mapped read-only: (mapping, position of the file in it)."""
    with open(path, "rb") as file:
        return map_extent(file, *Disc.extent(file, name))


def synthetic(files):
    """A small non-update, non-bootable ISO-9660/Joliet image of {name: bytes} in the root."""
    check(files and all(0 < len(data) <= 1 << 20 for data in files.values()), "synthetic file size")
    date = bytes([126, 1, 1, 0, 0, 0, 0])  # 2026-01-01, fixed for reproducible bytes
    tables = ((20, 21), (22, 23))  # little, big endian per tree
    roots, data = (24, 25), 26
    placed, volume = [], data
    for name in sorted(files):
        placed.append((name, volume, files[name]))
        volume += sectors(len(files[name]))
    out = bytearray(volume * SECTOR)

    def put(sector, blob):
        out[sector * SECTOR : sector * SECTOR + len(blob)] = blob

    for kind, encoding, table, root in zip((1, 2), ("ascii", "utf-16-be"), tables, roots):
        entry = Record(root, SECTOR, date, DIRECTORY, 1, b"\0")
        records = [entry, Record(root, SECTOR, date, DIRECTORY, 1, b"\1")] + [
            Record(extent, len(blob), date, 0, 1, (name + ";1").encode(encoding))
            for name, extent, blob in placed
        ]
        directories = {root: records}
        descriptor = bytearray(SECTOR)
        descriptor[:7] = bytes([kind]) + b"CD001\1"
        fields = ((8, 32, ""), (40, 32, "SYNTHETIC_TEST"), (190, 384, ""))
        for at, width, text in fields + ((574, 239, "NOT AN UPDATE DISC"),):
            space = " ".encode(encoding)
            descriptor[at : at + width] = (text.encode(encoding) + space * width)[:width]
        if kind == 2:
            descriptor[88:91] = b"%/E"
        path_table = emit_path_table(directories, "<")
        descriptor[80:88] = both("I", volume)
        descriptor[120:132] = both("H", 1) + both("H", 1) + both("H", SECTOR)
        descriptor[132:140] = both("I", len(path_table))
        struct.pack_into("<I", descriptor, 140, table[0])
        struct.pack_into(">I", descriptor, 148, table[1])
        descriptor[156:190] = entry.emit()
        for at in (813, 830, 847, 864):
            descriptor[at : at + 17] = b"0" * 16 + b"\0"
        descriptor[881] = 1
        put(PRIMARY + kind - 1, descriptor)
        put(table[0], path_table)
        put(table[1], emit_path_table(directories, ">"))
        put(root, emit_directory(records))
    put(END, b"\xffCD001\1")
    for _, extent, blob in placed:
        put(extent, blob)
    return bytes(out)
