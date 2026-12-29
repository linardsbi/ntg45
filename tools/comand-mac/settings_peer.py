"""HMI Manager's side of the system settings: profile relay, language notice and data transfer.

The guest owns every setting. This peer sends back what the guest asked to broadcast, answers
the language notice it shows, and keeps the simulated SD and USB contents in memory.
"""

import struct

from ipi import NOTIFY, REQUEST
from machine import GuestError
from unit import SYSTEM_PARAMETERS

PROFILE, NOTICE = 0xA0F, 0xA0D  # message kinds: a changed system profile, show or close a notice
IMPORT, EXPORT = 0x25000000, 0x25000001  # commands: transfer from or to a device
ASSIGN_FAVOURITE = 0x107
PROFILE_REPLY, NOTICE_CLOSED = 0xF0, 0x101  # screen commands of the program
MONITOR_DAY_NIGHT = 64  # slot of the program's IPI client
LANGUAGE_NOTICE = 0xF11
DEVICES = (1, 2)  # memory card, USB
SETTINGS_CATEGORY = 32  # the one transfer category that is kept here
# A profile is 256 parameter bytes, one extension flag and 256 bytes of the extension object.
PARAMETERS, SIZE = 256, 516
DESIGN, NIGHT = 6, 2  # parameter offset and value
NOTICE_HEADER = struct.Struct("<IHBBI")  # pid, observer, show, flags, tag
# Results of a transfer, as HMI Manager display requests.
EXPORTED, PARTLY_EXPORTED, NOT_EXPORTED = 0xF48, 0xF4B, 0xF47
IMPORTED, PARTLY_IMPORTED, NOTHING_IMPORTED = 0xF45, 0xF4A, 0xF44


def notice_argument(body):
    """The sized text of a notice request, checked before the guest decodes it.

    After the header and three more bytes come a count of UTF-16 units, its NUL included, and
    the units. HMI Manager's decoder reads this one text; a notice without one sends only the NUL.
    """
    if len(body) < 19 or len(body) != 19 + 2 * struct.unpack_from("<I", body, 15)[0]:
        raise GuestError(f"notice of {len(body)} bytes")
    return body[19:].decode("utf-16le", "replace").removesuffix("\0")


