"""The original HMIManager.exe as a process, with the programs it starts as its children.

HMI Manager decides which program is shown, runs the keyboard overlay and draws and answers the
notices. Each program is a process of its own, so a CE queue name means something else in each.
A sender holds a queue of the same name as the one it writes to, and the `Bridge` copies whole
packets across while every process is at rest. No packet is changed, dropped or made up, and
what HMI Manager sends to different queues arrives in the order it sent it.

A `Session` is synchronous and belongs to one thread. `equip` it once, `select` a tab, then give
it input with `key` and time with `tick`. After a `GuestError`, close it and build a new one.
It runs CarConditioner and PIM unless told otherwise. A program left in `lazy` has no process
until `start`, and what is sent to it waits. The session starts it itself before a screen of its
tab is asked for, when Bluetooth Audio is selected (Telephone), when Telephone asks PIM for
something, and before too much waits.

AVUnit (`Audio`) is eager. With it, AVUnit and HMI Manager each get the sub CPU's ready signal
once, after which HMI Manager chooses the first screen itself. `favourite` presses the button that
HMI Manager assigns, also to switching the display off: `dark` then holds until a key, which HMI
Manager keeps to itself. Without Navi the map favourite does nothing.

HMI Manager creates the application line, the statuses of the sources and tabs, and writes it
alone. Its programs see that line under the same names, not one of the host's.

Two programs that both run here talk through queues of each other's servers, which the Bridge
carries unchanged. PIM's address book is named memory that it shares with Telephone, copied by
`Mirror` before the packet that announces a change. A host stand-in serves a program's messages
only for a counterpart that is not run here.

What the host still does: stands in for the unit's equipment and sub CPUs, which keep the date
and time, gives HMI Manager the fitted equipment once, and picks the process a key goes to. Of a
program's messages to HMI Manager, `HOST_OWNED` stay with the host's device services. HMI Manager
changes the language of every program at once and waits for each participant to report: for the
voice equipment and the programs that do not run here, the host reports once HMI Manager has told
them the new profile. An imported profile is given to HMI Manager, which distributes it.
"""

import struct
from collections import Counter, deque
from datetime import datetime, timedelta
from types import SimpleNamespace

import hmi_hit
import menu
from av import EQUIPMENT_FLAGS, AVUnit
from av_sources import BT_AUDIO, DAB
from bluetooth import AV_READY
from bluetooth import PROFILE as AV_PROFILE
from browser import Browser
from ccn import (
    CLOCK_INTERVAL,
    HISTORY,
    PARKED,
    SUB_CPU_READY,
    SUB_CPU_TIME,
    TIME_REPLY,
    TIME_VALID,
    CarConditioner,
    consumption,
    equipment,
)
from hmi_display import SET_REGISTERS, WEIGHT_REGISTER, Overlay
from ipi import COMMAND, NOTIFY, REQUEST, START_SCREEN, TARGET
from machine import GuestError
from notices import RESTART
from peers import Monitor, SubCPU
from pim import PIM
from pim_link import BOOK_MAP, CHANGE, MEDIA_MAPS, PUBLISH, Media
from process import NO_HANDLE, Object
from settings_peer import (
    ASSIGN_FAVOURITE,
    EXPORT,
    IMPORT,
    PROFILE,
    PROFILE_REPLY,
)
from telephone import POWER_EVENT, Telephone
from unit import (
    BANK_BASE,
    BOOT_EVENTS,
    LINE_SHM,
    PAINTER_VTABLE,
    PHY2,
    REGISTER,
    Bank,
    Program,
)

MIB = 1 << 20
CAPACITY = 4096  # of an IPI queue's message
ROUNDS = 24  # passes of the bridge one step may take
HELD = 32  # packets after which a program that is not booted yet is started
# Routes HMI Manager has before its first screen, and the longest it takes to choose that.
NO_ROUTE, FIRST_SCREEN_TICKS = (0, 0xFFFFFFFF), 50
PLAYING_STEP = 250  # ms of the longest step while media plays, so that no report is skipped
# In the order of `Session.units`, which is also the order of equipment.
PIDS = {
    "hmimanager.exe": 0x51,
    "avunit.exe": 0xA6,
    "carconditioner.exe": 0x62,
    "pim.exe": 0x73,
    "telephone.exe": 0x84,
    "browser.exe": 0x95,
}
TABS = struct.pack("<6I", *(1,) * 6)
HOST_OWNED = {(NOTIFY, RESTART), (REQUEST, IMPORT), (REQUEST, EXPORT)}
# What CarConditioner reports about its keyboard: the screen it is, and whether it takes keys.
KEYBOARD, SHOWN, VISIBLE = 0x09040003, 0x102, 157
# HMI Manager's overlay over its programs: a show or hide with the route of the dark screen.
OVERLAY, DARK_SCREEN = 0x10A, 0x4000B
EVENT_SET = 3  # what the queue library does to the event of a queue it has written
# IPI slots of HMI Manager's public client: a route request with the arguments after it, and the
# system settings.
SELECT, SELECT_ARGUMENTS = 52, (0, 2, 0, 0, 0, 0, 0, 0, 9)
FAVOURITE_KEY = 59  # the first favourite button, whose assignment HMI Manager keeps
SETTINGS = 74
# What HMI Manager sends its programs when the settings change: a kind, then a profile body.
BROADCAST = struct.pack("<I", 0x116)
# The screen command a participant in a change of language reports with: the language, a status
# and its number.
REPORT, REPORT_BODY = 0x8D, struct.Struct("<BBI")
# CarConditioner's completion of a change, which it gives HMI Manager's `PROFILE_REPLY` of success.
COMPLETION, COMPLETED = 0xF5, struct.pack("<II", 0, 1)
VOICE = (21, 23)  # the numbers of the voice control equipment
# Offsets in a broadcast: the language of the parameters, of the extension, and its voice flag.
LANGUAGE, EXTENSION_LANGUAGE, VOICE_FITTED = 7, 260 + 0x92, 260 + 0x1F
# The calls HMI Manager makes to its sub CPU as it boots and as settings change, with the size of
# their argument. Each gets eight empty bytes, which is all that is known of the answers.
SUB_CPU_CALLS = (
    (0x8504, 0),
    (0xA50A, 1),
    (0x8602, 1),
    (0x8502, 1),
    (0x0206, 2),
    (0x9502, 2),
    (0x8505, 2),  # asked once ready
    (0xA105, 1),  # asked for the dark screen
)
# Monitor functions HMI Manager asks for once its sources are ready: their argument, and the size
# of the zeros or the word answered. The meaning of neither is known.
MONITOR_POLLS = {(35, b""): bytes(12), (34, struct.pack("<I", 1)): struct.pack("<I", 1),
                 (37, b""): struct.pack("<I", 1)}  # fmt: skip
