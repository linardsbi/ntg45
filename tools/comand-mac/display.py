"""Mac window: the original programs' frames, and drawing for the adapters. ROM fonts."""

import ctypes as c
import json
import os

from av_menu import AV_TABS, AVMenu, strip_free
from dialogs import Dialogs
from graphics import Graphics, Layout, placements, rectangles
from hmi_menu import HMI_TABS, NAMES, program_for
from machine import NATIVE
from menu import MAIN
from resources import Resources
from system_menu import SystemMenu

BLACK, WHITE, CREAM = 0xFF100F0A, 0xFFFCFBF2, 0xFFF7F7B7
TOP = (0, 120, 286, 372, 532, 704, 800)


class Display:
    def __init__(self, menu, language="en"):
        self.menu = menu
        self.resources = Resources(menu.image, language)
        self.gfx = Graphics(menu.image, self.resources)
        self.layout = Layout(self.gfx)
        self.drawn = {}
        self.night = False
        self.colors = self.gfx.palette
        mac = c.CDLL(str(NATIVE))
        mac.mac_font.argtypes = [c.c_char_p, c.c_void_p, c.c_uint]
        mac.mac_texture.argtypes = [c.c_int, c.c_void_p, c.c_uint, c.c_int, c.c_int]
        mac.mac_paint.argtypes = [c.c_char_p]
        mac.mac_png.argtypes = [c.c_char_p]
        mac.mac_status.argtypes = [c.c_char_p]
        mac.mac_status.restype = None
        mac.mac_text_entry.argtypes = [c.c_int]
        mac.mac_text_entry.restype = None
        mac.mac_input.argtypes = [c.c_int, c.c_char_p, c.c_int, c.c_int, c.c_int]
        mac.mac_poll.argtypes = [c.c_int, c.POINTER(c.c_int), c.POINTER(c.c_int)]
        mac.mac_close.restype = None
        if not mac.mac_start():
            raise RuntimeError("AppKit could not initialize")
        for family, data in menu.image.fonts.items():
            if not mac.mac_font(family.encode(), bytes(data), len(data)):
                raise RuntimeError(f"CoreText could not load {family}")
        self.mac = mac
        self.dialogs = Dialogs(menu, self.resources)
        self.textures = {}
        self.commands = []
        self.showing = False
        self.top_focus = False
        self.footer_focus = False
        self.footer_cursor = 0
        self._footer_rows = []
        self._footer_stops = []
        self.panel_targets = []
        self.time = ""

    def art(self, family, i, x=0, y=0, opacity=1, crop=None):
        key = family, i
        if key not in self.textures:
            data, w, h = self.resources.art(family, i)
            token = len(self.textures) + 1
            if not self.mac.mac_texture(token, data, len(data), 0, 0):
                raise ValueError(f"AppKit could not draw {key}")
            self.textures[key] = token, w, h
        token, w, h = self.textures[key]
        if crop:
            sx, sy, width, height = crop
            if not (0 <= sx < sx + width <= w and 0 <= sy < sy + height <= h):
                raise ValueError(f"invalid source rectangle for {key}")
            self.commands.append(["texture", x, y, width, height, token, opacity, sx, sy])
        else:
            self.commands.append(["texture", x, y, w, h, token, opacity])

    def symbol(self, slot, x, y, ink=0, width=None, group="av"):
        ink = self._ink(ink)
        key = group, slot, ink, self.night
        if key not in self.textures:
            data, w, h = self.gfx.bitmap(slot, ink, group, self.night)
            token = len(self.textures) + 1
            if not self.mac.mac_texture(token, data, len(data), w, h):
                raise ValueError(f"AppKit could not draw symbol {slot}")
            self.textures[key] = (token, w, h)
        token, w, h = self.textures[key]
        self.commands.append(["texture", x, y, width or w, h, token, 1])

    def rect(self, x, y, w, h, ink):
        self.commands.append(["rect", x, y, w, h, ink])

    def ramp(self, x, y, w, h, top, bottom, angle=-90):
        self.commands.append(["ramp", x, y, w, h, top, bottom, angle])

    def _ink(self, color):
        if self.night:
            if color == BLACK:
                return self.colors[49]
            if color == self.colors[35]:
                return self.colors[55]
        return color

    def text(self, s, x, y, w, h, ink=WHITE, style=14, align=1):
        size, font, italic = self.layout.styles[style]
        self.commands.append(["text", x, y, w, h, self._ink(ink), size, s, align, font, italic])

    def av(self, i):
        return self.resources.text("av", i)

    def clock(self):
        """The monitor's clock, in the strip the programs leave at the top."""
        tx = 24
        time, period = self.dialogs.format_time(self.time)
        for char in time:
            self.symbol(330 if char == ":" else 320 + int(char), tx, 19, CREAM)
            tx += 8 if char == ":" else 24
        if period:
            self.text(period, tx + 4, 5, 48, 52, CREAM, 7)

    def head(self, status_only=False):
        menu = self.menu
        y = self.layout.bar_y
        self.rect(0, 0, 800, y, self.colors[38])
        self.clock()
        if status_only:
            return
        if self.dialogs.fullscreen:
            ui = self.dialogs.compass
            if ui:
                place = "" if ui.host_location else "Simulated  ·  "
                label = f"{place}{ui.direction}  ·  {ui.heading / 10:05.1f}°"
                self.text(label, 247, 5, 526, 52, CREAM, 7, 2)
            return
        self.symbol(53, 0, y, width=800)
        for i, base in enumerate(MAIN):
            a, b = TOP[i : i + 2]
            selected = menu.active == base
            ink = CREAM if selected else BLACK
            if self.top_focus and menu.focus == base:
                self.symbol(86, a, y, width=b - a)
                ink = BLACK
            if i == 5:
                self.symbol(315, (a + b) // 2 - 20, y + 12, ink)
            else:
                self.text(self.av(1390 + i), a + 5, y, b - a - 10, 59, ink)
                if selected and base in (*AV_TABS, 3000):
                    self.symbol(239, b - 31, y + 14, ink)

    def foot(self, stops=None):
        rows = self.dialogs.foreground.footer()
        if not rows:
            return
        n = len(rows)
        if stops is None or len(stops) != n + 1:
            stops = [round(800 * i / n) for i in range(n + 1)]
        self._footer_rows = rows
        self._footer_stops = stops
        y = self.layout.bands[-1]
        self.rect(0, y, 800, 480 - y, self.colors[40])
        self.symbol(50, 0, y, width=800)
        for ix, row in enumerate(rows):
            if not row.label:
                continue
            a, b = stops[ix], stops[ix + 1]
            if self.footer_focus and ix == self.footer_cursor:
                self.symbol(86, a, y, width=b - a)
            nav_back = self.menu.active == 1000 and self.dialogs.fullscreen
            self.text(
                row.label,
                a + (24 if nav_back else 8),
                y + 1,
                b - a - 16,
                62,
                self.colors[35] if not row.enabled else BLACK,
                align=0 if nav_back else 1,
            )
            if row.more:
                self.symbol(239, b - 31, y + 14, BLACK)

    def _screen_texture(self, key, frame):
        """One texture for all frames of this program; upload only on a new submission."""
        token, _, _ = self.textures.get(key, (len(self.textures) + 1, 800, 480))
        if self.drawn.get(key) is not frame:
            if not self.mac.mac_texture(token, frame, len(frame), 800, 480):
                raise ValueError(f"AppKit could not draw {key}")
            self.textures[key] = token, 800, 480
            self.drawn[key] = frame
        self.commands.append(["texture", 0, 0, 800, 480, token, 1])

    def _guest(self, cls, unit):
        """The program's own pixels, or why there are none."""
        if unit:
            self._screen_texture(unit.EXE, unit.shown)
            return
        self.rect(0, 0, 800, 480, 0xFF000000)
        name = "AVUnit" if cls is AVMenu else "System"
        self._stopped(name, self.dialogs.failed.get(cls, ""))

    def _stopped(self, name, reason):
        self.text(f"{name} stopped", 20, 178, 760, 59, WHITE, 9)
        self.text(reason, 20, 237, 760, 59, WHITE, 5)

    def _program(self):
        """The program's own pixels, with the keyboard over them."""
        app = program_for(self.menu, self.menu.active)
        if app in self.dialogs.hmi.failed:
            self.rect(0, 0, 800, 480, 0xFF000000)
            self._stopped(NAMES[app], self.dialogs.hmi.failed[app])
        for key, frame in self.dialogs.hmi.frames:
            self._screen_texture(key, frame)

    def body(self):
        m = self.menu
        if m.active in AV_TABS:
            self._guest(AVMenu, self.dialogs.av)
        elif m.active in HMI_TABS:
            self._program()
        elif m.active == 5000:
            self._guest(SystemMenu, self.dialogs.system)
        elif m.active == 1000:
            self.gfx.load_navigation()
            if self.dialogs.fullscreen:
                self._compass()
                return
            self.art("navi", 0, *self.gfx.compass_backdrop)
            # The disc supplies navigation UI resources, with no route database attached.
            lines = self.resources.text("hmi", 141).splitlines()
            for i, line in enumerate(lines):
                self.text(line, 18, 268 - 29 * len(lines) + 58 * i, 764, 58, WHITE, 5)
            self.foot([0, 153, 324, 565, 800])

    def _nav_icon(self, record, slot, ink, offset=0, index=0):
        points = tuple(placements(record, 0x16, slot))
        x, y = points[index]
        _, w, h = self.gfx.bitmap(slot, self._ink(ink), "navi", self.night)
        self.symbol(slot, offset + x - w // 2, y - h // 2, ink, group="navi")

    def _coordinates(self, panel):
        data = self.gfx.screen(76, "NAVI")
        left = 103
        self.rect(0, 0, 800, 480, 0x50000000)
        for x, y, w, h, ink in rectangles(data):
            if ink:
                self.rect(left + x, y, w, h, self.colors[ink])
        self.art("navi", 10 + self.night, left + 43, 11)
        self.text(self.resources.text("navi", 205), left + 19, 61, 534, 58, BLACK, 14, 0)
        axis, field = divmod(panel.cursor, 4)
        for j, y in enumerate((209, 327)):
            self._nav_icon(data, 2748 + j, BLACK, left)
            self.text(
                self.resources.text("navi", 206 + j), left + 64, y - 28, 201, 58, BLACK, 14, 0
            )
            centres = (326 if j else 337, 408, 474, 533)
            for i, cx in enumerate(centres):
                k = 4 * j + i
                x = left + cx
                w = 84 if i == 0 and j else 68 if i < 3 else 44
                if k == panel.cursor:
                    self.rect(x - w // 2 - 2, y - 31, w + 4, 62, self.colors[43])
                    self.rect(x - w // 2, y - 29, w, 58, self.colors[39])
                self.text(panel.rows[k].label, x - w // 2, y - 29, w, 58, BLACK, 5)
                self.panel_targets.append((x - w // 2, y - 29, w, 58, 0, "field", k))
                if k == panel.cursor:
                    self.panel_targets.append((x - w // 2, y - 62, w, 33, 0, "dial", 1))
                    self.panel_targets.append((x - w // 2, y + 29, w, 33, 0, "dial", -1))
        if field > 0:
            self._nav_icon(data, 2709, BLACK, left, axis)
        if field < 3:
            self._nav_icon(data, 2711, BLACK, left, axis)
        self._nav_icon(data, 2710 if not axis else 2708, BLACK, left, field)

    def _compass(self):
        """Navi.exe's frame, with what its map-less profile leaves empty."""
        ui = self.dialogs.foreground
        if frame := ui.navi_frame(self.night, self.dialogs.now()):
            self._screen_texture("navi.exe", frame)
        else:
            self.rect(0, 0, 800, 480, 0xFF000000)
            self._stopped("Navi", ui.navi_error)
        data = self.gfx.screen(12, "NAVI")
        for x, y, w, h, ink in rectangles(data):
            if y == 353:  # the divider above the position
                self.rect(x, y, w, h, self.colors[ink])
        for slot in (2745, 2746, 2747):
            self._nav_icon(data, slot, WHITE)
        label = {i: ui.translate(ui.strings[i]) for i in range(99, 108)}

        def coordinate(i):
            if not ui.position:
                return "–"
            return f"{label[i]}°{label[i + 1]}'{label[i + 2]}\"{label[i + 3]}"

        self.text(coordinate(99), 66, 356, 264, 58, WHITE, 13, 0)
        self.text(label[107] or "–", 404, 356, 58, 58, WHITE, 13, 0)
        self.text(coordinate(103), 470, 356, 264, 58, WHITE, 13, 2)
        self.foot([0, 400])
        for x, key in ((0, 18), (400, 19)):
            self.body_targets.append((x, 68, 400, 342, key))

    def _columns(self):
        columns = self.dialogs.columns
        if columns[-1].style == "guide":
            panel = columns[-1]
            self.text(panel.title, 20, 127, 760, 56, WHITE, 13)
            stops = self._footer_stops
            for i, (start, end) in enumerate(zip(stops, stops[1:])):
                self.panel_targets.append(
                    (start, self.layout.bands[-1], end - start, 64, 0, "row", i)
                )
            return
        if columns[-1].style == "coordinates":
            return self._coordinates(columns[-1])
        if columns[-1].style == "notice":
            return self._notice(columns[-1])
        width = sum(panel.width for panel in columns)
        # When a long country name needs a third list, the earlier parent
        # slides off screen as a whole. Back still restores its selection.
        while width > 800 and len(columns) > 2:
            width -= columns[0].width
            columns = columns[1:]
        # Keep a child adjacent to its parent, sliding the group left if needed.
        anchor = 400
        if 0 <= self.footer_cursor < len(self._footer_stops) - 1:
            stop = self._footer_stops
            anchor = (stop[self.footer_cursor] + stop[self.footer_cursor + 1]) // 2
        left = min(max(0, anchor - columns[0].width // 2), 800 - width)
        top = 1
        for i, panel in enumerate(columns):
            depth = len(columns) - 1 - i
            w = panel.width
            self.ramp(left - 12, 0, 12, 480, 0, 0x8C000000, 0)
            self.ramp(left + w, 0, 12, 480, 0x8C000000, 0, 0)
            n = len(panel.rows)
            top = max(0, min(8 - n, 8 if panel.align_bottom else top))
            self._list(panel, left, top, depth)
            top += panel.cursor - panel.first
            left += w

    def _list(self, panel, left, top, depth):
        w = panel.width
        self.rect(left, 0, w, 480, self.colors[36])
        self.rect(left, 0, 3, 480, self.colors[43])
        self.rect(left + w - 1, 0, 1, 480, self.colors[38])
        start = panel.first
        for j, row in enumerate(panel.rows[start : start + 8]):
            i = start + j
            y = self.layout.bands[top + j]
            selected = i == panel.cursor
            if selected:
                if depth:
                    self.rect(left + 3, y, w - 4, 59, self.colors[39])
                else:
                    self.symbol(31, left + 3, y, width=w - 4)
            ink = BLACK if row.enabled else self.colors[35]
            if i in panel.checkboxes:
                self.symbol(203 if row.marked else 202, left + 9, y + 23, ink, group="online")
            elif row.marked:
                self.symbol(227, left + 15, y + 26, ink)
            self.text(row.label, left + 38, y + 2, w - (72 if row.more else 51), 58, ink, 14, 0)
            if row.more:
                self.symbol(213, left + w - 28, y + 22, ink, group="online")
            self.panel_targets.append((left, y, w, 59, depth, "row", i))
        if start > 0:
            self.symbol(160, left + w - 25, 4, BLACK)
        if start + 8 < len(panel.rows):
            self.symbol(161, left + w - 25, 460, BLACK)

    def _notice(self, panel):
        left = (800 - panel.width) // 2
        lines = panel.title.splitlines()
        height = 60 * (len(lines) + bool(panel.rows))
        top = 240 - height // 2
        self.rect(0, 0, 800, 480, 0x70000000)
        self.rect(left - 3, top - 3, panel.width + 6, height + 6, self.colors[43])
        self.rect(left, top, panel.width, height, self.colors[36])
        for i, line in enumerate(lines):
            self.text(line, left + 18, top + i * 60, panel.width - 36, 60, BLACK, 13)
        if not panel.rows:
            return
        y = top + height - 60
        width = panel.width // len(panel.rows)
        for i, row in enumerate(panel.rows):
            x = left + i * width
            if i == panel.cursor:
                self.symbol(31, x, y, width=width)
            self.text(row.label, x, y, width, 60, BLACK)
            self.panel_targets.append((x, y, width, 60, 0, "row", i))

    def paint(self):
        if not self.mac.mac_paint(json.dumps(self.commands).encode()):
            raise RuntimeError("display frame failed")
        if self.showing:
            self.mac.mac_present()

    def screen(self):
        self.dialogs.activate()
        self.mac.mac_text_entry(self.dialogs.typing)
        self.night = self.dialogs.night
        self.colors = self.gfx.night_palette if self.night else self.gfx.palette
        self.time = self.dialogs.clock()
        self.commands = []
        self._footer_stops = []
        self._footer_rows = ()
        self.body_targets = []
        self.panel_targets = []
        if self.dialogs.sleeping:
            self.rect(0, 0, 800, 480, 0xFF000000)
            self.paint()
            return
        if self.dialogs.fullscreen:
            self.footer_focus = self.top_focus = False
        compass = self.dialogs.compass
        instrument = compass.instrument_frame() if compass else None
        if instrument is not None:
            self._screen_texture("compass.exe", instrument)
            self.body_targets.extend([(0, 0, 400, 480, 18), (400, 0, 400, 480, 19)])
        else:
            self.body()
            active = self.menu.active
            av = self.dialogs.av if active in AV_TABS else None
            system = self.dialogs.system if active == 5000 else None
            frames = self.dialogs.hmi.frames if active in HMI_TABS else ()
            if av or frames:
                period = self.dialogs.format_time(self.time)[1]
                if strip_free(av.shown if av else frames[0][1], 184 if period else 130):
                    self.clock()
            elif not system:
                self.head()
            elif system.active in (24, 25) and not self.dialogs.fullscreen:
                # The system clock is supplied by the monitor on other instruments.
                self.head(status_only=True)
        if self.dialogs.panel is not None:
            self._columns()
        brightness = self.dialogs.brightness
        if brightness < 1.0:
            self.rect(0, 0, 800, 480, round((1.0 - brightness) * 255) << 24)
        self.paint()

    def show(self):
        if not self.mac.mac_open():
            raise RuntimeError("no graphical macOS session")
        self.showing = True

    def snapshot(self, path):
        if not self.mac.mac_png(os.fsencode(path)):
            raise OSError(f"could not save {path}")

    def poll(self, ms):
        x, y = c.c_int(), c.c_int()
        action = self.mac.mac_poll(ms, c.byref(x), c.byref(y))
        return action, x.value, y.value

    def close(self):
        self.gfx.close()
        self.dialogs.close()
        self.mac.mac_close()
        self.showing = False
