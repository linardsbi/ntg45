"""Run the HU45 AVUnit application line with a local controller and display list."""

import struct
from dataclasses import dataclass, field

from machine import MASK, VM, GuestError

APP = "applinelib.dll"
AV = "avunit.exe"
HMB = "hmblib.dll"
CCE = "ccelib.dll"
STD = "nstandardlib.dll"
GFX = "graphicslib.dll"
MAIN = (1000, 2000, 3000, 4000, 5000, 6000)
# HMB animation variables emitted by the three AppLine position routines.
MARKER = {2000: 134, 3000: 111, 4000: 650}
# Simulated equipment. The order here is also the status-table order used by the head unit.
SOURCES = (2001, 2012, 2013, 2009, 2014, 2010)
ALL_SOURCES = (2001, 2004, 2012, 2013, 2009, 2016, 2014, 2015, 2008, 2010)
OTHER = (3001, 3002, 4001, 4002, 4003)
AV_INITIALIZE = 0x1DC750
AV_KEY = 0x1DB8D0


def line_status(sources=SOURCES, selected=None):
    """The equipment and current selections advertised on the application line."""
    if sources not in (SOURCES, ALL_SOURCES):
        raise ValueError("unsupported equipment fixture")
    flags = {100: 0, 900: 0}
    flags.update(dict.fromkeys((*MAIN, *sources, *OTHER), 1))
    if 2004 in sources:  # HMI Manager keeps digital radio off the Audio list; Band has it
        flags[2004] = 0
    flags.update(dict.fromkeys((sources[0], 3001, 4002) if selected is None else selected, 3))
    return flags


def quiet(*_):
    return 0


def ok(*_):
    return 1


@dataclass
class ListBox:
    """Host counterpart to the HMB controller. All indices include spacer rows."""

    cursor: int = 0
    count: int = 0
    labels: dict = field(default_factory=dict)

    @property
    def first(self):
        return min(max(0, self.cursor - 5), max(0, len(self.labels) - 8))

    def advance(self, delta):
        if self.labels:
            sequence = sorted(self.labels)
            self.cursor = sequence[(sequence.index(self.cursor) + delta) % len(sequence)]


