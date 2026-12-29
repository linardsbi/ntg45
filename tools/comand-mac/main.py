"""Launch the menu from the local disc and handle a rotary-push controller on macOS."""

import argparse
import os
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter, time

from av_menu import AV_TABS, AVMenu
from av_sources import USB
from ce import Image, load
from display import TOP, Display
from graphics import Graphics, Layout
from hmi_menu import HMI_TABS
from mac_panel import host
from media import SD as SD_CARD
from media import USB as USB_STICK
from menu import ALL_SOURCES, MAIN, SOURCES, Menu
from resources import Resources
from system_menu import SystemMenu

CARD_KEYS = {11: SD_CARD, 12: USB_STICK}  # the window's C and U


class Controller:
    def __init__(self, view):
        self.v = view
        self.m = view.menu
        self.folder = None
        self.muted = False

    def focus_tab(self, i):
        m = self.m
        m.back()
        for _ in range(abs(i - m.tab.cursor)):
            m.move(1 if i > m.tab.cursor else -1)
        self.v.top_focus = False
        self.v.footer_focus = False

    def choose(self, i):
        dialogs = self.v.dialogs
        if dialogs.hmi.blocked():
            return
        if MAIN[i] in HMI_TABS and MAIN[i] == self.m.active and dialogs.foreground is dialogs.hmi:
            self._hmi(lambda hmi: hmi.tab(i))
            return
        if dialogs.av_input and MAIN[i] in AV_TABS:
            self._av(lambda av: av.tab(MAIN[i]))
            return
        self.focus_tab(i)
        self.activate()

    def activate(self):
        navi = self.m.active == self.m.focus == 1000
        # The programs draw their own lists, so the line never opens one for them.
        if not self.m.active == self.m.focus in (*AV_TABS, *HMI_TABS):
            self.m.enter()
        if navi:
            self.v.dialogs.body(1)

    def _av(self, action):
        """Give AVUnit one input, then follow its tab, selections and requests."""
        v = self.v
        dialogs = v.dialogs
        av = dialogs.av

        def run():
            action(av)
            target = av.destination()
            dialogs.follow()
            self.m.show_tab(av.base)
            return target

        target = dialogs.guard(AVMenu, run)
        v.top_focus = v.footer_focus = False
        if target:
            self.choose(MAIN.index(target))

    def _hmi(self, action):
        """Give the programs one input, then follow their tab and requests."""
        dialogs = self.v.dialogs
        action(dialogs.hmi)
        target = dialogs.hmi.run(dialogs.sync)
        self.v.top_focus = self.v.footer_focus = False
        if target:
            self.choose(MAIN.index(target))

    def _program(self, key, x, y):
        """Route one window event to the programs. They own their focus."""
        hmi = self.v.dialogs.hmi
        if hmi.active:
            if key == 4:
                buttons = self.v.panel_targets
                row = next(
                    (r for a, b, w, h, _, _, r in buttons if a <= x < a + w and b <= y < b + h),
                    None,
                )
                self._hmi(lambda hmi: hmi.notice_key(row))
            elif (code := {2: 50, 7: 18, 8: 19}.get(key, key)) in (1, 16, 17, 18, 19, 50):
                self._hmi(lambda hmi: hmi.key(code))
        elif not hmi.router.app:  # its program stopped
            return
        elif key == 4:
            self._hmi(lambda hmi: hmi.click(x, y))
        elif key in (7, 8):
            self._hmi(lambda hmi: hmi.turn(-1 if key == 7 else 1))
        elif key in (1, 2, 16, 17, 18, 19):
            self._hmi(lambda hmi: hmi.key(50 if key == 2 else key))
        elif key == 9 or key >= 256:
            self._hmi(lambda hmi: hmi.type("\b" if key == 9 else chr(key - 256)))

    def _card(self, kind):
        """Put a medium in or take it out, and follow what the program in front makes of it."""
        dialogs = self.v.dialogs
        dialogs.toggle_card(kind)
        if dialogs.av_input:
            self._av(lambda _: None)
        elif dialogs.hmi_input:
            self._hmi(lambda _: None)

    def settle(self):
        """Give the programs the time the window loop would, and follow them."""
        if self.v.dialogs.hmi_input:
            self.v.dialogs.hmi.tick(100)
            self._hmi(lambda _: None)

    def _nav_footer(self, delta):
        v = self.v
        rows = v._footer_rows
        usable = [i for i, r in enumerate(rows) if r.label and r.enabled]
        if not usable:
            return
        if v.footer_cursor in usable:
            v.footer_cursor = usable[(usable.index(v.footer_cursor) + delta) % len(usable)]
        else:
            v.footer_cursor = usable[0]

    def _init_footer_cursor(self):
        v = self.v
        rows = v._footer_rows
        usable = [i for i, r in enumerate(rows) if r.label and r.enabled]
        if usable and v.footer_cursor not in usable:
            v.footer_cursor = usable[0]

    def click(self, x, y):
        m = self.m
        v = self.v
        layout = v.layout

        if v.dialogs.panel is not None:
            for a, b, w, h, depth, action, value in reversed(v.panel_targets):
                if a <= x < a + w and b <= y < b + h:
                    for _ in range(depth):
                        v.dialogs.back()
                    if action == "field":
                        v.dialogs.foreground.focus(value)
                    elif action == "dial":
                        v.dialogs.rotate(value)
                    elif v.dialogs.panel:
                        v.dialogs.pick(value)
                    return
            v.dialogs.back()
            return

        if not v.dialogs.fullscreen and layout.bar_y <= y < layout.bar_y + 60 and 0 <= x < 800:
            v.dialogs.home()
            self.choose(next(i for i, stop in enumerate(TOP[1:]) if x < stop))
        elif layout.bands[-1] <= y < 480 and v._footer_stops:
            stops = v._footer_stops
            for ix in range(len(stops) - 1):
                if stops[ix] <= x < stops[ix + 1] and ix < len(v._footer_rows):
                    row = v._footer_rows[ix]
                    if row.label and row.enabled:
                        v.footer_focus = True
                        v.footer_cursor = ix
                        v.dialogs.open(ix)
                        if v.dialogs.fullscreen:
                            v.footer_focus = False
                    break
            v.top_focus = False
        else:
            for a, b, w, h, key in v.body_targets:
                if a <= x < a + w and b <= y < b + h:
                    v.top_focus = v.footer_focus = False
                    v.dialogs.body(key)
                    return
            if v.dialogs.fullscreen or (m.active == 5000 and 120 <= y < layout.bands[-1]):
                v.top_focus = v.footer_focus = False
                v.dialogs.body(1)
                return
            self.focus_tab(MAIN.index(m.active))

    def _system(self, unit, key, x, y):
        """Route one window event to the foreground process. The guest owns focus."""
        if unit.notices.active:
            if key == 4:
                for a, b, w, h, _, _, row in self.v.panel_targets:
                    if a <= x < a + w and b <= y < b + h:
                        if row != unit.panel.cursor:
                            unit.key(18 if row == 0 else 19)
                        unit.key(1)
                        return
                key = 50
            code = {2: 50, 7: 18, 8: 19}.get(key, key)
            if code in (1, 16, 17, 18, 19, 50):
                unit.key(code)
            return
        if key == 4:
            unit.click(self.v.layout, x, y)
        elif key in (7, 8):
            unit.turn(-1 if key == 7 else 1)
        elif key in (1, 2, 16, 17, 18, 19):
            unit.key(50 if key == 2 else key)
        else:
            return
        self.v.resources.language = unit.state["language"]
        if unit.target:
            # Resolve the selected route with the DVD's application line.
            for index, base in enumerate(MAIN):
                if self.m.app(22, base) == unit.target:
                    self.choose(index)
                    return
            raise RuntimeError(f"unrecognised System destination {unit.target:#x}")

    def key(self, key, x=0, y=0):
        m = self.m
        v = self.v

        if v.dialogs.sleeping:
            v.dialogs.wake()
            return

        if key == 10:
            nav = v.dialogs.compass
            if nav and nav.dial and nav.dial.graphical:
                nav.instrument = not nav.instrument
            return
        if key in CARD_KEYS:
            self._card(CARD_KEYS[key])
            return
        system = v.dialogs.system_input
        if (
            system
            and key not in (3, 6)
            and (system.notices.active or (key != 5 and not 31 <= key <= 36))
        ):
            v.dialogs.guard(SystemMenu, lambda: self._system(system, key, x, y))
            return
        if v.dialogs.hmi_input and key not in (3, 5, 6) and not 31 <= key <= 36:
            self._program(key, x, y)
            return
        av = v.dialogs.av_input
        if av and key not in (3, 5, 6):
            if 30 <= key <= 49:
                taken = []
                self._av(lambda av: taken.append(av.digit(key % 10, key >= 40)))
                if not any(taken) and 31 <= key <= 36:
                    self.choose(key - 31)
            elif key == 4:
                self._av(lambda av: av.click(x, y))
            elif key in (7, 8):
                self._av(lambda av: av.turn(-1 if key == 7 else 1))
            elif key in (1, 2, 16, 17, 18, 19):
                self._av(lambda av: av.key(50 if key == 2 else key))
            return

        if key == 1:
            if v.dialogs.panel is not None:
                v.dialogs.enter()
            elif v.footer_focus:
                rows = v._footer_rows
                fc = v.footer_cursor
                if 0 <= fc < len(rows) and rows[fc].label and rows[fc].enabled:
                    v.dialogs.open(fc)
            elif v.top_focus or not v.dialogs.body(1):
                self.activate()
                v.top_focus = False
        elif key == 2:
            if v.dialogs.panel is not None:
                v.dialogs.back()
            elif v.dialogs.fullscreen:
                v.dialogs.body(2)
                v.footer_focus = False
            elif v.footer_focus:
                v.footer_focus = False
            elif not v.dialogs.body(2):
                self.focus_tab(MAIN.index(m.active))
        elif key == 3:
            if not self.folder:
                self.folder = Path(tempfile.mkdtemp(prefix="COMAND-"))
            out = self.folder / (datetime.now().strftime("%H%M%S-%f") + ".png")
            v.snapshot(out)
            print("Saved", out, flush=True)
        elif key == 4:
            self.click(x, y)
        elif key == 5:
            if v.dialogs.hmi.blocked():
                return
            m.back()
            v.top_focus = v.footer_focus = False
            target = v.dialogs.favourite()
            if target:
                self.choose(MAIN.index(target))
        elif key == 6:
            self.muted = not self.muted
        elif key in (7, 8):
            # The wheel normally moves through lists. In coordinate entry it
            # changes the selected value, leaving both axes on the arrow keys.
            if not v.dialogs.rotate(1 if key == 7 else -1):
                self.key(16 if key == 7 else 17)
        elif key in (16, 17, 18, 19):
            if v.dialogs.panel is not None:
                if key in (16, 17):
                    v.dialogs.move(-1 if key == 16 else 1)
                else:
                    if not v.dialogs.adjust(-1 if key == 18 else 1):
                        if key == 18:
                            v.dialogs.back()
                        else:
                            v.dialogs.enter()
            elif v.top_focus:
                if key == 17:
                    v.top_focus = False
                elif key in (18, 19):
                    m.move(-1 if key == 18 else 1)
            elif v.footer_focus:
                if key == 16:
                    v.footer_focus = False
                elif key in (18, 19):
                    self._nav_footer(-1 if key == 18 else 1)
            else:
                if not v.dialogs.body(key):
                    if key == 16:
                        v.top_focus = True
                    elif key == 17:
                        v.footer_focus = True
                        self._init_footer_cursor()
        elif 30 <= key <= 49 and v.dialogs.number(key % 10, key >= 40):
            v.top_focus = v.footer_focus = False
        elif 31 <= key <= 36:
            if not system or key == 35:
                v.dialogs.home()
            self.choose(key - 31)


