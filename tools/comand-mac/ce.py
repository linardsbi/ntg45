"""Read the application region of the European HU45 13/22.00 release in memory."""

import copy
import struct

from disc import Disc, map_file, read_at
from pages import expand
from rom import COMPRESSED, FILE, MODULE, Directory, regions

COMPONENT = "HU45/132200/A172902/2805_001/E311E1_C.HB2"
DATA_COMPONENT = "HU45/113200/A172902/8403_001/E293EX_D.HB2"
# The navigation UI in the data component, in its directory's order.
NAVIGATION_RESOURCES = (
    "NAVI.scrn", "NAV_Symb.symb", "Map_BMP.symb",
    "Language_navi_eu.tbl", "Image_NTG45_navi.iarc", "GMP_BMP.symb",
)  # fmt: skip
APPS = {
    "avunit.exe",
    "carconditioner.exe",
    "hmimanager.exe",
    "telephone.exe",
    "pim.exe",
    "browser.exe",
    "navi_dll.dll",
    "applinelib.dll",
    "graphicslib.dll",
    "hmblib.dll",
    "ccelib.dll",
    "nstandardlib.dll",
    "coredll.dll",
    "fontlib.dll",
    "nsysteminfolib.dll",
    "sqlite3.dll",  # AVUnit's Music Register
    # CarConditioner.exe as a whole process.
    "neventbaselib.dll",
    "nstoragelib.dll",
    "ndevicelib.dll",
    "fontengine.dll",
    "mostmiddlelib.dll",
    "ipi.dll",
    "ipi_avunit.dll",
    "ipi_browser.dll",
    "ipi_carconditioner.dll",
    "ipi_communicator.dll",  # Browser.exe's peer library
    "ipi_dataserver.dll",
    "ipi_diagnosis.dll",
    "ipi_navigation.dll",
    "ipi_pim.dll",
    "ipi_telephone.dll",
    "btmanagerlib.dll",  # Telephone.exe
    "mapmsgmanagerlib.dll",
    "apdmanagerlib.dll",
}
# What Navi.exe links besides, and the MBX driver it opens. Kept out of `APPS` because the
# other programs import MSVCR80 too and have always run with it unlinked.
NAVIGATION = {"navi.exe", "ipi_opening.dll", "msvcr80.dll", "mbx.dll"}
# Subsystem versions of the modules not built for CE 6.0.
VERSIONS = {"msvcr80.dll": (4, 20)}


def check(ok, what):
    if not ok:
        raise ValueError("Not the expected HU45 13/22.00 image: " + what)


def u32(blob, i):
    return struct.unpack_from("<I", blob, i)[0]


def zstr(blob, i, cap):
    head = bytes(blob[i : i + cap])
    j = head.find(b"\0")
    check(j >= 0, "name length")
    return head[:j].decode("ascii")


def manifest(blob, origin=0):
    """(name, offset in `blob`, size) of each entry of the application's resource directory.

    `origin` is where the component begins in `blob`."""
    check(blob[origin : origin + 16] == b"HUBIN_FORMAT_V02", "container")
    first = origin + 0x2FF0
    end = blob.find(b"NBACKUP_FILE_FORMAT_VERSION", first) - 8
    check(end > first and (end - first) % 96 == 0, "resource table")
    for at in range(first, end, 96):
        start, size = struct.unpack_from("<II", blob, at)
        check(start + size <= len(blob) - origin, "resource range")
        yield zstr(blob, at + 8, 72), origin + start, size


def read_iso(iso):
    """The application component as bytes. No disk mounting, vendor loader or extraction."""
    with open(iso, "rb") as file:
        return read_at(file, *Disc.extent(file, COMPONENT))


def load(iso):
    """The `Image` over a read-only mapping of the disc, which its views keep alive."""
    blob, origin = map_file(iso, COMPONENT)
    return Image(blob, iso, origin)


class Region:
    """One CE ROM region. Its modules, or only those in `names`, load as `Module`."""

    def __init__(self, blob, start, names=None):
        toc = Directory(blob, start)
        self.blob = blob
        self.start, self.end = start, start + toc.size
        self.bias = start - toc.base
        self.directory = {}
        for raw, row in toc.entries(MODULE):
            name = raw.decode("ascii").lower()
            if names is None or name in names:
                self.directory[name] = (self.offset(row[5], 88), self.offset(row[6], 24))
        self.modules = {}

    def offset(self, ptr, n):
        at = ptr + self.bias
        check(self.start <= at <= self.end - n, "ROM boundary")
        return at

    def module(self, name):
        name = name.lower()
        if name not in self.modules:
            if name not in self.directory:
                raise ValueError("Outside the menu module set: " + name)
            self.modules[name] = Module(self, name, *self.directory[name])
        return self.modules[name]


