"""The simulated devices behind AVUnit's source menus: which one is selected, and what it says.

Device classes know messages only. A command from the unit changes the selection and returns
the events the real devices would send, each as (event code, data), like the tuner's. Nothing
plays: the drives are empty, no picture or audio signal exists and no phone is paired. The
digital receiver (`av_dab.py`) reports three invented services without sound.

The SD slot and the USB socket are the exception, for a unit that is given a `media.Removable`:
they then report their sound, and `av_media.py` plays their files silently.
"""

import amplifier as amp
from av_dab import QUERY as DAB_QUERY
from av_dab import Receiver
from machine import GuestError
from tuner import STATE

# Application line ids of the sources.
RADIO, DAB, BT_AUDIO, REAR, AUX = 2001, 2004, 2015, 2008, 2010
DISC, SD, REGISTER, INTERFACE, USB = 2012, 2013, 2009, 2014, 2016
TV, DVD, VIDEO_AUX = 4001, 4002, 4003
VIDEO = (TV, DVD, VIDEO_AUX)
CARDS = (SD, USB)
SOUND_STATUS = 0x9184  # follows the state event when the sound comes from or leaves a card

# (source, subsource) of the sub CPU's state event. Radio bands have their own subsource.
# The second half of a pair of front or video input depends on the Media Interface.
PAIRS = {
    DISC: (3, 2),
    DVD: (3, 4),
    REGISTER: (4, 3),
    SD: (5, 3),
    USB: (6, 3),
    INTERFACE: (0x42, 0),
    TV: (0x21, 0),
    DAB: (1, 0x81),
    REAR: (0x44, 0),
    BT_AUDIO: (0x80, 0),
}
AUX_PAIRS = {False: (0x40, 0), True: (0x43, 0)}
VIDEO_AUX_PAIRS = {False: (0x41, 0), True: (0x45, 0)}
ALL_PAIRS = {
    **{pair: source for source, pair in PAIRS.items()},
    **{pair: AUX for pair in AUX_PAIRS.values()},
    **{pair: VIDEO_AUX for pair in VIDEO_AUX_PAIRS.values()},
}

# Operations of command 0x9402 that select a source.
RETURN_TO_RADIO, SWITCH, OUTPUT, CONFIGURE = (0x11, 5), 0x12, 0x13, (0x11, 6)
SELECT = {0x32: DISC, 0x34: DVD, 0x43: REGISTER, 0x62: INTERFACE, 0x52: TV, 0x64: BT_AUDIO}
SELECT |= {0x65: REAR, 0x95: DAB}
BAND_OPERATIONS = (0x91, 0x92, 0x93, 0x94)
TRAFFIC = (0xD0, 0xD1)  # Frequency fix and TA
VOLUME, VOLUMES = 0x27, (0, 1)  # input volume, Standard or Boost
VOLUME_SOURCES = (VIDEO_AUX, AUX, BT_AUDIO)
# Sent once during boot, the second form with rear equipment. Meaning unknown.
BOOT_ACTIONS = (bytes.fromhex("ffffff11060000"), bytes.fromhex("ffffff1106ff00"))
REAR_OFF = bytes((0xA0, 0, 0, OUTPUT, 2, 1, 0))
# Requests of the digital receiver and the video equipment that only need an acknowledgement.
# 0xDD 0x10 opens DAB Info and 0xDE 0x10 closes it.
RECEIVER_REQUESTS = ((0xD4, 14), (0xD4, 32), (0xDD, 3), (0xDD, 8), (0xDD, 0x10), (0xDE, 0x10))
DAB_INFO = bytes((0x01, 0x81, 0, 0xDD, 0x10))  # DAB Info opening


def check(ok, what):
    if not ok:
        raise GuestError("source: " + what)


def source_of(pair):
    """Application line id of a state event's (source, subsource)."""
    if pair[0] == 1 and pair != PAIRS[DAB]:
        return RADIO
    check(pair in ALL_PAIRS, f"unknown state {pair[0]:#x} {pair[1]:#x}")
    return ALL_PAIRS[pair]


