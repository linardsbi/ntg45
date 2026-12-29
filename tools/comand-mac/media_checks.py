"""The mount table, the synthetic media and their memory windows, offline.

`check_media(resources)` is the short run. `python3 -B media_checks.py ISO` adds timings. CE
calls go through coredll's exports, as the guest's do, and PIM scans and imports the cards.
"""

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter, process_time

import ce
import pim
from av_checks import p95
from machine import GuestError
from media import (
    BYTE_RATE, ROOTS, SD, USB, VCARD, WINDOW, WINDOWS, BankView, Removable,
)  # fmt: skip
from process import NO_HANDLE, Process
from process_checks import check, check_program
from resources import Resources
from unit import BANK_BASE, KEYS, PHY2, Program
from volume import (
    ACCESS_DENIED, ALREADY_EXISTS, DEVICE_REMOVED, DIRECTORY, EXISTS, GENERIC_WRITE,
    NO_MORE_FILES, NORMAL, NOT_FOUND, OPEN_ALWAYS, OPEN_EXISTING, WRITE_PROTECT, Volume,
)  # fmt: skip

START = datetime(2013, 6, 26, 8, 53)
READ, CREATE_ALWAYS = 0x80000000, 2
VIRTUAL_COPY = 0xFFFFFE01 - 2 * ((PHY2 << 8) | 4)  # PhysicalMemory2's copy, as unit.py hooks it
BOOK = pim.ADDRESS_BOOK_ROOTS[0]
CARD_FILE = r"\sd\sample.vcf"


class CE:
    """coredll calls made as the guest makes them: in registers and on the stack."""

    def __init__(self, process):
        self.p = process
        self.done = process.alloc(4)

    def __call__(self, name, *args):
        return self.p.call(self.p.core.address(name), *args)

    def text(self, value):
        address = self.p.alloc(2 * len(value) + 2)
        self.p.put_wide(address, value)
        return address

    def failed(self, result, error, what):
        check(result in (0, NO_HANDLE) and self.p.error == error, f"{what}: {self.p.error}")

    def open(self, path, access=READ, mode=OPEN_EXISTING):
        return self("CreateFileW", self.text(path), access, 0, 0, mode, 0, 0)

    def read(self, handle, size=4096):
        out = self.p.alloc(size)
        check(self("ReadFile", handle, out, size, self.done, 0) == 1, "ReadFile")
        return self.p.read(out, self.p.u32(self.done))

    def write(self, handle, data):
        address = self.p.alloc(len(data))
        self.p.put(address, data)
        return self("WriteFile", handle, address, len(data), self.done, 0)

    def listing(self, pattern):
        """(name, attributes, size) of each entry, or None where nothing is listed."""
        out = self.p.alloc(560)
        handle = self("FindFirstFileW", self.text(pattern), out)
        if handle == NO_HANDLE:
            check(self.p.error == NOT_FOUND, "an empty listing")
            return None
        entries = []
        while True:
            entries.append((self.p.wide(out + 40), self.p.u32(out), self.p.u32(out + 32)))
            if not self("FindNextFileW", handle, out):
                break
        check(self.p.error == NO_MORE_FILES, "the listing ends")
        check(self("FindClose", handle) == 1, "FindClose")
        return entries


def bare(resources):
    """A process with CE's services only, without a program."""
    return Process(resources.image, "coredll.dll", r"\Windows\check.exe", START)


