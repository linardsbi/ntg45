"""The notices a program asks HMI Manager to show, and System's Telephone application reply.

The questions, spinners and results are drawn up by the original HMI Manager's own dialog,
which runs in a second process with nothing else of that program. It keeps the buttons, the
default and the timer, and reports each result through its own IPI server. `Presenter` passes
that result on to the program that asked, and `Notices` adds what only CarConditioner needs.
Nothing is reset, and no setting is written here.
"""

import struct
from collections import namedtuple
from datetime import datetime

from ipi import NOTIFY, REQUEST, HMIManager
from machine import GuestError
from process import Process
from settings_peer import NOTICE, NOTICE_HEADER, notice_argument
from unit import BOOT_EVENTS, Program
from widgets import Panel, Row

RESET_QUESTIONS = (0xF21, 0xF22, 0xF23)  # two questions, then a timed message
SPINNER = 0xF26  # "Please wait..." while the Telephone switches Bluetooth
UNAVAILABLE = 0xF49  # "Function not possible at the moment"
REQUESTED = (*RESET_QUESTIONS, SPINNER)  # what CarConditioner asks for itself
RESTART = 0x82  # command: the program asks to be restarted after a reset
BLUETOOTH = 200  # command to the Telephone; `info` is 200 for off, 201 for on

# Button labels by dialog kind: the indices HMI Manager's own label function takes.
# Yes and no; yes and no; one button; none; Cancel; none, closed by Back; OK.
BUTTONS = {26: (3, 4), 19: (3, 4), 20: (1,), 12: (), 13: (2,), 14: (), 15: (1,)}

# HMIManager.exe: its main object, dialog base class and IPI server.
GRAPHICS, GRAPHICS_VTABLE, GRAPHICS_SIZE = 0xB4414, 0x26B9AC, 0x10B8
RECEIVER, SERVER, SERVER_VTABLE, SET_RECEIVER = 0x114A4, 0x12F5C, 0x24333C, 0x12F04
TAKE_REQUEST = 0xB2544  # what the main object does with a decoded notice request
DIALOG_VTABLE, PAINTER_VTABLE = 0x276D7C, 0x4046E710
DESCRIBE, KIND, LABEL, CURSOR = 0xBDB18, 0xBDBF0, 0xBE078, 0xC12EC
COMPLETE = 0xC2C50
REPLY = struct.Struct("<IBBIHI")  # message kind, show, flags, tag, token, result
REPLY_KIND = 0xA06
# What the dialog answered. `token` is the requester's own, from its request.
Reply = namedtuple("Reply", "show result token")
# The open notice and who asked for it; `program` is None for HMI Manager's own.
Asked = namedtuple("Asked", "tag program pid observer flags")
OWN_PID = 66  # the pid that CarConditioner's requests carry, and our observer reads
LIBRARIES = (  # of HMIManager.exe's imports, those its notice dialog needs
    "hmimanager.exe",
    "hmblib.dll",
    "graphicslib.dll",
    "fontlib.dll",
    "fontengine.dll",
    "coredll.dll",
    "nstandardlib.dll",
    "nsysteminfolib.dll",
    "ndevicelib.dll",
    "neventbaselib.dll",
    "nstoragelib.dll",
    "ccelib.dll",
    "ipi.dll",
    "applinelib.dll",
)


class Telephone(HMIManager):
    """The Telephone application's server. All it does is confirm a Bluetooth switch."""

    LIBRARY, CONSTRUCTOR = "ipi_telephone.dll", 15
    MUTEX = "NMSG_SYNC_ipi_Telephone_server"

    def __init__(self, process):
        super().__init__(process)
        self.handlers[REQUEST, BLUETOOTH] = self._switch

    @staticmethod
    def _switch(message):
        if message.info not in (200, 201) or message.payload:
            raise GuestError(f"unexpected Bluetooth request {message.info}")
        return True


def request(tag):
    """A notice request without text, in the form a program sends it."""
    header = NOTICE_HEADER.pack(OWN_PID, 0, 1, 0, tag)
    return struct.pack("<I", NOTICE) + header + bytes(3) + struct.pack("<IH", 1, 0)


class _Libraries:
    def __init__(self, image):
        self.module = image.module
        self.directory = set(image.directory).intersection(LIBRARIES)


