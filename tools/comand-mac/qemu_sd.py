"""Build HU45 SD, ATA and disposable USB images."""

import mmap
import struct
from collections import defaultdict

from hubin import walk

SECTOR = 512
SECTORS = 131072  # 64 MiB SDSC card
PART = 2048
FAT = 128
ROOT = PART + 1 + 2 * FAT
DATA = ROOT + 32
HDD_SIZE = 80_000_000_000
HDD_SECTORS = 8 * SECTORS  # 512 MiB per test volume, 16 KiB clusters
ART = (".tbl", ".iarc", ".symb", ".scrn", ".gif", ".png", ".bmp", ".n3d")
# Navigation resources and the DA810 boot and firmware images used by the DSP drivers.
RDATA = {"flvoice.dat", "ct_c_njtan.a", "kr_k_njbase.a", "bootcode.img", "da810fw.img"}


def _short(name, start, size, attr, *, date=33 + (2013 - 1980) * 512):
    # Default to 2013-01-01. Directory records, including . and .., have zero length.
    return struct.pack(
        "<11sB2xHHHH2xHHI", name, attr, 0, date, date, start >> 16, date, start & 65535, size
    )


def _records(name, index, start, size, attr):
    ext = name.rpartition(".")[2][:3].upper() if "." in name else ""
    alias = f"D{index:07d}{ext:3}".encode("ascii")
    checksum = 0
    for byte in alias:
        checksum = ((checksum >> 1) + ((checksum & 1) << 7) + byte) & 255
    text = name.encode("utf-16le")
    if len(text) % 26:
        text += b"\0\0"
        text += b"\xff" * (-len(text) % 26)
    for i in reversed(range(0, len(text), 26)):
        seq = 1 + i // 26
        if i + 26 == len(text):
            seq |= 0x40
        chunk = text[i : i + 26]
        yield struct.pack(
            "<B10sBxB12s2x4s", seq, chunk[:10], 15, checksum, chunk[10:22], chunk[22:]
        )
    yield _short(alias, start, size, attr)


def _geometry(lba):
    track, sector = divmod(lba, 63)
    cylinder, head = divmod(track, 16)
    if cylinder > 1023:
        return b"\xfe\xff\xff"
    return bytes((head, (sector + 1) | ((cylinder >> 2) & 0xC0), cylinder & 255))


def _partition(table, index, kind, start, end, relative=0):
    struct.pack_into(
        "<x3sB3sII",
        table,
        446 + index * 16,
        _geometry(start),
        kind,
        _geometry(end - 1),
        start - relative,
        end - start,
    )
    struct.pack_into("<H", table, 510, 0xAA55)


def _fat16(card, dirs, base=0):
    sectors = len(card) // SECTOR
    # Leave room for both reserved entries in the 32,768-entry FAT.
    cluster = sectors // (FAT * SECTOR // 2) * SECTOR
    boot = PART * SECTOR
    struct.pack_into(
        "<3s8sHBHBHHBHHHII3BI11s8s",
        card,
        boot,
        b"\xeb\x3c\x90",
        b"MSDOS5.0",
        SECTOR,
        cluster // SECTOR,
        1,
        2,
        512,
        0,
        248,
        FAT,
        63,
        16,
        base + PART,
        sectors - PART,
        128,
        0,
        41,
        1 + base,
        b"NO NAME    ",
        b"FAT16   ",
    )
    struct.pack_into("<H", card, boot + 510, 0xAA55)
    fat = bytearray(FAT * SECTOR)
    struct.pack_into("<HH", fat, 0, 0xFFF8, 0xFFFF)
    next_cluster = 2

    def allocate(content):
        nonlocal next_cluster
        start = next_cluster
        next_cluster += (len(content) + cluster - 1) // cluster
        if next_cluster > 2 + (sectors - DATA) * SECTOR // cluster:
            raise ValueError("HU45 resources exceed FAT16 volume size")
        for i in range(start, next_cluster):
            struct.pack_into("<H", fat, i * 2, i + 1 if i + 1 < next_cluster else 0xFFFF)
        offset = DATA * SECTOR + (start - 2) * cluster
        card[offset : offset + len(content)] = content
        return start

    def files(entries):
        result = bytearray()
        for i, (name, data) in enumerate(entries, 1):
            result.extend(b"".join(_records(name, i, allocate(data), len(data), 0x20)))
        return result

    def directory(folder):
        # Write children first, then fill their ".." once the parent has
        # a cluster. Root has a fixed sector and is always cluster zero.
        entries = dirs[folder]
        records = files(entries)
        children = []
        for index, path in enumerate(dirs, len(entries) + 1):
            parent, _, name = path.rpartition("\\")
            if path and parent == folder:
                child = directory(path)
                children.append(child)
                records.extend(b"".join(_records(name, index, child, 0, 16)))
        current = 0
        if folder:
            dots = _short(b".          ", next_cluster, 0, 16) + _short(b"..         ", 0, 0, 16)
            current = allocate(dots + records)
        for child in children:
            offset = DATA * SECTOR + (child - 2) * cluster
            struct.pack_into("<H", card, offset + 32 + 26, current)
        return current if folder else records

    root = directory("")
    if len(root) > (DATA - ROOT) * SECTOR:
        raise ValueError("HU45 root directory too large")
    card[ROOT * SECTOR : ROOT * SECTOR + len(root)] = root
    card[(ROOT - 2 * FAT) * SECTOR : (ROOT - FAT) * SECTOR] = fat
    card[(ROOT - FAT) * SECTOR : ROOT * SECTOR] = fat