class Image(Region):
    """The HU45 application region, its fonts and the modules the emulator uses."""

    def __init__(self, blob, iso=None, origin=0):
        self.iso, self.origin = iso, origin
        self._navigation = {}  # shared with the `navigation()` copies
        for start in regions(blob, origin):
            toc = Directory(blob, start)
            if toc.header[4] == 184 and toc.size == 62021984:
                break
        else:
            check(False, "Windows CE application region missing")
        check(toc.cpu == 0x1A6, "CPU is not SH-4")
        super().__init__(blob, start, APPS)
        self.fonts = {}
        for raw, row in toc.entries(FILE):
            name = raw.decode("ascii")
            if name in ("dc204high-all.ttf", "dc204high-reg.ttf"):
                size, stored, _, ptr = row[3:]
                check(size == stored and size < 8 * 1024**2, "font storage")
                self.fonts[name[:-4]] = toc.take(ptr, size)

    def navigation(self):
        """This image with Navi's modules as well. Modules already loaded are shared."""
        extra = Region(self.blob, self.start, NAVIGATION)
        check(extra.directory.keys() == NAVIGATION, "navigation modules")
        view = copy.copy(self)
        view.directory = {**self.directory, **extra.directory}
        return view

    def navigation_resources(self):
        """Navi's six resources as views of the data component, mapped on first use.

        A1729028403 matches the recorded unit. The later data sets reuse these names but
        assign different meanings to the same menu IDs."""
        if not self._navigation:
            blob, origin = map_file(self.iso, DATA_COMPONENT)
            data = memoryview(blob)[origin:]
            check(len(data) >= 0x2540 and data[:16] == b"HUBIN_FORMAT_V02", "ECE data")
            entries, pos = {}, 0x2540
            for i, name in enumerate(NAVIGATION_RESOURCES):
                at = 0x2300 + 96 * i
                start, size = struct.unpack_from("<II", data, at)
                found = bytes(data[at + 8 : at + 80]).split(b"\0")[0]
                check(found == name.encode(), "navigation directory")
                check(pos <= start < 208 << 20 and 0 < size < 2 << 20, "navigation range")
                check(start + size <= len(data), "truncated navigation resource")
                entries[name], pos = data[start : start + size], start + size
            self._navigation.update(entries)
        return self._navigation


class Module:
    def __init__(self, image, name, pe, obj):
        blob = image.blob
        self.name = name
        self.base = u32(blob, pe + 8)
        self.entry = self.base + u32(blob, pe + 4)
        self.sections = []
        count = struct.unpack_from("<H", blob, pe)[0]
        version = VERSIONS.get(name, (6, 0))
        check(
            0 < count <= 16 and struct.unpack_from("<HH", blob, pe + 12) == version, "CE subsystem"
        )
        check(obj + 24 * count <= image.end, "ROM boundary")
        for i in range(count):
            length, rva, sz, ptr, real, flags = struct.unpack_from("<6I", blob, obj + 24 * i)
            limit = (9 if name == "navi_dll.dll" else 8) * 1024**2
            check(length <= limit and real == self.base + rva, "section definition")
            check(ptr or not sz, "null stored section")
            if not flags & COMPRESSED:
                sz = min(length, sz)  # Other modules can occupy the alignment padding.
            pos = image.offset(ptr, sz)
            if not flags & COMPRESSED and sz == length:
                data = memoryview(blob)[pos : pos + sz]  # stored whole: no copy
            else:
                data = blob[pos : pos + sz]
                if flags & COMPRESSED:
                    data = expand(data, length)
                data = data[:length].ljust(length, b"\0")
            mode = (flags >> 31) | ((flags >> 28) & 2)
            self.sections.append((real, data, mode))
        self.tables(u32(blob, pe + 36), *struct.unpack_from("<II", blob, pe + 44))

    def tables(self, export_dir, imports, size):
        """Read the export and import directories from the loaded sections."""
        self.exports = {}
        self.names = {}
        if export_dir:
            base, n, names, functions, tab, ords = struct.unpack(
                "<6I", self.get(export_dir + 16, 24)
            )
            check(names <= n < 8192, "export count")
            for i in range(n):
                address = self.word(functions + 4 * i)
                if address:
                    self.exports[base + i] = self.base + address
            for i in range(names):
                ordno = base + struct.unpack("<H", self.get(ords + i * 2, 2))[0]
                self.names[self.name_at(self.word(tab + 4 * i))] = ordno
        self.by_ord = {n: s for s, n in self.names.items()}
        self.imports = []
        check(size < 16384, "import count")
        for pos in range(imports, imports + size - 19, 20):
            orig, _, _, lib, iat = struct.unpack("<5I", self.get(pos, 20))
            if not lib:
                break
            dll = self.name_at(lib).lower()
            for j in range(4096):
                sym = self.word((orig or iat) + 4 * j)
                if not sym:
                    break
                name = sym & 65535 if sym >> 31 else self.name_at(sym + 2)
                self.imports.append((self.base + iat + 4 * j, dll, name))

    def get(self, rva, size):
        for start, data, _ in self.sections:
            offset = self.base + rva - start
            if 0 <= offset <= len(data) - size:
                return bytes(data[offset : offset + size])
        raise ValueError(f"{self.name}: invalid directory at {rva:x}")

    def word(self, rva):
        return u32(self.get(rva, 4), 0)

    def name_at(self, rva):
        for addr, data, _ in self.sections:
            start = rva + self.base - addr
            if 0 <= start < len(data):
                return zstr(data, start, 1024)
        raise ValueError(self.name + ": bad symbol name")

    def address(self, name):
        return self.exports[name if isinstance(name, int) else self.names[name]]