# Settings extension bytes that AVUnit's own profile turns on beside the shared equipment: video
# input, LW and SW, DVD changer.
AV_FLAGS = (0x14, 0x22, 0x90, 0x91)
# The date and time entered by hand: HMI Manager passes it to the sub CPU, which later answers
# with the request's first three bytes and a result.
SET_TIME, SET_TIME_RESULT = 0xA201, 0xA282
ACCEPTED, REFUSED = 6, 21
TIME_ACCEPTED = 2  # the status of `TIME_REPLY`
LINE_RECORDS, SELECTED = 66, 3  # entries of the application line, the status of the chosen source
# IPI slot of HMI Manager's public client that shows a notice, and the reply its observer gets.
NOTICE_SLOT = 56
NOTICE_REPLY = struct.Struct("<IBBIHI")  # kind, show, flags, tag, token, result
REPLIED = 0xA06
# The programs whose own quit `Session.shutdown` asks for.
QUITTERS = ("carconditioner.exe", "pim.exe", "avunit.exe")
# HMIManager.exe: its handler, UI and notice dialog, and where its main loop waits.
HANDLER_VTABLE, UI_VTABLE, DIALOG_VTABLE = 0x243034, 0x26B9AC, 0x276D7C
MAIN_WAIT = 0x405F327E


def _queue_name(program):
    return program.SERVER.removeprefix("NMSG_WAIT_")


CCN_SERVER, PIM_SERVER = _queue_name(CarConditioner), _queue_name(PIM)
# Queue name: its number in a change of language. HMI Manager waits for each of them.
PARTICIPANTS = {
    CCN_SERVER: 0,
    "ipi_Navigation_server": 2,
    _queue_name(AVUnit): 3,
    "ipi_Diagnosis_server": 4,
    _queue_name(Telephone): 5,
    _queue_name(Browser): 6,
    PIM_SERVER: 7,
    "ipi_DataServer_server": 10,
    "ipi_Communicator_server": 11,
}


class SubClock:
    """The sub CPU's side of HMI Manager: the calls it acknowledges, and the date and time
    entered by hand. It owes each of those a `result`, or never answers if that is None."""

    result = ACCEPTED

    def __init__(self, process):
        peer = SubCPU(process)
        for command, size in SUB_CPU_CALLS:
            peer.handlers[command, size] = lambda _: bytes(8)
        peer.handlers[SET_TIME, 14] = self._set_time
        self.entered = None  # the date and time of the last request
        self._owed = None  # its first bytes, until `answer`

    def _set_time(self, data):
        self.entered, self._owed = datetime(*struct.unpack_from("<H5B", data, 6)), data[:3]
        return bytes(8)

    def answer(self):
        """The data of the result event that is due, or None."""
        owed, self._owed = self._owed, None
        return owed + bytes((self.result,)) if owed and self.result is not None else None


class Mirror:
    """Named memory of one writer in other processes' namespaces. Each reader keeps one mapping of
    each name, as CE shares one, so that changes take no new address space."""

    def __init__(self, writer):
        self.writer, self._views = writer, {}  # (reader, name): its mapping

    def read(self, name):
        p = self.writer
        source = p.objects.get(p.named.get(name))
        if not source or source.kind != "mapping" or not source.address:
            raise GuestError(name + " is not there")
        return p.read(source.address, source.size)

    def copy(self, reader, name, data=None, only_reader=False):
        """Bring `reader`'s mapping of `name` up to date with `data`, by default the writer's.
        With `only_reader` nothing but the writer may have changed it."""
        data = self.read(name) if data is None else data
        view = self._views.get((reader, name))
        if view is None:
            view = self._views[reader, name] = Object(
                "mapping", size=len(data), address=0, data=data
            )
            reader._handle(view, name)
        if view.size != len(data):
            raise GuestError(f"{name} is {view.size} bytes, not {len(data)}")
        if only_reader and view.data == data:
            return
        if view.address:
            if only_reader and reader.read(view.address, view.size) != view.data:
                raise GuestError(name + " was written by a reader")
            reader.put(view.address, data)
        view.data = data  # for a view it has yet to map


class HMIMonitor(Monitor):
    def _answer(self, function, arguments):
        if (function, arguments) not in MONITOR_POLLS:
            return super()._answer(function, arguments)
        self.calls.append(function)
        return MONITOR_POLLS[function, arguments]


class Line(Mirror):
    """HMI Manager's application line in its programs' namespaces, brought up to date as it
    releases the mutex after writing. It is the only writer."""

    MUTEX = LINE_SHM + "_pso"

    def __init__(self, process):
        super().__init__(process)
        self.readers = []  # processes of the programs
        process.service("ReleaseMutex", self._release)

    def bind(self, process):
        """Put the line into a program's namespace, before that program's first instruction."""
        owner = self.writer.objects.get(self.writer.named.get(self.MUTEX))
        if not owner or owner.owner:
            raise GuestError("the application line is not ready")
        self.copy(process, LINE_SHM)
        process._handle(Object("mutex", owner=0, count=0), self.MUTEX)
        self.readers.append(process)

    def _release(self, handle, *_):
        p = self.writer
        result = p._release_mutex(handle)
        if self.readers and handle == p.named.get(self.MUTEX) and not p.objects[handle].owner:
            self.publish()
        return result

    def status(self, source):
        """The status of an application or source on the line."""
        data = self.read(LINE_SHM)
        records = struct.iter_unpack("<HH", data[8 : 8 + 4 * LINE_RECORDS])
        return next((status for key, status in records if key == source), 0)

    def publish(self):
        data = self.read(LINE_SHM)
        for process in self.readers:
            self.copy(process, LINE_SHM, data, only_reader=True)