def check_mounts(resources):
    process = bare(resources)
    try:
        call = CE(process)
        process.add_file("\\disc on chip\\asset", b"disc")
        book, media = Volume(), Removable()
        book.attach(process, pim.ADDRESS_BOOK_ROOTS)
        media.attach(process)
        check(call.read(call.open("\\disc on chip\\asset")) == b"disc", "the disc still reads")

        for root in ROOTS.values():
            check(call.listing(f"\\{root}\\*") is None, f"an empty {root} slot lists nothing")
            call.failed(call("GetFileAttributesW", call.text(root)), NOT_FOUND, "no card")
        call.failed(call.open(CARD_FILE), NOT_FOUND, "open without a card")

        media.set(SD, True)
        check(call.listing("\\uh\\*") is None, "the stick stays out")
        check(
            call.listing("\\sd\\*")
            == [
                ("amber.mp3", NORMAL, 4 * BYTE_RATE),
                ("blue.mp3", NORMAL, 6 * BYTE_RATE),
                ("garden", DIRECTORY, 0),
                ("sample.vcf", NORMAL, len(VCARD)),
            ],
            "card root",
        )
        check([name for name, *_ in call.listing("\\sd\\garden\\*")] == ["fern.mp3", "lily.mp3"],
              "card folder")  # fmt: skip
        sizes = call.p.alloc(24)
        check(call("GetDiskFreeSpaceExW", call.text("\\sd"), sizes, sizes + 8, sizes + 16) == 1,
              "card capacity")  # fmt: skip
        card = call.open(CARD_FILE)
        check(call("GetFileSize", card, 0) == len(VCARD), "card file size")
        check(call.read(card) == VCARD, "card file")
        check(call("SetFilePointer", card, 6, 0, 0) == 6 and call.read(card, 5) == VCARD[6:11],
              "seek on the card")  # fmt: skip

        # Write protection, including copy and delete.
        call.failed(call.open(CARD_FILE, READ | GENERIC_WRITE), WRITE_PROTECT, "write access")
        call.failed(call.open(CARD_FILE, mode=CREATE_ALWAYS), WRITE_PROTECT, "truncate")
        call.failed(call.open("\\sd\\new", mode=OPEN_ALWAYS), WRITE_PROTECT, "create")
        call.failed(call.write(card, b"x"), ACCESS_DENIED, "write to a card handle")
        check(process.u32(call.done) == 0, "nothing was written")
        call.failed(call("DeleteFileW", call.text(CARD_FILE)), WRITE_PROTECT, "delete")
        call.failed(call("CreateDirectoryW", call.text("\\sd\\new"), 0), WRITE_PROTECT, "mkdir")
        call.failed(call("CreateDirectoryW", call.text("\\sd\\garden"), 0), ALREADY_EXISTS, "made")

        # The private volume beside it keeps its write path, and takes copies from the card.
        check(call("CreateDirectoryW", call.text(BOOK), 0) == 1, "a private folder")
        saved = f"{BOOK}\\saved.vcf"
        check(call("CopyFileW", call.text(CARD_FILE), call.text(saved), 1) == 1, "copy off a card")
        call.failed(call("CopyFileW", call.text(CARD_FILE), call.text(saved), 1), EXISTS, "again")
        call.failed(
            call("CopyFileW", call.text(saved), call.text(CARD_FILE), 0), WRITE_PROTECT, "onto"
        )
        handle = call.open(saved, READ | GENERIC_WRITE)
        check(call.write(handle, b"private") == 1, "write the copy")
        check(call("SetFilePointer", handle, 0, 0, 0) == 0, "rewind")
        check(call.read(handle).startswith(b"private"), "read it back")
        check(media.volumes[SD].files["sd\\sample.vcf"] == VCARD, "the card is unchanged")
        check(call("DeleteFileW", call.text(saved)) == 1 and not book.files, "delete the copy")

        # Root boundaries.
        call.failed(call.open("\\sdx\\sample.vcf"), NOT_FOUND, "a longer name")
        call.failed(call.open("\\sd\\..\\sample.vcf"), NOT_FOUND, "no way up")
        try:
            call.listing("\\sdx\\*")
        except GuestError:
            pass
        else:
            check(False, "a listing outside every mount is not served")

        # Taken out with a file and a search open, and put back.
        out = process.alloc(560)
        search = call("FindFirstFileW", call.text("\\sd\\*"), out)
        media.set(SD, False)
        for what in "removed", "back in":
            check(call("ReadFile", card, out, 4, call.done, 0) == 0, f"read {what}")
            check(process.error == DEVICE_REMOVED and process.u32(call.done) == 0, what)
            call.failed(call("FindNextFileW", search, out), DEVICE_REMOVED, f"search {what}")
            call.failed(call("SetFilePointer", card, 0, 0, 0), DEVICE_REMOVED, f"seek {what}")
            call.failed(call("GetFileSize", card, 0), DEVICE_REMOVED, f"size {what}")
            if what == "removed":
                check(call.listing("\\sd\\*") is None, "nothing listed")
                media.set(SD, True)
        check(call("CloseHandle", card) == 1 and call("FindClose", search) == 1, "close")
        check(call.read(call.open(CARD_FILE)) == VCARD, "the card reads again")
        media.set(USB, True)
        check(len(call.listing("\\uh\\*")) == 4 and len(call.listing("\\sd\\*")) == 4, "both in")
    finally:
        process.close()