class Controls(Program):
    """HMI Manager's notice dialog in its own process. Its main loop stays parked.

    One notice is open at a time. Once it closes, `press`, `tick` and `hide` return the
    dialog's replies as `Reply`: result 9 yes, 10 no, 8 cancelled, 7 the only button,
    6 dismissed, 5 expired, and 1 for both requests when the requester closes it."""

    def __init__(self, resources):
        self.resources = resources
        self.display, self.submissions = None, 0
        self.tag = self.message = None
        self.labels = ()
        image = resources.image
        self.process = Process(
            _Libraries(image), "hmimanager.exe", r"\Windows\HMIManager.exe", datetime.now()
        )
        try:
            self._files(image, resources)
            self._hardware()
            self._open()
        except BaseException:
            self.close()
            raise

    def _call_slot(self, obj, slot, *args):
        p = self.process
        return p.call(p.u32(p.u32(obj) + 4 * slot), obj, *args)

    def _make(self, address, size, what):
        obj = self.process.alloc(size)
        if self.process.call(address, obj) != obj:
            raise GuestError(f"HMI Manager {what}")
        return obj

    def _open(self):
        p = self.process
        for name in BOOT_EVENTS:
            p.create_event(name, manual=True)
            p.signal(name)
        p.boot()
        p.main.suspended = True
        self.graphics = g = self._make(GRAPHICS, GRAPHICS_SIZE, "main object")
        self._expect(g, GRAPHICS_VTABLE, "HMI main object")
        self._open_drivers()
        self.receiver = receiver = self._make(RECEIVER, 424, "message receiver")
        setup = p.create_thread(p.u32(p.u32(g) + 4), g)
        p.run(until=lambda: setup.done)
        self._call_slot(g, 27, receiver)
        self._call_slot(g, 11)  # load HMI.scrn
        p.run()
        self._call_slot(g, 10)  # create the dialogs
        self.dialog = p.u32(p.u32(g + 0xC4C) + 4 * 6)
        self._expect(self.dialog, DIALOG_VTABLE, "notice dialog")
        self._call_slot(self.dialog, 20)
        self.renderer = p.u32(g + 12)
        painter = p.u32(self.renderer + 4)
        self._expect(painter, PAINTER_VTABLE, "HMI painter")
        # The parked main loop would have started the painter, which frees list updates.
        p.create_thread(p.u32(p.u32(painter) + 4), painter)
        p.run()
        # The one font group of HMI.scrn. The dialog's lists measure their labels with it.
        table = p.u32(p.u32(self.renderer + 16) + 52)
        group = table + p.u32(table + 8)
        fonts = table + p.u32(table + 16) + p.u32(group + 4)
        self._call_slot(p.u32(g + 20), 2, p.u32(group), fonts)

        # The dialog answers through HMI's own server; an observer here reads the answers.
        server = self._make(SERVER, 512, "server")
        self._expect(server, SERVER_VTABLE, "HMI server")
        self._call_slot(server, 1)
        self._call_slot(server, 11, 245)
        self._call_slot(g, 28, server)
        p.call(SET_RECEIVER, server, receiver)
        p.run()
        client = p.alloc(512)
        if p.call(p.modules["ipi.dll"].address(106), client) != client:
            raise GuestError("HMI observer")
        self._call_slot(client, 1)
        if self._call_slot(client, 20):
            raise GuestError("HMI observer is not connected")
        p.run()
        self.replies = client + 28
        self.reply = p.alloc(REPLY.size + 8)
        self.out, self.event = p.alloc(32), p.alloc(44)

    def _flush(self):
        """Let the dialog's list updates reach the painter, and release its local events."""
        p = self.process
        p.call(p.modules["hmblib.dll"].address(1148), self.renderer)
        p.advance(50)
        pop = p.modules["nstandardlib.dll"].address(858)
        for offset in (16, 20, 24):
            while event := p.call(pop, p.u32(self.receiver + offset)):
                self._call_slot(event, 0, 1)

    def _replies(self):
        """Read what the dialog answered about the open notice."""
        p, out = self.process, self.reply
        library = p.modules["nstandardlib.dll"]
        replies = []
        while p.call(library.address(477), self.replies):
            size = REPLY.size
            if p.call(library.address(910), self.replies, out, size, out + size, 0):
                raise GuestError("HMI reply queue")
            kind, show, flags, tag, token, result = REPLY.unpack(p.read(out, size))
            if (kind, flags, tag) != (REPLY_KIND, self.flags, self.tag):
                raise GuestError(f"unexpected HMI reply {kind:#x} for {tag:#x}")
            replies.append(Reply(show, result, token))
        return replies

    def _closed(self):
        replies = self._replies()
        if not replies or self.process.u32(self.dialog + 172):
            raise GuestError(f"HMI notice {self.tag:#x} did not close")
        self.tag = self.message = None
        return replies

    def _take(self, packet):
        """Hand a request to the main object, decoded by HMI Manager's own IPI library.
        Returns the request's text."""
        argument = notice_argument(packet[4:])
        p, library = self.process, self.process.modules["ipi.dll"]
        buffer = p.alloc(len(packet))
        p.put(buffer, packet)
        if p.call(library.address(95), self.event, buffer) != self.event:
            raise GuestError("notice request decoder")
        try:
            p.call(TAKE_REQUEST, self.graphics, self.event)
        finally:
            p.call(library.address(383), self.event)
            p.free(buffer)
        return argument

    def show(self, packet):
        p, d, out = self.process, self.dialog, self.out
        _, _, _, flags, tag = NOTICE_HEADER.unpack_from(packet, 4)
        if self.tag is not None:
            raise GuestError(f"HMI notice {tag:#x} while {self.tag:#x} is open")
        outputs = (out + offset for offset in (0, 4, 12, 16, 20, 24, 28))
        if p.call(DESCRIBE, tag, *outputs) != 1:
            raise GuestError(f"unknown HMI display request {tag:#x}")
        _, message, _, _, style, _, _, _ = struct.unpack("<8I", p.read(out, 32))
        kind = p.call(KIND, style)
        if kind not in BUTTONS:
            raise GuestError(f"HMI notice {tag:#x} of unknown kind {kind}")
        self.box = p.u32(p.u32(d + 156) + 4 * (style - 1))
        argument = self._take(packet)
        if p.u32(d + 172) != 1:
            raise GuestError(f"HMI Manager did not take notice {tag:#x}")
        self.tag, self.flags = tag, flags
        self._call_slot(d, 40, 1)  # builds the buttons, selects the default, starts the timer
        self.message = self.resources.text("hmi", message)
        # One text fills one placeholder. How HMI Manager would share it between several, or
        # what it shows without one, is not known, so those stay as the resource has them.
        if argument and self.message.count("%s") == 1:
            self.message = self.message.replace("%s", argument)
        self.labels = tuple(self.resources.text("hmi", p.call(LABEL, i)) for i in BUTTONS[kind])
        self._flush()

    @property
    def cursor(self):
        value = self.process.call(CURSOR, self.box)
        return -1 if value == 0xFFFFFFFF else value

    def press(self, code):
        """The replies once the key closes the notice, or None."""
        self._call_slot(self.box, 25, 0, code, 0)
        self._flush()
        if not self.process.u32(self.dialog + 224):
            return None
        self.process.call(COMPLETE, self.dialog)
        self._flush()
        return self._closed()

    def tick(self, elapsed_ms):
        """The replies once the dialog's own timer runs out, or None."""
        p = self.process
        p.advance(elapsed_ms)
        timer = p.u32(self.dialog + 136)
        if not timer or not p.u32(timer + 24) or p.now < p.u32(timer + 4):
            return None
        self._call_slot(self.dialog, 42, 0)
        self._flush()
        return self._closed()

    def hide(self, packet):
        """Close on the requester's word, as for the spinner."""
        self._take(packet)
        self._flush()
        return self._closed()