class Queue:
    """One end of an NStandardLib queue in one process, used as the IPI library uses it."""

    def __init__(self, process, name):
        self.process, self.name = process, name
        self._api = process.modules["nstandardlib.dll"].address
        self._queue, self._buffer = process.alloc(256), process.alloc(CAPACITY + 4)
        self._wait = None

    def _named(self, construct, open_, *args):
        p = self.process
        p.put_wide(self._buffer, self.name)
        if p.call(self._api(construct), self._queue) != self._queue:
            raise GuestError(self.name + " queue")
        if p.call(self._api(open_), self._queue, self._buffer, *args) != 1:
            raise GuestError(self.name + " queue did not open")
        return self

    def create(self):
        """A queue that stands here for another process's, to be read with `take`."""
        event = "NMSG_WAIT_" + self.name
        if event in self.process.named:
            raise GuestError(self.name + " queue exists already")
        self._named(79, 514, CAPACITY, 1)
        self._wait = self.process.named[event]
        return self

    @property
    def wait(self):
        """The event a writer sets, for a queue made by `create`."""
        return self._wait

    def open(self):
        """A queue of this process, to write into."""
        return self._named(75, 501)

    def take(self):
        p, size = self.process, self._buffer + CAPACITY
        # The auto-reset wait that the queue's reader would make.
        if not p._take(p._object(self._wait, "event"), p.host.id):
            return
        while p.call(self._api(477), self._queue):
            if p.call(self._api(910), self._queue, self._buffer, CAPACITY, size, 0):
                raise GuestError(self.name + " receive")
            length = p.u32(size)
            if not 4 <= length <= CAPACITY:
                raise GuestError(f"{self.name} message of {length} bytes")
            yield p.read(self._buffer, length)

    def send(self, packet):
        p = self.process
        p.put(self._buffer, packet)
        if p.call(self._api(968), self._queue, self._buffer, len(packet), 0):
            raise GuestError(self.name + " send")
        p.run()


class _Sends:
    """A process whose queue writes are noted in the order made, for the Bridge to keep."""

    def _note_sends(self):
        # The event of each queue written here, in the order written, until the bridge takes them.
        self.sent = []
        self.process.service("EventModify", self._modify_event)

    def _modify_event(self, handle, action, *args):
        if action == EVENT_SET:
            self.sent.append(handle)
        return self.process._event(handle, action, *args)


class _Outbox(deque):
    """What a program's own server took for HMI Manager, read like a `Queue`."""

    def take(self):
        while self:
            yield self.popleft()


class _Child(_Sends):
    """A program that HMI Manager started. Its requests go there, and HMI Manager gives it its
    parameters and screens, so it does not do that for itself; `equip` is the simulated equipment
    boot. `peers` are the queue names of the programs it writes to that run here."""

    PEERS = ()  # executables of the programs whose server it may write to
    STAND_INS = True  # whether it serves a counterpart that is not run here

    def __init__(
        self,
        image,
        resources,
        display=True,
        now=None,
        line_status=None,
        *,
        appline,
        peers=(),
        **options,
    ):
        self.outbox, self.shadows, self.peers = _Outbox(), {}, peers
        self.appline = appline
        super().__init__(
            image, resources, display=display, now=now, line_status=line_status, **options
        )

    def _application_line(self, status):
        """HMI Manager's line, whatever `status` says about the fitted sources."""
        self.appline.bind(self.process)

    def _hardware(self):
        self.process.pid = PIDS[self.EXE]
        super()._hardware()
        self._note_sends()

    def _peers(self):
        attach = self.peer.attach

        def stand_in(server):
            if self.STAND_INS and server.MUTEX.removeprefix("NMSG_SYNC_") not in self.peers:
                attach(server)

        self.peer.attach = stand_in
        super()._peers()
        for name in self.peers:
            self.shadows[name] = Queue(self.process, name).create()
        self.peer.forward = self._forward

    def _start(self):
        pass

    def prepare(self):
        """What it needs before the first delivery of HMI Manager's startup packets."""

    def signal_ready(self):
        """What it needs after that. Not `ready`, which is the program's own event."""

    def _forward(self, message, packet):
        key = message.kind, message.code
        if key in HOST_OWNED and key in self.peer.handlers:
            return False
        self.outbox.append(packet)
        return True

    def _initial(self):
        p = self.process
        initial = p.alloc(24)
        p.call(p.modules["ipi.dll"].address(183), initial)
        self.send(62, initial)


class Audio(_Child, AVUnit):
    """AVUnit, whose source the sub CPU ready signal lets HMI Manager switch to. `media` is the
    `media.Removable` of its SD card and USB stick."""

    TAB = 3
    PEERS = ("telephone.exe",)

    def _publish(self):
        """HMI Manager keeps the application line."""

    def prepare(self):
        self._parameters()  # HMI Manager's broadcasts need the source profile set first

    def equip(self):
        self._sub_cpu(0x8189, self._machine_status())
        self._sub_cpu(*self.tuner.state())
        self.device_event(56, 234)  # the hard disk is ready
        self._settle(tick=True)
        for event in self.tuner.snapshot():
            self._sub_cpu(*event)
        if DAB in self.sources:
            self._report_services()
        self._report_disk()

    def signal_ready(self):
        self._parameters()  # HMI Manager's broadcasts replaced it
        self._sub_cpu(SUB_CPU_READY, (0, 3))

    def announce_media(self):
        """The changer's startup report, without which folders wait 70 s for it, and then what
        the slots hold, now and from here on. Call once it has run a moment."""
        self.device_event(28, 134, 3, 0)
        self._settle(tick=True)
        self.media.listen(self)


class System(_Child, CarConditioner):
    TAB = 9  # the high byte of its screens' routes
    PEERS = ("pim.exe", "browser.exe", "telephone.exe")  # keyboard users and the telephone
    accepted = None  # a date and time the sub CPU has taken, to report

    def _forward(self, message, packet):
        if message.kind == PROFILE:
            self.settings.keep(message.payload)  # HMI Manager tells the programs
        elif (message.kind, message.code) == (NOTIFY, ASSIGN_FAVOURITE):
            self.settings.favourite = bytes(message.payload)  # for an export
        return super()._forward(message, packet)

    def equip(self):
        now, *_ = self._profile
        self.command(149, TABS)
        self.command(0x103, arg=3)  # ignition on: no warning
        self._sub_cpu(SUB_CPU_READY, (0, 3))
        self.update_time(now)  # and every ten seconds from then on
        self.report_readiness()
        self._sub_cpu(0xA982, consumption(HISTORY))  # dropped unless an instrument is fitted
        if self.extended:
            self._sub_cpu(0xA981, PARKED)

    def _report_time(self, time):
        """The sub CPU's report of the date and time. The program asks HMI Manager to set the
        clock and tells it of the time, and HMI Manager tells every program."""
        date = time.year - 2000, time.month, time.day
        self._sub_cpu(SUB_CPU_TIME, (*date, time.hour, time.minute, time.second, TIME_VALID))
        self._rest(True)
        self.local_time, self._reported_at = time, self.process.now

    def _service(self):
        now = self.process.now
        if self.accepted:
            time, self.accepted = self.accepted, None
        elif self.local_time and now - self._reported_at >= CLOCK_INTERVAL:
            time = self.local_time + timedelta(milliseconds=now - self._reported_at)
        else:
            return False
        self._report_time(time)
        return True


