"""Files and folders in memory, mounted at roots of a guest program. Nothing reaches the Mac.

One `Volume` holds the data and outlives its processes, so a restarted program reads back what
the guest wrote. A removable medium is a read-only `Volume` that can also be taken out. `attach`
mounts it in one process, whose one mount table serves the CE file calls of all its volumes. A
call about another path or handle goes on to the service installed before the table, if any.
Anything else there, and any open mode or use not seen on a writable volume, fails.
"""

import struct
from fnmatch import fnmatchcase

from machine import GuestError
from process import NO_HANDLE, Object

LIMIT = 8 << 20  # bytes in one file
CAPACITY = 1 << 30  # what a volume reports as its size
NOT_FOUND, ACCESS_DENIED, NO_MORE_FILES, WRITE_PROTECT = 2, 5, 18, 19
EXISTS, ALREADY_EXISTS, DEVICE_REMOVED = 80, 183, 1617
DIRECTORY, NORMAL = 16, 128
OPEN_EXISTING, OPEN_ALWAYS = 3, 4
GENERIC_WRITE = 0x40000000


class Volume:
    def __init__(self, writable=True):
        self.files, self.folders = {}, set()  # lower-case paths without outer backslashes
        self.writable = writable
        self.medium = object()  # None while taken out, and new at each insertion

    def remove(self):
        """Nothing is listed or opens, and the handles open now stay dead."""
        self.medium = None

    def insert(self):
        self.medium = object()

    def attach(self, process, roots):
        """Mount at `roots` of `process`. Call after its other file services are served: the
        table keeps them for what is outside every mount."""
        if not hasattr(process, "mounts"):
            process.mounts = _Mounts(process)
        for root in roots:
            process.mounts.volumes[root.lower().strip("\\")] = self


