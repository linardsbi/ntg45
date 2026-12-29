"""The original AVUnit.exe: what its host and peers know about it.

`unit.py` runs it and plays its surroundings, `tuner.py` is the receiver, `amplifier.py`
holds the sound settings, `av_sources.py` the selected source and the other devices, `av_dab.py`
the digital receiver, and `av_media.py` plays synthetic media silently. `video.py` puts a test
signal on the Video AUX input, in `shown`. The addresses below read
the program, never change it. A new source adds its sub CPU commands to `av_sources.Devices`,
which posts its events the same way the tuner does.

The application line lists the fitted equipment. It fixes which sources AVUnit is given, and
AVUnit keeps its Audio and Video selections on it up to date as the devices report them. To
change settings or the other applications' entries, call `apply_settings` or `set_sources`
while AVUnit is hidden, then `show` its route.

Given a `media.Removable`, the SD slot and USB socket follow it, and other programs may share
it. Without one they stay empty.

Choosing Artists, Albums or Tracks of an unindexed medium asks first. Give `notices`, or
connect a Telephone, to draw that question; without either it stays unanswered.

Alone, AVUnit hears that no phone is paired. `connect` relays Bluetooth Audio to a running
Telephone, see `bluetooth.py`.
"""

import struct
from collections import deque, namedtuple
from datetime import datetime, timedelta

import amplifier as amp
from av_media import Player, attach_database
from av_sources import (
    BT_AUDIO,
    DAB,
    INTERFACE,
    RADIO,
    REAR,
    REGISTER,
    USB,
    VIDEO,
    Devices,
    source_of,
)
from bluetooth import BT_COMMAND, FAVOURITE_LIST, PROFILE, TO_PHONE, Link
from ipi import NOTIFY, REQUEST, START_SCREEN, replies
from machine import GuestError
from menu import line_status as equipment
from notices import Telephone as PhoneServer
from peers import EmptyPartition, Mailbox, empty_changer
from settings_peer import MONITOR_DAY_NIGHT, NOTICE, NOTICE_HEADER
from tuner import STATE, Tuner
from unit import CHANGE_SCREEN, KEY_EVENT, SYSTEM_PARAMETERS, Program
from video import AuxPicture

# Guest objects, identified by their vtable.
HANDLER_VTABLE, SYSTEM_VTABLE, UI_VTABLE = 0x52A8D4, 0x46E45C, 0x4DCCE4
MANAGER_VTABLE, RADIO_VTABLE, FM_VTABLE, BAND_VTABLE = 0x4E3114, 0x549104, 0x54B0DC, 0x5582DC
SOUND_VTABLE, TIMER_VTABLE = 0x51823C, 0x4E5734
# The screen manager's number for Sound, and the controller's pages in its own order.
SOUND_SCREEN = 24
SOUND_PAGES = ("main", "treble", "bass", "balance-fader", "logic7")
# Main cursor indexes SOUND_PAGES[1:] with the optional Logic 7 last.
# Back follows the fitted controls. With the focus in the
# application line, and on the other pages, None.
SoundPage = namedtuple("SoundPage", "name cursor")
# Screens: the Audio route AVUnit takes, and the IPI command that selects FM.
AUDIO, SELECT_FM = 0x03000430, 0x10000001
FRONT = 0x1F8  # the screen manager's route while its screen is shown, else 0
SELECT = 14  # slot of the program's IPI client
# HMI Manager 0x87b46 sends an assigned favourite through that slot; 17 is the only one of AVUnit.
FAVOURITE, ANNOUNCEMENTS = 0x27000000, 17
# Keys of the number pad, in addition to `unit.KEYS`: DIGIT + 1 to DIGIT + 9, DIGIT for 0.
DIGIT = 64
# Sub CPU commands that are only acknowledged, with the size of their data.
ACKNOWLEDGED = {
    (0xD00F, 0),
    (0xA507, 0),
    (0x8503, 1),
    (0x9603, 1),
    (0x910F, 0),
    (0x9208, 0),
}
BACKLOG = 32  # events a single input may owe the program
PLAYING_STEP = 250  # ms of the longest step while a card plays, so that no report is skipped
# Bytes of the settings block that fit equipment: the Music Register, USB, rear AUX, Bluetooth.
EQUIPMENT_FLAGS = ((REGISTER, (0x1C,)), (USB, (0x44,)), (REAR, (0x26,)), (BT_AUDIO, (0x16, 0x32)))
# HMI Manager's part in the Music Register's Memory info: a short busy notice that it closes
# with a reply, and the screen over the menu that the program asks for afterwards.
NOTICES, BUSY_NOTICE = 0xA6, 0x62E  # command that lets the program ask for notices
CAPACITY_SCREEN, CLOSE_SCREEN = 0x0304046C, 0xA0C
PHONE_LIST = 706  # AVUnit asks the Telephone application for the paired devices
SEARCH_NOTICE, NOTHING_FOUND = 1688, 1690  # AVUnit's own notices of a device search
BLUETOOTH_OFF = 11  # byte of the settings extension, 1 while Bluetooth is off
# Search's notices for a card: whether to index it, whether to finish an incomplete index and
# the timed message at the end. A window that draws no notices leaves them unanswered.
INDEX_NOTICES = (0x6B1, 0x6B2, 0x6B3)