class Book(_Child, PIM):
    TAB = 7
    PEERS = ("telephone.exe",)
    STAND_INS = False  # without a Telephone it greys what needs one

    def equip(self):
        self._initial()
        self.command(149, TABS)
        self.command(202, arg=21)  # lights the Tel tab
        self.device_event(56, 234)  # the hard disk is ready
        if isinstance(self, Media):
            self.media.listen(self)  # Telephone learns of the media from what PIM shares


class Phone(_Child, Telephone):
    TAB = 5
    PEERS = ("pim.exe", "avunit.exe")

    def equip(self):
        self._initial()
        self.command(149, TABS)
        if AVUNIT not in self.peers:  # else AVUnit tells it itself
            self.command(0x11A, struct.pack("<I124x", 3))  # AV application present
            if self._bt_audio:
                self.command(AV_PROFILE, AV_READY)
        for power in (0, 1):
            self._event(POWER_EVENT, struct.pack("<12xII", power, 0))
            self._service()


class Web(_Child, Browser):
    TAB = 6

    def equip(self):
        self._initial()
        self.command(149, TABS)
        self.command(0x103, arg=3)  # ignition on
        self._report_disk()


AVUNIT = _queue_name(Audio)
_MEDIA = {}  # a program class with the card slots, by the class without them


def _with_media(program):
    if program not in _MEDIA:
        _MEDIA[program] = type("Media" + program.__name__, (Media, program), {})
    return _MEDIA[program]


class Manager(_Sends, Program):
    """HMIManager.exe at its main wait, with its own server and public client."""

    EXE, PATH = "hmimanager.exe", r"\Windows\HMIManager.exe"
    SERVER = "NMSG_WAIT_ipi_HMIManager_server"
    line_class = Line
    BANK = Bank(192 * MIB, BANK_BASE, 66 * MIB, 80 * MIB)

    def __init__(self, image, resources, spawn, servers, now=None, line_status=None):
        """`spawn(name, appline)` returns the booted program of that executable, or None if the
        unit has none here. `servers` are the queue names of the programs that are run here."""
        self._spawn, self._servers = spawn, servers
        self.shadows, self.ranges, self.invalid_reads = {}, [], 0
        super().__init__(image, resources, Overlay(), now, line_status)

    def _hardware(self):
        super()._hardware()
        p = self.process
        p.pid = PIDS[self.EXE]
        self.appline = self.line_class(p)
        p.service("CreateProcessW", self._create_process)
        p.service("ReadFile", self._read)
        p.devices["DSK5:"] = None  # asked for after a language change; no disk
        self._note_sends()
        p.hook(0xFFFFFE01 - 2 * ((PHY2 << 8) | 2), self._allocate, ("Phy2", 2))

    def _backup(self):
        super()._backup()
        self.clock = SubClock(self.process)

    def signal_ready(self):
        """The sub CPU's ready signal. HMI Manager then shows the first screen by itself."""
        self._sub_cpu(SUB_CPU_READY, (1, 3))

    def _service(self):
        data = self.clock.answer()
        if data:
            self._sub_cpu(SET_TIME_RESULT, data)
        return bool(data)

    def _create_process(self, path, *_):
        p = self.process
        child = self._spawn(p.wide(path).lower().rsplit("\\", 1)[-1], self.appline)
        if not child:
            p.error = 2  # file not found
            return 0
        other = child.process
        process = p._handle(Object("process", process=other))
        thread = p._handle(Object("thread", thread=other.main))
        # The tenth argument is the PROCESS_INFORMATION to fill.
        p.put(p.u32(p.reg[15] + 36), struct.pack("<4I", process, thread, other.pid, other.main.id))
        return 1

    def _read(self, handle, out, size, done, *rest):
        """It reads from a file it could not open, and takes the failure."""
        p = self.process
        if handle != NO_HANDLE:
            return p._read_file(handle, out, size, done, *rest)
        if done:
            p.put32(done, 0)
        p.error = 6  # invalid handle
        self.invalid_reads += 1
        return 0

    def _map_bank(self, virtual, physical, size, mode, *_):
        bank = self.BANK
        wanted = (bank.address, BANK_BASE + bank.offset, bank.size, 1)
        if not self._reserved2 or self._mapped2 or (virtual, physical, size, mode) != wanted:
            raise GuestError("unexpected bank mapping")
        half = 64 * MIB  # the largest single mapping
        self.process.map(virtual, half)
        self.process.map(virtual + half, size - half)
        self._mapped2 = True
        return virtual

    def _allocate(self, physical, size, mode, *_):
        """Six further ranges of the bank: five of 1 MiB from 151 MiB, then 10 MiB."""
        index = len(self.ranges)
        wanted = BANK_BASE + (151 + index) * MIB, (10 if index == 5 else 1) * MIB, 1
        if index > 5 or (physical, size, mode) != wanted:
            raise GuestError("unexpected physical allocation")
        self.process.map(physical, size)
        self.ranges.append(physical)
        return physical

    def _graphics(self, code, ib, il, ob, ol):
        if (code, il, ol) == (REGISTER, 4, 4) and self.process.u32(ib) == WEIGHT_REGISTER:
            self.process.put32(ob, self.display.read_weight_register())
            return
        if code == SET_REGISTERS:
            self.display.set_registers(self.process, ib, il)
        super()._graphics(code, ib, il, ob, ol)

    def _boot(self):
        # Unlike `Program._boot`: the server is the program's own, and no sub CPU is fitted.
        p = self.process
        for name in BOOT_EVENTS:
            p.create_event(name, manual=True)
        p.boot()
        self.monitor = HMIMonitor(p)
        self._backup()
        # Its clients of the programs connect to these names.
        for name in self._servers:
            self.shadows[name] = Queue(p, name).create()
        self._open_drivers()
        for name in BOOT_EVENTS:
            p.run(until=lambda event=p.named[name]: p.main.waits == (event,))
            p.signal(name)
        p.run()
        p.run(until=lambda: p.named.get("ProcessQuitEvent") in p.main.waits)

        self.handler = p.main.reg[8]
        self.ready = p.u32(self.handler + 8)
        self.inbox = p.named[self.SERVER]
        self.client, self.event = p.alloc(512), p.alloc(24)
        if p.call(p.modules["ipi.dll"].address(106), self.client) != self.client:
            raise GuestError("IPI client")
        self._client(1)
        if self._client(20) or p.u32(self.client + 300) != self.inbox:
            raise GuestError("IPI client is not connected")
        self.make_key = p.modules["ndevicelib.dll"].address(406)
        p.run()
        self._expect(self.handler, HANDLER_VTABLE, "HMI handler")
        self.ui = p.u32(self.handler + 0x114)
        self._expect(self.ui, UI_VTABLE, "HMI UI")
        self.dialog = p.u32(p.u32(self.ui + 0xC4C) + 24)
        self._expect(self.dialog, DIALOG_VTABLE, "HMI notice dialog")
        waits = {self.ready, p.named["ProcessQuitEvent"]}
        if p.main.reg[16] != MAIN_WAIT or p.main.suspended or set(p.main.waits) != waits:
            raise GuestError("HMI Manager is not at its main wait")

    @property
    def route(self):
        """The screen of the program in front, 0 before the first."""
        return self.process.u32(self.ui + 0xC54)

    @property
    def notice_open(self):
        # 0 is closed. A notice over another one is 2.
        return self.process.u32(self.dialog + 172) != 0


