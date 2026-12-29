"""Verify the ECE HDD driver's DMA transfers and mounts on disposable storage."""

import argparse
import struct
import tempfile
from contextlib import closing
from pathlib import Path

import ce
from machine import GuestError
from qemu_boot import RAM_BASE, board, drives, enter, reach, reset_media
from qemu_guest import Guest
from qemu_sd import FAT, HDD_SECTORS, PART, SECTOR, resource_card
from qemu_sub import Sub


def check_invalid_install(image):
    """Keep MAIN intact on the SD card but invalidate the simulated installation record."""
    card = resource_card(image)
    nor = reset_media(image, card)
    nor[0x800F0] ^= 1
    with tempfile.TemporaryDirectory() as root:
        args = ["-icount", "shift=4,sleep=off"]
        for bus, data in (("pflash", nor), ("sd", card)):
            path = Path(root) / bus
            path.write_bytes(data)
            args.extend(("-drive", f"if={bus},index=0,file={path},format=raw"))
        with closing(Guest("qemu-board", "hu45-reset", 512 << 20, *args, sub=Sub())) as guest:
            guest.breakpoint(0x93700000)  # Fail immediately if MAIN starts.
            reach(guest, 0x8000ED4C, "V3.13 rejected invalid installation record")
            reach(guest, 0xA8020000, "recovery loader")
            if guest.mem[0x20000:0x60000] != nor[0x20000:0x60000]:
                raise GuestError("Recovery loader in RAM differs from NOR")
            reach(guest, 0x880315F8, "B-loader startup")


def dma_buffer(guest):
    # Check the multi-page transfer at the actual destinations chosen by CE.
    start = reach(guest, 0xC06F55CC, "ATA descriptor list", verbose=False)
    table = start[2] - RAM_BASE
    reach(guest, 0xC06F56A0, "DMA complete", verbose=False)
    data = bytearray()
    for i in range(64):
        address, count = struct.unpack_from("<II", guest.mem, table + i * 8)
        offset = (address & ~1) - RAM_BASE
        data.extend(guest.mem[offset : offset + count])
        if address & 1:
            return data
    raise GuestError("Unterminated ATA descriptor list")


def check(iso, maps=None, *, reset=False):
    image = ce.load(iso)
    if reset:
        check_invalid_install(image)
    with (
        drives(image, None, maps, reset=reset) as (args, disk),
        board(image, False, args, reset=reset) as (guest, region),
    ):
        reach(guest, region.module("k.ata_hdd.dll").address("DSK_Init"), "ATA driver")
        reach(guest, 0x9370D33C, "ATA interrupt")
        # At completion, R8 is the byte count and R10 points at the first sector.
        regs = reach(guest, 0xC06F56A0, "DMA complete")
        disk.seek(0)
        if regs[8] != SECTOR or guest.read(regs[10], SECTOR) != disk.read(SECTOR):
            raise GuestError("ATA DMA buffer does not match the partition table")
        enter(guest, region.module("hmimanager.exe"))
        core = region.module("coredll.dll")
        base = 0
        for i, volume in enumerate(("HDD", "HDD2", "HDD3", "HDD4", "HDD5")):
            name = f"Part{i:02}"
            partition = reach(guest, core.address("OpenPartition"), "OpenPartition")
            if guest.read(partition[5], 14) != (name + "\0").encode("utf-16le"):
                raise GuestError(f"Expected {name}")
            mount = reach(guest, core.address("MountPartition"), "MountPartition")
            data = dma_buffer(guest)
            fat32 = maps and volume in maps.spans
            disk.seek((base + PART + (32 if fat32 else 1)) * SECTOR)
            if len(data) != (256 if fat32 else FAT) * SECTOR or data != disk.read(len(data)):
                raise GuestError(f"Guest DMA buffers differ from the FAT on {name}")
            if reach(guest, mount[17], "MountPartition return")[0] != 1:
                raise GuestError(f"CE failed to mount {name}")
            print(f"Verified {len(data):,} FAT bytes. CE mounted {name}.")
            base += maps.spans[volume] if fat32 else HDD_SECTORS

        # Read commands can begin before a file. Compare the actual transfers
        # at completion, including writes while CE prepares its new volumes.
        pending = {name: bytes(body[:4096]) for name, body in image.navigation_resources().items()}
        if maps:
            import gzip

            for path, _ in maps.chunks:
                if path.name in ("ALLDATA.000", "INDEXDAT.000", "REGION.000"):
                    with gzip.open(path, "rb") as stream:
                        pending[path.name] = stream.read(4096)
        reads = len(pending)
        guest.debug.settimeout(45)
        writes = changed = 0
        for _ in range(1024):
            regs = reach(guest, 0xC06F2E06, "ATA task file", verbose=False)
            command, _, count, lo, mid, hi, drive = struct.unpack("<7I", guest.read(regs[9], 28))
            if command not in (0xC8, 0xCA):
                guest.step()
                continue
            lba = lo | (mid << 8) | (hi << 16) | ((drive & 15) << 24)
            size = (count or 256) * SECTOR
            if command == 0xCA:
                disk.seek(lba * SECTOR)
                before = disk.read(size)
            data = dma_buffer(guest)
            disk.seek(lba * SECTOR)
            expected = maps.read(disk.fileno(), lba * SECTOR, size) if maps else disk.read(size)
            if len(data) != size or data != expected:
                raise GuestError(f"DMA {command:#x} mismatch at sector {lba}")
            if command == 0xCA:
                writes += 1
                changed += data != before
            else:
                pending = {name: prefix for name, prefix in pending.items() if prefix not in data}
            if not pending and changed:
                print(f"Verified {reads} navigation reads and {writes} writes ({changed} changed)")
                return
        raise GuestError(f"Missing HDD reads {list(pending)} or writes ({changed} changed)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument("--maps", type=Path)
    parser.add_argument("--reset", action="store_true", help="check V3.13 recovery and normal boot")
    options = parser.parse_args()
    maps = None
    if options.maps:
        from qemu_maps import Maps

        maps = Maps(options.maps)
    check(options.iso, maps, reset=options.reset)