def exercise(m, sources):
    def verify(test, message):
        if not test:
            raise RuntimeError(f"{message} (active={m.active}, focus={m.focus})")

    main = MAIN[1:] + MAIN[:1]
    verify(m.focus == m.active == 2000, "boot")
    for base in main:
        if m.active != base:
            m.enter()
        verify(m.focus == m.active == base, "activate")
        if base in (2000, 3000, 4000):
            audio = tuple(source for source in sources if source != 2004)  # Band has DAB
            ids = {2000: audio, 3000: (3001, 3002), 4000: (4001, 4002, 4003)}[base]
            m.enter()
            verify(m.submenu and len(m.submenu.labels) == len(ids), "list size")
            verify(m.focus == ids[0], "first row")
            for n in ids[1:] + ids[:1]:
                m.move(1)
                verify(m.focus == n, "next")
            m.move(-1)
            verify(m.focus == ids[-1], "previous")
            m.back()
            verify(m.focus == base and not m.submenu, "return to tab")
            for index, n in enumerate(ids):
                m.enter()
                for _ in range(index):
                    m.move(1)
                m.enter()
                verify(
                    m.selected[base] == n
                    and m.last_request[0] == n
                    and m.active == base
                    and not m.submenu,
                    "source dispatch",
                )
                m.enter()
                verify(m.marker == (index + (len(ids) < 8) if index < 8 else -1), "source dot")
                if index >= 8:
                    m.move(-1)
                    verify(m.marker == index - m.submenu.first, "scrolled source dot")
                m.back()
        m.move(1)
        verify(m.focus == MAIN[(MAIN.index(base) + 1) % 6], "next tab")
    m.enter()
    verify(m.focus == m.active == 2000 and m.frames > 20, "wrap")
    print(
        f"Passed {m.frames} guest repaints, {m.requests} screen requests, {m.steps:,} SH-4 instructions"
    )