class _Mounts:
    def __init__(self, process):
        self.p, self.volumes, self.previous = process, {}, {}
        for name, function in (
            ("CreateDirectoryW", self._make_folder),
            ("GetFileAttributesW", self._attributes),
            ("GetDiskFreeSpaceExW", self._capacity),
            ("FindFirstFileW", self._find),
            ("FindNextFileW", self._find_next),
            ("FindClose", self._close_find),
            ("CreateFileW", self._create),
            ("ReadFile", self._read),
            ("WriteFile", self._write),
            ("GetFileSize", self._size),
            ("SetFilePointer", self._seek),
            ("FlushFileBuffers", self._flush),
            ("CopyFileW", self._copy),
            ("DeleteFileW", self._delete),
        ):
            self.previous[name] = process.callbacks.get(process.core.address(name))
            process.service(name, function)

    # --- which volume ---

    def _at(self, address):
        """(path, volume) of a path inside a mount."""
        name = self.p.wide(address).lower().strip("\\")
        if ".." not in name:
            for root, volume in self.volumes.items():
                if name == root or name.startswith(root + "\\"):
                    return name, volume

    def _open(self, handle, kind):
        """The "file" or "find" object the table made for `handle`."""
        obj = self.p.objects.get(handle)
        if obj and obj.kind == kind and hasattr(obj, "volume"):
            return obj

    def _elsewhere(self, call, *args):
        if not self.previous[call]:
            raise GuestError(f"{call} outside the mounted volumes")
        return self.previous[call](*args)

    def _fail(self, error, value=0):
        self.p.error = error
        return value

    def _removed(self, obj, value=0):
        """True and the error set if the medium of an open handle has been taken out."""
        if obj.medium is obj.volume.medium:
            return False
        self._fail(DEVICE_REMOVED, value)
        return True

    def _nothing_moved(self, done):
        """The result of a transfer that failed."""
        if done:
            self.p.put32(done, 0)
        return 0

    # --- paths ---

    def _attributes(self, address, *rest):
        found = self._at(address)
        if not found:
            return self._elsewhere("GetFileAttributesW", address, *rest)
        name, volume = found
        if volume.medium is not None:
            if name in volume.folders:
                return DIRECTORY
            if name in volume.files:
                return NORMAL
        return self._fail(NOT_FOUND, NO_HANDLE)

    def _make_folder(self, address, *rest):
        found = self._at(address)
        if not found:
            return self._elsewhere("CreateDirectoryW", address, *rest)
        name, volume = found
        if volume.medium is None:
            return self._fail(NOT_FOUND)
        if name in volume.folders:
            return self._fail(ALREADY_EXISTS)
        if not volume.writable:
            return self._fail(WRITE_PROTECT)
        volume.folders.add(name)
        return 1

    def _capacity(self, address, available, total, free, *rest):
        found = self._at(address)
        if not found:
            return self._elsewhere("GetDiskFreeSpaceExW", address, available, total, free, *rest)
        volume = found[1]
        if volume.medium is None:
            return self._fail(NOT_FOUND)
        left = CAPACITY - sum(map(len, volume.files.values()))
        for out, value in ((available, left), (total, CAPACITY), (free, left)):
            if out:
                self.p.put(out, struct.pack("<Q", value))
        return 1

    def _find(self, address, out, *rest):
        """The entries of one folder that match the last part of the path, by name."""
        found = self._at(address)
        if not found:
            return self._elsewhere("FindFirstFileW", address, out, *rest)
        name, volume = found
        folder, _, pattern = name.rpartition("\\")
        pattern = "*" if pattern == "*.*" else pattern.replace("[", "[[]")
        entries = () if volume.medium is None else (*volume.files, *volume.folders)
        entries = sorted(
            entry
            for entry in entries
            if entry.rpartition("\\")[0] == folder
            and fnmatchcase(entry.rpartition("\\")[2], pattern)
        )
        if not entries:
            return self._fail(NOT_FOUND, NO_HANDLE)
        search = Object("find", volume=volume, medium=volume.medium, entries=iter(entries))
        self._describe(volume, next(search.entries), out)
        return self.p._handle(search)

    def _find_next(self, handle, out, *rest):
        search = self._open(handle, "find")
        if not search:
            return self._elsewhere("FindNextFileW", handle, out, *rest)
        if self._removed(search):
            return 0
        name = next(search.entries, None)
        if name is None:
            return self._fail(NO_MORE_FILES)
        self._describe(search.volume, name, out)
        return 1

    def _describe(self, volume, name, out):
        p = self.p
        p.fill(out, 0, 560)  # WIN32_FIND_DATAW
        p.put32(out, DIRECTORY if name in volume.folders else NORMAL)
        p.put32(out + 32, len(volume.files.get(name, b"")))
        p.put_wide(out + 40, name.rpartition("\\")[2])

    def _close_find(self, handle, *rest):
        if not self._open(handle, "find"):
            return self._elsewhere("FindClose", handle, *rest)
        return self.p.close_handle(handle)

    def _create(self, address, access, share, security, mode, *rest):
        found = self._at(address)
        if not found:  # a device or a read-only file of the disc
            return self._elsewhere("CreateFileW", address, access, share, security, mode, *rest)
        name, volume = found
        writing = bool(access & GENERIC_WRITE)
        if volume.writable and mode not in (OPEN_EXISTING, OPEN_ALWAYS):
            raise GuestError(f"unserved open mode {mode}: {name}")
        if volume.medium is None:
            return self._fail(NOT_FOUND, NO_HANDLE)
        existed = name in volume.files
        creating = mode != OPEN_EXISTING and not (mode == OPEN_ALWAYS and existed)
        if not volume.writable and (writing or creating):
            return self._fail(WRITE_PROTECT, NO_HANDLE)
        if not existed and mode == OPEN_EXISTING:
            return self._fail(NOT_FOUND, NO_HANDLE)
        handle = self.p._handle(
            Object(
                "file",
                volume=volume,
                medium=volume.medium,
                data=volume.files[name] if existed else volume.files.setdefault(name, bytearray()),
                position=0,
                writable=writing,
            )
        )
        if existed and mode == OPEN_ALWAYS:
            self.p.error = ALREADY_EXISTS
        return handle

    def _delete(self, address, *rest):
        found = self._at(address)
        if not found:
            return self._elsewhere("DeleteFileW", address, *rest)
        name, volume = found
        if volume.medium is None or name not in volume.files:
            return self._fail(NOT_FOUND)
        if not volume.writable:
            return self._fail(WRITE_PROTECT)
        del volume.files[name]
        return 1

    def _copy(self, source, target, exclusive, *rest):
        a, b = self._at(source), self._at(target)
        if not a or not b:
            return self._elsewhere("CopyFileW", source, target, exclusive, *rest)
        (a, origin), (b, destination) = a, b
        if origin.medium is None or a not in origin.files or destination.medium is None:
            return self._fail(NOT_FOUND)
        if exclusive and b in destination.files:
            return self._fail(EXISTS)
        if not destination.writable:
            return self._fail(WRITE_PROTECT)
        destination.files[b] = bytearray(origin.files[a])
        return 1

    # --- handles ---

    def _read(self, handle, buffer, size, done, *rest):
        file = self._open(handle, "file")
        if not file:
            return self._elsewhere("ReadFile", handle, buffer, size, done, *rest)
        if self._removed(file):
            return self._nothing_moved(done)
        return self.p._read_file(handle, buffer, size, done)

    def _write(self, handle, buffer, size, done, *rest):
        file = self._open(handle, "file")
        if not file:
            return self._elsewhere("WriteFile", handle, buffer, size, done, *rest)
        if self._removed(file):
            return self._nothing_moved(done)
        if not file.volume.writable:
            self._fail(ACCESS_DENIED)
            return self._nothing_moved(done)
        end = file.position + size
        if not file.writable or end > LIMIT:
            raise GuestError(f"refused volume write up to byte {end}")
        if file.position > len(file.data):
            file.data.extend(bytes(file.position - len(file.data)))
        file.data[file.position : end] = self.p.read(buffer, size)
        file.position = end
        if done:
            self.p.put32(done, size)
        return 1

    def _size(self, handle, high, *rest):
        file = self._open(handle, "file")
        if not file:
            return self._elsewhere("GetFileSize", handle, high, *rest)
        if self._removed(file):
            return NO_HANDLE
        return self.p._file_size(handle, high)

    def _seek(self, handle, offset, high, method, *rest):
        file = self._open(handle, "file")
        if not file:
            return self._elsewhere("SetFilePointer", handle, offset, high, method, *rest)
        if self._removed(file):
            return NO_HANDLE
        bits = 64 if high else 32
        distance = offset | (self.p.u32(high) << 32 if high else 0)
        if distance >> (bits - 1):
            distance -= 1 << bits
        position = (0, file.position, len(file.data))[method] + distance
        if not 0 <= position <= LIMIT:  # past the end is allowed, as on CE
            raise GuestError(f"unserved seek to byte {position}")
        file.position = position
        if high:
            self.p.put32(high, 0)
        return position

    def _flush(self, handle, *rest):
        file = self._open(handle, "file")
        if not file:
            return self._elsewhere("FlushFileBuffers", handle, *rest)
        return 0 if self._removed(file) else 1