class Scanner(BankView, Program):
    """A program that has only its media windows."""

    def __init__(self, resources, media):
        self.media = media
        self.process = bare(resources)
        self._hardware()
        self.ce = CE(self.process)
        library = self.ce.text("PhysicalMemory2.dll")
        check(self.ce("LoadKernelLibrary", library) == PHY2, "extended memory")

    def reserve(self):
        return self.ce("VirtualAlloc", 0, WINDOW, 0x2000, 1)

    def map(self, address, kind):
        check(self.process.call(VIRTUAL_COPY, address, BANK_BASE + WINDOWS[kind], WINDOW, 1),
              "VirtualCopy")  # fmt: skip

    def free(self, address):
        check(self.ce("VirtualFree", address, 0, 0x8000) == 1, "VirtualFree")

    def view(self, kind):
        address = self.reserve()
        self.map(address, kind)
        return address

    def tail(self, address):
        return self.process.read(address + WINDOW - 8, 8)

    def mark(self, address, text):
        self.process.put(address + WINDOW - 8, text.ljust(8, b"\0"))


def check_windows(resources):
    media = Removable()
    writer, reader = Scanner(resources, media), Scanner(resources, media)
    empty = bytes(8)
    try:
        sd = writer.view(SD)
        writer.mark(sd, b"sd scan")
        usb = writer.view(USB)
        check(usb != sd and writer.tail(usb) == empty, "the windows are disjoint")
        writer.mark(usb, b"usb scan")

        second = writer.view(SD)  # a second copy of a window that is still mapped
        check(second not in (sd, usb) and writer.tail(second) == b"sd scan\0", "a second copy")
        writer.free(second)
        check(writer.tail(sd) == b"sd scan\0", "releasing it leaves the first")

        other = reader.view(SD)
        check(reader.tail(other) == b"sd scan\0", "another program sees a window still held")
        reader.free(other)
        writer.mark(sd, b"changed")
        other = reader.view(SD)
        check(reader.tail(other) == b"changed\0", "and what was written since")
        reader.free(other)

        writer.free(sd)
        writer.free(usb)
        again = writer.view(USB)
        check(again == sd and writer.tail(again) == b"usb scan", "no stale bytes at one address")
        writer.free(again)
        check(writer.tail(writer.view(SD)) == b"changed\0", "the window kept its bytes")
        address = next(iter(writer._reservations))
        try:
            writer.map(address, USB)
        except GuestError:
            pass
        else:
            check(False, "an address holds one window")
        writer.mark(address, b"closing")
        writer.close()  # still mapped
        check(reader.tail(reader.view(SD)) == b"closing\0", "a closed program's window stays")
    finally:
        writer.close()
        reader.close()


class Scanning(BankView, pim.PIM):
    """PIM with the card slots and their memory windows."""

    def __init__(self, resources, media):
        self.media = media
        super().__init__(resources.image, resources, now=START)

    def _peers(self):
        super()._peers()
        self.media.attach(self.process)


def open_pim(resources, media):
    equipment = pim.EQUIPMENT
    pim.EQUIPMENT = equipment + (0x44,)  # a USB socket
    try:
        unit = Scanning(resources, media)
    finally:
        pim.EQUIPMENT = equipment
    media.listen(unit)
    return unit


def slots(unit):
    """PIM's availability of an SD card and a USB stick."""
    p = unit.process
    return p.read(p.u32(unit.handler + 0x114) + 0x18, 2)


def scanned(unit, label):
    """The number of vCards PIM found on a medium, as it publishes it."""
    p = unit.process
    name = "IPI_PIM_SM_FOLDER_" + label
    if name in p.named:
        mapping = p.objects[p.named[name]]
        check(mapping.size == 30008, "folder list")
        return p.u32(mapping.address + 4) >> 16


def insert(unit, kind):
    unit.media.set(kind, True)
    unit.tick(500)