def check_graphics(resources):
    gfx = Graphics(resources.image, resources)
    try:
        layout = Layout(gfx)
        if layout.bands != (0, 61, 120, 179, 238, 297, 356, 415):
            raise RuntimeError("unexpected list geometry")
        gfx.load_navigation()
        records = {
            "AV": (147, 606182),
            "BROWSER": (55, 119550),
            "CCN": (58, 392556),
            "HMI": (27, 66824),
            "ADDRESS": (81, 749040),
            "TEL": (51, 167070),
            "COMPASS": (4, 2858),
            "DIAG": (34, 67868),
            "NAVI": (143, 474622),
        }
        for group, (count, size) in records.items():
            if sum(len(gfx.screen(i, group)) for i in range(count)) != size:
                raise RuntimeError(f"incomplete {group} screen directory")
        for index in (31, 53, 111, 178, 227, 315, 320):
            pixels, _, _ = gfx.bitmap(index)
            if not any(pixels[3::4]):
                raise RuntimeError(f"empty menu symbol {index}")
        if gfx.bitmap(53) == gfx.bitmap(53, night=True):
            raise RuntimeError("unchanged bar after switching to the night palette")
        if gfx.bitmap(2730, 0, "navi")[1:] != (40, 10) or gfx.compass_backdrop != (0, 0):
            raise RuntimeError("navigation screen geometry")
        count = sum(n for n, _ in records.values())
        print(
            f"Passed {count} screen records across {len(records)} families and 8 symbols, "
            f"{gfx.steps:,} graphics instructions"
        )
    finally:
        gfx.close()