class SettingsPeer:
    """Register on a `Program` whose HMI Manager is open, then call `initial` before the
    first system parameters.

    `favourite` is the last assignment record the program sent, None before the first. An
    import restores it here, for the peer that serves the favourite key. The program reads
    its assignment only as it starts (no live message is known), so an export also keeps the
    unit's backup sector, and a successful import leaves that in `restored` for the
    replacement unit (`SystemMenu.restored`).

    `on_notice(pid, observer, show, flags, tag, body)` receives every notice but the language one,
    `on_transfer_result(tag)` the message the user should see after a transfer.
    `on_import(settings)` distributes an imported profile where HMI Manager runs; without it the
    program is given the profile directly."""

    on_notice = on_transfer_result = on_import = None

    def __init__(self, unit):
        self.unit = unit
        self.settings = self.favourite = self.restored = None
        self.storage = {}  # device: (settings, favourite, backup sector)
        self._notice = None  # the open language notice
        self._night = False
        p = unit.process
        self._raw, self._event = p.alloc(4 + SIZE), p.alloc(292)
        handlers = unit.peer.handlers
        own = {
            (PROFILE, None): self._profile,
            (NOTICE, None): self._show_notice,
            (REQUEST, IMPORT): self._transfer,
            (REQUEST, EXPORT): self._transfer,
            (NOTIFY, ASSIGN_FAVOURITE): self._assign,
        }
        if taken := own.keys() & handlers.keys():
            raise ValueError(f"settings handlers already registered: {taken}")
        handlers.update(own)

    def initial(self, params, extra):
        """Keep the settings the program starts with: its parameters and extension object."""
        read = self.unit.process.read
        self.settings = read(params, PARAMETERS) + struct.pack("<I", 1) + read(extra + 4, 256)

    def resume(self, settings, storage):
        """Carry the profile and both devices' contents over to a restarted unit."""
        self.settings, self.storage = settings, storage
        self._relay(settings)

    # --- profile and language ---

    def keep(self, body):
        """Record a profile as the settings an export takes. Answering it is the caller's."""
        if len(body) != SIZE or struct.unpack_from("<I", body, PARAMETERS)[0] != 1:
            raise GuestError("unexpected system profile")
        self.settings = bytes(body)

    def _profile(self, message):
        self.keep(message.payload)
        self._relay(self.settings)

    def _relay(self, body):
        """Give a profile to the program, as the answer it waits for or as a broadcast."""
        unit, p = self.unit, self.unit.process
        library = p.modules["ipi.dll"]
        p.put(self._raw, struct.pack("<I", PROFILE) + body)
        # The program's own parser builds the extension object, with its table of methods.
        if p.call(library.address(169), self._event, self._raw) != self._event:
            raise GuestError("system profile parser")
        try:
            params, extra = struct.unpack("<II", p.read(self._event + 284, 8))
            if params != self._event + 28 or not extra:
                raise GuestError("parsed system profile")
            if self._notice:
                language = p.read(params + 3, 1)[0], p.read(extra + 0x92, 1)[0]
                unit.command(PROFILE_REPLY, struct.pack("<III", 0, *language))
            else:
                unit.send(SYSTEM_PARAMETERS, params, extra)
        finally:
            p.call(library.address(410), self._event)
        self._report_night(body)

    def _report_night(self, body):
        night = body[DESIGN] == NIGHT
        if night != self._night:
            self._night = night
            self.unit.send(MONITOR_DAY_NIGHT, int(night))

    def _show_notice(self, message):
        body = message.payload
        if len(body) < NOTICE_HEADER.size:
            raise GuestError("notice is cut short")
        pid, observer, show, flags, tag = NOTICE_HEADER.unpack_from(body)
        if tag != LANGUAGE_NOTICE:
            if self.on_notice:
                self.on_notice(pid, observer, show, flags, tag, body)
            return
        notice_argument(body)  # the language's name, of whatever length
        notice = pid, observer, flags, tag
        if show == 1 and not self._notice:
            self._notice = notice
        elif show == 0 and self._notice == notice:
            self._notice = None
            self.unit.peer.notice_reply(flags, tag, pid, observer)
            self.unit.command(NOTICE_CLOSED)
        else:
            raise GuestError(f"unexpected language notice, show {show}")

    # --- favourite and transfer ---

    def _assign(self, message):
        if len(message.payload) != 8:
            raise GuestError("unexpected favourite assignment")
        self.favourite = bytes(message.payload)

    def _transfer(self, message):
        """Acknowledged always; the result reaches the user as a display request."""
        device, categories = divmod(message.arg, 1 << 16)
        if device not in DEVICES:
            raise GuestError(f"unknown transfer device {device}")
        kept = categories & SETTINGS_CATEGORY
        alone = categories == SETTINGS_CATEGORY
        if message.code == EXPORT:
            if kept:
                if self.settings is None:
                    raise GuestError("export before the initial settings")
                sector = bytes(self.unit.sector)
                self.storage[device] = self.settings, self.favourite, sector
                result = EXPORTED if alone else PARTLY_EXPORTED
            else:
                result = NOT_EXPORTED
        elif kept and device in self.storage:
            self.settings, self.favourite, self.restored = self.storage[device]
            if self.on_import:
                self.on_import(self.settings)
                self._report_night(self.settings)
            else:
                self._relay(self.settings)
            result = IMPORTED if alone else PARTLY_IMPORTED
        else:
            result = NOTHING_IMPORTED
        if self.on_transfer_result:
            self.on_transfer_result(result)
        return True
