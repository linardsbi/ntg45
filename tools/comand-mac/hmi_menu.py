"""Telephone, Address Book and COMAND Online in the Mac window: its side of `hmi.Router`.

The original programs draw their own tabs, menus and notices, and CarConditioner their keyboard.
This only passes on the window's input and time, and says which tab they ask for. `system` is
the window's own `SystemMenu`, which the router shares as keyboard and for language and night.
"""

from time import monotonic
from weakref import WeakKeyDictionary

import hmi_hit
import hmi_keys
from av_menu import AVMenu
from hmi import ADDRESS_BOOK, BROWSER, SYSTEM, TELEPHONE, Router
from machine import GuestError
from menu import line_status
from notices import UNAVAILABLE
from pim import PHONE_LIST
from unit import KEYS
from volume import Volume

HMI_TABS = (3000, 6000)
# The window's tab, and its source on the application line, for each program.
WHERE = {TELEPHONE: (3000, 3001), ADDRESS_BOOK: (3000, 3002), BROWSER: (6000, None)}
SOURCE_APPS = {3001: TELEPHONE, 3002: ADDRESS_BOOK}
NAMES = {TELEPHONE: "Telephone", ADDRESS_BOOK: "Address Book", BROWSER: "COMAND Online"}


def program_for(menu, base):
    """The program that shows the tab `base`."""
    return BROWSER if base == 6000 else SOURCE_APPS[menu.selected[3000]]


