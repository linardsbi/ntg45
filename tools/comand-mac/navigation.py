"""Navi's ECE menu dialogs with a host or simulated position source."""

import re
from struct import pack
from time import monotonic

import navi
from location import Position
from machine import MASK
from menu import APP, CCE, HMB, STD, ok, quiet
from prompts import HMI
from widgets import CORE, DialogVM, Panel, Row

NAVI = "navi_dll.dll"
GUIDE = 0x40B7B6D0
SETTINGS = 0x40BDD0A0
DESTINATION = 0x40BD12B8
POSITION = 0x40BD4C00
COMPASS = 0x40B5A0C8
DEMO = Position(-266410000, 146531000, 900, 550)
PERSONAL_SYMBOLS = 0x413093CC
AVOID_AREA = 0x412FB84C
# Vtables of the child dialogs selected by UI_MenuControlNR204.
ROUTE_OPTIONS, MAP, ORIENTATION, POIS, INFO, COMPASS_ON_MAP, COORDINATES = (
    0x41304C2C,
    0x4130606C,
    0x41308C1C,
    0x41308874,
    0x4130914C,
    0x413085C4,
    0x413021C4,
)
PICKS = {ORIENTATION: 60, POIS: 67, INFO: 58, COMPASS_ON_MAP: 56}