def import_card(unit):
    """Receive the vCards of the first medium offered, all folders."""
    for key in ("left", "enter", "enter", "enter", "down", "enter", "up"):
        unit.key(KEYS[key])
    unit.tick(100)
    unit.key(KEYS["enter"])
    unit.tick(1100)
    unit.tick(3200)


def check_scan(resources):
    media = Removable()
    unit = open_pim(resources, media)
    try:
        process = unit.process
        check(slots(unit) == b"\0\0" and scanned(unit, "SD") is None, "no medium")
        insert(unit, SD)
        check(slots(unit) == b"\1\0" and scanned(unit, "SD") == 1, "PIM scanned the card")
        check(process.wide(BANK_BASE, 32).lower() == "\\sd", "into its window")
        insert(unit, USB)
        check(slots(unit) == b"\1\1" and scanned(unit, "USB") == 1, "and the stick")
        check(process.wide(BANK_BASE + WINDOW, 32).lower() == "\\uh", "into a second window")

        import_card(unit)  # reads the file, through a second copy of one window
        check(unit.names == ["Synthetic"] and unit.stack == [0], "imported from a read-only card")
        database = unit.volume.files[BOOK + r"\pimdb_common.db"]
        check("Synthetic".encode("utf-16le") in database, "into PIM's own database")
        for kind, volume in media.volumes.items():
            check(volume.files[ROOTS[kind] + "\\sample.vcf"] == VCARD, "the media are unchanged")

        for present, state in ((False, b"\0\0"), (True, b"\1\1")):
            for kind in SD, USB:
                media.set(kind, present)
                unit.tick(500)
            check(slots(unit) == state, f"taken out and put back: {slots(unit)}")
        check_program(process)
    finally:
        unit.close()


def check_media(resources):
    check_mounts(resources)
    check_windows(resources)
    check_scan(resources)
    print("Passed mount table, media windows and PIM's scan and import")


def footprint():
    """This process's memory footprint in MiB, as macOS counts it."""
    command = ["/usr/bin/footprint", "-f", "bytes", "-p", str(os.getpid())]
    out = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    return int(re.search(r"Footprint: (\d+) B", out)[1]) / (1 << 20)


def timed(function, *args):
    start = perf_counter()
    function(*args)
    return perf_counter() - start


def report(name, samples, goal, value=None):
    value = p95(samples) if value is None else value
    verdict = "met" if value <= goal else "MISSED"
    print(f"{name:34} n={len(samples):3} {value:7.2f} ms, goal <={goal} ms {verdict}")


def measure(resources):
    media = Removable()
    scanner = Scanner(resources, media)
    try:
        maps, releases = [], []
        address = scanner.reserve()
        for i in range(60):
            kind = (SD, USB)[i % 2]
            maps.append(timed(scanner.map, address, kind))
            scanner.mark(address, b"%d" % i)  # so the release takes the window back
            releases.append(timed(scanner.free, address))
            address = scanner.reserve()
        report("2.5 MiB window, map p95", maps, 5)
        report("2.5 MiB window, release p95", releases, 5)
    finally:
        scanner.close()

    media = Removable()
    unit = open_pim(resources, media)
    try:

        def idle(label):
            wall, cpu = [], []
            for _ in range(200):
                start, used = perf_counter(), process_time()
                unit.tick(250)
                wall.append(perf_counter() - start)
                cpu.append(process_time() - used)
            report(f"idle tick p95, {label}", wall, 4)
            report(f"idle tick CPU max, {label}", cpu, 16, max(cpu) * 1000)

        idle("slots empty")
        before = footprint()
        insert(unit, SD)
        insert(unit, USB)
        import_card(unit)
        idle("both in")
        unit.notices.close()  # the program that draws notices is the window's, not the media's
        print(f"footprint added by both media      {footprint() - before:7.1f} MiB, goal <=20 MiB")
        changes = []
        for i in range(40):
            changes.append(timed(media.toggle, (SD, USB)[i % 2]))
            unit.tick(500)
        report("medium in or out, PIM at rest p95", changes, 150)
    finally:
        unit.close()


if __name__ == "__main__":
    iso = Path(sys.argv[1])
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    start = perf_counter()
    check_media(loaded)
    print(f"media checks {perf_counter() - start:.1f} s")
    measure(loaded)
