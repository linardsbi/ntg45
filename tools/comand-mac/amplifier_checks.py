"""Sound on the original AVUnit program with a simulated amplifier, offline, silent, no window.

`check_amplifier(resources)` runs the journeys with both equipment sets.
`python3 -B amplifier_checks.py ISO` adds timings, the heap check and PNGs in a new temporary
folder. The Mac receiver gets a stand-in driver that only records what it is told.
"""

import struct
import sys
import tempfile
from os import getloadavg
from pathlib import Path
from time import perf_counter

from amplifier import ACTION, AXES, QUERY, Amplifier
from av import AUDIO, AVUnit
from av_checks import (
    BANDS,
    MAIN,
    SOUND,
    START,
    SYSTEM_ROOT,
    SYSTEM_TAB,
    Drive,
    first_frame,
    p95,
)
from av_sources import DAB
from machine import GuestError
from menu import ALL_SOURCES, SOURCES, line_status
from process_checks import check, check_program
from receiver import Receiver
from tuner import FM, MW
from unit import Screen

FLAT = (0, 0, 0, 0)
BACK = 3  # the main page's focus below its three controls
# Where each page draws the mark that moves, as (left, top, right, bottom).
TONE_MARKS = {"treble": (0, 50, 136, 350), "bass": (136, 50, 272, 350)}
SPATIAL_MARK = (478, 194, 606, 322)


class Silent:
    """The receiver's audio driver: no player, library or network."""

    settings = None

    def audio_settings(self, *settings):
        self.settings = settings

    def audio_play(self, _):
        pass

    def audio_stop(self):
        self.settings = None

    def audio_state(self):
        return 0


class Timed(Screen):
    def __init__(self):
        super().__init__()
        self.scans = []

    def __call__(self, *submission):
        begin = perf_counter()
        super().__call__(*submission)
        self.scans.append(perf_counter() - begin)


class Sound(Drive):
    def __init__(self, resources, folder=None, levels=FLAT, sources=SOURCES):
        self.screen = Timed()
        unit = AVUnit(
            resources.image,
            resources,
            display=self.screen,
            now=START,
            line_status=line_status(sources),
            amplifier=Amplifier(levels),
        )
        super().__init__(unit, folder)
        self.host = Receiver(Silent())
        self.dial = unit.frame

    def writes(self):
        """The amplifier's commands so far: None for a query, else (operation, value)."""
        requests = self.unit.sub_cpu_requests.requests
        check(len(requests) < requests.maxlen, "no request was dropped")
        return [
            None if command == QUERY[0] else (data[3], data[4])
            for command, data in requests
            if command == QUERY[0] or (command == ACTION[0] and data[3] in AXES)
        ]

    def at(self, page, cursor, levels):
        """The page in front, and the same settings in it, the amplifier and the Mac."""
        unit = self.unit
        check(unit.sound_page == (page, cursor), f"{page} {cursor}, not {unit.sound_page}")
        check(unit.dialog is None, "no radio dialog behind Sound")
        check(unit.levels == levels, f"amplifier at {levels}, not {unit.levels}")
        shown = struct.unpack("4b", unit.process.read(unit.sound + 0xE0, 4))
        check(shown == levels, f"the unit holds {shown}, not {levels}")
        self.heard(levels)

    def heard(self, levels):
        unit = self.unit
        self.host.sync(unit.station, unit.levels, False, unit.process.now / 1000)
        if unit.station:
            check(self.host.driver.settings == (*levels, False), "the Mac receiver follows")

    def focus_sound(self):
        """The footer's Sound item, without choosing it."""
        item = SOUND if self.unit.tuner.band == FM else SOUND - 1  # medium wave has no Info
        self.press("down", "left", "left", "left", "left", *["right"] * item)
        self.focused = self.unit.frame

    def open(self, levels):
        count = len(self.writes())
        self.press("enter")
        check(self.writes()[count:].count(None) == 1, "opening Sound asks the amplifier")
        self.at("main", 1, levels)

    def close(self, key="back"):
        """Leave the main page. The footer must return exactly as it was."""
        if key == "enter":
            self.press("down")
            check(self.unit.sound_page == ("main", BACK), "focus on Back")
        self.press(key)
        check(self.unit.sound_page is None, "Sound closed")
        check(self.unit.frame == self.focused, "the footer returns unchanged")

    def mark(self, key, region):
        """Press and return (left, top) of what changed inside `region`."""
        before = self.unit.frame
        self.press(key)
        for _ in range(16):  # balance and fader redraw at the next refresh
            if self.unit.frame != before:
                break
            self.unit.tick(16)
        left, top, right, bottom = region
        xs, ys = [], []
        for y in range(top, bottom):
            a, b = (
                memoryview(frame)[y * 3200 + left * 4 : y * 3200 + right * 4].cast("I")
                for frame in (before, self.unit.frame)
            )
            changed = [left + x for x in range(right - left) if a[x] != b[x]]
            if changed:
                xs.append(changed[0])
                ys.append(y)
        check(xs, f"{key} moves the mark")
        return min(xs), min(ys)


