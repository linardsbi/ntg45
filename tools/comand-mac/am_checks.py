"""AVUnit's medium, long and short wave journeys with a simulated receiver that receives nothing,
offline, silent and without a window.

`python3 -B am_checks.py ISO` runs them with both equipment sets, times warm input and leaves
PNGs of the checked screens in a new temporary folder.
"""

import struct
import sys
import tempfile
from pathlib import Path
from time import perf_counter

from av import DIGIT
from av_checks import (
    ACTION,
    LIST_HOLD,
    MAIN,
    errors,
    first_frame,
    open_unit,
    p95,
    quiet,
)
from av_sources import DAB, DISC, RADIO
from av_sources_checks import Sources
from machine import GuestError
from menu import ALL_SOURCES, SOURCES, line_status
from process_checks import check, check_program
from resources import Resources
from tuner import AUTOSTORE, EMPTY, FM, LW, MW, RECALL, SEEK, SETTLED, STORE, SW, WAVES
from unit import KEYS

AM_MAIN = "UI_RadioAMMainEcDialog"
LIST = "UI_RadioMemoryListDialog"
ENTRY = "UI_RadioEnterFreqDialog"
ROWS = {FM: 0, MW: 1, SW: 2, LW: 3}  # the band list, below digital radio where fitted
TYPED = {MW: 999, SW: 6050, LW: 198}  # kHz
# Footer items of an AM screen.
RADIO_OPTIONS, PRESETS, BANDS = range(3)