class Presenter:
    """The open notice of one window, on one `Controls` that any of its programs can use.

    While `active`, keys and time go to `key` and `tick`. A program's replies reach it
    through its own `peer`, after which it runs until it is at rest."""

    def __init__(self, resources):
        self.resources = resources
        self.controls = None  # opened by the first notice
        self._asked = None

    @property
    def active(self):
        return self._asked is not None

    @property
    def message(self):
        return self.controls.message if self.active else None

    @property
    def panel(self):
        """What to draw, or None. A spinner or timed message may have no rows."""
        if not self.active:
            return None
        c = self.controls
        rows = tuple(Row(label) for label in c.labels)
        return Panel(rows, c.cursor, c.message, style="notice", width=650)

    def show(self, tag):
        """A notice of HMI Manager's own: a transfer result, or `UNAVAILABLE`."""
        self._open(request(tag), Asked(tag, None, None, None, None))

    def _open(self, packet, asked):
        if self.controls is None:
            self.controls = Controls(self.resources)
        self.controls.show(packet)
        self._asked = asked

    def request(self, program, pid, observer, show, flags, tag, body):
        """A program asks to show a notice, or to close the one it asked for."""
        packet = struct.pack("<I", NOTICE) + body
        asked = Asked(tag, program, pid, observer, flags)
        if show == 1:
            self._open(packet, asked)
        elif asked == self._asked:
            self._deliver(self.controls.hide(packet))

    def _deliver(self, replies):
        """Close the notice and forward the dialog's replies to whoever asked for it."""
        tag, program, pid, observer, flags = self._asked
        self._asked = None
        if program:
            for show, result, token in replies:
                program.peer.notice_reply(flags, tag, pid, observer, result, show, token)

    def _finish(self, replies):
        """Deliver replies from outside the program's own run, and let it react."""
        if replies is None:
            return
        program = self._asked.program
        self._deliver(replies)
        if program:
            program.process.run()
            program._settle(tick=True)

    def key(self, code):
        """Give a key to the open notice. False if there is none."""
        if not self.active:
            return False
        self._finish(self.controls.press(code))
        return True

    def tick(self, elapsed_ms):
        if self.active:
            self._finish(self.controls.tick(elapsed_ms))

    def close(self):
        if self.controls:
            self.controls.close()
            self.controls = None
        self._asked = None