class Devices:
    """The selected audio and video source and every command that changes it.

    It owns command 0x9402: the amplifier takes its axes, the tuner the radio's operations
    and the rest are selections."""

    def __init__(self, tuner, amplifier, installed, cards=False, digital=None):
        """`cards` is whether the SD slot and the USB socket can hold a medium. `digital` is
        the DAB receiver, by default one that receives three services."""
        self.tuner, self.amplifier, self.cards = tuner, amplifier, cards
        self.digital = digital or Receiver()
        self.installed = frozenset(installed) | set(VIDEO)
        self.active = self.audio = RADIO
        self.video = DVD
        self.rear = False  # the rear screen shows the source
        self._boost = {}  # input volume, by source
        self.report_due = False  # the amplifier owes a status
        # (command, data size): method(data) returning the events that follow.
        self.commands = {
            **tuner.commands,
            (0x9402, 6): self._action,
            amp.ACTION: self._action,
            amp.QUERY: self._query,
            (0x9402, 5): self._receiver,
            (0x9C05, 8): self._dab_query,
            (0x9C11, 0): self._nothing,
            (0x9B07, 0): self._nothing,
        }
        if DAB in self.installed:
            for command, serve in self.digital.commands.items():
                self.commands[command] = self._on_dab(serve)
        if SD in self.installed or USB in self.installed:
            self.commands[0x9A01, 4] = self._reader
        if cards:
            self.commands[0x9303, 3] = self._finished
        if REAR in self.installed:
            self.commands[0x910B, 5] = self._rear_monitor

    @property
    def interface(self):
        return INTERFACE in self.installed

    @property
    def boost(self):
        """The input volume of the source in use is Boost, not Standard."""
        return self._boost.get(self.active, False)

    @property
    def pair(self):
        """(source, subsource) as the sub CPU reports the active source."""
        if self.active == RADIO:
            return 1, self.tuner.band
        if self.active == AUX:
            return AUX_PAIRS[self.interface]
        if self.active == VIDEO_AUX:
            return VIDEO_AUX_PAIRS[self.interface]
        return PAIRS[self.active]

    def select(self, source):
        check(source in self.installed or source == RADIO, f"{source} is not fitted")
        self.active = source
        if source in VIDEO:
            self.video = source
        else:
            self.audio = source
        if source == RADIO:
            return [self.tuner.state(), *self.tuner.snapshot()]
        events = [(STATE, bytes((*self.pair, 0, 0)))]
        if source == DAB:
            events.extend(self.digital.select(events[0][1]))
        return events

    # --- commands ---

    def _nothing(self, _):
        return []

    def _query(self, _):
        self.report_due = True
        return []

    def _receiver(self, data):
        check(tuple(data[3:]) in RECEIVER_REQUESTS, f"receiver request {data.hex()}")
        return self.digital.info() if self.active == DAB and data == DAB_INFO else []

    def _dab_query(self, data):
        if self.active != DAB:  # also sent while booting, and without DAB
            check(data == DAB_QUERY, f"digital receiver query {data.hex()}")
            return []
        return self.digital.query(data)

    def _on_dab(self, serve):
        def answer(data):
            check(self.active == DAB, f"digital receiver request without DAB {data.hex()}")
            return serve(data)

        return answer

    def _rear_monitor(self, data):
        check(data[0] < 16 and not any(data[1:]), f"rear monitor {data.hex()}")  # per source
        return []

    def _reader(self, data):
        source = {3: SD, 4: USB}.get(data[0])
        if self.cards and source and data[1:] == b"\x11\0\0":  # its medium has gone
            return []
        check(source and data[1:3] == b"\x10\0", f"card reader {data.hex()}")
        events = self.select(source)
        if self.cards:  # without this the player waits
            events.append((SOUND_STATUS, bytes((*self.pair, 0, 0, data[3]))))
        return events

    def _finished(self, data):
        """Sent on leaving a card and at USB's first position report. It only takes the
        acknowledgement: no other meaning of it has been seen."""
        check(data == bytes(3), f"0x9303 {data.hex()}")
        return []

    def _action(self, data):
        before = self.active
        events = self._act(data)
        if self.cards and before in CARDS and self.active not in CARDS:
            # The new source's sound. On it the player stops its decoder.
            events.insert(1, (SOUND_STATUS, bytes((*self.pair, 0, 0, 0))))
        return events

    def _act(self, data):
        if len(data) == 6 and data[3] in TRAFFIC and self.active != RADIO:
            # The radio's switches are on every audio menu and still name the radio.
            return self.tuner.commands[0x9402, 6](data)
        if len(data) == 7 and data[3] in (*amp.AXES, amp.LOGIC7):
            self.amplifier.change(data, self.pair)
            self.report_due = True
            return []
        operation = tuple(data[3:5])
        if len(data) == 7:
            if data in BOOT_ACTIONS:
                return []
            if data == REAR_OFF:
                check(REAR in self.installed, "no rear equipment")
                self.rear = False
                return []
            if operation[0] == OUTPUT:
                return self._rear_output(data)
            if operation[0] == VOLUME:
                check(
                    tuple(data[:2]) == self.pair and operation[1] in VOLUMES, f"volume {data.hex()}"
                )
                check(self.active in VOLUME_SOURCES and not any(data[5:]), f"volume {data.hex()}")
                self._boost[self.active] = bool(operation[1])
                self.report_due = True
                return []
            selects = operation == RETURN_TO_RADIO or operation[0] == SWITCH
            if selects or operation == CONFIGURE:
                check(tuple(data[:2]) == self.pair and not data[2], f"not current: {data.hex()}")
            if operation == CONFIGURE:
                # Sent when the parameters change, with 0xff there on rear equipment. No event.
                check(data[5] in (0, 0xFF) and not data[6], f"configuration {data.hex()}")
                return []
            if selects:
                # The guest sets byte 5 when selecting the device that also
                # feeds the rear monitor, including another band of its tuner.
                check(not data[5] or (self.rear and data[5] == 1), f"rear selection {data.hex()}")
            if operation == RETURN_TO_RADIO and self.active != RADIO:
                check(not data[6], f"radio request {data.hex()}")
                return self.select(RADIO)
            if operation[0] == SWITCH:
                return self._switch(data)
        check(self.active == RADIO, f"unserved action {data.hex()}")
        return self.tuner.commands[0x9402, len(data)](data)

    def _switch(self, data):
        value = data[4]
        # The Music Register numbers its requests in the last byte.
        check(value == 0x43 or not data[6], f"selection {data.hex()}")
        if value in BAND_OPERATIONS:
            events = self.tuner.commands[0x9402, 7](
                bytes((1, self.tuner.band, 0, SWITCH, value, 0, 0))
            )
            self.active = self.audio = RADIO
            return events
        if value in (0x60, 0x63):
            check((value == 0x63) == self.interface, "front input follows the interface")
            return self.select(AUX)
        if value in (0x61, 0x66):
            check((value == 0x66) == self.interface, "video input follows the interface")
            return self.select(VIDEO_AUX)
        check(value in SELECT, f"unserved source {value:#x}")
        return self.select(SELECT[value])

    def _rear_output(self, data):
        check(REAR in self.installed, "no rear equipment")
        check(tuple(data[:2]) == self.pair and not data[2], f"rear output {data.hex()}")
        check(data[4] and data[5] == 1, f"rear output {data.hex()}")  # the last byte counts
        self.rear = True
        return []