class Band:
    """One AM band on the screen, checked against the guest's own values."""

    def __init__(self, drive, band):
        self.drive, self.unit, self.band = drive, drive.unit, band
        self.op, self.low, self.high, self.step = WAVES[band]
        self.since = 0

    def word(self, offset):
        return self.unit.process.u32(self.unit.radio + offset)

    def values(self, offset, size):
        """Bytes of the guest's object for the band in use."""
        return self.unit.process.read(self.word(0x158) + offset, size)

    def table(self):
        return list(self.values(60, 10))

    def mark(self):
        self.since = self.drive.count()

    def sent(self, *expected):
        """Exactly these receiver operations have been asked for since `mark`, at rest."""
        self.drive.wait()
        requests = self.drive.sent(self.since)
        actions = [tuple(data[3:5]) for number, data in requests if number == ACTION and len(data) == 6]
        check(actions == list(expected), f"{self.band:x}: {actions}, not {list(expected)}")
        check(self.unit.station is None, f"{self.band:x}: nothing is received")
        self.mark()

    def dial(self, khz, slot=0):
        check(self.unit.dialog == AM_MAIN, f"AM dial, not {self.unit.dialog}")
        check(self.word(0x3BC) == khz, f"dial at {khz}, not {self.word(0x3BC)}")
        channel = (khz - self.low) // self.step
        check(self.values(26, 3) == bytes((slot, self.band, channel)), f"slot {slot} at {khz}")

    def switch(self):
        drive, unit = self.drive, self.unit
        drive.item(3 if unit.tuner.band == FM else BANDS)
        drive.pick(int(DAB in drive.sources) + ROWS[self.band])
        drive.wait(1500)
        drive.back(2)
        check(unit.tuner.band == self.band, f"band {self.band:x}")
        check(self.word(0x1BC) == self.band, f"{self.band:x}: the sound follows")
        drive.state(RADIO, f"{self.band:x}")
        self.mark()

    def enter(self, khz):
        """Type a frequency. The program rounds down to the grid and ignores one outside."""
        drive, unit = self.drive, self.unit
        drive.item(RADIO_OPTIONS)
        drive.pick(0)
        check(unit.dialog == ENTRY, "frequency entry")
        for digit in str(khz):
            unit.key(DIGIT + int(digit))
        if unit.dialog == ENTRY:
            drive.press("enter")
        if self.low <= khz <= self.high:
            self.sent((self.op, (khz - self.low) // self.step))
            self.dial(khz - (khz - self.low) % self.step)
        else:
            self.sent()
            drive.back(2)

    def seek(self, key, khz):
        self.drive.press(key)
        self.sent((SEEK, 3 if key == "right" else 4), (SETTLED, 0))
        self.dial(khz)

    def recall(self, slot, khz):
        self.unit.key(DIGIT + slot)
        self.sent((RECALL, slot))
        self.dial(khz, slot)

    def presets(self, stored):
        """The guest's table and the receiver's agree on `stored`, {slot: kHz}."""
        table = [EMPTY] * 10
        for slot, khz in stored.items():
            table[slot - 1] = (khz - self.low) // self.step
        check(self.table() == table, f"{self.band:x}: guest presets {self.table()}")
        check(self.unit.tuner.waves[self.band].slots == table, f"{self.band:x}: receiver presets")


def journey(band):
    """Dial limits, seek in both directions with wrap, and presets by key and by list."""
    drive, unit = band.drive, band.unit
    typed, low, high, step = TYPED[band.band], band.low, band.high, band.step
    band.switch()
    band.dial(low)
    quiet(unit)
    drive.shot(f"am-{band.band:x}")

    band.enter(low)
    band.seek("left", high)
    band.seek("right", low)
    for khz in (low + 1, high, high + 1, low - 1, high - 1, typed + step):
        band.enter(khz)
    stepped = unit.frame
    band.enter(typed)
    base = unit.frame
    band.seek("right", typed + step)
    check(unit.frame == stepped, "one seek step shows what typing it shows")
    band.seek("left", typed)
    check(unit.frame == base, "the opposite seek restores the dial")

    unit.key(DIGIT + 7)
    band.sent()
    unit.hold(DIGIT + 7, LIST_HOLD)
    band.sent((STORE, 7))
    band.dial(typed, 7)
    stored = unit.frame
    check(stored != base, "the preset number shows")

    band.enter(typed + step)
    drive.item(PRESETS)
    check(unit.dialog == LIST, "preset list")
    unit.hold(KEYS["enter"], LIST_HOLD)  # the first row
    band.sent((STORE, 1))
    band.dial(typed + step, 1)
    drive.shot(f"am-{band.band:x}-stored")
    band.presets({1: typed + step, 7: typed})
    drive.item(PRESETS)
    drive.pick(6)
    band.sent((RECALL, 7))
    band.dial(typed, 7)
    check(unit.frame == stored, "a list row recalls the same screen")
    band.recall(1, typed + step)
    band.recall(7, typed)
    check(unit.frame == stored, "a number key recalls the same screen")


def autostore(band):
    """Nothing is found, which empties this band's presets."""
    drive = band.drive
    drive.item(PRESETS)
    drive.press("up", "enter")
    drive.wait()
    band.sent((AUTOSTORE, 1))
    band.presets({})
    drive.back(2)


def queries_and_refusals(unit):
    """The reports the program may ask for again, and what stops the run."""
    tuner = unit.tuner
    wave = tuner.waves[tuner.band]
    before = wave.channel, wave.slot, list(wave.slots)
    for data, report in ((bytes(3), tuner.band_report()), (bytes((0, 0, 1)), tuner.bank())):
        check(tuner.commands[0x9201, 3](data) == [report], f"query {data.hex()}")
    direct = WAVES[tuner.band][0]
    other = next(op for op, *_ in WAVES.values() if op != direct)
    empty = wave.slots.index(EMPTY) + 1
    for operation, value in (
        (direct, 200),
        (other, 0),
        (0xB2, 0),
        (RECALL, empty),
        (RECALL, 11),
        (STORE, 0),
        (SEEK, 5),
        (AUTOSTORE, 2),
        (SETTLED, 1),
    ):
        data = bytes((1, tuner.band, 0, operation, value, 0))
        try:
            unit.sub_cpu_requests.answer(0, struct.pack("<II", ACTION, len(data)) + data)
        except GuestError:
            pass
        else:
            check(False, f"operation {operation:#x} {value} fails")
    check((wave.channel, wave.slot, wave.slots) == before, "refusals change nothing")
    errors(unit)


def run(resources, sources, folder=None):
    status = line_status(sources)
    status[3001], status[3002] = 1, 3  # the Telephone selection that the source checks expect
    unit = open_unit(resources, line_status=status)
    try:
        drive = Sources(unit, sources, folder)
        check(unit.dialog == MAIN, "FM dial")
        unit.hold(DIGIT + 7, LIST_HOLD)
        drive.wait()
        home, fm = unit.frame, (unit.tuner.frequency, unit.tuner.slot, list(unit.tuner.slots))

        bands = [Band(drive, b) for b in (MW, SW, LW)]
        for band in bands:
            journey(band)
            queries_and_refusals(unit)
        for band in bands:  # each band kept its channel and presets, also past another source
            band.switch()
            typed = TYPED[band.band]
            band.dial(typed, 7)
            band.presets({1: typed + band.step, 7: typed})
        screen = unit.frame
        drive.audio(DISC)
        drive.audio(RADIO)
        band.dial(TYPED[band.band], 7)
        check(unit.frame == screen, "the AM screen returns from another source")
        autostore(band)
        for band in bands[:-1]:
            band.switch()
            typed = TYPED[band.band]
            band.presets({1: typed + band.step, 7: typed})
            band.recall(1, typed + band.step)

        drive.item(BANDS)
        drive.pick(int(DAB in sources) + ROWS[FM])
        drive.wait(1500)
        drive.back(2)
        check(unit.tuner.band == FM and unit.process.u32(unit.radio + 0x1BC) == FM, "FM sounds")
        check((unit.tuner.frequency, unit.tuner.slot, unit.tuner.slots) == fm, "FM is kept")
        drive.state(RADIO, "back on FM")
        check(unit.frame == home, "the FM screen returns")
        unit.key(DIGIT + 1)
        drive.wait()
        check(unit.shown_frequency == fm[2][0], "an FM preset recalls")
        unit.key(DIGIT + 7)
        drive.wait()
        check(unit.shown_frequency == fm[0], "and back")

        milliseconds = measure(bands[0])
        check_program(unit.process)
        print(
            f"Passed original AVUnit AM journeys, {drive.name} equipment, "
            f"{unit.submissions} rendered frames, warm input p95 {milliseconds:.1f} ms"
        )
    finally:
        unit.close()


def measure(band):
    """Seconds to the first changed screen of warm seeks and preset recalls, as p95 in ms."""
    drive = band.drive
    band.switch()
    band.enter(TYPED[band.band])
    times = []
    for attempt in range(-5, 100):
        for key in ("right", "left", DIGIT + 1, DIGIT + 7):
            elapsed = first_frame(drive, key)
            if attempt >= 0:
                times.append(elapsed)
            drive.wait(500)
    return p95(times)


def check_am(resources, folder=None):
    started = perf_counter()
    for sources in (SOURCES, ALL_SOURCES):
        run(resources, sources, folder)
    print(f"AM checks {perf_counter() - started:.2f} s")


if __name__ == "__main__":
    import ce

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    shots = Path(tempfile.mkdtemp(prefix="comand-am-"))
    check_am(loaded, shots)
    print(shots)