class NoticeClient(Program):
    """A program that sends its notice requests directly to HMI Manager.

    The foreground client or System drives the shared dialog. Standalone programs
    own their presenter and release it along with the rest of the machine.
    """

    def __init__(self, image, resources, display, now, line_status, notices):
        self.notices = notices if notices is not None else Presenter(resources)
        self._own_notices = notices is None
        try:
            super().__init__(image, resources, display, now, line_status)
        except BaseException:
            if self._own_notices:
                self.notices.close()
            raise

    def _peers(self):
        self.peer.handlers[NOTICE, None] = self._notice

    def _notice(self, message):
        body = message.payload
        if len(body) < NOTICE_HEADER.size:
            raise GuestError("notice is cut short")
        self.notices.request(self, *NOTICE_HEADER.unpack_from(body), body)

    def key(self, code):
        """An open notice takes the key; the program does not see it."""
        self.peer.target = None
        if not self.notices.key(code):
            super().key(code)

    def tick(self, elapsed_ms, now=None):
        super().tick(elapsed_ms, now)
        self.notices.tick(elapsed_ms)

    def close(self):
        if self._own_notices:
            self.notices.close()
        super().close()


class Notices:
    """CarConditioner's notices. Construct at the end of its `_peers`.

    While `active`, give keys to `key` and time to `tick` as well as to the program, and stop
    any wait for the program to finish a key: it may be waiting for the person. `presenter`
    is shared with the window's other programs, and the caller closes it."""

    def __init__(self, unit, resources, presenter=None):
        self.unit = unit
        self.presenter, self._own = presenter or Presenter(resources), presenter is None
        self._reset = False
        unit.peer.attach(Telephone(unit.process))
        unit.peer.handlers[NOTIFY, RESTART] = self._restart
        unit.settings.on_notice = self._notice
        unit.settings.on_transfer_result = self.show

    @property
    def controls(self):
        return self.presenter.controls

    @property
    def active(self):
        return self.presenter.active

    @property
    def message(self):
        return self.presenter.message

    @property
    def panel(self):
        return self.presenter.panel

    @property
    def restart(self):
        """The program asked for a restart, and the message that says so has closed."""
        return self._reset and not self.active

    def show(self, tag):
        self.presenter.show(tag)

    def _notice(self, pid, observer, show, flags, tag, body):
        if tag in REQUESTED:  # others are left unanswered
            self.presenter.request(self.unit, pid, observer, show, flags, tag, body)

    def _restart(self, message):
        if message.info or message.payload:
            raise GuestError("unexpected restart request")
        self._reset = True  # nothing is reset here

    def key(self, code):
        return self.presenter.key(code)

    def tick(self, elapsed_ms):
        self.presenter.tick(elapsed_ms)

    def close(self):
        if self._own:
            self.presenter.close()
