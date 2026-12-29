"""A synthetic SD card and USB stick shared by the programs, and the windows of extended
memory a scan of them fills. Nothing is read from the Mac and no audio is decoded."""

import struct

from machine import GuestError
from unit import BANK_BASE, Bank
from volume import Volume

SD, USB = 427, 628  # the ndevicelib event that reports each medium
ROOTS = {SD: "sd", USB: "uh"}
BYTE_RATE = 128_000 // 8  # a placeholder "plays" as 128 kbit/s: the one value that is made up
TRACKS = (("amber.mp3", 4), ("blue.mp3", 6), ("garden\\fern.mp3", 9), ("garden\\lily.mp3", 12))
VCARD = (
    b"BEGIN:VCARD\r\nVERSION:2.1\r\nN:Synthetic;Sample;;;\r\n"
    b"FN:Sample Synthetic\r\nTEL;CELL:0\r\nEND:VCARD\r\n"
)

# The unit's extended memory, and the window in it that a scan of each medium fills.
EXTENDED, WINDOW = 0x9700000, 0x280000
WINDOWS = {SD: 0x9200000, USB: 0x9480000}
ZEROS = bytes(1 << 16)  # the step in which the empty end of a window's copy is dropped
VIRTUAL_FREE_RELEASE = 0x8000


def _contents(root):
    """One medium, out. Tracks are zeros of the length that gives their duration, without tags."""
    volume = Volume(writable=False)
    volume.folders.update((root, root + "\\garden"))
    volume.files[root + "\\sample.vcf"] = VCARD
    for name, seconds in TRACKS:
        volume.files[root + "\\" + name] = bytes(seconds * BYTE_RATE)
    volume.remove()
    return volume


def report(kind, present):
    """(event size, data) from which the device library builds its report of a medium."""
    if kind == SD:
        slot = bytearray(180)
        struct.pack_into("<I", slot, 4, present)
        if present:
            struct.pack_into("<I", slot, 172, 1)
            slot += struct.pack("<I", 1)
        return 24, struct.pack("<5I", 1, 0, 116, 1, 0) + slot
    packet = bytearray(104 if present else 32)
    struct.pack_into("<3I", packet, 0, 1, 0, 96)
    if present:  # one removable device with one mounted partition, and its name
        name = "uh\0".encode("utf-16le")
        struct.pack_into("<I", packet, 40, len(name))
        for offset in (24, 52, 56, 60, 96, 100):
            struct.pack_into("<I", packet, offset, 1)
        packet += name
    return 36, bytes(packet)


class Removable:
    """The two slots, empty at first, and the memory their scans go to.

    One instance serves every program that sees the unit's media, so they agree on what is in."""

    def __init__(self):
        self.volumes = {kind: _contents(root) for kind, root in ROOTS.items()}
        self.memory = PhysicalBank()
        self._listeners = []

    def attach(self, process):
        """Mount both slots, read-only. Call after the process's other file services."""
        for kind, volume in self.volumes.items():
            volume.attach(process, (ROOTS[kind],))

    def present(self, kind):
        return self.volumes[kind].medium is not None

    def listen(self, program):
        """Report changes to `program` from now on, and what is in already. Call once it has
        booted. A closed program is forgotten."""
        self._listeners.append(program)
        for kind in ROOTS:
            if self.present(kind):
                self._report(program, kind)

    def toggle(self, kind):
        self.set(kind, not self.present(kind))

    def set(self, kind, present):
        """Insert or take out a medium and run every listening program until it is at rest."""
        if present == self.present(kind):
            return
        volume = self.volumes[kind]
        if present:
            volume.insert()
        else:
            volume.remove()
        self._listeners = [program for program in self._listeners if program.process.ptr]
        for program in self._listeners:
            self._report(program, kind)

    def _report(self, program, kind):
        size, data = report(kind, self.present(kind))
        p = program.process
        address = p.alloc(len(data))
        try:
            p.put(address, data)
            program.device_event(size, kind, address, len(data))
            program._settle(tick=True)
        finally:
            p.free(address)