def ordinary(sound):
    """Cancel, quick reopen, Back and Enter, the four settings and the application line."""
    unit = sound.unit
    sound.focus_sound()
    sound.open(FLAT)
    sound.shot("sound")
    main = unit.frame

    sound.press("enter")
    sound.at("bass", None, FLAT)
    sound.press("back")
    check(unit.frame == main and sound.writes() == [None], "an unchanged page writes nothing")

    # Both tone pages, then close and reopen before the unit has written either.
    sound.press("enter")
    first = sound.mark("up", TONE_MARKS["bass"])
    check(sound.mark("up", TONE_MARKS["bass"])[1] < first[1], "up raises the bass mark")
    sound.shot("bass")
    sound.press("back", "left", "enter")
    first = sound.mark("down", TONE_MARKS["treble"])
    check(sound.mark("down", TONE_MARKS["treble"])[1] > first[1], "down lowers the treble mark")
    check(unit.sound_page == ("treble", None), "on the treble page")
    sound.press("back")
    sound.close()
    pending = unit.levels == FLAT and sound.writes() == [None]
    check(pending, "both tone writes are still pending")
    levels = (-2, 2, 0, 0)
    sound.open(levels)

    sound.press("right", "enter")
    sound.at("balance-fader", None, levels)
    first = sound.mark("right", SPATIAL_MARK)
    check(sound.mark("right", SPATIAL_MARK)[0] > first[0], "right moves the balance mark right")
    first = sound.mark("up", SPATIAL_MARK)
    check(sound.mark("up", SPATIAL_MARK)[1] < first[1], "up moves the fader mark up")
    levels = (-2, 2, 2, 2)
    sound.at("balance-fader", None, levels)
    sound.shot("balance-fader")
    sound.press("enter")  # Enter keeps the settings, as Back does
    sound.at("main", 2, levels)
    sound.close("enter")
    sound.open(levels)
    sound.close()
    sound.press("back")
    sound.wait()
    check(unit.frame == sound.dial and unit.dialog == MAIN, "FM returns exactly")

    sound.press("up", "right", "right", "right", "enter")
    check(unit.target == SYSTEM_TAB, "System from the application line")
    unit.show(SYSTEM_ROOT)
    frozen = unit.frame
    unit.tick(1000)
    check(unit.frame == frozen, "a hidden program leaves the screen alone")
    unit.show(AUDIO)
    sound.wait()
    sound.focus_sound()
    sound.open(levels)
    sound.close()


def medium_wave(sound):
    """The same settings and writes while the receiver is on medium wave."""
    unit = sound.unit
    sound.press("back")
    sound.wait()
    levels = unit.levels
    sound.footer(BANDS)
    if DAB in unit.sources:
        sound.press("down")  # skip digital radio
    sound.press("down", "enter")
    sound.wait()
    check(unit.tuner.band == MW and unit.station is None, "medium wave")
    sound.focus_sound()
    sound.open(levels)
    sound.press("enter", "up", "back", "right", "enter", "left", "back")
    treble, bass, balance, fader = levels
    sound.at("main", 2, (treble, bass + 1, balance - 1, fader))
    sound.close()


def limits(sound, sign):
    """Each setting to one end, with one press beyond it, and the settings on reopening."""
    unit = sound.unit
    levels = list(unit.levels)
    sound.focus_sound()
    sound.open(tuple(levels))
    for cursor, axis, page, key in (
        (1, 1, "bass", "down" if sign > 0 else "up"),
        (0, 0, "treble", "up" if sign > 0 else "down"),
    ):
        sound.press(*["left"] * (1 - cursor), "enter")
        if page == "bass" and sign > 0:
            # The first changer scan at 72.5 s must not delay the pending amplifier write.
            unit.tick(72_400 - unit.process.now)
        count = len(sound.writes())
        sound.press(key)
        levels[axis] = 10 if key == "up" else -10
        frame = unit.frame
        sound.press(key)
        check(unit.frame == frame, f"{page} stops at its limit")
        check(len(sound.writes()) == count, "a tone is written after a pause")
        sound.wait(500)
        check(sound.writes()[count:] == [(AXES[axis], levels[axis] + 10)], f"{page} write")
        sound.at(page, None, tuple(levels))
        sound.press("back")
    sound.press("right", "right", "enter")
    for axis, key in ((2, "right" if sign > 0 else "left"), (3, "down" if sign > 0 else "up")):
        count = len(sound.writes())
        sound.press(key)
        sound.wait(250)
        levels[axis] = 10 if key in ("right", "up") else -10
        frame = unit.frame
        sound.press(key)
        sound.wait(250)
        check(unit.frame == frame, f"{key} stops at its limit")
        step = 4 if levels[axis] > 0 else 3
        check(sound.writes()[count:] == [(AXES[axis], step)] * 2, "one step for each press")
        sound.at("balance-fader", None, tuple(levels))
    sound.press("back")
    sound.close()
    sound.open(tuple(levels))
    sound.close("enter")