class Menu(VM):
    """Simulated CE services and window objects. The guest owns the menu state."""

    def __init__(self, image, sources=SOURCES):
        super().__init__(image, (APP, AV, HMB, CCE))
        self.frames = 0
        self.drawing = False
        self.requests = 0
        self.last_request = None
        self._trap = 0x72000000
        self._controls = {}
        self._rows = {}
        self._lists = {}
        self.animation = {}
        self.sources = sources
        self._equipment(sources)
        self._services()
        self._dialog()
        self._activate(2000)

    def _activate(self, base):
        # Acknowledge the unit change as the offline HMI. AVUnit reuses its
        # application-line object and sets the active function and cursor.
        self.put16(self.dialog + 0xF0, base)
        self.invoke(AV_INITIALIZE, self.dialog)
        self.obj = self.u32(self.dialog + 0xE8)
        if not self.obj or self.app(11, self.dialog, 1) != 1 or self.active != base:
            raise GuestError("AVUnit did not activate its application line")
        self.repaint()

    def _service(self, dll, n, fn):
        key = dll, n
        where = self.modules[dll].address(n) if dll in self.modules else self.externs[key]
        self.hook(where, fn, key)

    def _method(self, fn):
        self._trap += 4
        return self.hook(self._trap, fn, fn.__name__)

    def _object(self, methods, size=2048, prefix=0):
        obj = self.alloc(size + prefix) + prefix
        table = self.alloc(256)
        self.put32(obj, table)
        for offset, fn in methods.items():
            self.put32(table + offset, self._method(fn))
        return obj

    def _equipment(self, sources):
        flags = line_status(sources)
        self.shared = self.alloc(2048)
        self.selected = {key // 1000 * 1000: key for key, value in flags.items() if value == 3}
        self.status = {key: self.shared + 6 + 4 * j for j, key in enumerate(flags)}
        self.put(self.shared + 4, b"".join(struct.pack("<HH", k, v) for k, v in flags.items()))

    def _open(self, ptr, *_):
        self.put32(ptr + 8, self.shared)
        return 1

    def _format(self, out, capacity, fmt, value):
        pattern = self.read(fmt, 20).decode("utf-16le").split("\0")[0]
        if pattern != "\x1b[tbl:%d]" or capacity != 64:
            raise GuestError("unexpected label format")
        text = pattern.replace("%d", str(value))
        self.put(out, (text + "\0").encode("utf-16le"))
        return len(text)

    def _name(self, out, fmt, value, _):
        pattern = self.read(fmt, 16).decode("utf-16le").split("\0")[0]
        name = self.read(value, 70).decode("utf-16le", errors="ignore").split("\0")[0]
        key = pattern.replace("%s", name)[:63]
        self.put(out, (key + "\0").encode("utf-16le"))
        return len(key)

    def _services(self):
        for n in (1062, 1064, 515):
            self._service(STD, n, ok)
        for n in (85, 543, 208, 207):
            if (STD, n) in self.externs:
                self._service(STD, n, quiet)
        self._service("coredll.dll", "wsprintfW", self._name)
        self._service("coredll.dll", "swprintf_s", self._format)
        memory = self._object({16: self._open, 12: quiet}, 64)
        slot = next(addr for addr, dll, n in self.modules[APP].imports if dll == STD and n == 406)
        self.put32(slot, self.u32(memory))
        # Display and animation system. No device or platform handles are forwarded.
        service = self.alloc(2048)
        render = self.alloc(2048)
        self.put32(self.modules[HMB].address(2776), service)
        self.put32(service + 12, render)
        self.put32(render + 4, self.alloc(2048))
        for n in (1011, 2000, 2002, 1001, 2730, 2537):
            self._service(HMB, n, quiet)
        self._service(HMB, 981, self._animation)
        self._service(HMB, 1322, lambda addr, *_: self._controls[addr].first)
        self._service(HMB, 1463, self._cursor)
        self._service(HMB, 1416, self._control)
        self._service(HMB, 2527, self._size)
        self._service(HMB, 1550, self._row)
        self._service(HMB, 2582, self._label)

    def _dialog(self):
        self.tab = ListBox(count=6)
        widget = self._object(
            {
                20: self._paint,
                28: quiet,
                48: quiet,
                52: quiet,
                56: lambda *_: 2,
                68: self._set_cursor,
            }
        )
        self._controls[widget] = self.tab
        control = self._object({48: self._cursor})
        self._controls[control] = self.tab
        self.put32(widget + 108, control)
        self.put32(control + 20, self.alloc(2048))
        table = self.alloc(256)
        self.put32(table, widget)
        self.dialog = self._object({164: self._present}, 4096)
        self.put32(self.dialog + 0xEC, self.dialog)
        self.put32(self.dialog + 184, 5)
        self.put(self.dialog + 0xE5, b"\x01")  # European AV menu
        for i in range(1, 4):
            addr = self._object(
                {
                    4: quiet,
                    16: quiet,
                    20: quiet,
                    48: quiet,
                    52: quiet,
                    56: lambda *_: 2,
                    68: self._set_cursor,
                    100: quiet,
                    128: quiet,
                    164: self._present,
                    224: quiet,
                    232: quiet,
                },
                prefix=12,
            )
            self._controls[addr] = self._lists[i] = ListBox()
            self.put32(self.dialog + 0xD4 + 4 * i, addr - 12)
            self.put32(addr + 108, control)
            for row in range(16):
                self._rows[addr + 512 + 4 * row] = self._lists[i], row
        for addr in [
            self.dialog,
            *(addr for addr in self._controls if addr not in (control, widget)),
        ]:
            self.put32(addr + 136, 1)
            self.put32(addr + 140, table)
            self.put32(addr + 156, 1)

    def _control(self, addr, *_):
        if addr not in self._controls:
            raise GuestError(f"unexpected list {addr:08x}")
        return addr

    def _cursor(self, addr, *_):
        return self._controls[addr].cursor

    def _animation(self, _render, slot, value, _):
        self.animation[slot] = value
        return 0

    @property
    def marker(self):
        # A value of zero hides the marker. Other values are one-based screen rows.
        return self.animation[MARKER[self.active]] - 1

    def _set_cursor(self, addr, value, *_):
        self._controls[addr].cursor = value
        return 0

    def _size(self, addr, size, *_):
        if size > 16:
            raise GuestError(f"oversize menu {size}")
        box = self._controls[addr]
        box.count = size
        box.labels.clear()
        return 0

    def _row(self, addr, row, *_):
        if row >= 16:
            raise GuestError("invalid label row")
        return addr + 512 + row * 4

    def _label(self, addr, text, *_):
        box, index = self._rows[addr]
        content = self.read(text, 64).decode("utf-16le", errors="ignore").split("\0")[0]
        if not content.startswith("\x1b[tbl:") or not content.endswith("]"):
            raise GuestError("unknown HMB row type")
        box.labels[index] = int(content[6:-1])
        return 0

    def _paint(self, *_):
        self.drawing = True
        return 0

    def _present(self, *_):
        if self.drawing:
            self.frames += 1
            self.drawing = False
        return 0

    def app(self, ordinal, *args):
        return self.invoke(self.modules[APP].address(ordinal), self.obj, *args)

    @property
    def focus(self):
        return self.u16(self.obj + 0xBC0)

    @property
    def active(self):
        return self.u16(self.obj + 0xBCE)

    @property
    def submenu(self):
        return self._lists.get(self.u32(self.obj + 0xB94))

    def repaint(self):
        before = self.frames
        self.app(33)
        if before == self.frames:
            self.invoke(self.modules[HMB].address(2288), self.dialog)
        if before == self.frames:
            raise GuestError("missing HMB presentation")

    def _key(self, key):
        self.put32(self.obj + 0xBD0, key)
        self.put32(self.obj + 0xBD8, -1)
        result = self.invoke(AV_KEY, self.dialog)
        self.repaint()
        return result

    def move(self, delta):
        if self.submenu:
            self.submenu.advance(delta)
            self._key(16 if delta < 0 else 17)
        else:
            self.tab.cursor = (self.tab.cursor + delta) % self.tab.count
            self._key(18 if delta < 0 else 19)

    def back(self):
        if self.submenu:
            self._key(19)

    def select(self, source):
        """Mark a selection made in another program on the application line."""
        base = source // 1000 * 1000
        self.put16(self.status[self.selected[base]], 1)
        self.put16(self.status[source], 3)
        self.selected[base] = source

    def show_tab(self, base):
        """Put another program's tab in front of the line."""
        if self.active == base:
            return
        self.back()
        index = MAIN.index(base)
        while self.tab.cursor != index:
            self.move(1 if index > self.tab.cursor else -1)
        self.enter()

    def enter(self):
        if self._key(1) != 2:
            return
        choice = self.focus
        target = self.u32(self.obj + 0xBDC)
        if target == MASK or target != self.app(22, choice):
            raise GuestError(f"unknown AVUnit route {choice} to {target:08x}")
        self.last_request = choice, target
        self.requests += 1
        self.back()
        if choice in MAIN:
            self._activate(choice)
        else:
            # Feed the selected source back through the emulated HMI status table.
            self.put16(self.status[self.selected[self.active]], 1)
            self.put16(self.status[choice], 3)
            self.selected[self.active] = choice
            self.repaint()
