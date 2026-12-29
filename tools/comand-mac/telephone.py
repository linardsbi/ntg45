"""The original Telephone.exe, unpaired: what its host and peers know about it.

`unit.py` runs it and plays its surroundings. The host plays the Bluetooth adapter, the object
store, the diagnosis service and an empty contacts store, all without a phone, contacts or
network. Addresses here read the program, never change it.

While hidden, `apply_settings` takes System's language and night state, and `bluetooth` its
Bluetooth switch. The keys reach the program through `key`, and `target` names another
application's screen after a press that selected one.

A device search asks HMI Manager for the search notice and the adapter for an inquiry. The
adapter finds nothing: after `INQUIRY_MS` of guest time it ends the inquiry with no device
records, unless the program cancels it first.

`MediaTelephone` has the card slots too. It reads no device report: what is on a medium comes
from PIM, and Telephone maps the folders and their part of extended memory itself.

With Bluetooth Audio fitted it also has AVUnit's server, whose notifications wait in `to_av`
for `AVUnit.connect`. Its requests to PIM wait in `pim.queue` for `pim_link.Link`.
"""

import struct
from collections import deque
from datetime import datetime

from av_sources import BT_AUDIO
from bluetooth import AV_READY, PROFILE, TO_PHONE, AVServer
from ipi import NOTIFY, replies
from machine import GuestError
from menu import line_status as equipment
from notices import NoticeClient
from peers import SECTOR, Backup, Mailbox, empty_store
from pim_link import Media, PIMServer
from settings_peer import MONITOR_DAY_NIGHT
from unit import SYSTEM_PARAMETERS

# Guest objects, identified by their vtable.
HANDLER_VTABLE, KEYS_VTABLE, MANAGER_VTABLE = 0x1D0BE4, 0x1DA17C, 0x1FC7E4
TELEPHONE = 0x05000001  # the route of the program's own screen
SEARCH_NOTICE, NOTHING_FOUND = 0x939, 0x92E
BLUETOOTH = 200  # slot 14 command; the second value is 200 for off and 201 for on
# Adapter functions that are acknowledged later by an event, with their request sizes.
ADAPTER = {
    0: 16, 1: 16, 4: 16, 5: 12, 6: 12, 9: 20, 10: 8, 15: 12, 16: 24,
    24: 44, 30: 12, 34: 8, 35: 92, 37: 12, 39: 12, 48: 12,
}  # fmt: skip
INQUIRY, CANCEL = 9, 10
INQUIRY_MS = 3000
# Ordinals in ndevicelib.dll.
INQUIRY_EVENT, ADAPTER_EVENT, POWER_EVENT, TELEPHONE_RESULT = 338, 348, 354, 576
FOR_AV = (213, 204, 216)  # notifications to AVUnit about Bluetooth
REDRAW = 100  # ms
BACKLOG = 16  # replies a single input may owe the program
EQUIPMENT = (0x14, 0x16, 0x1D, 0x24, 0x38)  # bytes of the settings extension that fit hardware


class TelephoneStore(Backup):
    """The blank backup sector of the Bluetooth manager, and no saved telephone data."""

    def __init__(self, process):
        super().__init__(process, bytearray(SECTOR), b"BTM_")

    def _answer(self, function, data):
        if function == 0 and data[:4] == b"TEL_":
            return empty_store(function, data)
        if (function, len(data)) == (11, 164):
            return bytes(4)
        return super()._answer(function, data)


