"""The original PIM.exe: its address book, editor and databases.

`unit.py` runs it and plays its surroundings. PIM creates its own SQLite files with the disc's
sqlite3.dll in a memory-only `Volume`, so the book starts empty and holds only what the guest
saved. Addresses here read the program, never change it.

`MediaPIM` has the card slots too. After `media.listen` it scans what is inserted, keeps what
it found in extended memory and imports from there into its own database.

It types with CarConditioner's keyboard through `keyboard.KeyboardClient`; notices go to HMI
Manager, and what it asks of Telephone waits in `telephone.queue` for `pim_link.Link`.

- `target`: another application's screen after a press that selected one.
"""

import struct
from datetime import datetime

from keyboard import KeyboardClient
from machine import GuestError
from menu import line_status as equipment
from peers import SECTOR, Backup
from pim_link import Media, TelephoneServer
from settings_peer import MONITOR_DAY_NIGHT
from unit import CHANGE_SCREEN, SYSTEM_PARAMETERS
from volume import Volume

# Guest objects, identified by their vtable.
HANDLER_VTABLE, KEYS_VTABLE, BOOK_VTABLE = 0xE04CC, 0xEFD34, 0xE7A54
CONTROL_VTABLE, PHONE_CONTROL_VTABLE = 0x1029B4, 0x10BDB4
PHONES_VTABLE = 0xE7A98
BOOK = 0x07000001  # the route of the program's own screen
PHONE_LIST = 0x07000101  # the route of the list behind Telephone's Name
BOOK_VIEW, EDITOR_VIEW = 0, 14
# The views of the phone list, which has its own control: list, menu, number's category, its
# editor and a number's details.
PHONE_VIEW, PHONE_MENU, PHONE_CATEGORY, PHONE_EDITOR, PHONE_DETAILS = 7, 5, 6, 0, 15
REDRAW = 100  # ms
ADDRESS_BOOK_ROOTS = tuple(
    root + "\\addressbook" for root in ("disc on chip", "ramdisk", "hdd4")
) + ("hdd4\\addressbook~~",)
EQUIPMENT = (0x16, 0x1D, 0x24, 0x38)  # bytes of the settings extension that fit hardware


