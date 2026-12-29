"""The original Browser.exe (COMAND Online), offline: what its host and peers know about it.

`unit.py` runs it and plays its surroundings. The guest decodes its own artwork, builds its
cards and draws every screen. No network or data service is implemented; see `_version`.
The addresses below read the program, never change it.

The process is meant to stay alive: `show` another application's route to hide it and `show(ROOT)`
to bring it back. `target` is the screen of another application if a key asked for one, and `tab`
the application line's current tab. The pages of the sector the guest keeps its settings in stay
in the `bytearray` passed as `sector`, so a later process restores them.
"""

import struct
from datetime import datetime

import ce
import menu
from keyboard import KeyboardClient
from machine import GuestError
from peers import SECTOR, Backup
from settings_peer import MONITOR_DAY_NIGHT
from unit import BANK_BASE, SYSTEM_PARAMETERS, Bank
from volume import Volume

ROOTS = (r"hdd4\browser", r"hdd5\browser")  # where the guest keeps history and favourites
# HMI Manager translates the tab request to the application's root screen.
TAB, ROOT = 0x06000100, 0x06000000
BRW_DAT = 0x38E07C  # the four bytes naming the program's backup area
# The resource files the program opens by name, and how many the disc has.
PANELS, BACKDROP, ARTWORK = ("panel_", "mouse_loop_"), "back_browser_eu.gif", 140
# Guest objects, identified by their vtable.
HANDLER_VTABLE, UI_VTABLE, KEYS_VTABLE = 0x38462C, 0x38ABD4, 0x38D874
CONTROLLER_VTABLE, DATA_VTABLE, ROOT_VTABLE = 0x3985A4, 0x390870, 0x39DF4C
CARDS_VTABLE = 0x39519C


class Storage(Backup):
    """The guest's sector, plus the seekable log device. No log payload is kept or read."""

    def _answer(self, function, data):
        if (function, len(data)) == (11, 164):
            return bytes(4)  # an empty sector: the guest sets its defaults and commits them
        return super()._answer(function, data)

    def _is_log(self, handle):
        return getattr(self.process.objects.get(handle), "device", None) == "LGD1:"

    def _seek(self, handle, offset, high, method, *rest):
        if not self._is_log(handle):
            return super()._seek(handle, offset, high, method, *rest)
        if high or method:
            raise GuestError("unexpected log seek")
        self.process.objects[handle].position = offset
        return offset

    def _io(self, write, handle, buffer, count, done, *rest):
        if not self._is_log(handle):
            return super()._io(write, handle, buffer, count, done, *rest)
        p = self.process
        stream = p.objects[handle]
        if not write:  # a blank header
            if (stream.position, count) != (0, 32):
                raise GuestError("unexpected log read")
            p.fill(buffer, 0, count)
        stream.position += count
        if done:
            p.put32(done, count)
        return 1


