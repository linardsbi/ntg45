"""Small isolated CE application runtime. No file, network, or device services."""

import ctypes as c
import mmap
import struct
from collections import Counter
from pathlib import Path

U = c.c_uint32
P = c.c_void_p
MASK = 0xFFFFFFFF
FILL = c.CFUNCTYPE(U, U, U, P)  # a seeded page's source token, its address and its buffer
RETURN = 0x70000000
HEAP = 0x10000000
HEAP_SIZE = 16 << 20  # AVUnit uses over 9 MB to switch language after visiting all media.
STACK = 0x3E000000
FAILURES = [
    "stop",
    "unsupported instruction",
    "unmapped memory",
    "write to read-only memory",
    "invalid instruction fetch",
    "instruction budget exhausted",
    "invalid mapping",
]

NATIVE = Path(__file__).resolve().parents[2] / "target" / "comand-mac" / "runtime.dylib"


def load_library():
    lib = c.CDLL(str(NATIVE))
    for name, restype, args in [
        ("vm_new", P, []),
        ("vm_free", None, [P]),
        ("vm_map", U, [P, U, U, U, P]),
        ("vm_seed", U, [P, U, U, U, U, U, FILL]),
        ("vm_io", U, [P, U, P, U, U]),
        ("vm_regs", U, [P, P, U]),
        ("vm_run", U, [P, U]),
        ("vm_stop", U, [P, U, U]),
        ("vm_fault", U, [P]),
        ("vm_steps", c.c_uint64, [P]),
        ("vm_trace", U, [P, U]),
        ("vm_native", U, [P, U, U, U]),
        ("vm_error", U, [P]),
        ("vm_set_error", None, [P, U]),
        ("vm_ctype", U, [P, c.c_char_p]),
        ("vm_hits", c.c_uint64, [P, U]),
        ("vm_enter", U, [P, U, U, U, U, U]),
        ("vm_go", U, [P, P, c.c_uint64]),
        ("vm_lock", U, [P, U, U]),
        ("vm_unlock", U, [P, U, U]),
        ("vm_forget_lock", U, [P, U]),
    ]:
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = restype, args
    return lib


class GuestError(RuntimeError):
    pass


