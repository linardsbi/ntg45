"""Mount the NTG4.5 update scenario as files on the guest's two map volumes."""

import gzip
import hashlib
import os
import re
import socket
import stat
import struct
import tempfile
from array import array
from bisect import bisect_right
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from threading import Event, Thread

from qemu_sd import HDD_SECTORS, HDD_SIZE, PART, SECTOR, _records, _short

# Both data volumes have enough clusters for FAT32. Existing FAT16 volumes
# and raw sectors near the end of the ATA disk retain their original sizes.
CLUSTER = 32 << 10
RESERVED = 32
SCENARIO = "MelcoMapUpdateSenario_45.sce"
CHUNK = 8 << 20
EXCLUDED = re.compile(r"key|hasp|softing|licen[cs]e|\.lic$", re.I)


def _plain(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular map file at {path}")
    return path


def _scenario(root, script):
    """Read TGP / TGT / CPY records only. Never run commands from the media."""
    files = {"HDD2": {}, "HDD3": {}}
    drive = target = None
    remaining = 0
    for line in script.decode("ascii").splitlines():
        if not line:
            continue
        command, *args = line.split("\t")
        if command in ("LBL", "CHG"):
            continue
        if command == "TGP" and not remaining and len(args) == 1 and args[0] in files:
            drive = args[0]
            target = None
        elif command == "TGT" and drive and not remaining:
            name, _, size, _ = args
            if (
                not re.fullmatch(r"(?:\w+\\)?\w+\.\w+", name)
                or EXCLUDED.search(name)
                or name in files[drive]
            ):
                raise ValueError(f"Invalid map target {name}")
            remaining = int(size)
            if not 0 < remaining <= 0xFFFFFFFF:
                raise ValueError(f"Invalid map size for {name}")
            chunks = []
            target = name
            files[drive][name] = remaining, chunks
        elif command == "CPY" and target:
            source, mode, packed, size, _ = args
            if (
                mode != "Y"
                or not re.fullmatch(r"\\(?:\w+\\)?\w+\.[0-9A-F]{3}", source)
                or EXCLUDED.search(source)
                or not 0 < int(size) <= min(remaining, CHUNK)
            ):
                raise ValueError(f"Unsupported map chunk for {target}")
            path = root / drive / source[1:].replace("\\", "/")
            if path.parent.is_symlink() or _plain(path).stat().st_size != int(packed):
                raise ValueError(f"Invalid map chunk at {path}")
            chunks.append((path, int(size)))
            remaining -= int(size)
        elif command == "END" and not remaining:
            break
        else:
            raise ValueError(f"Unsupported or incomplete map scenario at {command}")
    else:
        raise ValueError("Incomplete map scenario")
    if not {"ALLDATA.KWI", "DBINFO.ME"} <= files["HDD2"].keys() or not files["HDD3"]:
        raise ValueError("Missing NTG4.5 map files")
    return files


def _inflate(path, size):
    with gzip.open(path, "rb") as stream:
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError(f"Unexpected map chunk length at {path}")
    return raw


class Maps:
    """Expose the compressed files as read-only extents on a writable sparse HDD."""

    spans = {"HDD2": (40 << 30) // SECTOR, "HDD3": (4 << 30) // SECTOR}

    def __init__(self, root):
        for name in self.spans:
            if (root / name).is_symlink():
                raise ValueError("Map directories must be on the selected medium")
        script = _plain(root / SCENARIO).read_bytes()
        files = _scenario(root, script)
        self.identity = hashlib.sha256(script).hexdigest()
        self.starts = []
        self.chunks = []
        self.inflate = lru_cache(8)(_inflate)
        self.metadata = {}
        base = HDD_SECTORS
        for drive, sectors in self.spans.items():
            self.metadata[drive] = self._volume(files[drive], base, sectors)
            base += sectors

    def _volume(self, files, base, span):
        """Generate two FATs and the one-level directory tree. Only file data is lazy."""
        sectors = span - PART
        per_cluster = CLUSTER // SECTOR
        fat_sectors = span // per_cluster * 4 // SECTOR
        data = RESERVED + fat_sectors * 2
        clusters = (sectors - data) // per_cluster
        dirs = {"": bytearray()}
        for name in files:
            folder, _, _ = name.rpartition("\\")
            dirs.setdefault(folder, bytearray())
        fat = array("I", [0]) * (fat_sectors * SECTOR // 4)
        fat[0], fat[1] = 0x0FFFFFF8, 0xFFFFFFFF
        for i, (folder, records) in enumerate(dirs.items(), 2):
            fat[i] = 0x0FFFFFFF
            if folder:
                records.extend(_short(b".          ", i, 0, 16))
                records.extend(_short(b"..         ", 0, 0, 16))
                dirs[""].extend(b"".join(_records(folder, i, i, 0, 16)))
        current = 2 + len(dirs)
        for i, (name, (size, chunks)) in enumerate(files.items(), current):
            end = current + (size + CLUSTER - 1) // CLUSTER
            if end > 2 + clusters:
                raise ValueError("Map exceeds the ATA partition")
            folder, _, basename = name.rpartition("\\")
            dirs[folder].extend(b"".join(_records(basename, i, current, size, 0x21)))
            fat[current : end - 1] = array("I", range(current + 1, end))
            fat[end - 1] = 0x0FFFFFFF
            offset = (base + PART + data) * SECTOR + (current - 2) * CLUSTER
            for path, length in chunks:
                self.starts.append(offset)
                self.chunks.append((path, length))
                offset += length
            current = end

        header = bytearray(data * SECTOR + len(dirs) * CLUSTER)
        boot = bytearray(SECTOR)
        boot[:11] = b"\xeb\x58\x90MSDOS5.0"
        struct.pack_into("<HBHB", boot, 11, SECTOR, per_cluster, RESERVED, 2)
        boot[21] = 248
        struct.pack_into("<HHIII", boot, 24, 63, 16, base + PART, sectors, fat_sectors)
        struct.pack_into("<IHH", boot, 44, 2, 1, 6)
        struct.pack_into("<BBBI11s8s", boot, 64, 128, 0, 41, base + 1, b"NO NAME    ", b"FAT32   ")
        boot[510:] = b"\x55\xaa"
        info = bytearray(SECTOR)
        info[:4] = b"RRaA"
        struct.pack_into("<4sII12xI", info, 484, b"rrAa", clusters + 2 - current, current, 0xAA550000)
        for start in (0, 6):
            header[start * SECTOR : (start + 2) * SECTOR] = boot + info
        for start in (RESERVED, RESERVED + fat_sectors):
            header[start * SECTOR : (start + fat_sectors) * SECTOR] = fat.tobytes()
        for i, records in enumerate(dirs.values()):
            if len(records) > CLUSTER:
                raise ValueError("Map directory exceeds one cluster")
            start = data * SECTOR + i * CLUSTER
            header[start : start + len(records)] = records
        return header

    def write_volume(self, name, card):
        header = self.metadata[name]
        card[PART * SECTOR : PART * SECTOR + len(header)] = header

    def _overlaps(self, offset, length):
        i = max(0, bisect_right(self.starts, offset) - 1)
        while i < len(self.starts) and self.starts[i] < offset + length:
            start = self.starts[i]
            path, size = self.chunks[i]
            if start + size > offset:
                yield start, path, size
            i += 1

    def read(self, disk, offset, length):
        result = bytearray(os.pread(disk, length, offset))
        for start, path, size in self._overlaps(offset, length):
            begin = max(offset, start)
            end = min(offset + length, start + size)
            result[begin - offset : end - offset] = self.inflate(path, size)[begin - start : end - start]
        return result

    def _serve(self, conn, disk):
        # QEMU's oldstyle NBD handshake. Only this process and its own
        # guest use this socket. No TCP listener and no guest network.
        conn.sendall(struct.pack(">8sQQI124x", b"NBDMAGIC", 0x420281861253, HDD_SIZE, 5))
        while True:
            header = conn.recv(28, socket.MSG_WAITALL)
            if not header:
                return
            magic, flags, op, token, offset, size = struct.unpack(">IHHQQI", header)
            if magic != 0x25609513 or flags or offset + size > HDD_SIZE or size > 1 << 20:
                raise ValueError("Invalid ATA block request")
            error, data = 0, b""
            if op == 0:
                data = self.read(disk, offset, size)
            elif op == 1:
                payload = conn.recv(size, socket.MSG_WAITALL)
                if len(payload) != size:
                    raise ValueError("Short ATA write")
                if any(self._overlaps(offset, size)):
                    error = 1
                elif os.pwrite(disk, payload, offset) != size:
                    error = 5
            elif op == 2:
                return
            elif op == 3:
                os.fsync(disk)
            else:
                error = 22
            conn.sendall(struct.pack(">IIQ", 0x67446698, error, token) + data)

    @contextmanager
    def drive(self, path):
        with tempfile.TemporaryDirectory() as root, socket.socket(socket.AF_UNIX) as server:
            address = str(Path(root) / "ata")
            server.bind(address)
            server.listen(1)
            # A failed QEMU launch never connects. Let the listener exit in that case too.
            server.settimeout(0.1)
            closing = Event()
            errors = []

            def serve():
                try:
                    while not closing.is_set():
                        try:
                            sock, _ = server.accept()
                        except socket.timeout:
                            continue
                        with sock, path.open("r+b", buffering=0) as disk:
                            self._serve(sock, disk.fileno())
                        break
                except Exception as exc:
                    errors.append(exc)

            thread = Thread(target=serve)
            thread.start()
            try:
                yield f"nbd:unix:{address}"
            finally:
                closing.set()
                thread.join()
                if errors:
                    raise errors[0]
