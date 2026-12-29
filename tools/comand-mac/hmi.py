"""HMI Manager's part between the original programs: screens, keyboard and notices.

A `Router` has one program in front, one CarConditioner that also serves as the keyboard of PIM
and Online, one notice presenter and their memory-only storage. It passes on what one program asks
of another, between Telephone and PIM through a `pim_link.Link`, and writes no guest state. It is
synchronous and belongs to one thread at a time.

With `media`, a `media.Removable` the caller keeps, PIM reads its SD card and USB stick and
Telephone learns of them from PIM. PIM starts behind Telephone once a medium is in. After
`media.toggle`, the next `key` or `tick` passes on what PIM makes of it.

Use it like this:

- `load(app)` boots a program without showing it; `enter(app)` shows it. Apps are `TELEPHONE`,
  `BROWSER`, `ADDRESS_BOOK` and `SYSTEM`. `shown` is the screen route on display: an app's root
  screen, or `PHONE_LIST`, PIM's list behind Telephone's Name, while `app` is `ADDRESS_BOOK`.
- `key` and `tick` take the input. Keys go to an open notice, else the keyboard, else the program
  in front.
- Draw `frames` bottom to top (the keyboard frame is opaque in its lowest rows only), then
  `panel` over them.
- `target` is a screen a program selected that is not the router's (audio, video or navigation).
  Call `leave` before showing it.

`system(notices=presenter)` makes or returns the CarConditioner. It is asked on each use, so a
window that owns one can replace it; the router never closes it. Without it the router boots its
own.

After a `GuestError` close the router and build a new one with the same `volume` and `sectors`;
replace a System that had the keyboard open too.
"""

import struct
from collections import Counter, deque
from datetime import datetime

from browser import ROOT as BROWSER_ROOT
from browser import Browser
from ccn import ROOT_SCREEN, CarConditioner
from ipi import NOTIFY, replies
from keyboard import REFRESH
from machine import GuestError
from media import SD, USB
from menu import line_status as equipment
from notices import Presenter
from peers import SECTOR
from pim import BOOK, PHONE_LIST, PIM, MediaPIM
from pim_link import Link
from telephone import TELEPHONE as DIAL
from telephone import MediaTelephone, Telephone
from unit import CHANGE_SCREEN, KEYS, Program
from volume import Volume

TELEPHONE, BROWSER, ADDRESS_BOOK, SYSTEM = 5, 6, 7, 9  # the high byte of a screen route
SCREENS = {TELEPHONE: DIAL, BROWSER: BROWSER_ROOT, ADDRESS_BOOK: BOOK, SYSTEM: ROOT_SCREEN}
# Screens the programs were seen to ask for, and the screen shown for each. PIM rejects
# 0x07000400 itself. The high byte of a shown screen is its program.
ROUTES = {
    0x05000001: DIAL,  # Back from PIM's phone list
    0x05000100: DIAL,  # the Telephone tab of System and Online
    0x05000009: DIAL,  # PIM's Telephone menu item
    0x06000100: BROWSER_ROOT,  # the Online tab
    PHONE_LIST: PHONE_LIST,  # what PIM asks for when Telephone's Name asks it
    0x07000400: BOOK,  # Telephone's and PIM's Address book menu item
    0x09000100: ROOT_SCREEN,  # the System tab
}
EXTERNAL = (2, 3)  # navigation and AV, which the window runs
# CarConditioner's keyboard: screen, commands to IPI slot 14 and its messages.
KEYBOARD, OPEN, CLOSE, CLOSED = 0x09040003, 105, 106, 107
EVENT, STOP, VISIBLE = 123, 0xA0C, 157  # `info` 0 of the last hides the keyboard
BACK = 6  # the `info` of the keyboard event for Back
LIMIT = 32  # relays one input may cause