class AVUnit(Program):
    EXE = "avunit.exe"
    PATH = "\\Windows\\AVUnit.exe"
    SERVER = "NMSG_WAIT_ipi_AVUnit_server"
    IPI = ("ipi_avunit.dll", 10)

    def __init__(
        self,
        image,
        resources,
        display=True,
        now=None,
        line_status=None,
        tuner=None,
        amplifier=None,
        media=None,
        digital=None,
        notices=None,
    ):
        """Boot to FM with `tuner`, by default one that receives the five stations, and
        `amplifier`, by default one with flat settings. `line_status` says which sources are
        fitted; the selection starts at FM. `media` is the `media.Removable` whose card and
        stick the unit sees. `digital` is the `av_dab.Receiver`, by default one with three
        services. `notices` is the window's `notices.Presenter`, which draws Search's
        questions; without one the linked Telephone's is used."""
        self.tuner = tuner or Tuner()
        self.amplifier = amplifier or amp.Amplifier()
        self._events = deque()  # sub CPU events the program has not had yet
        self._sequence = 0
        # System's language and night state, as AVUnit last got them. Night starts off.
        self._settings = resources.language, False
        status = equipment() if line_status is None else line_status
        self.sources = tuple(key for key in status if 2000 < key < 3000)
        self.media, self.player = media, None
        self.notices = notices
        self.selection = Devices(
            self.tuner, self.amplifier, self.sources, media is not None, digital
        )
        self.selection.digital.clock = self._local_time
        self.audio, self.video = self.selection.audio, self.selection.video
        self.phone_queries = 0
        self.link = None  # to the running Telephone, after `connect`
        # AVUnit's messages to Telephone that no Telephone has had yet.
        self._to_phone = deque(maxlen=TO_PHONE)
        self._busy = False  # the capacity notice is open
        self.partition = None
        self._line = {}
        super().__init__(image, resources, display, now or datetime.now(), status)

    # --- peers ---

    def _hardware(self):
        super()._hardware()
        if REGISTER in self.sources:
            self.partition = EmptyPartition(self.process)

    def _peers(self):
        self.aux = AuxPicture(self)
        Mailbox(self.process, "NDiskHandler", empty_changer)
        self.process.devices["DSK5:"] = None  # asked for after a language change; no disk
        handlers = self.sub_cpu_requests.handlers
        for command in ACKNOWLEDGED:
            handlers[command] = lambda _: self._acknowledge()
        for command, serve in self.selection.commands.items():
            handlers[command] = self._served(serve)
        if REGISTER in self.sources or BT_AUDIO in self.sources:
            self.peer.handlers[NOTICE, None] = self._notice
        if REGISTER in self.sources:
            self.peer.handlers[START_SCREEN, None] = self._open_screen
            self.peer.handlers[CLOSE_SCREEN, None] = self._close_screen
        if BT_AUDIO in self.sources:
            self.phone_server = PhoneServer(self.process)
            self._await_phone()
            self.peer.attach(self.phone_server)
        if self.media:  # last: its mounts keep the other file services for what is outside
            self.player = Player(self, self.media)
            attach_database(self.process)
            self.media.attach(self.process)

    def _await_phone(self):
        """Serve Telephone's part without one: no device is paired, and what AVUnit tells
        Telephone waits for it."""
        phone = self.phone_server
        phone.strict = False
        phone.handlers = {(REQUEST, PHONE_LIST): self._no_devices}
        for code in (PROFILE, FAVOURITE_LIST, BT_COMMAND):
            phone.handlers[NOTIFY, code] = self._to_phone.append

    def _no_devices(self, message):
        """Without a connected Telephone no phone is paired, so the list is empty."""
        if message.payload or message.info:
            raise GuestError(f"unexpected Telephone query {message.info}")
        self.phone_queries += 1
        return True

    def _notice(self, message):
        pid, observer, show, flags, tag = NOTICE_HEADER.unpack_from(message.payload)
        # Coming back to its screen, AVUnit closes its notice and asks for it again at once.
        # The replies to that close would reach it after the new request, and it would take the
        # notice for closed. The notice just stays.
        if show != 1 and self._asked_again(tag):
            return
        notices = None
        if self.link and tag in (SEARCH_NOTICE, NOTHING_FOUND):
            notices = self.link.notices
        elif tag in INDEX_NOTICES:
            notices = self._presenter
        # Once in a while AVUnit repeats the request for the result already shown.
        if notices and not (show == 1 and notices.active and notices.controls.tag == tag):
            notices.request(self, pid, observer, show, flags, tag, message.payload)
        if tag != BUSY_NOTICE or REGISTER not in self.sources:
            return
        if show == 1:
            self._busy = True
        elif self._busy:
            self._busy = False
            self.peer.notice_reply(flags, tag, pid, observer)

    def _asked_again(self, tag):
        """A request to show the notice `tag` has arrived and waits for its turn."""
        waiting = (
            NOTICE_HEADER.unpack_from(m.payload) for m in self.peer._pending if m.kind == NOTICE
        )
        return any(show == 1 and asked == tag for _, _, show, _, asked in waiting)

    def _open_screen(self, message):
        """Give the Register's capacity screen back to the program that asked for it."""
        data = message.payload
        if self.peer.target != CAPACITY_SCREEN:
            return
        if len(data) != 44 or struct.unpack_from("<I", data, 36)[0] != 4:
            raise GuestError("unexpected capacity screen arguments")
        p = self.process
        token = p.alloc(4)  # names the guest's pending overlay, and differs every time
        try:
            p.put(token, data[40:])
            self.send(CHANGE_SCREEN, 1, CAPACITY_SCREEN, 0, token, 4, 0, 0)
            self.peer.target = None
        finally:
            p.free(token)

    def _close_screen(self, message):
        if message.payload == struct.pack("<I", CAPACITY_SCREEN):
            self.send(CHANGE_SCREEN, 0, CAPACITY_SCREEN, 0, 0, 0, 0, 0)

    def _acknowledge(self):
        self._sequence += 1
        return struct.pack("<II", self._sequence, 0)

    def _served(self, serve):
        def answer(data):
            self._events.extend(serve(data))
            if len(self._events) > BACKLOG:
                raise GuestError("the program does not take its events")
            return self._acknowledge()

        return answer

    def _deliver(self):
        """Post what the peers owe. The program is asking for nothing while it is at rest."""
        if self.selection.report_due:
            # The status replaces what the unit shows, so writes it still holds go in first.
            self._finish_tones()
            self.selection.report_due = False
            self._events.append(self.amplifier.report(self.selection.boost))
        delivered = 0
        while self._events:
            delivered += 1
            if delivered > 4 * BACKLOG:
                raise GuestError("sub CPU events do not end")
            self._sub_cpu(*self._events.popleft())
        if self.player and self.player.deliver():
            delivered += 1
        return bool(delivered)

    @property
    def _presenter(self):
        """Where Search's notices are drawn, else None."""
        return self.notices or (self.link and self.link.notices)

    @property
    def _report_due(self):
        """The amplifier owes a status."""
        return self.selection.report_due

    def _finish_tones(self):
        """Let guest time reach the delayed tone writes that are still armed."""
        p = self.process
        wait = 0
        for offset in (0x114, 0x118):  # the treble and bass timers
            timer = p.u32(p.u32(self.sound + offset))
            self._expect(timer, TIMER_VTABLE, "tone timer")
            if p.u32(timer + 0x18):
                delay = (p.u32(timer + 4) - p.now) & 0xFFFFFFFF
                if delay > 500:
                    raise GuestError("unexpected tone timer deadline")
                wait = max(wait, delay)
        if wait:
            p.advance(wait)

    def _settle(self, tick=False):
        # A reply to the last input goes in before time moves to the paint deadline, so the
        # program paints once.
        super()._settle(self._deliver() or tick)

    def _graphics(self, code, ib, il, ob, ol):
        self.aux.before(code, ib, il)
        super()._graphics(code, ib, il, ob, ol)
        self.aux.after(code)

    def _service(self):
        delivered = self._deliver()
        relayed = self.link.pump() if self.link else False
        return delivered or relayed

    def _sub_cpu(self, code, data):
        if code == STATE:  # the line follows what the device reports
            self.aux.source(tuple(data[:2]))
            source = source_of(tuple(data[:2]))
            if source in VIDEO:
                self.video = source
            else:  # HMI Manager shows digital radio as Radio
                self.audio = RADIO if source == DAB else source
            self._publish()
        super()._sub_cpu(code, data)

    # --- the application line ---

    def set_sources(self, status):
        """Publish `status`, with AVUnit's own Audio and Video selections in place of its."""
        if {key for key in status if 2000 < key < 3000} != set(self.sources):
            raise ValueError("the fitted equipment cannot change while AVUnit runs")
        self._line = dict(status)
        self._publish()

    def _publish(self):
        for key in self._line:
            if key == DAB:  # the Audio menu never offers it; the band list does
                self._line[key] = 0
            elif key in self.sources:
                self._line[key] = 3 if key == self.audio else 1
            elif key in VIDEO:
                self._line[key] = 3 if key == self.video else 1
        super().set_sources(self._line)

    # --- boot ---

    def _objects(self):
        p = self.process
        self._expect(self.handler, HANDLER_VTABLE, "main handler")
        system = p.u32(self.handler + 0x190)
        self.ui = p.u32(system + 0x34)
        self.agent = p.u32(system + 0x38)
        self.radio = p.u32(system + 0x68)
        self.keys = p.u32(self.ui + 8)
        self.manager = p.u32(self.ui + 0x40)
        self.fm = p.u32(self.radio + 0x1D4)
        self.band_data = p.u32(self.radio + 0x168)
        self.sound = p.u32(self.manager + 0x334)
        for address, vtable, what in (
            (system, SYSTEM_VTABLE, "system"),
            (self.ui, UI_VTABLE, "UI"),
            (self.manager, MANAGER_VTABLE, "screen manager"),
            (self.radio, RADIO_VTABLE, "radio controller"),
            (self.fm, FM_VTABLE, "FM dialog"),
            (self.band_data, BAND_VTABLE, "FM band"),
            (self.sound, SOUND_VTABLE, "Sound controller"),
        ):
            self._expect(address, vtable, what)

    def _start(self):
        self._parameters()
        # HMI Manager turns the FM tab into this selection. AVAgent keeps the status of the
        # sound until both readiness messages below have arrived.
        self._select(SELECT_FM, status=7)
        self._expect(self.agent + 0x8C, SELECT_FM, "FM selection")
        self._sub_cpu(*self.tuner.state())
        self._expect(self.agent + 0x4E4, 1, "tuner state")
        self.device_event(56, 234)  # NHDDStatEvent, with no disk behind it
        self._expect(self.agent + 0x4E4, 3, "disk state")
        # Advance the painter once before the first station input. Without this a program with
        # an empty backup store lays out its first screen wrongly.
        self._settle(tick=True)
        self.send(CHANGE_SCREEN, 1, AUDIO, 0, 0, 0, 0, 0)
        for event in self.tuner.snapshot():
            self._sub_cpu(*event)
        self._settle(tick=True)
        self._expect(self.manager + 0x2AC, 1, "radio in front")
        self._expect(self.radio + 0x9C, self.fm, "FM dialog in front")
        if not self.submissions:
            raise GuestError("FM did not appear")
        self._report_equipment()
        if self.media:
            self._report_media()

    def _report_media(self):
        """The changer's startup report, without which folders wait 70 s for it, and then
        what the card slot and the USB socket hold, now and from here on."""
        self.tick(500)
        self.device_event(28, 134, 3, 0)
        self._settle(tick=True)
        self.media.listen(self)

    def _report_equipment(self):
        """What the other devices say once the unit is up: an empty Music Register disk, the
        fitted hardware, the digital services and no paired phone."""
        if REGISTER in self.sources:
            self.command(NOTICES, arg=1)
            self._report_disk()
        self._sub_cpu(0x8189, self._machine_status())
        self._settle(tick=True)
        if DAB in self.sources:
            self._report_services()
        if BT_AUDIO in self.sources:
            self.command(213)  # makes the program ask Telephone for its devices
            self._settle(tick=True)
            if self.phone_queries != 1:
                raise GuestError("AVUnit did not ask for paired devices")
        self._expect(self.manager + 0x2AC, 1, "radio still in front")

    def _machine_status(self):
        """AVAudioDataMachineStatus: one byte for each fitted device."""
        fitted = bytearray(13)
        fitted[3] = fitted[7] = fitted[10] = 1  # tuner, front input, TV
        fitted[4] = self.amplifier.logic7 is not None
        fitted[11] = int(DAB in self.sources)
        if INTERFACE in self.sources:
            fitted[6] = fitted[8] = 1
        return bytes(fitted)

    def _local_time(self):
        """The time the program reads from the system."""
        base, at = self.process.clock
        return base + timedelta(milliseconds=self.process.now - at)

    def _report_services(self):
        """NMOSTRecvEvent: the digital receiver's list of services."""
        data = self.selection.digital.catalogue()
        if not data:
            return
        p = self.process
        buffer = p.alloc(len(data))
        try:
            p.put(buffer, data)
            self.device_event(0x4024, 293, buffer, len(data))
        finally:
            p.free(buffer)
        self._settle(tick=True)

    def _report_disk(self):
        """NHDDStatEvent: the Music Register's partition is ready, the others are absent."""
        report = struct.pack(
            "<7I10B2xIII", 1, 0, 96, 0, 0, 0, 0, 4, 3, 3, 1, 3, 3, 3, 3, 3, 3, 0, 0xFFFFFFFF,
            0x80000000,
        )  # fmt: skip
        p = self.process
        buffer = p.alloc(len(report))
        try:
            p.put(buffer, report)
            self.device_event(56, 233, buffer, len(report))
        finally:
            p.free(buffer)
        self._settle(tick=True)

    def _parameters(self):
        p = self.process
        parameters, extra = self._parameter_pair = p.alloc(256), p.alloc(260)
        language = bytes((self._settings[0],))
        p.put(parameters + 3, language)
        p.put(parameters + 8, b"\x0a")  # brightness
        p.put(parameters + 31, b"\x01\x01")
        p.call(p.modules["ipi.dll"].address(317), extra)
        # Video input, LW and SW, DVD changer, and RDS (0x38).
        flags = [0x14, 0x22, 0x24, 0x38, 0x90, 0x91]
        flags += [
            offset
            for source, offsets in EQUIPMENT_FLAGS
            if source in self.sources
            for offset in offsets
        ]
        for offset in flags:
            p.put(extra + offset, b"\x01")
        p.put(extra + 0x36, b"\x02")
        p.put(extra + 0x92, language)
        self.send(SYSTEM_PARAMETERS, parameters, extra)
        self.command(149, struct.pack("<6I", *(1,) * 6))  # all six tabs
        self.command(0x103, arg=3)  # ignition on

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

    # --- Bluetooth Audio ---

    def bluetooth(self, on):
        """Take System's Bluetooth switch. Call while hidden, or enter the source again after."""
        p = self.process
        parameters, extra = self._parameter_pair
        p.put(extra + BLUETOOTH_OFF, bytes((not on,)))
        self.send(SYSTEM_PARAMETERS, parameters, extra)
        self._settle(tick=True)

    @property
    def wants_phone(self):
        """Bluetooth Audio is the selected source and no Telephone is connected yet."""
        return BT_AUDIO in self.sources and not self.link and self.selection.active == BT_AUDIO

    def connect(self, phone):
        """Relay Bluetooth Audio between this unit and the running `telephone.Telephone`.

        Both programs may have been started first. From then on `tick` also advances `phone`,
        and the notices of both are drawn by `phone.notices`. The caller still closes `phone`,
        after `disconnect` or after closing this unit."""
        if BT_AUDIO not in self.sources:
            raise ValueError("Bluetooth Audio is not fitted")
        if self.link:
            raise ValueError("a Telephone is already connected")
        self.link = Link(self, phone)
        self._settle()

    def disconnect(self):
        """Forget the Telephone and drop an open notice of the device search."""
        link, self.link = self.link, None
        if not link:
            return
        notices = link.notices
        if notices.active and notices.controls.tag in (SEARCH_NOTICE, NOTHING_FOUND):
            notices.close()  # its replies would have no one to go to
        self._await_phone()

    def close(self):
        self.disconnect()
        notices = self.notices
        if notices and notices.active and notices.controls.tag in INDEX_NOTICES:
            notices.close()  # its replies would have no one to go to
        super().close()

    def relay(self, elapsed_ms, now=None):
        """Time for a hidden unit, only while something is under way with Telephone or a
        card plays or is indexed. Telephone's time and the notices' are their owner's to
        give."""
        if (self.link and self.link.busy) or (self.player and self.player.playing):
            self._pass(elapsed_ms, now)

    def _pass(self, elapsed_ms, now):
        while self.player and self.player.playing and elapsed_ms > PLAYING_STEP:
            self._step(PLAYING_STEP, now)
            elapsed_ms, now = elapsed_ms - PLAYING_STEP, None
        self._step(elapsed_ms, now)

    def _step(self, elapsed_ms, now):
        if self.player:
            self.player.step()
        Program.tick(self, elapsed_ms, now)

    def key(self, code):
        """An open notice of the device search or of Search takes the key."""
        self.peer.target = None
        notices = self._presenter
        if not (notices and notices.key(code)):
            super().key(code)

    def tick(self, elapsed_ms, now=None):
        self._pass(elapsed_ms, now)
        if self.link:  # the device search runs on Telephone's own time
            self.link.phone.tick(elapsed_ms, now)
            self._settle()

    # --- the unit's controls ---

    def announcements(self):
        """Switch traffic announcements, as the favourite key does. AVUnit asks the receiver,
        and its setting and checkmark follow the report, hidden or with any source selected."""
        self._select(FAVOURITE, ANNOUNCEMENTS)
        self._settle()

    def _select(self, tag, action=0, status=0):
        """Send through slot 14 and take the reply, which fills the client's queue if unread."""
        self.send(SELECT, tag, 0, 0, action, 0, 0)
        got = [(r.arg, r.code, r.status) for r in replies(self.process, self.client)]
        if got != [(action, tag, status)]:
            raise GuestError(f"IPI reply to {tag:#x} {action}: {got}")

    def _edge(self, code):
        if self.process.call(self.make_key, self.event, code) != self.event:
            raise GuestError("key event")
        self.post(KEY_EVENT, self.event)
        self.process.run(until=self._handled)
        self._settle(tick=True)

    def hold(self, code, milliseconds):
        """Press, keep the key down and release: the long press."""
        self.peer.target = None
        self._edge(code)
        self.tick(milliseconds)
        self._edge(0)

    # --- read-only state ---

    @property
    def in_front(self):
        """AVUnit's screen is the one shown, whoever asked for it."""
        return self.process.u32(self.manager + FRONT) == AUDIO

    @property
    def shown(self):
        """`frame`, with the test signal of the Video AUX input where the monitor shows it."""
        return self.aux.picture() or self.frame

    @property
    def station(self):
        """The audible station for the Mac receiver, as `radio.Radio.station` gives it.
        None unless FM radio is the audio source, also while a video source shows."""
        if self.selection.active != RADIO:
            return None
        return self.tuner.station

    @property
    def source(self):
        """Application line id of the source in use: `audio` or `video`."""
        return self.selection.active

    @property
    def levels(self):
        """(treble, bass, balance, fader), each -10 to 10, as the amplifier holds them."""
        return self.amplifier.levels

    @property
    def sound_page(self):
        """The `SoundPage` in front, else None."""
        p = self.process
        if p.u32(self.manager + 0x2AC) != SOUND_SCREEN:
            return None
        page = p.u32(self.sound + 0x100)
        if page >= len(SOUND_PAGES):
            raise GuestError(f"unknown Sound page {page}")
        if page:
            return SoundPage(SOUND_PAGES[page], None)
        main = p.u32(self.sound + 0xC0)
        focus = p.u32(main + 0x3254)  # 0 the application line, 1 the three controls, 2 Back
        if focus not in (0, 1, 2):
            raise GuestError(f"unknown Sound focus {focus}")
        back = 3 + (self.amplifier.logic7 is not None)
        cursor = p.u32(main + 0x3250) if focus == 1 else back if focus == 2 else None
        return SoundPage("main", cursor)

    @property
    def mode(self):
        """The radio controller's screen number."""
        return self.process.u32(self.radio + 0x390)

    @property
    def dialog(self):
        """Class name of the dialog the radio shows, else None."""
        p = self.process
        dialog = p.u32(self.radio + 0x9C)
        if not dialog:
            return None
        vtable = p.u32(dialog)
        name = p.read(p.u32(p.u32(vtable - 4) + 12) + 8, 64).split(b"\0")[0]
        return name[4:].decode("ascii").split("@@")[0]

    @property
    def shown_frequency(self):
        """Frequency in tenths of MHz that the program holds for its dial."""
        return 875 + self.process.read(self.band_data + 28, 1)[0]