class PIM(KeyboardClient):
    EXE = "pim.exe"
    PATH = r"\Windows\PIM.exe"
    SERVER = "NMSG_WAIT_ipi_PIM_server"
    IPI = ("ipi_pim.dll", 1)

    def __init__(
        self,
        image,
        resources,
        display=True,
        now=None,
        line_status=None,
        volume=None,
        sector=None,
        night=False,
        notices=None,
    ):
        """Boot to the address book in the language of `resources`.

        Pass the same `volume` and `sector` to a restarted program to keep its book."""
        self.volume = Volume() if volume is None else volume
        self.sector = bytearray(SECTOR) if sector is None else sector
        self._settings = resources.language, night
        status = equipment(selected=(2001, 3002, 4002)) if line_status is None else line_status
        super().__init__(image, resources, display, now or datetime.now(), status, notices)

    # --- peers ---

    def _backup(self):
        Backup(self.process, self.sector, b"PIM_")

    def _peers(self):
        super()._peers()
        self.volume.attach(self.process, ADDRESS_BOOK_ROOTS)
        self.telephone = TelephoneServer(self.process)
        self.peer.attach(self.telephone)

    # --- boot ---

    def _fitted(self):
        return EQUIPMENT

    def _objects(self):
        p = self.process
        self._expect(self.handler, HANDLER_VTABLE, "PIM handler")
        ui = p.u32(self.handler + 0x110)
        self.keys = p.u32(ui + 8)
        self._expect(self.keys, KEYS_VTABLE, "PIM key manager")
        self.book = p.u32(p.u32(self.handler + 0x114) + 0x74)
        self._expect(self.book, BOOK_VTABLE, "PIM address book")
        self.owner = p.u32(ui + 0xC54)
        self.control = p.u32(self.owner + 0x1FC)
        self._expect(self.control, CONTROL_VTABLE, "PIM view control")

    def _start(self):
        p = self.process
        ipi = p.modules["ipi.dll"]
        parameters, extra = self._parameter_pair = p.alloc(256), p.alloc(260)
        language = bytes((self._settings[0],))
        p.put(parameters + 3, language)
        p.put(parameters + 8, b"\x0a")  # brightness
        p.put(parameters + 31, b"\x01\x01")
        p.call(ipi.address(317), extra)
        for offset in self._fitted():
            p.put(extra + offset, b"\x01")
        p.put(extra + 0x36, b"\x04")
        p.put(extra + 0x92, language)
        initial = p.alloc(24)
        p.call(ipi.address(183), initial)
        self.send(62, initial)
        self.send(SYSTEM_PARAMETERS, parameters, extra)
        self.command(149, struct.pack("<6I", *(1,) * 6))  # all six tabs
        self.command(202, arg=21)  # lights the Tel tab
        self.device_event(56, 234)  # NHDDStatEvent: the database thread may start
        self.tick(50)
        # One byte each for the disk, slot 62, slot 70, boot, commands 149 and 202.
        if p.read(self.owner + 0x1F1, 6) != bytes([1]) * 6 or not self.view(BOOK_VIEW):
            raise GuestError("PIM did not become ready")
        if self._settings[1]:
            self.send(MONITOR_DAY_NIGHT, 1)
        self.show(BOOK)
        self._settle(tick=True)
        if not self.submissions:
            raise GuestError("PIM did not appear")

    # --- System's settings and the screen ---

    def apply_settings(self, language, night):
        """Take System's language number and night state. Call while hidden, before `show`."""
        old_language, old_night = self._settings
        if (language, night) == self._settings:
            return
        self._settings = language, night
        p = self.process
        if language != old_language:
            parameters, extra = self._parameter_pair
            p.put(parameters + 3, bytes((language,)))
            p.put(extra + 0x92, bytes((language,)))
            self.send(SYSTEM_PARAMETERS, parameters, extra)
        if night != old_night:
            self.send(MONITOR_DAY_NIGHT, int(night))
        self._settle(tick=True)
        self.tick(REDRAW)  # text in a new language is redrawn by a timer of the program's

    def hide(self, route=BOOK):
        """Take `route` off the display."""
        self.send(CHANGE_SCREEN, 0, route, 0, 0, 0, 0, 0)
        self._settle(tick=True)

    # --- read-only state ---

    def view(self, index):
        return self._view(self.control, index)

    def _view(self, control, index):
        p = self.process
        return p.u32(p.u32(control + 0x90) + 4 * index)

    def _open_views(self, control):
        p = self.process
        layer = p.u32(p.u32(control + 0xA4))
        return [p.u32(p.u32(layer + 12) + 4 * i) for i in range(p.u32(layer + 8))]

    @property
    def stack(self):
        """The open views, the address book first."""
        return self._open_views(self.control)

    @property
    def phone_control(self):
        control = self.process.u32(self.owner + 0x200)
        self._expect(control, PHONE_CONTROL_VTABLE, "PIM phone control")
        return control

    def phone_view(self, index):
        return self._view(self.phone_control, index)

    @property
    def phone_stack(self):
        """The open views of the phone list, the list first."""
        return self._open_views(self.phone_control)

    @property
    def editor_finished(self):
        """OK saves without a keyboard-close request. Wait for the result notice first."""
        if self.stack[-1:] == [EDITOR_VIEW]:
            editor = self.view(EDITOR_VIEW)
        elif self.phone_stack[-1:] == [PHONE_EDITOR]:
            editor = self.phone_view(PHONE_EDITOR)
        else:
            return False
        return self.process.u32(editor + 0x424) == 10

    @property
    def ready_book(self):
        return self.process.u32(self.view(BOOK_VIEW) + 0x32A0) == 2

    @property
    def records(self):
        """The entries of the phone list, which the book's entries with a number share."""
        p = self.process
        phones = p.u32(p.u32(self.handler + 0x114) + 0x7C)
        self._expect(phones, PHONES_VTABLE, "PIM phone list")
        return [p.u32(phones + 8 + 4 * i) for i in range(p.u32(phones + 4))]

    @property
    def names(self):
        """The surnames in the book, in the program's order."""
        p = self.process
        return [
            p.wide(p.u32(p.u32(self.book + 8 + 4 * i) + 0x1C)) for i in range(p.u32(self.book + 4))
        ]


class MediaPIM(Media, PIM):
    """PIM with removable media. Call `media.listen` with it once it has booted."""