class Languages:
    """Whose report HMI Manager's broadcasts of a new language call for."""

    def __init__(self):
        self.boot = None  # the language of the first broadcast, which every program starts with
        self.seen = {}  # queue name: the language of its last one

    def due(self, name, running, packet):
        """The language of `packet` for `name`, whose program runs here if `running`, the
        numbers to report for, and whether the language is new to it. A profile that names two
        languages is not new: nothing is reported for it."""
        language = packet[LANGUAGE]
        if self.boot is None:
            self.boot = language
        if self.seen.get(name, self.boot) == language or packet[EXTENSION_LANGUAGE] != language:
            return language, (), False
        self.seen[name] = language
        roles = () if running or name not in PARTICIPANTS else (PARTICIPANTS[name],)
        if name == CCN_SERVER and packet[VOICE_FITTED]:
            roles += VOICE
        return language, roles, True


class Bridge:
    """Copies each packet to the queue of the same name in the process that reads it, unchanged,
    and PIM's address book before the packet that announces a change. Call it with every process
    at rest. `add` each program once it has booted; packets for one named in `held` wait until
    then. `absent` are the queue names of participants that are never run."""

    def __init__(self, hmi, held=(), absent=()):
        self.hmi, self.system = hmi, None
        self.absent, self.languages = tuple(absent), Languages()
        # HMI Manager has told CarConditioner a new language and not yet answered it, and how often
        # it has. CarConditioner's completion, given before the others have reported, leaves HMI
        # Manager's own dialogs in the old language: meanwhile its requests go last.
        self.changing, self.language_replies = False, 0
        self.books = {}  # PIM's process: its `Mirror`
        self.crossings = Counter()  # (sender's executable, kind, code): packets
        self.asleep = {}  # tab: name of a program that is not ready yet
        self.wanted = []  # names of those that something now waits for
        self.children = []
        self._inbox = Queue(hmi.process, _queue_name(hmi)).open()
        self._targets, self._replies, self._scanned = {}, {}, {}
        self.held = {name: [] for name in held}
        self._requests = ()
        self._keyboard = self._visible = False
        self.dark = False  # HMI Manager has switched the display off, until a key wakes it
        self.profile = None  # the latest settings HMI Manager told a program
        # watch(sender, receiver, queue name, packet) sees each one, for checks and counting.
        self.watch = None

    def add(self, program):
        name = _queue_name(program)
        self.children.append(program)
        if isinstance(program, System):
            self.system = program
        self._connect()
        self._discover()  # it has to find the queues it answers on
        for packet in self.held.pop(name, ()):
            self._targets[program].send(packet)

    def _connect(self):
        """The queues of every program there is now."""
        hmi, children = self.hmi, self.children
        for program in children:
            if program not in self._targets:
                self._targets[program] = Queue(program.process, _queue_name(program)).open()
        down = [(hmi, c) for c in children if _queue_name(c) in hmi.shadows]
        direct = [
            (s, c) for s in children for c in children if s is not c and _queue_name(c) in s.shadows
        ]
        up = [(c, hmi) for c in children]
        # Into server queues: sender, receiver, where it is read, where it is written.
        self._requests = tuple(
            (s, r, s.shadows[_queue_name(r)], self._targets[r]) for s, r in (*direct, *down)
        ) + tuple((s, r, s.outbox, self._inbox) for s, r in up)
        # Replies go to observer queues, which each client makes as it connects.
        for sender, receiver in (*down, *up, *direct):
            self._replies.setdefault((receiver, sender), {})

    @property
    def overlay(self):
        """CarConditioner's keyboard is up and takes the keys."""
        return self._keyboard and self._visible

    def _discover(self):
        for pair, routes in self._replies.items():
            server, client = pair
            p = client.process
            if self._scanned.get(pair) == p.handle:  # no new object, so no new queue
                continue
            self._scanned[pair] = p.handle
            base = _queue_name(server).removesuffix("_server")
            prefix = f"NMSG_WAIT_{base}_observer_{p.pid:X}_"
            for event in [name for name in p.named if name.startswith(prefix)]:
                name = event.removeprefix("NMSG_WAIT_")
                if name not in routes:
                    source = Queue(server.process, name).create()
                    routes[name] = server, client, source, Queue(p, name).open()

    def _note_reply(self, receiver, packet):
        """An accepted date and time: CarConditioner gets it from the sub CPU after the reply.
        Its answers about a language are counted."""
        (kind,) = struct.unpack_from("<I", packet)
        if receiver is not self.system or kind not in (REQUEST, NOTIFY):
            return
        *_, code, _, _ = COMMAND.unpack_from(packet)
        if code == PROFILE_REPLY:
            self.changing = False
            self.language_replies += 1
        elif code == TIME_REPLY and packet[COMMAND.size :] == bytes((TIME_ACCEPTED,)):
            receiver.accepted, self.hmi.clock.entered = self.hmi.clock.entered, None

    def _note(self, sender, receiver, packet):
        """Follow the keyboard through what CarConditioner reports about it, and the replies to
        it from HMI Manager."""
        if sender is self.hmi:
            self._note_reply(receiver, packet)
            self._note_overlay(packet)
        elif sender.EXE == PIM.EXE and receiver.EXE == Telephone.EXE:
            self._share_book(sender, receiver, packet)
        if sender is not self.system:
            return
        (kind,) = struct.unpack_from("<I", packet)
        if kind == NOTIFY:
            *_, code, info, _ = COMMAND.unpack_from(packet)
            if code == VISIBLE:
                self._visible = info != 0
        elif kind == SHOWN:
            shown, route = struct.unpack_from("<BI", packet, 4)
            if route == KEYBOARD:
                self._keyboard = shown == 1

    def _count(self, sender, packet):
        (kind,) = struct.unpack_from("<I", packet)
        code = None
        if kind in (REQUEST, NOTIFY) and len(packet) >= COMMAND.size:
            code = COMMAND.unpack_from(packet)[5]
        elif kind == 4 and len(packet) >= 56:  # a reply
            code = struct.unpack_from("<I", packet, 52)[0]
        self.crossings[sender.EXE, kind, code] += 1

    @staticmethod
    def _succeeded(name, packet):
        """HMI Manager tells a CarConditioner that does not run that its change succeeded."""
        if name != CCN_SERVER or len(packet) < COMMAND.size + 4:
            return False
        (kind,), code = struct.unpack_from("<I", packet), COMMAND.unpack_from(packet)[5]
        return kind in (REQUEST, NOTIFY) and code == PROFILE_REPLY and not packet[COMMAND.size]

    def _note_overlay(self, packet):
        if len(packet) >= 9 and struct.unpack_from("<I", packet)[0] == OVERLAY:
            shown, route = struct.unpack_from("<BI", packet, 4)
            if route == DARK_SCREEN:
                self.dark = shown == 1

    def _share_book(self, book, phone, packet):
        """PIM announces a change of its address book: Telephone gets what it changed first."""
        if len(packet) != CHANGE.size or struct.unpack_from("<I", packet)[0] != PUBLISH:
            return
        name = CHANGE.unpack(packet)[2].decode("utf-16le").partition("\0")[0]
        if name != BOOK_MAP:
            raise GuestError("unserved address book mapping " + name)
        mirror = self.books.setdefault(book.process, Mirror(book.process))
        for name in (BOOK_MAP, *MEDIA_MAPS):
            if name == BOOK_MAP or name in book.process.named:
                mirror.copy(phone.process, name)

    def _sent(self, sender, routes, last):
        """What `sender` has sent into its queues, in the order sent across them. That order
        matters: a notice's reply has to reach PIM before the screen event that follows it, and
        PIM's reply Telephone before the removal it reports. Its outbox for HMI Manager follows."""
        queues = {route[2].wait: route for route in routes if isinstance(route[2], Queue)}
        # Taken together while all are at rest: what a delivery triggers goes next time.
        sent, sender.sent = [wait for wait in sender.sent if wait in queues], []
        waiting = {wait: deque(queues[wait][2].take()) for wait in set(sent)}
        for wait in sent:
            if not waiting[wait]:
                raise GuestError(f"a queue of {sender.EXE} was set without a packet")
            _, receiver, _, target = queues[wait]
            yield sender, receiver, target, waiting[wait].popleft()
        if any(waiting.values()):
            raise GuestError(f"a packet of {sender.EXE} has no send of its own")
        for _, receiver, source, target in routes:
            if not isinstance(source, Queue):
                if sender is self.system and self.changing and not last:
                    continue
                while source:
                    if wanted := self._needs(source[0]):
                        self._want(wanted)  # its requests wait behind this one
                        break
                    yield sender, receiver, target, source.popleft()

    def _needs(self, packet):
        """The program that has to run before this request to HMI Manager for its screen."""
        if len(packet) < TARGET.size or struct.unpack_from("<I", packet)[0] != START_SCREEN:
            return None
        return self.asleep.get(TARGET.unpack_from(packet)[1] >> 24)

    def _want(self, name):
        if name not in self.wanted:
            self.wanted.append(name)

    def pump(self):
        """Move packets until nothing moves."""
        # Of equipment and programs that do not run, made once the others are done, and after
        # those what `changing` holds back.
        reports, last = [], False
        for _ in range(ROUNDS):
            self._discover()
            replies = [route for routes in self._replies.values() for route in routes.values()]
            routes = (*self._requests, *replies)
            senders = (self.hmi, *self.children)
            sent = {sender: [] for sender in senders}
            for route in routes:
                sent[route[0]].append(route)
            for sender in senders:  # into the queues of programs that are not running
                sent[sender] += [
                    (sender, name, sender.shadows[name], None)
                    for name in (*self.held, *self.absent)
                    if name in sender.shadows
                ]
            packets = [
                p for sender in senders for p in tuple(self._sent(sender, sent[sender], last))
            ]
            moved = False
            for sender, receiver, target, packet in packets:
                self._count(sender, packet)
                if sender is self.hmi and packet.startswith(BROADCAST):
                    self.profile = packet[len(BROADCAST) :]
                    name = receiver if target is None else _queue_name(receiver)
                    language, roles, changed = self.languages.due(name, target is not None, packet)
                    self.changing |= changed and receiver is self.system
                    reports += [(REPORT, REPORT_BODY.pack(language, 0, role)) for role in roles]
                elif sender is self.hmi and target is None and self._succeeded(receiver, packet):
                    reports.append((COMPLETION, COMPLETED))
                if target is None:
                    if receiver not in self.held:  # never run here
                        continue
                    self.held[receiver].append(packet)
                    kind = struct.unpack_from("<I", packet)[0]
                    asks = (
                        sender.EXE == Telephone.EXE and receiver == PIM_SERVER and kind == REQUEST
                    )
                    if asks or len(self.held[receiver]) >= HELD:
                        self._want(receiver)
                    if len(self.held[receiver]) > 4 * HELD:
                        raise GuestError(f"packets for {receiver} pile up")
                    continue
                self._note(sender, receiver, packet)
                if self.watch:
                    self.watch(sender, receiver, target.name, packet)
                target.send(packet)
                moved = True
            if self.hmi._service():  # its sub CPU
                moved = True
            for program in self.children:
                if program.peer.dispatch() or program._service():  # the host's own services
                    program.process.run()
                    moved = True
            if moved:
                last = False
            elif reports:
                for code, body in reports:
                    self.hmi.command(code, body)
                reports.clear()
            elif self.changing and not last:
                last = True
            else:
                return
        raise GuestError("the programs do not come to rest")


