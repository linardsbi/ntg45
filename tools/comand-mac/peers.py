"""Device services a program calls synchronously, served on the unit's own queues.

NStandardLib creates each queue. The scheduler serves it once every guest thread waits, before
it moves time, and the reply goes into the caller's shared memory as the real service puts it.
An unknown request, or one of a wrong size, fails the run.
"""

import struct
from collections import deque

from machine import GuestError
from process import NO_HANDLE

# mode, function, caller's process id and proxy, reply size
HEADER = struct.Struct("<5I")
SYNCHRONOUS = 1
CAPACITY = 8192
SECTOR = 1024  # the one backup area
# Addresses of the CE object names that NStorageLib of this release opens.
BACKUP_READY, BACKUP_MOUNTED = 0x4067B7B4, 0x4067B858
BACKUP_TABLE, BACKUP_DEVICE = 0x4067B794, 0x4067929C
# Monitor functions seen from the unit's programs, with the size of their arguments.
MONITOR_CALLS = {18: 12, 25: 12, 27: 12, 29: 12, 10: 0, 2: 4, 32: 4}
# AVUnit's video sources add these.
MONITOR_CALLS |= {3: 4, 23: 12, 24: 8, 31: 8, 33: 8}


class Mailbox:
    """One named server queue. `answer(function, arguments)` returns the reply."""

    def __init__(self, process, name, answer):
        self.process, self.name, self.answer = process, name, answer
        library = process.modules["nstandardlib.dll"]
        self._pending, self._receive = library.address(477), library.address(910)
        self._queue = process.alloc(256)
        self._buffer, self._length = process.alloc(CAPACITY), process.alloc(4)
        process.put_wide(self._buffer, name)
        if process.call(library.address(79), self._queue) != self._queue:
            raise GuestError(name + " queue")
        if process.call(library.address(514), self._queue, self._buffer, CAPACITY, 1) != 1:
            raise GuestError(name + " queue did not open")
        self._wait = process.named["NMSG_WAIT_" + name]
        process.mailboxes.append(self)

    @property
    def pending(self):
        return self.process.objects[self._wait].set

    def serve(self):
        """Answer everything queued. True if there was a request."""
        p = self.process
        if not self.pending:
            return False
        p.objects[self._wait].set = False
        served = False
        while p.call(self._pending, self._queue):
            if p.call(self._receive, self._queue, self._buffer, CAPACITY, self._length, 0):
                raise GuestError(self.name + " receive")
            size = p.u32(self._length)
            if not HEADER.size <= size <= CAPACITY:
                raise GuestError(f"{self.name} request of {size} bytes")
            self._reply(p.read(self._buffer, size))
            served = True
        return served

    def _reply(self, request):
        p = self.process
        mode, function, pid, proxy, count = HEADER.unpack_from(request)
        what = f"{self.name} call {function}, {len(request) - HEADER.size} in, {count} out"
        if mode != SYNCHRONOUS:
            raise GuestError(f"{what}: unserved mode {mode}")
        name = f"CLS_FUNC_PROXY_{pid:X}_{proxy:X}"
        mapping = p.objects.get(p.named.get(name + "_MEM"))
        if (
            not mapping
            or not mapping.address
            or name + "_WAIT" not in p.named
            # The proxy can reuse a larger reply area for a later, smaller answer.
            or mapping.size != p.u32(mapping.address) + 4
            or count > mapping.size - 4
        ):
            raise GuestError(f"{what}: no matching reply memory")
        reply = self.answer(function, request[HEADER.size :])
        if len(reply) != count:
            raise GuestError(f"{what}: the answer has {len(reply)} bytes")
        p.put(mapping.address + 4, reply)
        p.signal(name + "_WAIT")


def empty_store(function, arguments):
    """NStorageLib asks for a named block. The simulated flash starts empty."""
    if (function, len(arguments)) != (0, 32):
        raise GuestError(f"unserved backup call {function}, {len(arguments)} bytes")
    return bytes(12)