class PhysicalBank:
    """What the windows hold. Processes cannot share guest pages, so each gets a copy when it
    maps a window, and what it wrote there is taken back when another maps it or it lets go."""

    def __init__(self):
        self._content = {}  # window offset: the bytes last written there, without the empty end
        self._views = {}  # (process, address): (offset, what was there when last looked at)

    def map(self, process, address, offset):
        """The bytes `process` finds at `address`, mapped to the window at `offset`."""
        self._views = {key: view for key, view in self._views.items() if key[0].ptr}
        for key, (at, _) in list(self._views.items()):
            if at == offset:
                self._take(key)
        data = self._content.get(offset, b"")
        self._views[process, address] = offset, data
        return data.ljust(WINDOW, b"\0")

    def release(self, process, address):
        self._take((process, address))
        del self._views[process, address]

    def _take(self, key):
        offset, before = self._views[key]
        process, address = key
        now = process.read(address, WINDOW)
        end = WINDOW
        while end and now[end - len(ZEROS) : end] == ZEROS:
            end -= len(ZEROS)
        now = now[:end]
        if now != before:
            self._content[offset] = now
            self._views[key] = offset, now


class BankView:
    """A program's media windows. List it before the `Program` class, and set `media` to the
    `Removable` before `Program.__init__` runs.

    A program reserves address space for one window at a time and maps either medium there.
    PIM keeps the window of each medium it has scanned, and maps one of them a second time to
    import from it. The two copies meet only at the next mapping and release; PIM writes
    through neither while both exist."""

    BANK = Bank(EXTENDED, BANK_BASE, WINDOWS[SD], WINDOW)
    # What reservations get, the first free one: a window kept for each medium and one more.
    ADDRESSES = tuple(BANK_BASE + i * WINDOW for i in range(3))

    def _hardware(self):
        super()._hardware()
        self._reservations = {}  # address: the window offset mapped there, or None
        self._pages = set()  # addresses with VM pages, which it cannot unmap
        self.process.service("VirtualFree", self._release_window)

    def _reserve(self, address, size, flags, protect, *_):
        if self._phy2 and (address, size, flags, protect) == (0, WINDOW, 0x2000, 1):
            for base in self.ADDRESSES:
                if base not in self._reservations:
                    self._reservations[base] = None
                    return base
            raise GuestError("no address left for another media window")
        return super()._reserve(address, size, flags, protect)

    def _map_bank(self, virtual, physical, size, mode, *_):
        offset = physical - BANK_BASE
        if (
            virtual not in self._reservations
            or (size, mode) != (WINDOW, 1)
            or offset not in WINDOWS.values()
        ):
            raise GuestError(f"unexpected bank mapping of {physical:#x} at {virtual:#x}")
        current = self._reservations[virtual]
        if current != offset:
            if current is not None:
                raise GuestError(f"a second mapping of the window at {virtual:#x}")
            data = self.media.memory.map(self.process, virtual, offset)
            if virtual in self._pages:
                self.process.put(virtual, data)  # nothing of the last window stays
            else:
                self.process.map(virtual, WINDOW, data=data)
                self._pages.add(virtual)
            self._reservations[virtual] = offset
        return virtual

    def _release_window(self, base, size, operation, *_):
        if base not in self._reservations or (size, operation) != (0, VIRTUAL_FREE_RELEASE):
            raise GuestError(f"unserved VirtualFree {base:#x} {size:#x} {operation:#x}")
        self._unmap(base)
        del self._reservations[base]
        return 1

    def _unmap(self, base):
        if self._reservations[base] is not None:
            self.media.memory.release(self.process, base)
            self._reservations[base] = None

    def close(self):
        if self.process.ptr:
            for base in self._reservations:
                self._unmap(base)
        super().close()