class Session:
    """HMI Manager and its programs, sharing one virtual clock."""

    manager = Manager

    def __init__(
        self,
        image,
        resources,
        now=None,
        line_status=None,
        programs=(System, Book),
        options=None,
        lazy=(),
    ):
        """`line_status` says which sources are fitted to the programs. Their application line
        is HMI Manager's. It runs without one of the host's: with it, the first tab request
        crashes it. `options` are further arguments of a program, by executable."""
        now = now or datetime.now()
        if line_status is None:
            line_status = menu.line_status(selected=(2001, 3002, 4002))  # Address Book
        self.programs = {program.EXE: program for program in programs}
        self.children = {}  # by executable
        self.absent = []  # programs HMI Manager asked for and did not get
        self.hmi = None
        self.lazy = tuple(program.EXE for program in lazy)
        self._waking = False
        self._started, self.elapsed = now, 0  # milliseconds of guest time that `tick` passed
        self._token, self._notices = 0, {}  # the host's own notices: reply by token
        # A transfer's result that waits for a change of language, and HMI Manager's count of
        # answers when that change began.
        self._result, self._changing = None, None
        given = (options or {}).get(System.EXE, {})
        # Of the fitted equipment: language, brightness, and whether it is the extended kind.
        self._fitted = (
            given.get("language", resources.language),
            given.get("brightness", 10),
            2016 in line_status,
        )
        # AVUnit's own options of the profile: what HMI Manager broadcasts replaces them.
        self._av_flags = ()
        if Audio.EXE in self.programs:
            self._av_flags = AV_FLAGS + tuple(
                offset
                for source, offsets in EQUIPMENT_FLAGS
                if source in line_status
                for offset in offsets
            )
        self._bt_audio = BT_AUDIO in line_status
        self._settings = None  # what HMI Manager was given, as an export takes it

        def build(name, appline):
            factory = self.programs[name]
            extra = {"now": self.now(), "line_status": line_status, "appline": appline}
            extra |= (options or {}).get(name, {})
            extra["peers"] = tuple(
                _queue_name(self.programs[n]) for n in factory.PEERS if n in self.programs
            )
            if issubclass(factory, System):
                extra = {"language": resources.language, **extra}
            args = image, resources
            if extra.get("media") and not issubclass(factory, AVUnit):
                factory, args = _with_media(factory), (extra.pop("media"), *args)
            child = factory(*args, **extra)
            if isinstance(child, System):
                child.settings.on_import = self._import
                child.settings.on_transfer_result = self._transferred
            return child

        def spawn(name, appline):
            if name not in self.programs:
                self.absent.append(name)
                return None
            if name in self.lazy:  # what HMI Manager is given until `start`
                main = SimpleNamespace(id=PIDS[name], done=False)
                return SimpleNamespace(process=SimpleNamespace(pid=PIDS[name], main=main))
            if name in self.children:
                raise GuestError(f"HMI Manager started {name} twice")
            child = self.children[name] = build(name, appline)
            return child

        self._build = build
        servers = [_queue_name(program) for program in programs]
        absent = [name for name in PARTICIPANTS if name not in servers]
        try:
            self.hmi = self.manager(image, resources, spawn, [*servers, *absent], now)
            if self.children.keys() != self.programs.keys() - set(self.lazy):
                raise GuestError("HMI Manager did not start its programs")
            lazy_servers = [_queue_name(self.programs[n]) for n in self.lazy]
            self.bridge = Bridge(self.hmi, lazy_servers, absent)
            self.bridge.asleep = {self.programs[n].TAB: _queue_name(self.programs[n])
                                  for n in self.lazy}  # fmt: skip
            for program in self.units[1:]:
                self.bridge.add(program)
            self.hmi.command(149, TABS)  # all six tabs
        except BaseException:
            self.close()
            raise

    def start(self, program):
        """Boot a lazy program, hand it what waited and give it its equipment events. Returns
        it, also if it runs already."""
        if child := self.children.get(program.EXE):
            return child
        waking, self._waking = self._waking, True
        try:
            child = self.children[program.EXE] = self._build(program.EXE, self.hmi.appline)
            if isinstance(child, System) and self._settings:
                child.settings.keep(self._settings)
            child.prepare()
            self.bridge.add(child)
            self.bridge.pump()
            child.equip()
            child.signal_ready()
            if not isinstance(child, System):
                child.command(166, arg=1)  # notices are available
            self.bridge.pump()  # HMI Manager hears what it reports, then what waited for it
            self.bridge.asleep.pop(child.TAB, None)
            self.tick(50)
        finally:
            self._waking = waking
        self._wake()
        return child

    def _lazy(self, **where):
        """The program that is not started yet and has that `TAB` or queue name."""
        for name in self.lazy:
            program = self.programs[name]
            if name not in self.children and all(
                {"tab": program.TAB, "server": _queue_name(program)}[key] == value
                for key, value in where.items()
            ):
                return program
        return None

    def _wake(self):
        """Start what something now waits for."""
        if self._waking:
            return
        phone = self._bt_audio and self._lazy(tab=Phone.TAB)
        if phone and self.hmi.appline.status(BT_AUDIO) == SELECTED:
            self.bridge._want(_queue_name(phone))
        while self.bridge.wanted:
            if program := self._lazy(server=self.bridge.wanted.pop(0)):
                self.start(program)

    def close(self):
        """No guest code runs here."""
        for child in self.children.values():
            child.close()
        if self.hmi:
            self.hmi.close()

    audio = property(lambda self: self.children.get(Audio.EXE))
    system = property(lambda self: self.children.get(System.EXE))
    book = property(lambda self: self.children.get(Book.EXE))
    phone = property(lambda self: self.children.get(Phone.EXE))
    web = property(lambda self: self.children.get(Web.EXE))

    @property
    def units(self):
        return (self.hmi, *(self.children[n] for n in PIDS if n in self.children))

    def equip(self, fit=True):
        """The simulated equipment boot: the unit's surroundings report their state. With `fit`,
        HMI Manager first gets the fitted equipment, once, and tells the programs."""
        for program in self.units[1:]:
            program.prepare()
        self.bridge.pump()  # first what HMI Manager told the programs as it booted
        if fit:
            self._fit()
        for program in sorted(self.units[1:], key=lambda unit: isinstance(unit, System)):
            program.equip()
        self.tick(50)
        for program in self.units[1:]:
            program.signal_ready()
        self.bridge.pump()
        # Without AVUnit's sources a ready HMI Manager gives up waiting for them after some
        # seconds and opens System over the tab that is in front.
        if self.audio:
            self.hmi.signal_ready()
        for program in (self.hmi, *self.units[1:]):
            if not isinstance(program, System):
                program.command(166, arg=1)  # notices are available
        self.tick(50)
        for _ in range(FIRST_SCREEN_TICKS if self.audio else 0):
            if self.hmi.route not in NO_ROUTE:
                break
            self.tick(100)  # HMI Manager takes some seconds of guest time to choose it
        if self.audio and self.audio.media:
            self.tick(500)
            self.audio.announce_media()
            self.tick(50)

    def _fit(self):
        """Give HMI Manager the fitted equipment on top of its own settings, as its public client
        does. It tells the programs."""
        if not self.bridge.profile:
            raise GuestError("HMI Manager has told no program its settings")
        p = self.hmi.process
        parameters, extra = equipment(p, *self._fitted, base=self.bridge.profile)
        for offset in self._av_flags:
            p.put(extra + offset, b"\x01")
        try:
            self._give_settings(parameters, extra)
        finally:
            p.free(extra)
            p.free(parameters)
        if self.system:
            self.system.settings.keep(self._settings)
        self.tick(100)

    def _give_settings(self, parameters, extra):
        """Give HMI Manager a profile, as its public client does. It tells the programs."""
        p = self.hmi.process
        self._settings = p.read(parameters, 256) + struct.pack("<I", 1) + p.read(extra + 4, 256)
        self.hmi.send(SETTINGS, parameters, extra)

    def _import(self, body):
        """Distribute an imported profile through HMI Manager, so that its own dialogs take the
        language as every program does."""
        if body[3] != self.bridge.profile[3]:
            self._changing = self.bridge.language_replies
        p = self.hmi.process
        parameters, extra = p.alloc(256), p.alloc(260)
        try:
            p.call(p.modules["ipi.dll"].exports[317], extra)  # the extension object's methods
            p.put(parameters, body[:256])
            p.put(extra + 4, body[260:])
            self._give_settings(parameters, extra)
        finally:
            p.free(extra)
            p.free(parameters)

    def _transferred(self, tag):
        """Show the result of a settings transfer, after a change of language it began."""
        if self._changing is None:
            self.notice(tag)
        else:
            self._result = tag

    def tick(self, *steps):
        """Let each of `steps` milliseconds pass in turn, passing messages on after each."""
        self.bridge.pump()
        for elapsed in steps:
            while True:
                audio = self.audio
                playing = audio and audio.player and audio.player.playing
                step = min(elapsed, PLAYING_STEP) if playing else elapsed
                for unit in self.units:
                    unit.process.advance(step)
                self.bridge.pump()
                self.elapsed += step
                if self._result and self.bridge.language_replies > self._changing:
                    self.notice(self._result)
                    self._result = self._changing = None
                if self._notices:
                    self._answer_notices()
                elapsed -= step
                if elapsed <= 0:
                    break
        self._wake()

    def select(self, route):
        """Ask HMI Manager for a tab, as its public client does. Time passes with `tick`."""
        if program := self._lazy(tab=route >> 24):
            self.start(program)
        self.hmi.send(SELECT, route, *SELECT_ARGUMENTS)

    @property
    def front(self):
        """The program that HMI Manager has in front."""
        route = self.hmi.route
        for program in self.units[1:]:
            if route >> 24 == program.TAB:
                return program
        raise GuestError(f"no program in front for screen {route:#010x}")

    @property
    def route(self):
        """The screen of the program in front, as HMI Manager has it."""
        return self.hmi.route

    @property
    def app(self):
        """The tab byte of `route`, None before the first screen."""
        return None if self.route in NO_ROUTE else self.route >> 24

    @property
    def notice_open(self):
        return self.hmi.notice_open

    @property
    def overlay(self):
        """CarConditioner's keyboard is up and takes the keys."""
        return self.bridge.overlay

    @property
    def typing(self):
        """CarConditioner's keyboard is shown, also while a program's own field takes the keys."""
        return self.bridge._keyboard

    @property
    def frames(self):
        """(executable, frame) bottom to top: the program in front, CarConditioner's keyboard
        while typing, and HMI Manager's plane with its notices and the dark screen. Before the
        first screen, only the plane."""
        front = next((u for u in self.units[1:] if u.TAB == self.app), None)
        layers = [front] if front else []
        if self.typing and front and front is not self.system:
            layers.append(self.system)
        return tuple((unit.EXE, unit.shown) for unit in (*layers, self.hmi) if unit.frame)

    @property
    def notice_buttons(self):
        """The buttons of the open notice as HMI Manager draws them: (x, y, width, height), in
        the order Left and Right take them. None without a visible notice."""
        hmi = self.hmi
        if not hmi.notice_open or not hmi.frame or not any(hmi.frame[3::4]):
            return ()
        p = hmi.process
        painter = next(
            t for t in p.threads if not t.done and t.arg and p.u32(t.arg) == PAINTER_VTABLE
        )
        screen = p.u32(painter.arg + 0x10C)
        if p.u32(screen) != hmi_hit.SCREEN:
            return ()
        rows = sorted(hmi_hit._rows(p, screen), key=lambda row: row[5])
        return tuple(row[:4] for row in rows)

    @property
    def crossings(self):
        """(sender's executable, kind, code): packets that the Bridge has carried."""
        return self.bridge.crossings

    def now(self):
        """The simulated sub CPU clock: what CarConditioner last reported or took as entered,
        run on since by its own time; before it runs, the start time plus the time passed."""
        system = self.system
        if system and system.local_time:
            since = system.process.now - system._reported_at
            return system.local_time + timedelta(milliseconds=since)
        return self._started + timedelta(milliseconds=self.elapsed)

    def notice(self, tag, reply=None):
        """A notice of the host's own, painted by HMI Manager. `reply(result)` runs during a
        later tick, once it has ended or was refused."""
        self._token = self._token % 0xFFFF + 1
        self._notices[self._token] = reply
        self.hmi.send(NOTICE_SLOT, 1, 0, 0, tag, 0, self._token)

    def _answer_notices(self):
        """Take what HMI Manager answered its public client."""
        p = self.hmi.process
        api = p.modules["nstandardlib.dll"].address
        queue, buffer = self.hmi.client + 28, p.alloc(68)
        try:
            while p.call(api(477), queue):
                if p.call(api(910), queue, buffer, 64, buffer + 64, 0):
                    raise GuestError("public client reply")
                packet = p.read(buffer, p.u32(buffer + 64))
                if (
                    len(packet) != NOTICE_REPLY.size
                    or struct.unpack_from("<I", packet)[0] != REPLIED
                ):
                    continue
                *_, token, result = NOTICE_REPLY.unpack(packet)
                if token in self._notices and (reply := self._notices.pop(token)):
                    reply(result)
        finally:
            p.free(buffer)

    def shutdown(self):
        """For checks: ask CarConditioner, PIM and AVUnit to quit and then close. Returns each
        one's `Exit`."""
        try:
            return {
                name: self.children[name].shutdown() for name in QUITTERS if name in self.children
            }
        finally:
            self.close()

    @property
    def dark(self):
        """HMI Manager's plane covers the screen with the display switched off."""
        return self.bridge.dark

    def favourite(self, *steps):
        """The favourite button, which HMI Manager resolves."""
        self.press(self.hmi, FAVOURITE_KEY, *(steps or (100, 100)))

    def key(self, code, *steps):
        """A key of the controller: for a notice, the keyboard or the dark screen if one is up,
        else for the program in front. Then `steps` pass, 100 ms if none are given."""
        overlay = self.hmi.notice_open or self.bridge.overlay or self.dark
        self.press(self.hmi if overlay else self.front, code, *steps)

    def press(self, unit, code, *steps):
        """Give a key to one of the `units`."""
        unit._press(code)
        self.tick(*(steps or (100,)))