def native_input(view, k):
    """Put the controller action `k`, or a click at (x, y), into the window as its own event."""
    if isinstance(k, tuple):
        return view.mac.mac_input(-1, b"", *k, 0)
    code = {1: 36, 2: 53, 9: 51, 16: 126, 17: 125, 18: 123, 19: 124}.get(k, 0)
    char = (
        str(k % 10).encode()
        if 30 <= k <= 49
        else {5: b"f", 6: b"m", 7: b"+", 8: b"-", 10: b"i", 11: b"c", 12: b"u"}.get(k, b"")
    )
    if k >= 256:
        char = chr(k - 256).encode()
    return view.mac.mac_input(code, char, 0, 0, 40 <= k <= 49)


def capture(ctrl, folder):
    from av_window_checks import capture_av, settle

    view, menu = ctrl.v, ctrl.m
    folder.mkdir(exist_ok=True, parents=True)
    number = 0
    elapsed = []

    def key(k):
        x, y, expected = (*k, 4) if isinstance(k, tuple) else (0, 0, k)
        sent = native_input(view, k)
        event = view.poll(0)
        if event[0] < 0:
            raise KeyboardInterrupt
        if not sent:
            raise RuntimeError("Mac window unavailable for capture")
        if event[0] != expected or (expected == 4 and event[1:] != (x, y)):
            raise RuntimeError(f"Mac window returned {event} for {k}")
        ctrl.key(*event)
        settle(view.dialogs)
        ctrl.settle()

    def shot(name, *keys, source=None):
        nonlocal number
        # A click must use the geometry of the preceding, fully drawn frame.
        for k in keys:
            start = perf_counter()
            key(k)
            view.screen()
            elapsed.append(perf_counter() - start)
        if source is not None and (menu.submenu or menu.selected[menu.active] != source):
            raise RuntimeError(f"{name} did not select {source}")
        if view.poll(70)[0] < 0:
            raise KeyboardInterrupt
        # The guest can commit a setting before its next scheduled paint.
        unit = view.dialogs.system_input
        if unit:
            # One deadline publishes the profile and a later frame changes the palette.
            for _ in range(3):
                unit.tick(50, unit.now())
            view.screen()
        number += 1
        path = folder / f"{number:02d}-{name}.png"
        view.snapshot(path)
        print(
            f"{path.name}    active={menu.active} focus={menu.focus} frames={menu.frames}",
            flush=True,
        )

    shot("fm", source=2001)
    shot("audio", (195, 91))
    shot("source-list", 2)
    shot("telephone", 33)
    from hmi_window_checks import capture_hmi

    capture_hmi(view, shot)
    shot("navigation", 31)
    shot("tab-focus", 32)
    capture_av(view, shot)
    shot("system", 35)
    from checks import capture_system
    from navigation_checks import capture_navigation

    capture_system(view, shot)
    capture_navigation(view, shot)
    from media_window_checks import capture_media

    capture_media(view, shot)
    p95 = sorted(elapsed)[int(len(elapsed) * 0.95)]
    graphics = view.gfx.steps
    print(
        f"{number} window captures, {menu.steps:,} menu and {graphics:,} graphics helper instructions, "
        f"{sum(elapsed) * 1000 / len(elapsed):.2f} ms average input and redraw, "
        f"{p95 * 1000:.2f} ms p95, {max(elapsed) * 1000:.2f} ms peak"
    )