class Router:
    def __init__(
        self,
        resources,
        system=None,
        line_status=None,
        now=None,
        volume=None,
        sectors=None,
        media=None,
    ):
        """`line_status` is the application line of every program the router boots, `now` their
        clock. `volume` and `sectors` hold what PIM and Online saved. Without `media`, the
        programs have no card slots."""
        self.resources = resources
        self.media = media
        self.line_status = equipment() if line_status is None else line_status
        self.now = now
        self.volume = Volume() if volume is None else volume
        self.sectors = sectors or {app: bytearray(SECTOR) for app in (ADDRESS_BOOK, BROWSER)}
        self.presenter = Presenter(resources)
        self.app = self.shown = self.target = None
        self._link = Link(lambda: self.phone, self._book)
        self.crossings = Counter()  # relays by name
        self._system = system
        self._programs = {}
        self._queue = deque()  # what one program asked of another, oldest first
        self._hooked = None  # the CarConditioner that reports to us
        self._stopped = []  # its requests to close the keyboard
        self._keyboard = None  # CarConditioner, while the keyboard is open
        self._client = self._origin = None  # who opened it, and its observer
        self._visible = False  # hidden, the program's own form takes the keys
        self._back = False  # Back was pressed on the keyboard

    def close(self):
        for program in self._programs.values():
            program.close()
        self._programs.clear()
        self.presenter.close()
        self._queue.clear()
        self._link.close()
        self.app = self.shown = self._keyboard = self._client = self._hooked = None
        self._back = False

    # --- programs ---

    @property
    def phone(self):
        """Telephone if it has been booted, else None."""
        return self._programs.get(TELEPHONE)

    def _book(self, boot=False):
        return self._program(ADDRESS_BOOK) if boot else self._programs.get(ADDRESS_BOOK)

    def load(self, app):
        """The program, booted if need be."""
        booted = app not in self._programs
        unit = self._program(app)
        if booted and app in (TELEPHONE, ADDRESS_BOOK):
            self._exchange()
        return unit

    def _program(self, app):
        """`load` without passing anything between the programs."""
        if app == SYSTEM and self._system:
            unit = self._system(notices=self.presenter)
        elif app in self._programs:
            unit = self._programs[app]
        else:
            unit = self._programs[app] = self._boot(app)
            self._hide(unit, SCREENS[app])  # a program shows itself at boot; `enter` shows it
            if app == ADDRESS_BOOK and self.media:
                self.media.listen(unit)  # Telephone learns of the media from what PIM shares
            if app == TELEPHONE:
                self._start_book()
        if app == SYSTEM and unit is not self._hooked:
            unit.peer.handlers[NOTIFY, EVENT] = self._event
            unit.peer.handlers[STOP, None] = self._stopped.append
            unit.peer.handlers[NOTIFY, VISIBLE] = self._show_keyboard
            self._hooked = unit
        return unit

    def _start_book(self):
        """Boot PIM behind a Telephone that cannot otherwise show what there is: a book saved
        before, which would look empty, or a medium, which only PIM reads."""
        if not self.phone or ADDRESS_BOOK in self._programs:
            return
        inserted = self.media and (self.media.present(SD) or self.media.present(USB))
        if inserted or any(f.endswith("pimdb_common.db") for f in self.volume.files):
            self._program(ADDRESS_BOOK)

    def _boot(self, app):
        if app in (ADDRESS_BOOK, BROWSER):
            program = self._typist(app)
            program.on_ask = lambda kind, message: self._push(kind, (program, message))
            return program
        image, resources = self.resources.image, self.resources
        now, status = self.now or datetime.now(), self.line_status
        if app == TELEPHONE:
            options = {"notices": self.presenter}
            if self.media:
                return MediaTelephone(self.media, image, resources, True, now, status, **options)
            return Telephone(image, resources, True, now, status, **options)
        if app == SYSTEM:
            return CarConditioner(
                image, resources, True, now, resources.language,
                line_status=status, notices=self.presenter,
            )  # fmt: skip
        raise GuestError(f"no program {app}")

    def _typist(self, app):
        image, resources = self.resources.image, self.resources
        now, status = self.now or datetime.now(), self.line_status
        options = {"volume": self.volume, "sector": self.sectors[app], "notices": self.presenter}
        if app == BROWSER:
            return Browser(image, resources, True, now, status, **options)
        if self.media:
            return MediaPIM(self.media, image, resources, True, now, status, **options)
        return PIM(image, resources, True, now, status, **options)

    @staticmethod
    def _hide(program, route):
        program.send(CHANGE_SCREEN, 0, route, 0, 0, 0, 0, 0)
        program._settle(tick=True)

    def leave(self):
        """Take the program in front off the display."""
        if self.app and not self._keyboard:
            self._hide(self.load(self.app), self.shown)
            self.app = self.shown = None

    def enter(self, app, route=None):
        """Show a program, at its root screen or at `route`. False while the keyboard is open:
        it has to be closed first."""
        if self._keyboard:
            return False
        self.target = None
        self.leave()  # PIM drops its views if shown twice, so every show follows a hide
        program = self.load(app)
        if app == SYSTEM:
            if hasattr(program, "home"):
                program.home()
            else:
                program.resume()
                program._settle(tick=True)
        else:
            self._apply_settings(program)
            program.show(route or SCREENS[app])
            program._settle(tick=True)
        program.peer.target = None
        self.app, self.shown = app, route or SCREENS[app]
        self._exchange()
        return True

    def _apply_settings(self, program):
        """Give a hidden program System's language and night state."""
        if self._hooked:
            system = self.load(SYSTEM)
            program.apply_settings(system.state["language"], system.night)

    # --- input ---

    def key(self, code):
        self.target = None
        if self.presenter.active and code == KEYS["back"]:
            self._back = False  # backing out of the question goes on editing
        if not self.presenter.key(code):
            typing = self._keyboard if self._visible else None
            (typing or self.load(self.app)).key(code)
        self._relay()

    def tick(self, elapsed_ms, now=None):
        if self.media:
            self._start_book()
        units = [self.load(self.app)] if self.app else []
        if self._keyboard:
            units.append(self._keyboard)
        for unit in units:
            Program.tick(unit, elapsed_ms, now)  # not the notices, which get the time once
        self.tick_hidden_phone(elapsed_ms, now)
        self.presenter.tick(elapsed_ms)
        self._relay()

    def tick_hidden_phone(self, elapsed_ms, now=None):
        """An inquiry runs to completion even if another tab covers the Telephone screen."""
        phone = self.phone
        if self.app != TELEPHONE and phone and phone.pending_inquiry:
            Program.tick(phone, elapsed_ms, now)

    # --- what is shown ---

    @property
    def program(self):
        return self.load(self.app) if self.app else None

    @property
    def frames(self):
        if not self.app:
            return ()
        under = (self.program.frame,)
        shown = self._keyboard and self._visible
        return under + (self._keyboard.frame,) if shown else under

    @property
    def panel(self):
        return self.presenter.panel

    @property
    def typing(self):
        return self._keyboard is not None

    # --- relays ---

    def _push(self, kind, asked):
        if len(self._queue) == LIMIT:
            raise GuestError("relays pile up")
        # The program waits for a refresh, so it goes before the keyboard's further events.
        (self._queue.appendleft if kind == "refresh" else self._queue.append)((kind, asked))

    def _event(self, message):
        self._push("event", message)

    def _show_keyboard(self, message):
        self._visible = message.info != 0

    def _relay(self):
        """Pass on everything asked, then follow the screen the program in front selected."""
        early = []  # field commands that came before the keyboard was open
        for _ in range(LIMIT + 1):
            if self._queue:
                kind, asked = self._queue.popleft()
                if kind == "forward" and not self._keyboard:
                    early.append((kind, asked))
                    continue
                getattr(self, "_relay_" + kind)(asked)
                self.crossings[kind] += 1
                if kind == "keyboard":
                    self._queue.extendleft(reversed(early))
                    early.clear()
            elif (
                self._client
                and not self.presenter.active
                and (
                    self._back
                    or self._client.close_requested
                    or (self.app == ADDRESS_BOOK and self._client.editor_finished)
                )
            ):
                self._close_keyboard()
                self.crossings["keyboard closed"] += 1
            elif moved := self._link.step():
                self.crossings[moved] += 1
            else:
                break
        else:
            raise GuestError(f"more than {LIMIT} relays for one input")
        self._follow()

    def _exchange(self):
        """Pass on what Telephone and PIM have for each other, outside an input's relays."""
        for _ in range(LIMIT + 1):
            moved = self._link.step()
            if not moved:
                self._link.screen = None  # only an input may change what is shown
                return
            self.crossings[moved] += 1
        raise GuestError(f"more than {LIMIT} messages between Telephone and PIM")

    def _follow(self):
        asked, self._link.screen = self._link.screen, None
        if not self.app or self._keyboard:
            return
        program = self.load(self.app)
        route = program.target
        program.peer.target = None
        # A screen one program asked for while answering the other comes first.
        if asked and ROUTES.get(asked) != self.shown:
            route = asked
        if not route:
            return
        app = route >> 24
        if app == self.app == SYSTEM:
            return  # System asks HMI Manager for its own instruments and shows them itself
        if route in ROUTES:
            self.crossings[f"screen {route:#010x}"] += 1
            self.enter(ROUTES[route] >> 24, ROUTES[route])
        elif app in EXTERNAL:
            self.target = route
        else:
            raise GuestError(f"no relay for screen {route:#010x}")

    def _relay_keyboard(self, asked):
        """A program asks for the keyboard. Its payload starts with the observer to answer."""
        program, message = asked
        if self._keyboard:
            raise GuestError("the keyboard is already open")
        keyboard = self.load(SYSTEM)
        self._hide(keyboard, ROOT_SCREEN)
        self._visible = True
        self._request(keyboard, OPEN, message.payload)
        if keyboard.target != KEYBOARD:
            raise GuestError(f"no keyboard screen, but {keyboard.target}")
        keyboard.show(KEYBOARD)
        Program.tick(keyboard, 80)
        self._keyboard, self._client, self._origin = keyboard, program, message.payload[:6]

    def _relay_event(self, message):
        """A key of the keyboard, for the program that opened it."""
        if not self._keyboard:
            raise GuestError("keyboard event without an open keyboard")
        self._client.keyboard_event(message.code, message.info, message.payload)
        self._back |= message.info == BACK  # PIM leaves closing to HMI Manager

    def _relay_refresh(self, asked):
        """The program changes the open keyboard and waits for CarConditioner's answer."""
        program, message = asked
        if (
            program is not self._client
            or message.code != REFRESH
            or struct.pack("<IH", message.pid, message.observer) != self._origin
        ):
            raise GuestError(f"unexpected keyboard refresh {message.code:#x}")
        self._request(self._keyboard, REFRESH, self._origin + message.payload)
        if self._response(self._keyboard, REFRESH, 0):
            raise GuestError("unexpected keyboard refresh answer")
        program.refreshed()

    def _relay_forward(self, asked):
        """A program tells the open keyboard about its field."""
        program, message = asked
        if program is self._client:
            keyboard = self._keyboard
            keyboard.command(message.code, message.payload, arg=message.info, b=message.arg)
            keyboard._settle(tick=True)
            Program.tick(keyboard, 80)

    def _relay_close(self, asked):
        """Only noted by the program; the keyboard closes once no notice is open."""
        if asked[0] is not self._client:
            raise GuestError("close without an open keyboard")

    def _close_keyboard(self):
        keyboard, client = self._keyboard, self._client
        self._stopped.clear()
        self._request(keyboard, CLOSE)
        if [m.payload for m in self._stopped] != [struct.pack("<I", KEYBOARD)]:
            raise GuestError("the keyboard did not ask to close")
        self._hide(keyboard, KEYBOARD)
        answer = self._response(keyboard, CLOSE, CLOSED)
        self._keyboard = self._client = None
        self._back = False
        client.finish(self._origin, answer)

    @staticmethod
    def _request(keyboard, code, payload=b""):
        p = keyboard.process
        source = p.alloc(len(payload)) if payload else 0
        try:
            if source:
                p.put(source, payload)
            keyboard.send(14, code, 0, 0, 0, len(payload), source)
            keyboard._settle(tick=True)
        finally:
            if source:
                p.free(source)

    def _response(self, keyboard, code, result):
        """Read CarConditioner's answer to PIM from its client's observer queue."""
        answers = replies(keyboard.process, keyboard.client)
        if len(answers) != 1:
            raise GuestError(f"{len(answers)} answers to keyboard command {code:#x}")
        answer = answers[0]
        if (answer.code, answer.status, answer.data[:6]) != (code, result, self._origin):
            raise GuestError(f"unexpected answer to keyboard command {code:#x}")
        return answer.data[6:]