class VM:
    heap_size = HEAP_SIZE  # more for a program that reserves it

    def __init__(self, image, names=("applinelib.dll",)):
        self.lib = load_library()
        self.image = image
        # What seeded pages copy from, by the token the VM holds. The callback keeps only
        # this list, so it does not keep the VM alive.
        self._page_sources = sources = [None]

        def supply(token, base, out):
            try:
                start, view = sources[token]
                offset = base - start
                if not 0 <= offset < len(view):
                    return 0
                piece = bytes(view[offset : offset + 4096])
                c.memmove(out, piece, len(piece))
                return 1
            except BaseException:  # noqa: BLE001 - no exception may unwind into the native caller
                return 0

        self._supply_page = FILL(supply)
        self.ptr = self.lib.vm_new()
        if not self.ptr:
            raise MemoryError()
        self.reg = (U * 58)()
        self.callbacks = {}
        self.labels = {}
        self.calls = Counter()
        self.counts = Counter()
        self.top = HEAP
        self.modules = {}
        self.map(HEAP, self.heap_size)
        self.map(STACK, 1024**2)
        self.lib.vm_stop(self.ptr, RETURN, 1)
        for name in names:
            self.map_module(image.module(name))
        self.externs = {}
        services = {
            "memset": self.fill,
            "memcpy": self.copy,
            "memmove": self.copy,
            "memcpy_s": self.copy_s,
            "memmove_s": self.copy_s,
            "_modls": self.modls,
            "_divls": self.divls,
            "_modi64": self.div64,
            "_divi64": self.div64,
            "_modui64": self.div64,
            "_divui64": self.div64,
            "??2@YAPAXI@Z": self.alloc,
            "??3@YAXPAX@Z": lambda *a: 0,
            "malloc": self.alloc,
            "free": lambda *a: 0,
        }
        self.core = image.module("coredll.dll")
        for mod in self.modules.values():
            for addr, lib, name in mod.imports:
                if lib == "coredll.dll" and isinstance(name, int):
                    name = self.core.by_ord.get(name, name)
                if lib in self.modules:
                    dest = self.modules[lib].address(name)
                else:
                    key = lib, name
                    if key not in self.externs:
                        self.externs[key] = self.trap(
                            key, services.get(name) if lib == "coredll.dll" else None
                        )
                    dest = self.externs[key]
                self.put32(addr, dest)

    def bind_core(self, *routines):
        """Link selected self-contained CE functions directly into this process."""
        for section in self.core.sections:
            self._map_section(*section)
        for mod in self.modules.values():
            for ptr, dll, n in mod.imports:
                if dll == self.core.name and self.core.by_ord.get(n, n) in routines:
                    self.put32(ptr, self.core.address(n))

    def map_module(self, mod):
        self.modules[mod.name] = mod
        for section in mod.sections:
            self._map_section(*section)
        for i, pc in mod.exports.items():
            self.labels[pc] = (mod.name, mod.by_ord.get(i, i))

    def close(self):
        if self.ptr:
            self.lib.vm_free(self.ptr)
            self.ptr = None
            self._page_sources.clear()  # only now is no page left that could ask for them
            self._supply_page = None

    def __del__(self):
        if getattr(self, "ptr", None):
            self.close()

    def reserve_heap(self, size):
        """Extend the heap to `size` bytes. A page costs no host memory until it is written."""
        if size > self.heap_size:
            self.map(HEAP + self.heap_size, size - self.heap_size)
            self.heap_size = size

    def map(self, addr, n, flags=1, data=None):
        if data is not None:
            data = bytes(data)  # a view of the disc; the native side takes bytes
        if (data is not None and n != len(data)) or self.lib.vm_map(self.ptr, addr, n, flags, data):
            raise GuestError(f"invalid image map {addr:08x} size {n:x}")

    def seed(self, addr, n, flags, data):
        """Map `n` bytes that begin with `data`, which each page copies at its first use.

        False, with nothing mapped, unless `data` is a large aligned view that cannot change."""
        if not (
            addr & 4095 == 0
            and isinstance(data, memoryview)
            and data.readonly
            and data.c_contiguous
            and data.ndim == 1
            and data.itemsize == 1
            and 65536 <= len(data) <= 64 << 20
            and (
                type(data.obj) is bytes
                or isinstance(data.obj, mmap.mmap)
                and memoryview(data.obj).readonly
            )
        ):
            return False
        self._page_sources.append((addr, data))
        token = len(self._page_sources) - 1
        if self.lib.vm_seed(self.ptr, addr, n, flags, len(data), token, self._supply_page):
            raise GuestError(f"invalid image map {addr:08x} size {n:x}")
        return True

    def _map_section(self, addr, data, flags):
        # Writable sections are copied now, as imports are patched into them at once.
        if flags not in (0, 2) or not self.seed(addr, len(data), flags, data):
            self.map(addr, len(data), flags, data)

    def trap(self, key, callback):
        return self.hook(RETURN + 4 + 4 * len(self.externs), callback, key)

    def hook(self, addr, callback, key=None):
        if self.lib.vm_stop(self.ptr, addr, 1):
            raise GuestError("invalid stop")
        self.callbacks[addr] = callback
        if key is not None:
            self.labels[addr] = key
        return addr

    def read(self, addr, n):
        if not (0 <= addr <= MASK and 0 <= n <= self.heap_size):
            raise GuestError("bad guest read")
        data = c.create_string_buffer(n)
        if self.lib.vm_io(self.ptr, addr, data, n, 0):
            raise GuestError(f"guest read {addr:08x} length {n:x}")
        return data.raw

    def put(self, addr, data):
        if not (0 <= addr <= MASK and len(data) <= self.heap_size) or self.lib.vm_io(
            self.ptr, addr, data, len(data), 1
        ):
            raise GuestError(f"guest write {addr:08x} length {len(data):x}")

    def u32(self, addr):
        return int.from_bytes(self.read(addr, 4), "little")

    def u16(self, addr):
        return int.from_bytes(self.read(addr, 2), "little")

    def put32(self, addr, val):
        self.put(addr, struct.pack("<I", val & MASK))

    def put16(self, addr, val):
        self.put(addr, struct.pack("<H", val & 65535))

    def alloc(self, n, *_):
        addr = self.top
        size = max(16, (n + 15) & ~15)
        if n < 0 or size > HEAP + self.heap_size - addr:
            raise GuestError("guest heap exhausted")
        self.top += size
        return addr

    def fill(self, dst, val, n, *_):
        if n > self.heap_size:
            raise GuestError("oversize fill")
        self.put(dst, bytes((val & 255,)) * n)
        return dst

    def copy(self, dst, src, n, *_):
        self.put(dst, self.read(src, n))
        return dst

    def copy_s(self, dst, cap, src, n):
        if n > cap:
            raise GuestError("copy exceeds destination")
        self.copy(dst, src, n)
        return 0

    @staticmethod
    def modls(a, b, *_):
        return c.c_int32(a).value - VM.divls(a, b) * c.c_int32(b).value

    @staticmethod
    def divls(a, b, *_):
        if not b:
            raise GuestError("division by zero")
        return int(c.c_int32(a).value / c.c_int32(b).value)

    def div64(self, out, left, right, _):
        # CE SH-4 passes these 64-bit CRT arguments and the result by address.
        op = self.labels[self.reg[16]][1]
        a, b = [
            int.from_bytes(self.read(p, 8), "little", signed="u" not in op) for p in (left, right)
        ]
        if not b:
            raise GuestError("division by zero")
        quotient = abs(a) // abs(b) * (-1 if (a < 0) != (b < 0) else 1)
        value = a - quotient * b if op.startswith("_mod") else quotient
        self.put(out, (value & 0xFFFFFFFFFFFFFFFF).to_bytes(8, "little"))
        return out

    @property
    def steps(self):
        return self.lib.vm_steps(self.ptr)

    def trace(self, n=12):
        return " ".join(f"{self.lib.vm_trace(self.ptr, j):08x}" for j in reversed(range(n)))

    def args(self, n=4):
        return list(self.reg[4 : 4 + min(4, n)]) + [
            self.u32(self.reg[15] + i * 4) for i in range(4, n)
        ]

    def nested(self, pc, *args):
        """Call another CE routine inside a service, below the caller's stack frame."""
        caller = self.reg
        self.reg = type(caller)()
        try:
            return self.invoke(pc, *args, stack=caller[15])
        finally:
            self.reg = caller

    def invoke(self, pc, *args, budget=2_000_000, stack=STACK + 1024**2):
        r = self.reg
        for i in range(len(r)):
            r[i] = 0
        sp = stack - 512
        r[15] = sp
        r[16] = pc
        r[17] = RETURN
        for i, x in enumerate(args):
            if i < 4:
                r[i + 4] = x & MASK
            else:
                self.put32(sp + i * 4, x)
        mark = self.steps
        for j in range(20000):
            self.lib.vm_regs(self.ptr, r, 1)
            rem = budget - (self.steps - mark)
            if rem <= 0:
                raise GuestError("instruction budget exhausted")
            status = self.lib.vm_run(self.ptr, rem)
            self.lib.vm_regs(self.ptr, r, 0)
            if status:
                raise GuestError(
                    f"{FAILURES[status]} at {self.lib.vm_fault(self.ptr):08x} pc {r[16]:08x} pr {r[17]:08x} after {self.steps - mark} steps"
                )
            if r[16] == RETURN:
                self.counts[pc] += self.steps - mark
                return r[0]
            key = self.labels.get(r[16], hex(r[16]))
            fn = self.callbacks.get(r[16])
            if not fn:
                raise GuestError(f"unimplemented {key} return {r[17]:08x}")
            self.calls[key] += 1
            r[0] = fn(*self.args()) & MASK
            r[16] = r[17]
        raise GuestError("service budget exhausted")