def play(ctrl, receiver=None, location=None, audio=""):
    """Give the guest its time and each input, until the window closes."""
    view = ctrl.v
    status = ""
    while True:
        if receiver:
            audio = receiver.sync(
                view.dialogs.station, view.dialogs.levels, ctrl.muted, perf_counter()
            )
        if location and location.sync(view.dialogs.compass, time()):
            view.screen()
        fix = location.status if location else ""
        new = "  ·  ".join(filter(None, (view.dialogs.inserted, fix, audio)))
        if new != status:
            view.mac.mac_status(new.encode())
            status = new
        dialogs = view.dialogs
        unit, av = dialogs.system_input, dialogs.av_input
        wait = 100 if receiver or dialogs.compass or dialogs.hmi_input else 250
        if (unit and unit.refreshing) or dialogs.hmi.active or dialogs.hmi.router.typing:
            wait = 50
        if av and av.busy:
            wait = 30
        k, x, y = view.poll(wait)
        if k < 0:
            break
        changed = unit and dialogs.guard(SystemMenu, unit.advance)
        changed = dialogs.advance_compass() or changed
        # System's own advance gives the shared notices their time.
        if not dialogs.system_input and dialogs.hmi.advance():
            ctrl._hmi(lambda _: None)
            changed = True
        if av := dialogs.av_input:
            changed = dialogs.guard(AVMenu, av.advance) or changed
            if (av := dialogs.av_input) and av.target is not None:
                ctrl._av(lambda _: None)
        if k:
            ctrl.key(k, x, y)
        if k or changed or view.time != view.dialogs.clock():
            view.screen()


