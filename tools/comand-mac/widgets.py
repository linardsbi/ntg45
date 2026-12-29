"""CE services consumed by the HU45 dialog programs in the local SH-4 interpreter."""

import re
from dataclasses import dataclass, field
from datetime import datetime
from struct import pack

from machine import MASK, VM, GuestError
from menu import HMB, STD, quiet

CORE = "coredll.dll"
TABLE = re.compile(r"\x1b\[tbl:(\d+)]")


@dataclass(frozen=True)
class Row:
    label: str
    enabled: bool = True
    marked: bool = False
    more: bool = False


@dataclass(frozen=True)
class Panel:
    rows: tuple
    cursor: int
    title: str = ""
    value: str = ""
    style: str = "list"
    width: int = 338
    align_bottom: bool = False
    checkboxes: tuple = ()

    @property
    def first(self):
        return min(max(0, self.cursor - 5), max(0, len(self.rows) - 8))


@dataclass
class Control:
    address: int
    cursor: int = 0
    count: int = 0
    labels: dict = field(default_factory=dict)
    disabled: set = field(default_factory=set)
    fields: dict = field(default_factory=dict)

    def select(self, rows, delta=0):
        usable = [i for i, row in enumerate(rows) if row.enabled and row.label]
        if usable:
            start = usable.index(self.cursor) if self.cursor in usable else 0
            self.cursor = usable[(start + delta) % len(usable)]