class Backup(Mailbox):
    """One backup area in memory, whose contents the guest owns. `block` is the four bytes
    by which the program names it."""

    def __init__(self, process, sector, block):
        if len(sector) != SECTOR:
            raise ValueError("one backup sector required")
        super().__init__(process, "NBackupHandler", self._answer)
        p = process
        self.sector, self.block, self.device = sector, block, p.wide(BACKUP_DEVICE)
        for ref in BACKUP_READY, BACKUP_MOUNTED:
            name = p.wide(ref)
            p.create_event(name, manual=True)
            p.signal(name)

        # Size prefix, one area at offset 8 of type 7 and one sector, its directory
        # entry at area+128 and its allocation map at area+272.
        table = bytearray(288)
        struct.pack_into("<3I", table, 0, len(table) - 4, 1, 8)
        struct.pack_into("<9I", table, 12, 7, 0, SECTOR, 1, 0, 1, 1, 1, 0)
        struct.pack_into("<2I", table, 12 + 120, 128, 272)
        handle = p._mapping(NO_HANDLE, 0, 4, 0, len(table), BACKUP_TABLE)
        p.put(p._map_view(handle, 2, 0, 0, len(table)), bytes(table))
        p.devices[self.device] = self._geometry
        p.service("SetFilePointer", self._seek)
        p.service("ReadFile", lambda *args: self._io(False, *args))
        p.service("WriteFile", lambda *args: self._io(True, *args))

    def _answer(self, function, data):
        if (function, len(data)) == (0, 32) and data[:4] == self.block:
            return struct.pack("<3I", 1, 0, SECTOR)
        if (function, len(data)) == (9, 156):  # commit the sector written via WriteFile
            return struct.pack("<I", 1)
        raise GuestError(f"unserved backup call {function}, {len(data)} bytes")

    def _geometry(self, code, ib, il, ob, ol):
        if (code, il, ol) != (0xF0000000, 0, 52):
            raise GuestError("unexpected backup geometry request")
        self.process.put(ob, struct.pack("<4I36x", SECTOR, 1, SECTOR, 1))

    def _is_area(self, handle):
        return getattr(self.process.objects.get(handle), "device", None) == self.device

    def _seek(self, handle, offset, high, method, *rest):
        if not self._is_area(handle):
            return self.process._seek(handle, offset, high, method, *rest)
        if method or offset > SECTOR:
            raise GuestError("unexpected backup seek")
        self.process.objects[handle].position = offset
        return offset

    def _io(self, write, handle, buffer, count, done, *rest):
        p = self.process
        if not self._is_area(handle):
            if write:
                raise GuestError("write outside the backup area")
            return p._read_file(handle, buffer, count, done, *rest)
        start = p.objects[handle].position
        end = start + count
        if end > SECTOR:
            raise GuestError("backup transfer outside the sector")
        if write:
            self.sector[start:end] = p.read(buffer, count)
        else:
            p.put(buffer, bytes(self.sector[start:end]))
        p.objects[handle].position = end
        if done:
            p.put32(done, count)
        return 1


class Monitor(Mailbox):
    """The display's monitor. It accepts every mode it is known to be asked for."""

    def __init__(self, process):
        self.calls = deque(maxlen=64)  # the latest function numbers, oldest first
        self.settings = {}  # function: the arguments of its latest call
        super().__init__(process, "NMonitorHandler", self._answer)

    def _answer(self, function, arguments):
        if MONITOR_CALLS.get(function) != len(arguments):
            raise GuestError(f"unserved monitor call {function}, {len(arguments)} bytes")
        self.calls.append(function)
        self.settings[function] = arguments
        return struct.pack("<I", 1)


class SubCPU(Mailbox):
    """Commands to the sub CPU. A program's host adds the ones it can answer."""

    def __init__(self, process):
        self.requests = deque(maxlen=64)  # the latest (command, data), oldest first
        # (command, data size): handler(data) returning the reply.
        self.handlers = {}
        super().__init__(process, "NSubCpuHandler", self._answer)

    def _answer(self, function, arguments):
        if function or len(arguments) < 8:
            raise GuestError(f"unserved sub CPU call {function}, {len(arguments)} bytes")
        command, size = struct.unpack_from("<II", arguments)
        data = arguments[8:]
        handler = self.handlers.get((command, size))
        if size != len(data) or not handler:
            raise GuestError(f"unserved sub CPU command {command:#x}, {len(data)} bytes")
        self.requests.append((command, data))
        return handler(data)


def empty_changer(function, data):
    """Reply to the disc scan. A missing service makes AVUnit retry through tone deadlines."""
    unavailable = 0x80000001
    # 70 follows its startup report, and 74 the indexing of a card for Search.
    if (function, data) in ((70, struct.pack("<I", 32)), (74, struct.pack("<I", 1))):
        return struct.pack("<I", unavailable)
    if function == 65 and not data:
        return struct.pack("<4I", unavailable, 0, 0, 0)
    if function == 1 and not data:
        return struct.pack("<2I", unavailable, 0)
    if function == 71 and len(data) == 32 and struct.unpack_from("<2I", data) == (1, 6):
        # The request initializes only first/last. Report success and six (slot, empty) pairs.
        return struct.pack("<13I", 0, 1, 2, 2, 2, 3, 2, 4, 2, 5, 2, 6, 2)
    raise GuestError(f"unexpected NDiskHandler request {function}, {len(data)} bytes")


class EmptyPartition:
    """The Music Register's partition: present, empty and write protected.

    No host file is opened. A missing file already reads as not found in `Process`."""

    def __init__(self, process):
        self.process = process
        self.queries = 0
        process.service("CreateDirectoryW", self._readonly)
        process.service("DeleteFileW", self._readonly)
        process.service("FindFirstFileW", self._find)
        process.service("GetDiskFreeSpaceExW", self._capacity)

    def _partition(self, pointer):
        path = self.process.wide(pointer).upper().strip("\\")
        if path.split("\\", 1)[0] != "HDD3":
            raise GuestError(f"unexpected volume {path}")
        self.queries += 1

    def _readonly(self, path, *_):
        self._partition(path)
        self.process.error = 19  # ERROR_WRITE_PROTECT
        return 0

    def _find(self, path, *_):
        self._partition(path)
        self.process.error = 2
        return NO_HANDLE

    def _capacity(self, path, available, total, free, *_):
        self._partition(path)
        for out in (available, total, free):
            if out:
                self.process.put(out, struct.pack("<Q", 10 << 30))
        return 1