def refusals(unit):
    """What the amplifier does not know stops the run and changes nothing."""

    def command(number, data=b""):
        return struct.pack("<II", number, len(data)) + data

    def write(operation, value, band=unit.tuner.band, tail=0):
        return command(ACTION[0], bytes((1, band, 0, operation, value, 0, tail)))

    levels, due = unit.levels, unit._report_due
    treble, _, balance, _ = AXES
    for arguments, what in (
        (write(0x29, 1), "an unknown operation"),
        (write(treble, 21), "a tone beyond the limit"),
        (write(balance, 5), "an unknown step"),
        (write(treble, 10, band=MW if unit.tuner.band == FM else FM), "the other band"),
        (write(balance, 3, tail=1), "a changed tail"),
        (command(QUERY[0], b"\0"), "a query with data"),
        (command(0x9103), "an unserved command"),
    ):
        try:
            unit.sub_cpu_requests.answer(0, arguments)
        except GuestError:
            pass
        else:
            check(False, what + " fails")
        check((unit.levels, unit._report_due) == (levels, due), what + " changes nothing")
    try:
        Amplifier((11, 0, 0, 0))
    except ValueError:
        pass
    else:
        check(False, "a setting beyond the limit fails")


def check_amplifier(resources, folder=None):
    for sources, sign in ((SOURCES, 1), (ALL_SOURCES, -1)):
        nine = 9 * sign
        sound = Sound(resources, folder, sources=sources)
        try:
            ordinary(sound)
            medium_wave(sound)
            refusals(sound.unit)
            check_program(sound.unit.process)
        finally:
            sound.unit.close()
        sound = Sound(resources, levels=(nine, -nine, nine, -nine), sources=sources)
        try:
            limits(sound, sign)
            check_program(sound.unit.process)
        finally:
            sound.unit.close()
    print("Passed original AVUnit Sound journeys with both equipment sets")


def measure(resources, rounds=40):
    """Sustained steps apart from page changes, which load the disc's pictures."""
    sound = Sound(resources)
    try:
        unit = sound.unit
        steps, changes = [], []

        def cycle():
            sound.focus_sound()
            changes.append(first_frame(sound, "enter"))  # Sound
            changes.append(first_frame(sound, "enter"))  # bass
            steps.extend(first_frame(sound, key) for key in ("up", "down") * 3)
            changes.append(first_frame(sound, "back"))
            sound.press("right", "enter")
            steps.extend(first_frame(sound, key) for key in ("right", "left", "up", "down"))
            changes.append(first_frame(sound, "back"))
            sound.press("left")
            changes.append(first_frame(sound, "back"))
            sound.press("back")
            sound.wait()

        cycle()  # warm up
        steps.clear(), changes.clear(), sound.screen.scans.clear()
        used = unit.process.heap_used
        for _ in range(rounds):
            cycle()
        growth = unit.process.heap_used - used
        for name, samples in (
            ("sustained steps", steps),
            ("page changes", changes),
            ("scanouts", sound.screen.scans),
        ):
            median = sorted(samples)[len(samples) // 2] * 1000
            print(f"{len(samples)} {name}: median {median:.1f} ms, p95 {p95(samples):.1f} ms")
        print(f"heap growth {growth} B in {rounds} rounds")
        check(growth <= 64 << 10, "heap growth over 64 KiB")
        check_program(unit.process)
    finally:
        sound.unit.close()


if __name__ == "__main__":
    import ce
    from resources import Resources

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    shots = Path(tempfile.mkdtemp(prefix="comand-sound-"))
    print(f"load average {getloadavg()[0]:.1f}")
    started = perf_counter()
    check_amplifier(loaded, shots)
    print(f"checks {perf_counter() - started:.2f} s")
    measure(loaded)
    print(f"load average {getloadavg()[0]:.1f}")
    print(shots)