class HMIMenu:
    def __init__(self, dialogs):
        self.dialogs = dialogs
        self.menu, self.resources = dialogs.menu, dialogs.resources
        self.failed = {}  # app -> why its program stopped
        self._bluetooth = WeakKeyDictionary()  # the switch each program was last given
        self.shown = None  # the program the application line accounts for
        self._route = None  # the router's screen after the last work
        self._last = monotonic()
        self.router = self._router(Volume(), None)

    def _router(self, volume, sectors):
        return Router(
            self.resources,
            system=self.dialogs.system_unit,
            line_status=self._status(),
            media=self.dialogs.media,
            volume=volume,
            sectors=sectors,
        )

    def close(self):
        self.router.close()

    def rebuild(self):
        """A program failed, or the CarConditioner the router used. Keep what was saved."""
        old, self.shown, self._route = self.router, None, None
        keyboard, presenter = old.typing, old.presenter
        if self.dialogs.av:
            self.dialogs.av.disconnect()  # its Telephone closes with the router
        try:
            old.close()
        except GuestError:
            pass
        self.router = self._router(old.volume, old.sectors)
        self.router.presenter = presenter  # System holds it too, and it reopens by itself
        if keyboard:
            self.dialogs.drop_system()

    def run(self, action, app=None):
        """Work of the router. A failure stops the program in front and reports it."""
        try:
            result = action()
            self._keep_line()
            return result
        except GuestError as exc:
            if self.dialogs.strict:
                raise
            app = app or self.router.app
            if app == SYSTEM:
                self.dialogs.system_failed(str(exc))
            elif app:
                self.failed[app] = str(exc)
            print(f"COMAND: {NAMES.get(app, 'HMI')} stopped: {exc}", flush=True)
            self.rebuild()
        return None

    def _keep_line(self):
        """Name's list is PIM's screen under the Tel tab, so the line stays as it is there."""
        route = self.router.shown
        if route == PHONE_LIST:
            self.shown = self.router.app
        elif self._route == PHONE_LIST:
            self.shown = None  # the line follows whatever comes after the list
        self._route = route

    def _status(self):
        return line_status(self.menu.sources, self.menu.selected.values())

    # --- which program is in front ---

    def enter(self, app):
        """Show a program, booting it on first use. False if it cannot be shown.

        Name's list counts as Telephone's screen, not as the Address Book."""
        if app in self.failed:
            self.leave()
            return False
        front = TELEPHONE if self.router.shown == PHONE_LIST else self.router.app
        if front == app:
            return True
        if app != SYSTEM:  # where the switch changes
            self.sync_bluetooth()
        self.run(lambda: self._enter(app), app)
        self._last = monotonic()
        return self.router.app == app

    def _enter(self, app):
        if app != SYSTEM:  # System publishes the line itself when it is shown
            program = self._load(app)
            if app == TELEPHONE:
                self._set_bluetooth(program)
        self.router.enter(app)
        self.shown = self.router.app

    def _load(self, app):
        """The program, booted if need be but not shown, with the application line."""
        router = self.router
        router.now = self.dialogs.now()
        router.line_status = self._status()
        program = router.load(app)
        program.set_sources(router.line_status)
        return program

    def connect(self, av):
        """Give AVUnit's Bluetooth Audio the Telephone behind the Tel tab."""
        if TELEPHONE in self.failed:
            return

        def load():
            phone = self._load(TELEPHONE)
            self._set_bluetooth(phone)
            return phone

        if phone := self.run(load, TELEPHONE):
            av.connect(phone)

    def sync_bluetooth(self):
        """Give System's Bluetooth switch to the programs that have it. Call while they are
        hidden."""
        self.run(lambda: self._set_bluetooth(self.router.phone), TELEPHONE)
        if self.dialogs.av:
            self.dialogs.guard(AVMenu, lambda: self._set_bluetooth(self.dialogs.av))

    def _set_bluetooth(self, program):
        system = self.dialogs.system
        if program and system and system.bluetooth != self._bluetooth.get(program, True):
            on = system.bluetooth
            program.bluetooth(on)
            self._bluetooth[program] = on

    def leave(self):
        self.run(self.router.leave)

    def blocked(self):
        """The keyboard has to be closed before another program can be shown."""
        router = self.router
        if not router.typing:
            return False
        if not router.presenter.active:
            self.run(lambda: router.presenter.show(UNAVAILABLE))
        return True

    # --- input and time ---

    @property
    def active(self):
        """A notice is open, over whatever tab is in front."""
        return self.router.presenter.active

    def key(self, code):
        self.run(lambda: self.router.key(code))

    def notice_key(self, row):
        """A click on a notice's button, or outside them for None."""
        if row is None:
            self.key(KEYS["back"])
            return
        if row != self.router.panel.cursor:
            self.key(18 if row == 0 else 19)
        self.key(KEYS["enter"])

    @property
    def typing(self):
        """A keyboard of the programs takes characters now."""
        return bool(self.run(lambda: hmi_keys.active(self.router)))

    def click(self, x, y):
        def run():
            if hmi_keys.click(self.router, x, y):
                return
            hmi_hit.send(self.router, hmi_hit.hit(self.router, x, y))

        self.run(run)

    def turn(self, delta):
        """One notch of the wheel."""

        def run():
            if hmi_keys.turn(self.router, delta):
                return
            if code := hmi_hit.rotary(self.router, delta):
                self.router.key(code)

        self.run(run)

    def type(self, key):
        self.run(lambda: hmi_keys.type_key(self.router, key))

    def tab(self, index):
        """A number key or a click for the tab already in front: the program's own menu."""

        def run():
            hmi_hit.send(self.router, hmi_hit.tab_keys(self.router, index))

        self.run(run)

    def advance(self):
        """Let guest time pass, reporting whether the Mac needs a repaint."""
        instant = monotonic()
        elapsed = int(1000 * (instant - self._last))
        if elapsed < 1:
            return False
        self._last += elapsed / 1000
        av = self.dialogs.av_input
        if av and av.link:
            return False  # AVUnit's own advance gives Telephone and the notices their time
        before = self.frames, self.panel
        # A long host sleep does not need a replay of every missed frame.
        self.tick(min(elapsed, 1000))
        frames, panel = self.frames, self.panel
        return (
            panel != before[1]
            or len(frames) != len(before[0])
            or any(a[1] is not b[1] for a, b in zip(frames, before[0]))
        )

    def tick(self, elapsed_ms):
        self.run(lambda: self.router.tick(elapsed_ms, self.dialogs.now()))
        self._relay_av(elapsed_ms)

    def background(self, elapsed_ms):
        """Time for hidden programs while System is in front and gives the notices theirs."""
        self._last = monotonic()  # or `advance` would give it again on leaving System
        self.run(lambda: self.router.tick_hidden_phone(elapsed_ms, self.dialogs.now()), TELEPHONE)
        self._relay_av(elapsed_ms)

    def _relay_av(self, elapsed_ms):
        """A hidden AVUnit takes what Telephone has for it."""
        av = self.dialogs.av
        if av and av is not self.dialogs.foreground:
            self.dialogs.guard(AVMenu, lambda: av.relay(elapsed_ms, self.dialogs.now()))

    # --- what is shown ---

    @property
    def frames(self):
        """(texture key, frame) from the bottom up: the program, then the keyboard over it."""
        router = self.router
        if not router.app or router.app == SYSTEM:
            return ()
        frames = [router.program.frame]
        if len(router.frames) == 2:
            frames.append(router.frames[1])
        return tuple(zip((router.program.EXE, "carconditioner.exe"), frames))

    @property
    def panel(self):
        return self.router.panel