def session(args):
    """Load the disc, then test it offscreen or show the window until it closes."""
    start = perf_counter()
    program = None
    if args.compass_disc:
        from dial_sample import CompassProgram

        with args.compass_disc.open("rb") as media:
            program = CompassProgram.read(media)
        print(f"Test disc  COMPASS.EXE, {program.step / 10:g} degrees per manual turn")
        if program.graphical:
            print("In Navi → Position → Compass, press I to switch between the two dials.")
    if args.test or args.rebuild_app:
        from package import COMPONENT, rebuild_component

        # Both tests and the window can consume the bytes the CE writer just emitted.
        payload = rebuild_component(args.iso)
        print(f"Rebuilt {COMPONENT} in memory ({len(payload):,} bytes)")
        image = Image(payload, args.iso)
    else:
        image = load(args.iso)
    if args.test:
        for sources in (SOURCES, ALL_SOURCES):
            m = Menu(image, sources)
            try:
                exercise(m, sources)
            finally:
                m.close()
        resources = Resources(image)
        check_graphics(resources)
        from checks import check_dialogs

        check_dialogs(resources)
        if program:
            from dial_sample import exercise_program

            exercise_program(program, resources)
        return
    menu = Menu(image, ALL_SOURCES if args.all_sources else SOURCES)
    view = Display(menu, args.language)
    view.dialogs.compass_program = program
    view.dialogs.strict = bool(args.capture)
    ctrl = Controller(view)
    receiver = None
    location = None
    try:
        if args.capture:
            view.dialogs.fixed_time = datetime(2013, 6, 26, 8, 53)
        elif not args.no_location:
            from location import Location

            location = Location()
            view.dialogs.host_location = True
        view.screen()
        view.show()
        print(
            f"COMAND, active={menu.active}, {menu.steps:,} menu helper instructions, "
            f"window ready in {perf_counter() - start:.3f}s",
            flush=True,
        )
        if args.capture:
            capture(ctrl, args.capture)
            return
        audio = ""
        if not args.no_audio:
            from receiver import Receiver, load_audio

            try:
                receiver = Receiver(load_audio())
            except (OSError, AttributeError) as exc:
                print(f"FM playback unavailable: {exc}", flush=True)
                audio = "FM unavailable"
        stick = ", U USB stick" if USB in menu.sources else ""
        print(
            "Click the window first. Left/right tabs, up/down lists, Return select, "
            "Escape back, 1–6 shortcuts, Option+digit save FM, M mute, F favourite, "
            f"C SD card{stick}, S screenshot, Q close",
            flush=True,
        )
        play(ctrl, receiver, location, audio)
    finally:
        if location:
            location.close()
        if receiver:
            receiver.close()
        view.close()
        menu.close()


def capture_session(args):
    from process import process_steps

    # Read the totals after the window closes, when the last CE process has finished.
    with process_steps() as counts:
        session(args)
    print("SH-4 instructions by CE process, including libraries and restarts")
    for name, count in counts.most_common():
        print(f"  {name:<22} {count:>16,}")
    print(args.capture)


def main():
    parser = argparse.ArgumentParser(
        prog="tools/comand-mac/run",
        description=__doc__,
        epilog="Use tools/comand-mac/run --vm [iso] to boot Windows CE in QEMU. "
        "Use --sdk for a C app or --doom for the shareware game. "
        "Pass --help after the mode for its options.",
    )
    parser.add_argument(
        "iso",
        type=Path,
        nargs="?",
        default=Path(__file__).resolve().parents[2] / "1668274600_0001.iso",
    )
    parser.add_argument(
        "--language", choices=("en", "de"), default="en", help="British English or German"
    )
    parser.add_argument(
        "--all-sources", action="store_true", help="fit every audio source, with digital radio"
    )
    parser.add_argument("--no-audio", action="store_true", help="keep the radio offline and silent")
    parser.add_argument(
        "--no-location",
        action="store_true",
        help="use the simulated compass without requesting the Mac's location",
    )
    parser.add_argument(
        "--compass-disc",
        type=Path,
        help="run the compass program from a second test ISO built with package.py demo",
    )
    parser.add_argument(
        "--rebuild-app",
        action="store_true",
        help="run from the verified in-memory rebuild of the DVD application (automatic with --test)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--capture",
        type=Path,
        metavar="DIR",
        help="save a tour from the visible window, replacing matching PNGs, then close",
    )
    mode.add_argument(
        "--test", action="store_true", help="exercise the actual modules without opening a window"
    )
    args = parser.parse_args()
    if args.test:
        session(args)
        return
    if args.capture:
        os.environ["COMAND_TIMING"] = "1"
        host(lambda: capture_session(args))
    else:
        host(lambda: session(args))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (ValueError, RuntimeError, OSError) as exc:
        raise SystemExit(f"COMAND: {exc}") from None