def write_stick(path, files):
    """Create a 128 MiB FAT32 USB image from pairs of padded 8.3 names and file bytes."""
    # One sector per cluster. Leave file data beyond the root directory read-ahead.
    sectors, reserved, fat = 262144, 32, 2048
    root = reserved + 2 * fat
    first, clusters = 64, 0
    chain = bytearray()
    directory = bytearray(_short(b"HU45TEST   ", 0, 0, 8, date=0))
    files = tuple(files)
    for name, data in files:
        if len(name) != 11 or len(directory) >= SECTOR:
            raise ValueError("USB root holds up to 15 files with 11-byte names")
        count = (len(data) + SECTOR - 1) // SECTOR
        start = first + clusters if count else 0
        if root + start - 2 + count > sectors:
            raise ValueError("Files exceed USB image capacity")
        if count:
            chain.extend(struct.pack(f"<{count}I", *range(start + 1, start + count), 0x0FFFFFFF))
        directory.extend(_short(name, start, len(data), 32, date=0))
        clusters += count
    boot = bytearray(SECTOR)
    boot[:11] = b"\xeb\x58\x90MSDOS5.0"
    struct.pack_into("<HBHB", boot, 11, SECTOR, 1, reserved, 2)
    boot[21] = 248
    struct.pack_into("<HH", boot, 24, 63, 16)
    struct.pack_into("<II", boot, 32, sectors, fat)
    struct.pack_into("<IHH", boot, 44, 2, 1, 6)  # root, FSInfo, backup
    struct.pack_into("<BBBI11s8s", boot, 64, 128, 0, 41, 1, b"HU45TEST   ", b"FAT32   ")
    boot[510:] = b"\x55\xaa"
    info = bytearray(SECTOR)
    info[:4] = b"RRaA"
    struct.pack_into(
        "<4sII12xI", info, 484, b"rrAa", sectors - root - 1 - clusters, 3, 0xAA550000
    )
    with path.open("xb") as disk:
        disk.truncate(sectors * SECTOR)
        for start in (0, 6):
            disk.seek(start * SECTOR)
            disk.write(boot + info)
        for start in (reserved, reserved + fat):
            disk.seek(start * SECTOR)
            disk.write(struct.pack("<3I", 0x0FFFFFF8, 0xFFFFFFFF, 0x0FFFFFFF))
            disk.seek(start * SECTOR + 4 * first)
            disk.write(chain)
        disk.seek(root * SECTOR)
        disk.write(directory)
        disk.seek((root + first - 2) * SECTOR)
        for _, data in files:
            disk.write(data)
            disk.seek(-len(data) % SECTOR, 1)


def write_hdd(disk, package, maps=None):
    """NEventWatcher mounts five volumes. Only HDD and HDD4 ship on the system DVD."""
    volumes = {name: {"": []} for name in ("HDD", "HDD2", "HDD3", "HDD4", "HDD5")}
    for group in walk(package).groups:
        if group.type != 2:
            continue
        volume, *parts = group.folder.rstrip("\\").split("\\")
        dirs = volumes[volume]
        folder = ""
        for part in parts:
            folder = folder + "\\" + part if folder else part
            dirs.setdefault(folder, [])
        for entry in group.entries:
            dirs[folder].append((entry.name, package[entry.offset : entry.offset + entry.size]))

    # Three primary partitions and two logical volumes. EBR data
    # entries are local, links are relative to the extended partition.
    disk.truncate(HDD_SIZE)
    spans = [maps.spans.get(name, HDD_SECTORS) if maps else HDD_SECTORS for name in volumes]
    extended = sum(spans[:3])
    end = sum(spans)
    with mmap.mmap(disk.fileno(), end * SECTOR) as data:
        _partition(data, 3, 5, extended, end)
        base = 0
        for i, (name, dirs) in enumerate(volumes.items()):
            span = spans[i]
            mapped = maps and name in maps.spans
            with memoryview(data)[base * SECTOR : (base + span) * SECTOR] as card:
                if mapped:
                    _partition(data, i, 0x0C, base + PART, base + span)
                    maps.write_volume(name, card)
                elif base < extended:
                    _partition(data, i, 6, base + PART, base + span)
                else:
                    _partition(card, 0, 6, base + PART, base + span, base)
                    if base + span < end:
                        _partition(card, 1, 5, base + span, end, extended)
                if not mapped:
                    _fat16(card, dirs, base)
            base += span


def resource_card(image):
    """The DVD update directories identify the files installed at \\disc on chip."""
    dirs = defaultdict(list)
    for group in walk(image.blob, image.origin).groups:
        if group.type != 2 or not group.folder.startswith("disc on chip\\"):
            continue
        folder = group.folder[13:].rstrip("\\")
        for entry in group.entries:
            name = entry.name.lower()
            if not (name.endswith(ART) or (folder == "rdata" and name in RDATA)):
                continue
            if "\\" in folder or "\\" in entry.name:
                raise ValueError("Unexpected HU45 graphics directory")
            offset = image.origin + entry.offset
            dirs[folder].append((entry.name, memoryview(image.blob)[offset : offset + entry.size]))
    if len(dirs[""]) != 31:
        raise ValueError("HU45 main display resources missing")
    card = bytearray(SECTORS * SECTOR)
    _partition(card, 0, 6, PART, SECTORS)
    _fat16(card, dirs)
    return card
