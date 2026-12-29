"""The simulated ECE receiver behind AVUnit's tuner commands, and the stations it receives.

No guest access. A command from the unit changes the receiver's state and returns the sub CPU
events the real tuner would send afterwards, each as (event code, data). The layouts and the
sequences come from AVUnit's own decoders.
"""

import struct

from machine import GuestError

# Simulated dial positions in tenths of MHz, RDS names and live WXRadio relays.
# The guest receives the station tables. Only the Mac sees the stream names.
STATION_DATA = {
    957: ("Monterey", "CA-Monterey-KEC49"),
    1038: ("Dallas", "TX-Dallas-KEC56"),
    1055: ("Atlanta", "GA-Atlanta-KEC80"),
    1063: ("Tampa", "FL-TampaBay-KHB32"),
    1078: ("New York", "NY-NewYorkCity-KWO35"),
}
FREQUENCIES = tuple(STATION_DATA)  # tuning order; a station's PI code is its place from 1

FM, MW, LW, SW = 0x31, 0x21, 0x22, 0x23  # bands as the unit reports them
LOW, HIGH = 875, 1080  # FM limits in tenths of MHz

# Events of the sub CPU.
STATE, REPORT, STATIONS, CHANNELS, CHECKED = 0x9181, 0x9281, 0x9288, 0x9287, 0x928B
RADIO_TEXT = 0x928C
SOUND_CHANGED = 0x9184  # the sound follows the band: seek and presets wait for it
# Operations of command 0x9402.
CONFIGURE, BAND, SEEK, AUTOSTORE, RECALL, STORE, DIRECT, FIX, TA = (
    0x11,
    0x12,
    0x52,
    0x54,
    0x57,
    0x58,
    0xB2,
    0xD0,
    0xD1,
)
BAND_REQUESTS = {0x91: FM, 0x92: MW, 0x93: LW, 0x94: SW}
# Medium, long and short wave: the operation of a typed frequency, and the grid in kHz as lowest,
# highest and step. A channel is its place in the grid. Nothing is received on these bands.
WAVES = {MW: (0xB3, 531, 1602, 9), LW: (0xB4, 153, 282, 3), SW: (0xB5, 5800, 6250, 5)}
EMPTY = 255  # the channel of an empty preset
SETTLED = 0xD6  # sent on AM when a seek has ended
BOOT_ACTION = bytes.fromhex("ffffff11060000")  # sent once during boot, meaning unknown


def check(ok, what):
    if not ok:
        raise GuestError("tuner: " + what)


def station_name(frequency):
    return STATION_DATA[frequency][0].encode("ascii").ljust(8)


class Wave:
    """The tuned channel and the presets of an AM band."""

    def __init__(self):
        self.channel, self.slot, self.slots = 0, 0, [EMPTY] * 10