class Browser(KeyboardClient):
    EXE = "browser.exe"
    PATH = "\\Windows\\Browser.exe"
    SERVER = "NMSG_WAIT_ipi_Browser_server"
    IPI = ("ipi_browser.dll", 1)
    BANK = Bank(48 << 20, BANK_BASE, 0, 48 << 20)  # the whole area, at its own address

    def __init__(
        self,
        image,
        resources,
        display=True,
        now=None,
        line_status=None,
        night=False,
        sector=None,
        volume=None,
        notices=None,
    ):
        """Boot to the carousel in the language of `resources`, by day unless `night`.

        `sector` is the backup area and `volume` the files the unit starts with and writes to,
        both empty by default. `notices` is the window's `Presenter`, which the caller closes."""
        if line_status is None:
            line_status = menu.line_status()
        self.sector = bytearray(SECTOR) if sector is None else sector
        self._settings = resources.language, night
        self.volume = Volume() if volume is None else volume
        super().__init__(
            image, resources, display, now or datetime.now(), line_status, notices
        )

    # --- surroundings ---

    def _files(self, image, resources):
        super()._files(image, resources)
        # The same 96-byte directory that `Resources` reads; the guest asks for its panel and
        # mouse loop graphics by pathname and decodes each PNG itself.
        blob = image.blob
        images = 0
        for name, start, size in ce.manifest(blob, image.origin):
            name = name.lower()
            if name == BACKDROP or name.startswith(PANELS) and name.endswith(".png"):
                self.process.add_file(
                    "\\disc on chip\\rdata\\" + name, memoryview(blob)[start : start + size]
                )
                images += 1
        ce.check(images == ARTWORK, "Browser graphics")

    def _backup(self):
        p = self.process
        Storage(p, self.sector, p.read(BRW_DAT, 4))

    def _peers(self):
        super()._peers()
        self.volume.attach(self.process, ROOTS)

    def _hardware(self):
        super()._hardware()
        p = self.process
        p.service("IsBadReadPtr", self._bad_read)
        # An unresolved CE import at its synthetic trap address. It only reports the library
        # version; no other import is served, so there is no data path.
        p.callbacks[p.externs["winsock.dll", "WSAStartup"]] = self._version

    def _version(self, requested, out, *_):
        if requested != 0x0101:
            raise GuestError(f"unexpected CE library version {requested:#x}")
        self.process.put(out, struct.pack("<HH", requested, requested))
        return 0

    # --- boot ---

    def _objects(self):
        p = self.process
        self.ui = p.u32(self.handler + 0x14C)
        self.keys = p.u32(self.ui + 8)
        self.controller = p.u32(self.ui + 0x3C)
        self.data = p.u32(self.controller + 0x90)
        self.root = p.u32(p.u32(self.controller + 0xB4)) - 0x323C
        for address, vtable, what in (
            (self.handler, HANDLER_VTABLE, "main handler"),
            (self.ui, UI_VTABLE, "UI"),
            (self.keys, KEYS_VTABLE, "key manager"),
            (self.controller, CONTROLLER_VTABLE, "controller"),
            (self.data, DATA_VTABLE, "data manager"),
            (self.root, ROOT_VTABLE, "root dialog"),
        ):
            self._expect(address, vtable, what)

    def _start(self):
        p = self.process
        language, night = self._settings
        initial = p.alloc(24)
        p.call(p.modules["ipi.dll"].address(183), initial)
        self.send(62, initial)
        self._parameters(language)
        self.command(149, struct.pack("<6I", *(1,) * 6))  # all six tabs
        self.command(0x103, arg=3)  # ignition on
        self._report_disk()
        self._settle(tick=True)
        self._expect(self.ui + 0xC78, 0x7F, "startup flags")
        self._expect(self.controller + 0x118, 1, "completed list")
        if night:
            self._send_night(night)
        self.show(ROOT)
        self.cards = p.u32(self.root + 0x32BC)
        self._expect(self.cards, CARDS_VTABLE, "carousel")
        if not self.submissions:
            raise GuestError("the carousel did not appear")

    def _parameters(self, language):
        p = self.process
        settings, extra = self._parameter_pair = p.alloc(256), p.alloc(260)
        p.put(settings + 3, bytes((language,)))
        p.put(settings + 8, b"\x0a")  # brightness
        p.put(settings + 31, b"\x01\x01")
        p.call(p.modules["ipi.dll"].address(317), extra)
        # 0x14 gives the six tab layout, 0x23 and 0x63 fit the browser and the globe.
        for offset, value in (
            (0x14, 1), (0x23, 1), (0x24, 1), (0x36, 2),
            (0x38, 1), (0x63, 1), (0x92, language),
        ):  # fmt: skip
            p.put(extra + offset, bytes((value,)))
        self.send(SYSTEM_PARAMETERS, settings, extra)

    def _report_disk(self):
        """NHDDStatEvent: the program counts four of these, the last with its disk ready."""
        p = self.process
        event = p.alloc(56)
        try:
            p.call(p.modules["ndevicelib.dll"].address(234), event)
            if p.read(event + 32, 1) != b"\x04":
                raise GuestError("unexpected disk status count")
            p.put(event + 37, b"\x01")
            for _ in range(4):
                self.device_event(56, 233, event + 4, 52)
        finally:
            p.free(event)

    # --- System's settings ---

    def _send_night(self, night):
        self.send(MONITOR_DAY_NIGHT, int(night))
        self._settle(tick=True)

    def apply_settings(self, language, night):
        """Take System's language number and night state. Call while hidden, before `show`."""
        old_language, old_night = self._settings
        self._settings = language, night
        if language != old_language:
            p = self.process
            settings, extra = self._parameter_pair
            p.put(settings + 3, bytes((language,)))
            p.put(extra + 0x92, bytes((language,)))
            self.send(SYSTEM_PARAMETERS, settings, extra)
            self._settle(tick=True)
        if night != old_night:
            self._send_night(night)

    # --- read-only state ---

    @property
    def focus(self):
        """The dialog's focus: 3 the carousel, 5 the footer, 4 the application line."""
        return self.process.u32(self.root + 0x3264)

    @property
    def depth(self):
        """1 the carousel, 2 the settings, 3 the automatic disconnect choices."""
        return self.process.u32(self.controller + 0x15C)

    @property
    def selection(self):
        """Index of the card in front."""
        return self.process.u32(self.cards + 64)

    @property
    def timeout(self):
        """Minutes before the unit disconnects by itself."""
        return self.process.u32(self.process.u32(self.data + 0x160) + 96)

    @property
    def tab(self):
        """The application line's current tab: 6000 for COMAND Online, 5000 for System."""
        return self.process.u16(self.process.u32(self.controller + 0xFC) + 0xBC0)

    @property
    def state(self):
        language, night = self._settings
        return {
            "language": language,
            "night": night,
            "focus": self.focus,
            "depth": self.depth,
            "selection": self.selection,
            "timeout": self.timeout,
            "tab": self.tab,
        }