class Navigation(DialogVM):
    def __init__(self, resources, host_location=False, compass_program=None):
        resources.load_navigation()
        super().__init__(resources, "navi", NAVI, STD)
        self.bind_strings("??_L@YAXPAXIHP6AX0@Z1@Z", "_divlu", "strcpy")
        self._list_vt = self.table(
            {
                12: self._cursor,
                13: quiet,
                15: lambda h, *_: int(self._cursor(h) != MASK),
                17: self._select,
                18: quiet,
                20: self._cursor,
            },
            "navigation list",
        )
        self.ignore(CORE, "EnterCriticalSection", "LeaveCriticalSection")
        self.ignore(
            HMB, 1535, 1536, 1537, 1790, 1806, 1876, 1879, 1998, 1999, 2003, 2127, 2614, 2633
        )
        self.ignore(CCE, 255, 257, 258, 3, 4, 15, 21, 45, 53, 75, 154, 197, 227, 244, 262, 298, 299)
        self.ignore(
            APP,
            "?LineReDraw@AppLineInterFaceCls@@QAAHXZ",
            "?LineStsUpdateInfo@AppLineInterFaceCls@@QAAHXZ",
            "?KeyPushInfo@AppLineInterFaceCls@@QAAHXZ",
            "?ActiveStsInfo@AppLineInterFaceCls@@QAAHPAVHMB_DialogNR204@@G@Z",
        )
        self.service(APP, "??0AppLineInterFaceCls@@QAA@XZ", lambda p, *_: p)
        self.ignore(
            APP,
            "?InitializeAppLine@AppLineInterFaceCls@@QAAHPAVHMB_DialogNR204@@HPAVNR204_DialogVList@@11111@Z",
            "?SetAnimVariable@AppLineInterFaceCls@@QAAHHHPAH@Z",
        )
        self.service(HMB, 1318, self._item)
        self.compass_program = compass_program
        self.navi, self.navi_error, self._instant = None, "", None
        self.instrument = bool(compass_program and compass_program.graphical)
        self.dial = None
        self.host_location = host_location
        self.position = None if host_location else DEMO
        self.heading = 0 if host_location else DEMO.heading
        self.direction = "Manual"
        self.dialogs = {}
        self._controller()
        self._main()
        self.stack = []
        self.fullscreen = False
        self.prompts = None

    def close(self):
        if getattr(self, "prompts", None):
            self.prompts.close()
        self._stop_navi()
        self._stop_compass()
        super().close()

    def _stop_navi(self):
        if unit := getattr(self, "navi", None):
            self.navi = None
            try:
                unit.close()
            except RuntimeError as error:
                print(f"Navi: {error}", flush=True)

    def _stop_compass(self):
        if getattr(self, "dial", None):
            dial, self.dial = self.dial, None
            dial.close()

    def _compass_failed(self, error):
        # No fallback: the control stays where it stopped and says why.
        print(f"Compass program: {error}", flush=True)
        if self.dial:
            self.dial.process.close()  # A faulted process cannot service WM_QUIT.
            self.dial = None
        self.instrument = False
        self.direction = "Compass program failed"

    def _on_navi(self, work):
        """Run work of Navi.exe. A failure closes it and says why until the Compass reopens."""
        if not self.navi_error:
            try:
                return work()
            except (RuntimeError, ValueError, OSError) as error:
                print(f"Navi stopped: {error}", flush=True)
                self.navi_error = str(error)
                self._stop_navi()
        return None

    def navi_frame(self, night, now):
        """Navi.exe's own Compass at the current position and course. It boots on first use."""

        def show():
            if not self.navi:
                self.navi = navi.Navi(self.resources, now=now, night=night)
            self.navi.apply_settings(self.resources.language, night)
            if not self.navi.visible:
                self.navi.show()
            self.navi.feed(self.position, heading=self.heading)
            return self.navi.frame

        return self._on_navi(show)

    def advance(self, now):
        """Give the visible Compass its time. True if the window has to be drawn again."""
        if not (self.fullscreen and self.navi and not self.instrument):
            self._instant = None
            return False
        instant = monotonic()
        if self._instant is None:
            self._instant = instant
        elapsed = int(1000 * (instant - self._instant))
        self._instant += elapsed / 1000
        frame = self.navi.frame
        # A slow pass does not need a replay of every missed record.
        self._on_navi(lambda: self.navi.tick(min(elapsed, 500), now))
        return not self.navi or self.navi.frame is not frame

    def instrument_frame(self):
        """Forward a fresh course before the EXE draws. The same guest handles manual keys."""
        if self.instrument and self.dial:
            try:
                self.dial.course(self.heading)
                self.dial.show()
                return self.dial.frame
            except (RuntimeError, ValueError) as error:
                self._compass_failed(error)
        return None

    def _item(self, handle, index, *_):
        # Destination also asks HMB for a temporary item outside the visible list.
        return super()._item(handle, 1023 if index == MASK else index)

    def _attach(self, owner, offset, methods, size=256):
        p = self.alloc(size)
        if methods:
            self.put32(p, self.table(methods, "navigation service"))
        self.put32(owner + offset, p)
        return p

    def _controller(self):
        ctrl = self.menu = self.alloc(0x60000)
        # Keep the original route preferences and orientation accessors. Their
        # settings services retain state in this head unit's virtual memory.
        vt = {
            offset // 4: self.u32(0x4121D514 + offset)
            for offset in (0x9EC, 0x9F4, 0xCE4, 0xD04, 0xEA4, 0xC04, 0xEFC)
        }
        for offset in (
            0x258,
            0x25C,
            0x260,
            0x264,
            0x268,
            0x26C,
            0x770,
            0x918,
            0xA9C,
            0xD44,
            0xD48,
            0xA14,
            0x1318,
            0x8C4,
            0x1048,
        ):
            vt[offset // 4] = quiet
        vt.update({517: quiet, 602: quiet, 744: quiet})
        vt[0x8CC // 4] = 0x40A0F004
        self.put32(ctrl, self.table(vt, "navigation"))
        self.orientation = 0
        self.preferences = None
        self._attach(ctrl, 0xC0, {184: self._gps})
        self._attach(
            ctrl, 0xB0, {249: quiet, 254: lambda *_: self.orientation, 333: self._orientation}
        )
        self._attach(ctrl, 0xB8, {391: self._save_route, 421: self._load_route})
        self._attach(
            ctrl,
            0xAC,
            {
                188: self._request,
                223: quiet,
                464: quiet,
                502: quiet,
                503: quiet,
                504: quiet,
                507: quiet,
                512: ok,
            },
        )
        self._attach(ctrl, 0xC8, {278: quiet, 425: quiet})
        self._attach(ctrl, 0x2290, {}, 0x2000)
        self._attach(ctrl, 0x59128, {})
        self._attach(ctrl, 0x59178, {})
        self.status = self.alloc(1024)
        self.put32(self.status, self.table({65: quiet, 153: quiet, 154: quiet}, "navigation host"))
        # No personal POI database is inserted.
        pois = self._attach(ctrl, 0x27384, {}, 0x800)
        self.put32(ctrl + 0x58A60, pois)
        self.put32(pois + 12, ctrl)
        self.put32(pois + 40, ctrl)
        self.invoke(0x40AEB4FC, self._attach(ctrl, 0x27378, {}, 0x4000))
        self.put32(ctrl + 0x58408, 5)
        for off in (0x587E0, 0x583EC, 0x583F0, 0x583F8, 0x58A64):
            self.put32(ctrl + off, 1)
        # Map, guidance and event interfaces used by the ECE controller.
        sub = self._attach(ctrl, 0x84, {}, 0x1800)
        guidance = self._attach(
            sub, 0xC74, {444: ok, 454: quiet, 457: ok, 464: ok, 467: quiet, 472: quiet}, 0x4100
        )
        self.put32(guidance + 0xE4, ctrl)
        self._attach(sub, 0xC78, {6: ok})
        self._attach(sub, 0xC90, {186: quiet})
        maps = self._attach(sub, 0xCA4, {285: quiet, 432: quiet, 433: quiet}, 0x1000)
        self._attach(maps, 0xA4, {300: quiet, 301: quiet})
        self._attach(maps, 0xE18, {54: quiet})
        self._attach(maps, 0xE20, {68: quiet})
        self._attach(sub, 0xCB0, {}, 0xC000)
        # The guest telop controller maps Navi events to HMI requests before
        # sending them to the display service. No personal POI card is mounted.
        notices = self._attach(ctrl, 0xBC, {})
        self.put32(notices + 8, 1)
        self.telop = self._attach(sub, 0xCC0, {}, 0xE200)
        self.put32(notices + 20, self.telop)
        self.put32(self.telop, 0x41209604)
        self.put32(self.telop + 0xA0, 1)
        self._attach(self.telop, 0xE15C, {})
        self._attach(self.telop, 0x102C, {259: self._display_notice})
        self._attach(sub, 0xCC4, {0: quiet})
        self._attach(sub, 0xD34, {5: quiet, 7: quiet})

    def _gps(self, _, ptr, *args):
        self.put(ptr, pack("<ii", *self._coordinates()))
        return int(self.position is not None)

    def _coordinates(self):
        return self.position[:2] if self.position else (0, 0)

    def _orientation(self, _, index, *args):
        self.orientation = index
        return 0

    def _save_route(self, _, ptr, *args):
        self.preferences = self.read(ptr, 20)
        return 0

    def _load_route(self, _, ptr, *args):
        if self.preferences:
            self.put(ptr, self.preferences)
        return 0

    def _main(self):
        d = self.main = self.alloc(0x4000)
        self.invoke(0x40BADFA8, d, 0)
        self.put32(d + 0x3240, self.status)
        # Attaching the menu controller also constructs Navi settings.
        self.slot(d, 61, self.menu)
        for ctor, offset in ((SETTINGS, 0x3348), (POSITION, 0x3354), (DESTINATION, 0x3358)):
            self.dialogs[ctor] = self.u32(d + offset)
        for i in range(10):
            handle = self._list(d, i)
            self.put32(d + 0x3320 + 4 * i, handle)
            self.put32(handle + 56, 16)
        self.invoke(0x40BB2A08, d)
        self.bar = self.controls[d, 1]
        self.bar.count = len(self.bar.labels)

    def _request(self, _, command, *args):
        self.command = command
        return 0

    @property
    def notice(self):
        return self.prompts.request if self.prompts else None

    def _display_notice(self, _, show, *_args):
        if show:
            if not self.prompts:
                self.prompts = HMI(self.resources)
            self.prompts.show(self.args(5)[4])
        else:
            self.prompts.answer(0)
        return 0

    def footer(self):
        if self.fullscreen:
            return self.rows(self.controls[self.dialogs[COMPASS], 0])
        if self.stack and self.stack[-1] == self.dialogs.get(GUIDE):
            return self.rows(self.controls[self.stack[-1], 0])
        return self.rows(self.bar)

    def dispatch(self, index):
        if self.fullscreen:
            self.body(1)
            return
        if not self.footer()[index].enabled:
            return
        self._select_line(1, index)

    def _select_line(self, line, index):
        # The tab row and command bar share slot 161. Only one has focus.
        for i in range(10):
            self.controls[self.main, i].cursor = MASK
        self.controls[self.main, line].cursor = index
        self.put32(self.main + 0x3280, int(line == 0))
        self.put32(self.main + 0x3284, 0)
        self.command = None
        self.slot(self.main, 161)
        child = self.u32(self.main + 0x3258)
        if self.command == 0x0800000F:
            self._guide()
        elif child:
            self._show(child)

    def _guide(self):
        if GUIDE not in self.dialogs:
            d = self.dialogs[GUIDE] = self.alloc(0x4000)
            route = self.alloc(0x400)
            self.invoke(0x40B78514, route)
            self.invoke(GUIDE, d, route)
            self.invoke(0x40B1A27C, d, self.alloc(0x200))
            self.slot(d, 61, self.menu)
            self.put32(d + 0x33C, self.status)
        self._show(self.dialogs[GUIDE])

    def _show(self, d):
        self.slot(d, 23, 1)
        self.stack.append(d)
        if not self.editing:
            box = self.controls[d, 0]
            if d == self.dialogs.get(POSITION):
                # The compass remains useful even with no map database.
                box.cursor = 5
            box.select(self.panel.rows)

    def _panel(self, d):
        box = self.controls[d, 0]
        table = self.u32(d)
        if d == self.dialogs.get(GUIDE):
            return Panel(
                self.rows(box), box.cursor, self.rows(self.controls[d, 1])[0].label, style="guide"
            )
        if table == COORDINATES:
            fields = tuple(self.controls[d, i] for i in range(2))
            cursor = next(
                4 * i + field.cursor for i, field in enumerate(fields) if field.cursor != MASK
            )
            return Panel(self.rows(fields[0]) + self.rows(fields[1]), cursor, style="coordinates")
        if table == PERSONAL_SYMBOLS:
            row = Row(self.translate(box.labels[0, 1]), True, bool(self.animation.get(27)))
            return Panel((row,), 0, checkboxes=(0,))
        marked = set()
        checks = []
        if table == ROUTE_OPTIONS:
            marked.add(self.animation[59] - 1)
            checks = list(range(4, box.count))
            marked.update(i for i in checks if self.animation.get(539 + i))
        elif table in PICKS:
            marked.add(self.animation[PICKS[table]] - 1)
        rows = []
        for i, row in enumerate(self.rows(box)):
            label = row.label
            if label.startswith("\x1b[sym:"):
                checks.append(i)
                if label.startswith("\x1b[sym:2912"):
                    marked.add(i)
            # Limit requests to the services present in this equipment set.
            enabled = row.enabled
            if d == self.dialogs.get(POSITION):
                enabled &= i in (1, 5)
            elif d == self.dialogs.get(DESTINATION):
                enabled &= i in (4, 9)
            elif table == AVOID_AREA:
                enabled = False
            more = label.startswith("\x1b[hsp:") or (table == POIS and i == 1)
            label = re.sub(r"^\x1b\[[^]]+\]", "", label)
            rows.append(Row(label, enabled, i in marked, more))
        return Panel(tuple(rows), box.cursor, width=399, checkboxes=tuple(checks))

    @property
    def panel(self):
        if self.notice:
            return self.prompts.panel
        return self._panel(self.stack[-1]) if self.stack else None

    @property
    def columns(self):
        if self.notice or self.editing:
            return (self.panel,)
        return tuple(self._panel(d) for d in self.stack)

    @property
    def editing(self):
        return bool(self.stack and self.u32(self.stack[-1]) == COORDINATES and not self.notice)

    def move(self, delta):
        if self.notice:
            return
        d = self.stack[-1]
        if self.editing:
            self.slot(d, 25, 1, 16 if delta < 0 else 17, 0)
        else:
            self.controls[d, 0].select(self.panel.rows, delta)

    def adjust(self, delta):
        if self.stack and self.stack[-1] == self.dialogs.get(GUIDE):
            self.move(delta)
            return True
        if not self.editing:
            return False
        self.slot(self.stack[-1], 25, 1, 18 if delta < 0 else 19, 0)
        return True

    def number(self, digit, save):
        if not self.editing or save:
            return False
        self.slot(self.stack[-1], 25, 9, 64 + digit, 0)
        return True

    def focus(self, index):
        old = self.panel.cursor
        if index // 4 != old // 4:
            self.move(index - old)
        diff = (index % 4) - (old % 4)
        for _ in range(abs(diff)):
            self.adjust(diff)

    def rotate(self, delta):
        d = self.stack[-1]
        axis, field = divmod(self.panel.cursor, 4)
        # Slot 32 takes the absolute dial position in whole degrees, minutes
        # or seconds. The guest retains the fraction and handles hemisphere.
        if field == 3:
            value = delta
        else:
            unit = (3600000, 60000, 1000)[field]
            value = self.u32(d + 0x3298 + axis * 4) // unit + delta
            value = min(max(0, value), (90, 180)[axis] * 3600000 // unit)
        self.slot(d, 32, value)

    def pick(self, index):
        if self.notice:
            self.back()
            return
        d = self.stack[-1]
        if self.editing:
            self.slot(d, 26, 0, 1, 0)
            return
        self.controls[d, 0].cursor = index
        self.command = None
        self.slot(d, 25, 1, 1, 0)
        self.slot(d, 26, 0, 1, 0)
        if self.notice:
            return
        child = self.u32(d + (0x358 if d == self.dialogs.get(DESTINATION) else 0x354))
        if self.command == 0x20000036:
            self.home()
            self._compass()
        elif self.command == 1:
            self.back()
        elif child:
            self._show(child)
        elif self.u32(d) in PICKS:
            self.back()

    def update_position(self, fix, heading, source):
        # A stationary Mac may only supply coordinates. Keep the dial usable
        # until the next measured course or physical heading takes over.
        if heading is None or (source == "Last course" and self.direction == "Manual"):
            heading, source = self.heading, "Manual"
        if not self.dial and source in ("Manual", "Last course"):
            source = "Compass program failed"
        if (self.position, self.heading, self.direction) == (fix, heading, source):
            return False
        self.position, self.heading, self.direction = fix, heading, source
        self._refresh_compass()
        return True

    def _refresh_compass(self):
        self._position()
        self.slot(self.dialogs[COMPASS], 56)

    def _position(self):
        height = self.position.altitude if self.position else None
        # Only the position and direction text are read back: Navi.exe draws the instruments.
        self.put(
            self.menu + 0x586CC,
            pack("<iiHhHhI", *self._coordinates(), self.heading, height or 0, 0xFFFF, 0, 0),
        )

    def _compass(self):
        if COMPASS not in self.dialogs:
            d = self.dialogs[COMPASS] = self.alloc(0x4400)
            self.invoke(COMPASS, d)
            self.put32(d + 0x338, self.menu)
            self.put32(d + 0xF0, self.menu)
            self.put32(d + 0xF4, self.status)
            panel = self._attach(d, 0x13C, {})
            helper = self._attach(panel, 56, {})
            self.put32(helper + 4, self.table({19: quiet}, "compass"))
        if self.host_location:
            self.position = None
            self.direction = "Manual"
        if not self.dial:
            from dial_sample import Compass, CompassProgram, build

            try:
                program = self.compass_program or CompassProgram(build(), 150)
                self.dial = Compass(self.resources.image, program)
            except (RuntimeError, ValueError) as error:
                self._compass_failed(error)
        self.navi_error = ""
        self._position()
        self.slot(self.dialogs[COMPASS], 23, 1)
        self.fullscreen = True

    def body(self, key):
        if self.fullscreen:
            if key in (18, 19) and self.dial and self.direction in ("Manual", "Last course"):
                try:
                    self.heading = self.dial.move(self.heading, -1 if key == 18 else 1)
                    self.direction = "Manual"
                except (RuntimeError, ValueError) as error:
                    self._compass_failed(error)
                self._refresh_compass()
            elif key in (1, 2):
                self.back()
            return True
        if key == 1:
            self._select_line(0, 0)
            return True
        return False

    def back(self):
        if self.notice:
            # Hide the active message, then retire it from the guest queue.
            self.slot(self.telop, 177, 0)
            self.invoke(0x4099A804, self.telop, 0)
            return
        if self.fullscreen:
            self.fullscreen = False
            if self.navi:
                self._on_navi(self.navi.hide)
            d = self.dialogs[COMPASS]
        elif self.stack:
            d = self.stack.pop()
        else:
            return
        self.slot(d, 26, 5, 50, 0)
        self.slot(d, 24)

    def home(self):
        while self.stack or self.notice or self.fullscreen:
            self.back()