class Tuner:
    def __init__(self, frequency=1055, listing=True):
        """Without `listing` the receiver never sends a station list, so the program asks it
        to seek instead of animating the dial."""
        check(frequency in STATION_DATA, f"no station at {frequency}")
        self.listing = listing
        self.band, self.flags, self.frequency = FM, 0, frequency
        self.slots = list(FREQUENCIES) + [0] * (10 - len(FREQUENCIES))
        self.slot = self._slot_of(frequency)
        self.waves = {band: Wave() for band in WAVES}
        self._preview = None
        # (command, data size): method(data) returning the events that follow.
        self.commands = {
            (0x9201, 3): self._presets,
            (0x920B, 2): self._check,
            (0x920A, 6): self._show,
            (0x9209, 4): self._confirm,
            (0x9402, 6): self._action,
            (0x9402, 7): self._action,
        }

    @property
    def station(self):
        """(RDS name, live relay) of the audible FM station, else None."""
        return STATION_DATA.get(self.frequency) if self.band == FM else None

    # --- events ---

    def state(self):
        return STATE, bytes((1, self.band, 0, 0))

    def report(self, status=1, extra=0):
        """Frequency, station name and preset slot of the tuned FM frequency."""
        body = bytearray(21)
        body[1], body[3], body[4] = status, self.flags | self.slot | extra, FM
        body[5:7] = bytes.fromhex(f"{self.frequency:04d}")  # packed decimal
        if self.frequency in STATION_DATA:
            body[10] = 0xC0  # programme identification and service name are valid
            body[11:13] = (1 + FREQUENCIES.index(self.frequency)).to_bytes(2, "big")
            body[13:21] = station_name(self.frequency)
        return REPORT, bytes(body)

    def memory(self):
        """A stored frequency may lack a station name. Only an empty slot has channel 255."""
        body = bytearray((0, 1, 2))
        for frequency in self.slots:
            pi = FREQUENCIES.index(frequency) + 1 if frequency in STATION_DATA else 0
            body.extend(
                struct.pack(
                    ">BBH8s",
                    192 if pi else 0,
                    frequency - LOW if frequency else 255,
                    pi,
                    station_name(frequency) if pi else b"        ",
                )
            )
        body.append(FM)
        return REPORT, bytes(body)

    def band_report(self, status=1):
        """Frequency, preset slot and traffic announcement switch of the AM band."""
        wave = self.waves[self.band]
        _, low, _, step = WAVES[self.band]
        frequency = bytes.fromhex(f"{low + wave.channel * step:04d}")  # packed decimal
        head = bytes((0, status, 0, self.flags & 0x40 | wave.slot, self.band))
        return REPORT, head + frequency + bytes(3)

    def bank(self):
        """The AM band's presets, a channel each."""
        return REPORT, bytes((0, 1, 1, *self.waves[self.band].slots, 0, self.band))

    def station_list(self):
        """The received stations: names first, so the guest can resolve the channels."""
        if not self.listing:
            return []
        names = bytearray((0, len(FREQUENCIES)))
        channels = names + bytearray(10)
        for pi, frequency in enumerate(FREQUENCIES, 1):
            names.extend(struct.pack(">H8s", pi, station_name(frequency)))
            channels.extend(struct.pack(">BBH", 0xC0, frequency - LOW, pi))
        return [(STATIONS, bytes(names)), (CHANNELS, bytes(channels))]

    def radio_text(self):
        """RDS 2A carries the relay identity in numbered four-character segments."""
        station = self.station
        if not station:
            return []
        name, relay = station
        call_sign = relay.rsplit("-", 1)[-1]
        text = f"NOAA Weather Radio - {name} {call_sign}\r".encode("ascii")
        pi = FREQUENCIES.index(self.frequency) + 1
        body = bytearray(struct.pack(">BHB", 0, pi, (len(text) + 3) // 4))
        for offset in range(0, len(text), 4):
            body.append(offset // 4)
            body.extend(text[offset : offset + 4].ljust(4, b" "))
        return [(RADIO_TEXT, bytes(body))]

    def snapshot(self):
        """What the receiver says about the band in use."""
        if self.band != FM:
            return [self.band_report(), self.bank()]
        return [self.report(), self.memory(), *self.station_list(), *self.radio_text()]

    # --- what changes the receiver ---

    def tune(self, frequency, slot=None):
        """A retune: one transition report, two stable ones and a new station list."""
        check(LOW <= frequency <= HIGH, f"frequency {frequency} is outside the band")
        self.frequency = frequency
        self.slot = self._slot_of(frequency) if slot is None else slot
        transition = self.report(extra=0x60)  # clears the guest's pending tune
        return [transition, self.report(), self.report(), *self.station_list(), *self.radio_text()]

    def _slot_of(self, frequency):
        return self.slots.index(frequency) + 1 if frequency in self.slots else 0

    def _change_band(self, value):
        check(value in BAND_REQUESTS, f"unserved band {value:#x}")
        self.band = BAND_REQUESTS[value]
        sound = SOUND_CHANGED, bytes((1, self.band, 0, 0, 0, 0))
        return [self.state(), sound, *self.snapshot()]

    # --- commands ---

    def _presets(self, data):
        # The program repeats these while it misses an AM report: the frequency or the presets.
        if self.band != FM and data in (bytes(3), bytes((0, 0, 1))):
            return [self.band_report() if data == bytes(3) else self.bank()]
        if data == bytes((0, 0, 1)):  # asked during boot, meaning unknown: no event
            return []
        check(data == bytes((0, 0, 2)), f"unserved preset query {data.hex()}")
        return [self.memory()]

    def _check(self, data):
        check(data[0] == FM, f"unserved band check {data.hex()}")
        return [(CHECKED, bytes((FM, 1)))]

    def _station(self, pi, offset):
        check(1 <= pi <= len(FREQUENCIES), f"unknown station {pi}")
        check(FREQUENCIES[pi - 1] == offset + LOW, f"station {pi} is not at offset {offset}")
        return offset + LOW

    def _show(self, data):
        """The dial has started to move towards a station."""
        band, step, pi, offset, mode = struct.unpack("<BBHBB", data)
        check((band, mode) == (FM, 32) and step in (98, 162), f"unserved preview {data.hex()}")
        self._preview = self._station(pi, offset)
        return []

    def _confirm(self, data):
        """The dial has arrived, or a station was picked from the list without a preview."""
        _, pi, offset = struct.unpack(">BHB", data)
        frequency = self._station(pi, offset)
        check(self._preview in (None, frequency), f"unexpected confirmation {data.hex()}")
        self._preview = None
        return self.tune(frequency)

    def _action(self, data):
        if data == BOOT_ACTION:
            return []
        check(tuple(data[:3]) == (1, self.band, 0) and not any(data[5:]), f"action {data.hex()}")
        operation, value = data[3], data[4]
        if (operation, value) == (CONFIGURE, 6):  # sent when the parameters change: no event
            return []
        if operation == BAND:
            return self._change_band(value)
        if operation == TA or (operation == FIX and self.band == FM):  # TA is on every band
            check(value in (0, 1), f"unserved switch value {value}")
            mask = 0x80 if operation == FIX else 0x40
            self.flags = self.flags & ~mask | (mask if value else 0)
            return [self.report() if self.band == FM else self.band_report()]
        if operation == SEEK:
            check(value in (3, 4), f"unserved seek direction {value}")
        if operation in (STORE, RECALL):
            check(1 <= value <= 10, f"no preset slot {value}")
        if operation == AUTOSTORE:
            check(value == 1, f"unserved autostore {value}")
        if self.band != FM:
            return self._wave_action(operation, value)
        if operation == SEEK:
            step = 1 if value == 3 else -1
            stations = [f for f in FREQUENCIES if (f - self.frequency) * step > 0]
            wrapped = FREQUENCIES[0 if step > 0 else -1]
            return self.tune((min if step > 0 else max)(stations, default=wrapped))
        if operation == RECALL:
            check(self.slots[value - 1], f"no preset {value}")
            return self.tune(self.slots[value - 1], value)
        if operation == STORE:
            self.slots[value - 1], self.slot = self.frequency, value
            return [self.memory(), self.report()]
        if operation == DIRECT:
            return self.tune(LOW + value)
        if operation == AUTOSTORE:
            searching = self.report(status=11)
            self.slots = list(FREQUENCIES) + [0] * (10 - len(FREQUENCIES))
            self.slot = self._slot_of(self.frequency)
            return [searching, self.memory(), self.report(status=9)]
        raise GuestError(f"tuner: unserved operation {operation:#x}")

    def _wave_action(self, operation, value):
        """The radio's operations on an AM band. With no reception a seek moves one channel
        and Autostore finds nothing."""
        wave = self.waves[self.band]
        direct, low, high, step = WAVES[self.band]
        channels = (high - low) // step + 1
        if operation == direct:
            check(value < channels, f"channel {value} is outside the band")
            wave.channel, wave.slot = value, 0
            return [self.band_report()]
        if operation == SEEK:
            searching = self.band_report(status=4 if value == 3 else 5)
            wave.channel = (wave.channel + (1 if value == 3 else -1)) % channels
            wave.slot = 0
            return [searching, self.band_report()]
        if operation == RECALL:
            check(wave.slots[value - 1] != EMPTY, f"no preset {value}")
            wave.channel, wave.slot = wave.slots[value - 1], value
            return [self.band_report()]
        if operation == STORE:
            wave.slots[value - 1], wave.slot = wave.channel, value
            return [self.bank(), self.band_report()]
        if operation == AUTOSTORE:
            searching = self.band_report(status=11)
            wave.slots, wave.slot = [EMPTY] * 10, 0
            return [searching, self.bank(), self.band_report(status=9)]
        if (operation, value) == (SETTLED, 0):
            return []
        raise GuestError(f"tuner: unserved operation {operation:#x} on AM")
