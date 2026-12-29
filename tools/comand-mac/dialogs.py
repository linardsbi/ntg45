"""Route Mac controller events to the foreground CE application."""

from datetime import datetime

import media
from av_menu import AV_TABS, AVMenu
from av_sources import USB
from ccn import INSTRUMENTS
from hmi import ADDRESS_BOOK, SYSTEM
from hmi_menu import HMI_TABS, WHERE, HMIMenu, program_for
from machine import GuestError
from menu import MAIN
from navigation import Navigation
from system_menu import SystemMenu


class Cards(media.Removable):
    """The synthetic SD card and USB stick all the window's programs share."""

    def __init__(self, dialogs):
        super().__init__()
        self.dialogs, self.changing = dialogs, False

    def _report(self, program, kind):
        def report():
            media.Removable._report(self, program, kind)

        if not self.changing:  # a program is booting, which is guarded as a whole
            report()
        elif isinstance(program, AVMenu):  # one that fails stops alone
            self.dialogs.guard(AVMenu, report)
        else:
            self.dialogs.hmi.run(report, ADDRESS_BOOK)


class Dialogs:
    def __init__(self, menu, resources):
        self.menu = menu
        self.resources = resources
        self.fixed_time = None
        self.host_location = False
        self.compass_program = None
        self.language = resources.language
        self.apps = {}
        self.av = None
        self.foreground = None
        # A program that fails is closed and the others stay usable. Checks fail instead.
        self.strict = False
        self.failed = {}
        self.media = Cards(self)  # stays in its slots through a reset of the unit
        self.hmi = HMIMenu(self)  # Telephone, Address Book and Online

    @property
    def system(self):
        return self.apps.get(SystemMenu)

    def close(self):
        if self.av:
            self.av.close()
        for app in self.apps.values():
            app.close()
        self.apps.clear()
        self.hmi.close()  # after System, which shares its notices
        self.failed.clear()
        self.av = self.foreground = None

    def _app(self, cls, **kw):
        if cls not in self.apps:
            self.apps[cls] = cls(self.resources, **kw)
        return self.apps[cls]

    def guard(self, cls, action):
        """Run work of the original program `cls`. A failure closes it and reports."""
        try:
            return action()
        except GuestError as exc:
            if self.strict:
                raise
            self.failed[cls] = str(exc)
            print(f"COMAND: {cls.__name__} stopped: {exc}", flush=True)
            if cls is AVMenu:
                self._discard(self.av)
                self.av = None
            else:
                self._discard(self.apps.pop(cls, None))
            if cls is SystemMenu:
                self.hmi.rebuild()  # it may hold System as its keyboard
        return None

    def _discard(self, unit):
        if unit and self.foreground is unit:
            self.foreground = None
        if unit:
            try:
                unit.close()
            except GuestError:
                pass

    def drop_system(self):
        """The router gave up the System that had its keyboard open."""
        self._discard(self.apps.pop(SystemMenu, None))

    def system_failed(self, reason):
        self.failed[SystemMenu] = reason
        self.drop_system()

    def now(self):
        """The wall time every program reads."""
        return self.system.now() if self.system else self.fixed_time or datetime.now()

    def _start_av(self):
        self.av = AVMenu(
            self.resources, self.menu, self.now, self.media, self.hmi.router.presenter
        )
        self.follow()

    def toggle_card(self, kind):
        """Insert or take out a medium. A unit without the USB socket takes no stick."""
        if kind == media.USB and USB not in self.menu.sources:
            return
        self.media.changing = True
        try:
            self.media.toggle(kind)
        finally:
            self.media.changing = False
        # What PIM makes of it reaches Telephone now. Nothing else relays while System is in
        # front, and PIM fails after several changes that nobody took.
        self.hmi.tick(0)
        if self.av:
            self.follow()  # AVUnit may have left the medium's source

    @property
    def inserted(self):
        """What is in, for the window's status line."""
        words = ((media.SD, "SD card"), (media.USB, "USB"))
        return "  ·  ".join(word for kind, word in words if self.media.present(kind))

    def follow(self):
        """Give the application line AVUnit's selections, and Bluetooth Audio its Telephone."""
        for source in (self.av.audio, self.av.video):
            self.menu.select(source)
        if self.av.wants_phone:
            self.hmi.connect(self.av)

    def _front(self, app):
        """Give the display to `app`, taking AVUnit off it."""
        if self.av and self.foreground is self.av and app is not self.av:
            self.guard(AVMenu, self.av.leave)
        if app is not self.hmi and not isinstance(app, SystemMenu):
            self.hmi.leave()
        self.foreground = app

    def _show_av(self, base):
        if not self.av:
            self.foreground = None
            return
        if self.foreground is not self.av:
            self.hmi.leave()
            self.hmi.sync_bluetooth()
            if not self.av:
                return
            self.foreground = self.av
            language = self.system.state["language"] if self.system else self.resources.language
            self.guard(AVMenu, lambda: self.av.enter(language, self.night))
        if self.av and self.av.base != base:
            self.guard(AVMenu, lambda: self.av.tab(base))
        if self.av and self.av.wants_phone:  # the router was rebuilt
            self.guard(AVMenu, lambda: self.hmi.connect(self.av))

    def activate(self):
        if self.system and self.system.restart:
            # Reset volatile equipment and preferences, keeping removable media.
            storage = self.system.settings.storage
            self.close()
            self.hmi = HMIMenu(self)  # the programs' saved data goes with the equipment
            self.resources.language = self.language
            self._system().settings.storage = storage
        elif self.system and (unit := self.system.restored()):
            if self.foreground is self.system:
                self.foreground = unit
            self.apps[SystemMenu] = unit
        base = self.menu.active
        if not self.av and AVMenu not in self.failed:
            self.guard(AVMenu, self._start_av)
            if self.av and base in AV_TABS:
                self.foreground = self.av
            elif self.av:  # booted behind another application, after a reset
                self.guard(AVMenu, self.av.leave)
        if base in AV_TABS:
            self._show_av(base)
        elif base == 1000:
            self._front(
                self._app(
                    Navigation,
                    host_location=self.host_location,
                    compass_program=self.compass_program,
                )
            )
        elif base == 5000:
            self._show_system()
        elif base in HMI_TABS:
            self._front(self.hmi)
            self.hmi.enter(program_for(self.menu, base))
        else:
            raise ValueError(f"Unknown COMAND tab {base}")

    def _show_system(self):
        system = self._system()
        if system and self.foreground is not system:
            self.hmi.enter(SYSTEM)  # it takes the program in front off the display
        self._front(self.system)

    def sync(self):
        """Follow a screen that a program asked for. A tab is returned if it is the window's."""
        router = self.hmi.router
        if route := router.target:
            router.target = None
            base = next((base for base in MAIN if self.menu.app(22, base) == route), None)
            if base is None:
                raise GuestError(f"no tab for screen {route:#010x}")
            return base
        app = router.app
        if app and app != self.hmi.shown:  # a program asked for another, not the window
            self.hmi.shown = app
            base, source = WHERE.get(app, (5000, None))
            if source:
                self.menu.select(source)
            self.menu.show_tab(base)
        return None

    @property
    def compass(self):
        if isinstance(self.foreground, Navigation) and self.foreground.fullscreen:
            return self.foreground
        return None

    def advance_compass(self):
        """Guest time for the Compass, only while it is in front."""
        compass = self.compass
        return bool(compass and compass.advance(self.now()))

    @property
    def station(self):
        """The audible station for the Mac receiver, whichever application shows."""
        return self.av.station if self.av else None

    @property
    def levels(self):
        return self.av.levels if self.av else (0, 0, 0, 0)

    def system_unit(self, notices):
        """The one CarConditioner, for this window and as the router's keyboard."""
        if SystemMenu in self.failed:
            raise GuestError(self.failed[SystemMenu])
        unit = self._app(SystemMenu, menu=self.menu, fixed_time=self.fixed_time, notices=notices)
        unit.background = self._background
        return unit

    def _background(self, elapsed_ms):
        self.hmi.background(elapsed_ms)

    def _system(self):
        if SystemMenu in self.failed:
            return None
        return self.guard(SystemMenu, lambda: self.hmi.router.load(SYSTEM))

    @property
    def fullscreen(self):
        return isinstance(self.foreground, (Navigation, SystemMenu)) and self.foreground.fullscreen

    @property
    def _dialog(self):
        return self.system if self.system and self.system.notice else self.foreground

    @property
    def panel(self):
        if self.hmi.active:
            return self.hmi.panel
        return self._dialog.panel if self._dialog not in (None, self.hmi) else None

    @property
    def columns(self):
        if isinstance(self._dialog, Navigation) and not self.hmi.active:
            return self._dialog.columns
        return (self.panel,)

    @property
    def night(self):
        return bool(self.system and self.system.night)

    def format_time(self, text):
        if not self.system or not self.system.twelve_hour:
            return text, ""
        hour = int(text[:2])
        return f"{hour % 12 or 12:02d}{text[2:]}", self.resources.text("ccn", 479 + (hour >= 12))

    @property
    def sleeping(self):
        return bool(self.system and self.system.sleeping)

    def wake(self):
        self.guard(SystemMenu, lambda: self.system.key(1))

    @property
    def brightness(self):
        return self.system.brightness if self.system else 1.0

    def clock(self):
        return self.now().strftime("%H:%M")

    def open(self, index):
        self.foreground.dispatch(index)

    def move(self, delta):
        self._dialog.move(delta)

    def number(self, digit, save):
        return isinstance(self._dialog, Navigation) and self._dialog.number(digit, save)

    @property
    def typing(self):
        """2 while an original keyboard takes letters and spaces, else False."""
        keyboard = self.foreground is self.hmi and not self.hmi.active
        return 2 if keyboard and self.hmi.typing else False

    def rotate(self, delta):
        if self.compass:
            return self.compass.body(19 if delta > 0 else 18)
        if isinstance(self._dialog, Navigation) and self._dialog.editing:
            self._dialog.rotate(delta)
            return True
        return False

    def adjust(self, delta):
        return self._dialog.adjust(delta)

    def enter(self):
        self.pick(self.panel.cursor)

    def pick(self, index):
        if 0 <= index < len(self.panel.rows) and self.panel.rows[index].enabled:
            self._dialog.pick(index)

    def back(self):
        self._dialog.back()

    def home(self):
        # Not `_dialog`: a notice of another program must not bring System up behind this one.
        if self.foreground not in (None, self.hmi):
            self.foreground.home()

    def favourite(self):
        if self.hmi.active:  # the notice has to be answered first
            return None
        self.home()
        system = self._system()
        if not system:
            return None
        action, route = self.guard(SystemMenu, system.favourite) or (None, None)
        if route in INSTRUMENTS:
            self._show_system()
            self.guard(SystemMenu, lambda: system.show_fullscreen(route))
            return 5000
        if action == 1:  # Display on/off
            self.guard(SystemMenu, system.switch_off)
        elif action == 5:  # Map, with no route data attached
            return 1000
        elif action == 17:  # Traffic announcements, also with the program hidden
            if self.av:
                self.guard(AVMenu, self.av.announcements)
        elif action is not None:
            self.guard(SystemMenu, system.unavailable)
        return None

    @property
    def system_input(self):
        unit = self.system
        return unit if unit and self.foreground is unit else None

    @property
    def hmi_input(self):
        """Input is the programs': their tab is in front, or a notice is open."""
        return self.foreground is self.hmi or self.hmi.active

    @property
    def av_input(self):
        return self.av if self.av and self.foreground is self.av else None

    def body(self, key):
        return bool(self.foreground and self.foreground.body(key))