class Telephone(NoticeClient):
    EXE = "telephone.exe"
    PATH = r"\Windows\Telephone.exe"
    SERVER = "NMSG_WAIT_ipi_Telephone_server"
    IPI = ("ipi_telephone.dll", 1)

    def __init__(self, image, resources, display=True, now=None, line_status=None, notices=None):
        """Boot to the telephone screen with Bluetooth on and no paired device.

        `notices` is the window's `Presenter`, which the caller closes. Without one the
        program gets its own. While it is `active`, its `panel` is drawn over the frame."""
        self._replies = deque()  # adapter acknowledgements the program has not had yet
        self.pending_inquiry = None  # the running inquiry request, as sent
        self._inquiry_ends = 0  # guest time
        self._completion = None  # the separate Telephone handler also replies by event
        # System's language and night state, as the program last got them.
        self._settings = resources.language, False
        status = equipment() if line_status is None else line_status
        self._bt_audio = BT_AUDIO in status
        # Notifications for AVUnit that no connected AVUnit has had yet.
        self.to_av = deque(maxlen=TO_PHONE)
        super().__init__(image, resources, display, now or datetime.now(), status, notices)

    # --- peers ---

    def _backup(self):
        # Without the blank BTM_ sector the program's own device list request fails and it
        # waits forever. Nothing is saved on it.
        TelephoneStore(self.process)

    def _peers(self):
        super()._peers()

        def no_objects(function, data):
            if (function, len(data)) != (0, 4):
                raise GuestError(f"unserved Bluetooth object call {function}, {len(data)} bytes")
            return bytes(4)

        def disconnected(function, data):
            if (function, len(data)) != (17, 9) or self._completion is not None:
                raise GuestError(f"unserved Telephone request {function}, {len(data)} bytes")
            # Ack the request now. A separate result (tag 42) frees the adapter for Update.
            observer, seq = struct.unpack_from("<II", data, 1)
            self._completion = struct.pack("<12xIIII172x", seq, 42, 0, observer)
            return struct.pack("<I", 1)

        av = AVServer(self.process)
        for code in FOR_AV:
            av.handlers[NOTIFY, code] = self.to_av.append
        self.peer.attach(av)
        self.pim = PIMServer(self.process)
        self.peer.attach(self.pim)
        Mailbox(self.process, "NBtObjectHandler", no_objects)
        Mailbox(self.process, "NTelephoneHandler", disconnected)
        Mailbox(self.process, "NMultiBluetoothHandler", self._adapter)
        Mailbox(self.process, "NDiagHandler", self._diagnosis)

    def _adapter(self, function, data):
        """Accept a request. It succeeds by a later event; an inquiry also ends by one."""
        if ADAPTER.get(function) != len(data):
            raise GuestError(f"unserved adapter function {function}, {len(data)} bytes")
        if len(self._replies) == BACKLOG:
            raise GuestError("the program does not take its adapter events")
        self._replies.append(data[:8] + struct.pack("<II", function, 0))
        if function == INQUIRY:
            self.pending_inquiry = bytes(data)
            self._inquiry_ends = self.process.now + INQUIRY_MS
        elif function == CANCEL:
            self.pending_inquiry = None
        return struct.pack("<I", 1)

    @staticmethod
    def _diagnosis(function, data):
        requests = (struct.pack("<3I", item, 0, 128) for item in (0x17000000, 0x17000100))
        if function != 1 or data not in requests:
            raise GuestError("unexpected diagnosis request")
        return struct.pack("<I132x", 1)  # success, an empty display string

    def _event(self, ordinal, data):
        p = self.process
        length = len(data)
        # NTelephoneResultEvent takes the returned byte count by address. The other
        # constructors take the input length by value.
        result = ordinal == TELEPHONE_RESULT
        address = p.alloc(length + 4 if result else length)
        try:
            p.put(address, data)
            self.device_event(length + 4, ordinal, address, address + length if result else length)
            if result and p.u32(address + length) != length:
                raise GuestError("incomplete Telephone result")
        finally:
            p.free(address)

    def _service(self):
        if self._completion:
            data, self._completion = self._completion, None
            self._event(TELEPHONE_RESULT, data)
            return True
        if not self._replies:
            return self._end_inquiry()
        for _ in range(BACKLOG):
            if not self._replies:
                return True
            # The program matches the two opaque words of the request. No device records.
            self._event(ADAPTER_EVENT, (bytes(12) + self._replies.popleft()).ljust(0xB60, b"\0"))
        raise GuestError("adapter replies do not stop")

    def _end_inquiry(self):
        """Once it is due, the end marker alone: no device was found."""
        request = self.pending_inquiry
        if not request or self.process.now < self._inquiry_ends:
            return False
        self.pending_inquiry = None
        self._event(INQUIRY_EVENT, bytes(12) + request[:8] + struct.pack("<I96x", 1))
        return True

    # --- boot ---

    def _fitted(self):
        return EQUIPMENT

    def _objects(self):
        p = self.process
        self._expect(self.handler, HANDLER_VTABLE, "Telephone handler")
        self.ui = p.u32(self.handler + 0x110)
        self.keys = p.u32(self.ui + 8)
        self._expect(self.keys, KEYS_VTABLE, "Telephone key manager")
        self.manager = p.u32(self.ui + 0x38)
        self._expect(self.manager, MANAGER_VTABLE, "Telephone view manager")

    def _start(self):
        p = self.process
        parameters, extra = self._parameter_pair = p.alloc(256), p.alloc(260)
        language = bytes((self._settings[0],))
        p.put(parameters + 3, language)
        p.put(parameters + 8, b"\x0a")  # brightness
        p.put(parameters + 31, b"\x01\x01")
        p.call(p.modules["ipi.dll"].address(317), extra)
        for offset in self._fitted():
            p.put(extra + offset, b"\x01")
        p.put(extra + 0x36, b"\x04")
        p.put(extra + 0x92, language)
        # The start parameters leave the Bluetooth system on; without them the footer is off.
        initial = p.alloc(24)
        p.call(p.modules["ipi.dll"].address(183), initial)
        self.send(62, initial)
        self.send(SYSTEM_PARAMETERS, parameters, extra)
        self.command(149, struct.pack("<6I", *(1,) * 6))  # all six tabs
        self.command(0x11A, struct.pack("<I124x", 3))  # AV application present
        if self._bt_audio:
            # What AVUnit sends at its start. Telephone only reports Bluetooth Audio ready
            # if it has this before the adapter's power events.
            self.command(PROFILE, AV_READY)
        for power in (0, 1):
            self._event(POWER_EVENT, struct.pack("<12xII", power, 0))
            self._service()
        self.show(TELEPHONE)
        self._settle(tick=True)
        if not self.submissions:
            raise GuestError("Telephone did not appear")

    # --- System's settings ---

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
        self.tick(REDRAW)  # the centre text is redrawn by a timer of the program's

    def bluetooth(self, on):
        """Take System's Bluetooth switch, the request it sends the Telephone application."""
        self.send(14, BLUETOOTH, 200 + bool(on), 0, 0, 0, 0)
        self._settle(tick=True)
        replies(self.process, self.client)  # System's confirmation, not for AVUnit


class MediaTelephone(Media, Telephone):
    """Telephone with removable media, whose folders it reads from what PIM shares."""