class DialogVM(VM):
    """One CE address space. List and row handles are stable across guest callbacks."""

    def __init__(self, resources, kind, *names):
        super().__init__(resources.image, names)
        self.resources = resources
        self.kind = kind
        self.animation = {}
        self.strings = {}
        self._text = {}
        self.controls = {}
        self._handles = {}
        self._items = {}
        self._trap = 0x72000000
        self._list_vt = self.table(
            {
                4: quiet,
                12: self._cursor,
                13: quiet,
                15: lambda h, *_: int(self._cursor(h) != MASK),
                17: self._select,
                18: quiet,
                20: self._first,
                22: self._row,
            },
            "list",
        )
        self._item_vt = self.table({3: self._field}, "item")
        self._display()
        self._imports()

    def table(self, methods, name):
        table = self.alloc(4 * (max(methods) + 1))
        for index, method in methods.items():
            if callable(method):
                self._trap += 4
                method = self.hook(self._trap, method, (name, index))
            self.put32(table + 4 * index, method)
        return table

    def slot(self, obj, index, *args):
        return self.invoke(self.u32(self.u32(obj) + 4 * index), obj, *args)

    def service(self, lib, number, method):
        key = lib, number
        if lib in self.modules:
            addr = self.modules[lib].address(number)
        else:
            addr = self.externs.get(key)
        if addr:
            self.hook(addr, method, key)

    def ignore(self, lib, *numbers):
        for number in numbers:
            self.service(lib, number, quiet)

    def _display(self):
        # The HMB singleton is an imported pointer, not a call gate. Supply the
        # display and its resource manager to each executable that imports it.
        self.display = self.alloc(512)
        renderer, lookup = self.alloc(512), self.alloc(512)
        slot = self.alloc(4)
        self.put32(slot, self.display)
        for mod in self.modules.values():
            for ptr, dll, n in mod.imports:
                if dll == HMB and n == 2776:
                    self.put32(ptr, slot)
        for offset in range(0, 44, 4):
            self.put32(self.display + offset, renderer if offset == 12 else lookup)
        self.put32(self.display + 188, lookup)
        self.put32(renderer + 4, lookup)

    def _imports(self):
        for n, fn in {
            980: self._animation,
            981: self._animation,
            1010: self._string,
            1294: lambda _, slot, *_args: self.animation.get(slot, 0),
            1322: self._first,
            1405: self._list,
            1416: self._list,
            1463: self._cursor,
            1550: self._item,
            1653: self._translation,
            1990: self._select,
            2527: self._size,
            2537: self._dim,
            2582: self._label,
        }.items():
            self.service(HMB, n, fn)
        # Dialog lifecycle, repaint and focus notifications. AppKit repaints
        # once, after all commands for a single user action have returned.
        self.ignore(HMB, 65, 528, 1148, 1785, 1815, 2000, 2002, 2117, 2288, 2609, 2730)
        self.service(CORE, "swprintf_s", self._format)
        self.service(CORE, "swprintf", self._swprintf)
        # CE strings, sorts and list rebuilds reuse buffers between callbacks.
        self._working = {}
        self._released = {}
        for symbol in ("malloc", "??2@YAPAXI@Z", "??_U@YAPAXI@Z"):
            self.service(CORE, symbol, self._temporary)
        for symbol in ("free", "??3@YAXPAX@Z"):
            self.service(CORE, symbol, self._release)
        self.service(CORE, "GetLocalTime", self._time)
        self.service(CORE, "InterlockedExchange", self._exchange)
        self.ignore(CORE, "OutputDebugStringW", "GetTickCount", "_snwprintf_s")

    def _temporary(self, size, *_):
        pool = self._released.setdefault(size, [])
        ptr = pool.pop() if pool else self.alloc(size)
        self._working[ptr] = size
        return ptr

    def _release(self, ptr, *_):
        if ptr:
            self._released[self._working.pop(ptr)].append(ptr)
        return 0

    def _exchange(self, ptr, value, *_):
        old = self.u32(ptr)
        self.put32(ptr, value)
        return old

    def bind_strings(self, *additional):
        # Run the guest NString constructors, formatter and destructor. Only
        # the small, self-contained CE string and sorting routines are linked.
        if STD not in self.modules:
            raise GuestError("NString requires nstandardlib")
        self.bind_core(
            "qsort",
            "wcslen",
            "wcscmp",
            "wcsncmp",
            "wcscpy",
            "wcsncpy",
            "strncpy_s",
            "strlen",
            *additional,
        )
        self.service(CORE, "MultiByteToWideChar", self._widen)
        self.service(CORE, "_wtol", self._number)
        self.service(CORE, "_vsnwprintf", self._vformat)
        self.service(CORE, "InterlockedDecrement", lambda p, *_: self._add_ref(p, -1))
        self.service(CORE, "InterlockedIncrement", lambda p, *_: self._add_ref(p, 1))
        self.service(HMB, 2580, self._nlabel)
        self.service(HMB, 2581, lambda row, _, value, *_args: self._nlabel(row, value))

    def _ascii(self, ptr, size):
        return self.read(ptr, size).split(b"\0", 1)[0]

    def _widen(self, cp, flags, src, count):
        dst, cap = self.args(6)[4:]
        data = self.read(src, count) if count != MASK else self._ascii(src, 64) + b"\0"
        if cap:
            if len(data) > cap:
                return 0
            self.put(dst, data.decode("ascii").encode("utf-16le"))
        return len(data)

    def _number(self, ptr, *_):
        digits = re.match(r"\s*([+-]?\d+)", self.text(ptr, 16))
        return int(digits[1]) if digits else 0

    def _add_ref(self, ptr, delta):
        count = self.u32(ptr) + delta
        self.put32(ptr, count)
        return count

    def _nlabel(self, row, value, *_):
        # NString holds a pointer to a reference count, capacity, length and
        # then the UTF-16 characters. Read them before the temporary is freed.
        buf = self.u32(value + 4)
        return self._label(row, buf + 12)

    def now(self):
        return datetime.now()

    def _time(self, out, *_):
        t = self.now()
        self.put(
            out,
            pack(
                "<8H",
                t.year,
                t.month,
                (t.weekday() + 1) % 7,
                t.day,
                t.hour,
                t.minute,
                t.second,
                t.microsecond // 1000,
            ),
        )
        return 0

    def text(self, ptr, size=80):
        return self.read(ptr, 2 * size).decode("utf-16le", errors="ignore").split("\0")[0]

    def _swprintf(self, dest, fmt, *_):
        # The unbounded form passes the first two substitutions in r6 and r7.
        return self._write_format(
            dest, 128, fmt, iter(self.args(2 + self.text(fmt, 48).count("%"))[2:])
        )

    def _format(self, dest, cap, fmt, arg):
        return self._write_format(
            dest, cap, fmt, iter([arg] + self.args(4 + self.text(fmt, 48).count("%"))[4:])
        )

    def _vformat(self, dest, cap, fmt, args):
        return self._write_format(dest, cap, fmt, (self.u32(args + i * 4) for i in range(48)))

    def _write_format(self, dest, cap, fmt, args):
        if not 0 < cap <= 1024:
            raise GuestError("invalid format buffer")
        pattern = self.text(fmt, 48)

        def substitute(match):
            value = next(args)
            code = match[1]
            if code == "s":
                return self.text(value)
            if code == "c":
                return chr(value & 0xFFFF)
            if code != "u" and value >= 1 << 31:
                value -= 1 << 32
            return str(value).zfill(int(code[:-1] or "0"))

        out = re.sub(r"%(0?[1-9]?[du]|[sc])", substitute, pattern)
        data = (out + "\0").encode("utf-16le")
        if len(data) > cap * 2:
            raise GuestError("label too long")
        self.put(dest, data)
        return len(data) // 2 - 1

    def translate(self, raw):
        return TABLE.sub(lambda m: self.resources.text(self.kind, int(m[1])), raw)

    def _translation(self, _, number, *_args):
        key = self.resources.language, number
        if key not in self._text:
            raw = (self.resources.text(self.kind, number) + "\0").encode("utf-16le")
            ptr = self.alloc(len(raw))
            self.put(ptr, raw)
            self._text[key] = ptr
        return self._text[key]

    def _animation(self, _, slot, value, _flags):
        self.animation[slot] = value
        return 0

    def _string(self, _, slot, ptr, _flags):
        self.strings[slot] = self.text(ptr)
        return 0

    def _list(self, owner, index, *_):
        key = owner, index
        if key not in self.controls:
            handle = self.alloc(256)
            self.put32(handle, self._list_vt)
            self._handles[handle] = self.controls[key] = Control(handle)
            # CCE also accesses the eight visible slots through a 24-byte record array.
            data = self.alloc(24 * 9)
            self.put32(handle + 24, data)
            self.put32(handle + 108, self.alloc(64))
            self._handles[data] = self._handles[handle]
            self.put32(data + 12, 8)
            self.put32(data + 16, data + 24)
            for i in range(8):
                self.put32(data + 32 + i * 24, self._item(handle, i))
        return self.controls[key].address

    def _cursor(self, handle, *_):
        return self._handles[handle].cursor

    @staticmethod
    def _row(_, index, *_args):
        return index

    def _first(self, handle, *_):
        box = self._handles[handle]
        return min(max(0, box.cursor - 5), max(0, box.count - 8))

    def _select(self, handle, index, *_):
        self._handles[handle].cursor = index
        return 0

    def _size(self, handle, n, *_):
        if n > 1024:
            raise GuestError("invalid dialog list length")
        box = self._handles[handle]
        box.count = n
        box.labels.clear()
        box.disabled.clear()
        return 0

    def _item(self, handle, index, *_):
        if index >= 1024:
            raise GuestError("invalid row index")
        box = self._handles[handle]
        if index not in box.fields:
            ptr = self.alloc(64)
            self.put32(ptr, self._item_vt)
            box.fields[index] = ptr
            self._items[ptr] = box, index
        return box.fields[index]

    def _field(self, ptr, column, value, _):
        box, i = self._items[ptr]
        box.labels[i, column] = self.text(value)
        return 0

    def _dim(self, ptr, flag, *_):
        box, i = self._items[ptr]
        if flag:
            box.disabled.add(i)
        else:
            box.disabled.discard(i)
        return 0

    def _label(self, ptr, value, *_):
        box, i = self._items[ptr]
        box.labels[i] = self.text(value)
        return 0

    def rows(self, control, marked=(), more=()):
        result = []
        for i in range(control.count):
            label = self.translate(control.labels.get(i, ""))
            result.append(
                Row(label, bool(label) and i not in control.disabled, i in marked, i in more)
            )
        return tuple(result)
