"""AVUnit's FM journeys with a simulated receiver, offline, silent and without a window.

`check_av(resources)` is the short run. `python3 -B av_checks.py ISO` adds every radio dialog,
timings, the heap check and PNGs of the checked screens in a new temporary folder.
"""

import struct
import sys
import tempfile
from collections import deque
from datetime import datetime
from math import ceil
from pathlib import Path
from time import perf_counter

from amplifier import Amplifier
from av import AUDIO, DIGIT, AVUnit
from machine import GuestError
from mac_panel import png
from process_checks import check, check_program
from resources import Resources
from settings_peer_checks import LANGUAGES, Checked, design, language
from tuner import FM, FREQUENCIES, MW, STATION_DATA, TA, Tuner
from unit import KEYS

START = datetime(2026, 6, 13, 8, 53)
# Routes: the screen AVUnit asks for behind the System tab, and CarConditioner's own.
SYSTEM_TAB, SYSTEM_ROOT = 0x09000100, 0x09000B00
# Footer items of the FM screen, left to right. Medium wave has no Info.
RADIO, PRESETS, INFO, BANDS, SOUND = range(5)
MW_BANDS = INFO
# Sub CPU command of the dial's arrival, and of an action on the receiver.
CONFIRM, ACTION = 0x9209, 0x9402
LIST_HOLD = 1500  # ms of a key held down to store a preset


def traffic(unit):
    """AVUnit's own traffic announcement setting, which its checkmark shows."""
    return unit.process.read(0x6298C9, 1)[0]  # getter at 0x3BDD30


def unread(unit):
    """Replies waiting in the queue of the unit's IPI client."""
    library = unit.process.modules["nstandardlib.dll"]
    return unit.process.call(library.address(477), unit.client + 28)


class Held(Tuner):
    """Keeps the receiver's traffic reports back while `hold` is set."""

    def __init__(self):
        self.hold, self.held = False, []
        super().__init__()

    def _action(self, data):
        reports = super()._action(data)
        if self.hold and data[3] == TA:
            self.held += reports
            return []
        return reports


def announcements(drive):
    """The favourite key, with the options in front, hidden, and past the reply queue's size."""
    unit = drive.unit
    drive.footer(RADIO)
    drive.press("down", "down", "down", "down")  # the TA row
    unit.tick(500)
    off, mode = unit.frame, unit.mode
    check(not traffic(unit), "announcements start off")

    unit.tuner.hold = True
    unit.announcements()
    unit.tick(500)
    check(not traffic(unit) and unit.frame == off, "nothing changes before the report")
    unit.tuner.hold = False
    unit._events.extend(unit.tuner.held)
    unit._settle()
    unit.tick(500)
    on = unit.frame
    changed = [i for i in range(800 * 480) if on[4 * i : 4 * i + 4] != off[4 * i : 4 * i + 4]]
    check(traffic(unit) and changed, "the report marks announcements")
    check(all(27 <= i % 800 <= 41 and 437 <= i // 800 <= 448 for i in changed), "only the mark")
    check(unit.mode == mode and unit.target is None, "the options stay in front")
    since = drive.count()
    drive.press("enter")  # the focus has not moved, so this is the TA row again
    unit.tick(500)
    check(operations(drive, since) == [TA] and not traffic(unit), "menu switches it back")
    check(unit.frame == off, "the unmarked options return")
    drive.press("back")
    drive.wait()

    unit.show(SYSTEM_ROOT)
    frozen = unit.frame
    unit.announcements()
    check(traffic(unit) and unit.frame == frozen, "hidden change leaves the screen alone")
    check(unit.target is None, "a hidden favourite asks for no screen")
    unit.show(AUDIO)
    drive.wait()
    drive.footer(RADIO)
    drive.press("down", "down", "down", "down")
    unit.tick(500)
    check(unit.frame == on, "the hidden change shows in the options")
    drive.press("back")
    drive.wait()

    used, times = unit.process.heap_used, []
    for press in range(72):
        start = perf_counter()
        unit.announcements()
        times.append(perf_counter() - start)
        check(traffic(unit) == press % 2, f"favourite press {press + 1}")
    check(not unread(unit), "no reply is left unread")
    check(unit.process.heap_used == used, "repeats keep the heap")
    drive.on(MAIN)
    return p95(times)


def p95(samples):
    return sorted(samples)[ceil(0.95 * len(samples)) - 1] * 1000


class Drive:
    """Keys and time, as the unit's controls give them."""

    def __init__(self, unit, folder=None):
        self.unit, self.folder = unit, folder
        self.inputs = 0
        # `sent` counts from the start of a step, so keep more than the log of the last requests.
        log = unit.sub_cpu_requests
        log.requests = deque(log.requests, maxlen=4096)

    def press(self, *names):
        for name in names:
            self.inputs += 1
            self.unit.key(KEYS[name])

    def wait(self, ms=750):
        """Pass time as the window does, past the program's own delays."""
        for _ in range(ms // 250):
            self.unit.tick(250)

    def footer(self, item):
        """Open a footer item from the dial or the footer itself. The focus is remembered,
        so go to the left end first."""
        self.press("down", "left", "left", "left", "left", *["right"] * item, "enter")

    def info(self, name):
        self.footer(INFO)
        self.wait(500)
        check(self.unit.process.u32(self.unit.fm + 0x3424) == 1, "Info opens")
        self.shot(name)
        row = self.unit.frame[254 * 3200 : 283 * 3200]
        self.press("enter")
        self.wait(500)
        return row

    def sent(self, since):
        requests = self.unit.sub_cpu_requests.requests
        return list(requests)[since:]

    def count(self):
        return len(self.unit.sub_cpu_requests.requests)

    def turn(self, key, ticks=None):
        """Turn the dial one station. The first frame follows the key, then the animation runs
        until the program says the dial has arrived."""
        unit, before, since = self.unit, self.unit.frame, self.count()
        unit.key(KEYS[key])
        for _ in range(100):
            begin = perf_counter()
            unit.tick(16)
            if ticks is not None:
                ticks.append(perf_counter() - begin)
            if any(command == CONFIRM for command, _ in self.sent(since)):
                break
        else:
            check(False, "the dial arrives")
        check(unit.frame != before, "the dial moved")
        self.wait(500)

    def shot(self, name):
        if self.folder:
            png(self.unit.frame, self.folder / f"{name}.png")

    def on(self, dialog, frequency=None):
        check(self.unit.dialog == dialog, f"{dialog} is shown, not {self.unit.dialog}")
        if frequency:
            unit = self.unit
            check(unit.tuner.frequency == unit.shown_frequency == frequency, f"tuned {frequency}")
            check(unit.station == STATION_DATA.get(frequency), "station for the Mac receiver")


MAIN = "UI_RadioFMMainEcDialog"


def operations(drive, since):
    return [data[3] for command, data in drive.sent(since) if command == ACTION]


def quiet(unit):
    """With nothing moving, time draws nothing."""
    drawn = unit.submissions
    for _ in range(8):
        unit.tick(250)
    check(unit.submissions == drawn, f"idle time draws {unit.submissions - drawn} frames")


def journey(drive):
    """Dial, presets, long press, Info and options."""
    unit = drive.unit
    drive.on(MAIN, 1055)
    home = unit.frame
    check(home and len(home) == 800 * 480 * 4 and len(set(home)) > 4, "FM pixels")
    quiet(unit)
    drive.shot("fm")
    atlanta = b"NOAA Weather Radio - Atlanta KEC80\0"
    check(unit.process.read(unit.band_data + 0x181, len(atlanta)) == atlanta, "initial RadioText")

    drive.turn("right")
    drive.on(MAIN, 1038)
    drive.turn("left")
    drive.on(MAIN, 1055)
    check(unit.frame == home, "the same station gives the same screen")

    since = drive.count()
    unit.key(DIGIT + 1)
    drive.on(MAIN, 957)
    check(operations(drive, since) == [0x57], "number key recalls a preset")
    unit.hold(DIGIT + 7, LIST_HOLD)
    drive.wait(500)
    check(unit.tuner.slots[6] == 957 and unit.tuner.slot == 7, "long press stores a preset")
    drive.shot("stored")

    drive.footer(PRESETS)
    drive.on("UI_RadioMemoryListDialog")
    drive.shot("presets")
    drive.press("back")
    drive.wait()
    drive.on(MAIN, 957)

    monterey = b"NOAA Weather Radio - Monterey KEC49\0"
    check(unit.process.read(unit.band_data + 0x181, len(monterey)) == monterey, "preset RadioText")
    drive.info("info")

    drive.footer(RADIO)
    drive.on("UI_RadioSubFMEcDialog")
    drive.shot("options")
    drive.press("back")
    drive.wait()
    drive.on(MAIN)


def bands(drive):
    """Medium wave, which is empty, and back to FM."""
    unit = drive.unit
    frequency = unit.tuner.frequency
    drive.footer(BANDS)
    drive.on("UI_RadioSubMenuCenterEcDialog")
    drive.shot("bands")
    drive.press("down", "enter")
    drive.wait()
    check(unit.tuner.band == MW and unit.station is None, "medium wave has no station")
    drive.on("UI_RadioAMMainEcDialog")
    drive.shot("mw")
    drive.footer(MW_BANDS)
    drive.press("up", "enter")
    drive.wait()
    check(unit.tuner.band == FM, "back on FM")
    drive.on(MAIN, frequency)


def leave_and_return(drive):
    unit = drive.unit
    drive.press("back")
    drive.wait()
    home = unit.frame
    drive.press("up")
    check(unit.target is None, "the tab bar asks for nothing by itself")
    drive.press("right", "right", "right", "enter")
    check(unit.target == SYSTEM_TAB, f"System asks for its screen, not {unit.target}")
    drive.shot("system-asked")
    frozen = unit.frame
    unit.show(SYSTEM_ROOT)
    unit.tick(1000)
    check(unit.frame == frozen, "a hidden program leaves the screen alone")
    unit.show(AUDIO)
    drive.wait()
    drive.on(MAIN, 957)
    drive.press("up")
    check(unit.frame != home, "input is taken again")
    drive.press("down")


def errors(unit):
    """Unknown commands, sizes and values stop the run with a name."""

    def command(number, data=b""):
        return struct.pack("<II", number, len(data)) + data

    band = unit.tuner.band
    for arguments, what in (
        (command(0x9103), "an unserved command"),
        (command(0x9201, b"\0\0\3"), "an unknown preset query"),
        (command(0x9201, b"\0\0"), "a wrong size"),
        (command(ACTION, bytes((1, band, 0, 0x77, 0, 0, 0))), "an unknown operation"),
        (command(0x920A, bytes(6)), "an unknown preview"),
    ):
        try:
            unit.sub_cpu_requests.answer(0, arguments)
        except GuestError:
            pass
        else:
            check(False, what + " fails")


def open_unit(resources, **options):
    return AVUnit(resources.image, resources, now=START, **options)


def check_av(resources, folder=None):
    unit = open_unit(resources, tuner=Held())
    try:
        drive = Drive(unit, folder)
        journey(drive)
        leave_and_return(drive)
        errors(unit)
        latency = announcements(drive)
        check_program(unit.process)
        print(
            f"Passed original AVUnit FM journeys, {len(unit.process.modules)} modules and "
            f"{unit.submissions} rendered frames, favourite p95 {latency:.1f} ms"
        )
    finally:
        unit.close()


def check_dialogs(resources, folder):
    """The five-station lap, the source list, the station list, frequency entry, switches,
    Autostore, bands and seek without a station list."""
    unit = open_unit(resources)
    try:
        drive = Drive(unit, folder)
        home, frames, order = unit.frame, {}, []
        for key in ["right"] * 5 + ["left"] * 5:
            drive.turn(key)
            frequency = unit.tuner.frequency
            drive.on(MAIN, frequency)
            order.append(frequency)
            check(frames.setdefault(frequency, unit.frame) == unit.frame, f"{frequency} repeats")
        check(len(frames) == 5 and unit.frame == home, f"five stations and back, {order}")

        since = drive.count()  # two turns before the dial has moved
        drive.press("right", "right")
        for _ in range(100):
            unit.tick(16)
        drive.wait()
        arrivals = [command for command, _ in drive.sent(since) if command == CONFIRM]
        check(len(arrivals) == 1, "a burst of turns arrives once")
        drive.on(MAIN, unit.tuner.frequency)
        drive.turn("left")
        drive.turn("left")
        drive.on(MAIN, 1055)

        drive.press("up", "enter")
        check(unit.frame != home, "the Audio tab opens the sources")
        drive.shot("sources")
        drive.press("back", "down")
        drive.wait()

        drive.footer(RADIO)
        drive.press("enter")  # Station list, the first option
        drive.on("UI_RadioStationListEcDialog")
        drive.shot("station-list")
        drive.press("down", "enter")
        drive.wait()
        drive.on(MAIN, 1038)

        drive.footer(RADIO)
        drive.press("down", "enter")  # Frequency entry
        drive.on("UI_RadioEnterFreqDialog")
        drive.shot("entry")
        for digit in (9, 8, 5):
            unit.key(DIGIT + digit)
        drive.press("enter")
        drive.wait()
        drive.on(MAIN, 985)
        drive.shot("direct")
        no_signal = drive.info("no-signal")
        drive.press("back")
        drive.wait()

        # 98.5 has no RDS name or audio. A preset still carries its channel.
        unit.hold(DIGIT + 7, LIST_HOLD)
        drive.wait()
        drive.on(MAIN, 985)
        # The guest changes the surrounding labels with the previous station.
        title = slice(239 * 3200, 297 * 3200)
        stored = unit.frame[title]
        unit.key(DIGIT + 1)
        drive.wait()
        drive.on(MAIN, FREQUENCIES[0])
        check(drive.info("station-info") != no_signal, "a station supplies programme text")
        drive.press("back")
        drive.wait()
        unit.key(DIGIT + 7)
        drive.wait()
        drive.on(MAIN, 985)
        check(unit.frame[title] == stored and unit.station is None, "recall an unnamed channel")
        check(drive.info("no-signal-recalled") == no_signal, "an empty channel drops old RadioText")

        drive.footer(RADIO)
        drive.press("down", "down", "down", "enter")  # Frequency fix
        since = drive.count()
        drive.press("down", "enter")  # TA
        check(unit.tuner.flags == 0xC0 and operations(drive, since) == [0xD1], "both switches")
        drive.shot("switches")
        drive.press("back")
        drive.wait()

        drive.footer(PRESETS)
        unit.tuner.slots[:] = [0] * 10
        since = drive.count()
        drive.press("up", "enter")  # Autostore, above the first preset
        drive.wait()
        check(operations(drive, since) == [0x54], "Autostore is asked for")
        check(unit.tuner.slots[:5] == list(FREQUENCIES), "Autostore fills the presets")
        drive.shot("autostore")
        drive.press("down", "down")
        since = drive.count()
        drive.press("enter")
        check(operations(drive, since) == [0x57], "a list row recalls")
        drive.wait()
        drive.on(MAIN)
        drive.footer(PRESETS)
        drive.press("down")
        since = drive.count()
        unit.hold(KEYS["enter"], LIST_HOLD)
        check(0x58 in operations(drive, since), "a held list row stores")
        drive.press("back")
        drive.wait()
        bands(drive)
        check_program(unit.process)
    finally:
        unit.close()

    unit = open_unit(resources, tuner=Tuner(listing=False))
    try:
        drive = Drive(unit, folder)
        home, order = unit.frame, []
        for key in ["right"] * 5 + ["left"] * 5:
            since = drive.count()
            unit.key(KEYS[key])
            drive.wait(250)
            check(operations(drive, since) == [0x52], "without a list the program seeks")
            order.append(unit.tuner.frequency)
            drive.on(MAIN, order[-1])
        check(order[:5] == [1063, 1078, 957, 1038, 1055], f"seek order {order}")
        check(unit.frame == home, "seek returns to the same screen")
    finally:
        unit.close()
    print("Passed five-station lap, radio dialogs, Autostore, bands and seek")


def check_settings(resources, folder):
    """System's language and day or night reach a running AVUnit while it is hidden."""
    levels = 3, -2, 1, 4
    german = Resources(resources.image, "de")
    begin = perf_counter()
    unit = open_unit(resources, amplifier=Amplifier(levels))
    print(f"AVUnit entry {perf_counter() - begin:.2f} s")
    system = fresh = None
    try:
        system = Checked(resources.image, resources)
        drive = Drive(unit, folder)
        drive.turn("left")  # leave the boot station
        frequency = unit.tuner.frequency
        english = unit.frame
        unit.show(SYSTEM_ROOT)  # hidden from here on, as when System is in front
        frames = {}
        for number, row, name in ((4, 2, "german-night"), (4, 3, "german-day"), (1, 3, "english")):
            if system.state["language"] != number:
                language(system, LANGUAGES.index(number))
            if system.night != (row == 2):
                design(system, row)
            begin = perf_counter()
            unit.apply_settings(system.state["language"], system.night)
            applied = perf_counter() - begin
            begin = perf_counter()
            unit.apply_settings(system.state["language"], system.night)
            repeated = perf_counter() - begin
            unit.show(AUDIO)
            drive.wait()
            drive.on(MAIN, frequency)
            check(unit.levels == levels, "sound settings survive")
            frames[name] = unit.frame
            drive.shot(name)
            unit.show(SYSTEM_ROOT)
            print(f"{name}: apply {applied * 1000:.0f} ms, repeat {repeated * 1000:.3f} ms")
        check(len(set(frames.values())) == 3, "German, night and English differ")
        check(frames["english"] == english, "English day restores the first frame")

        fresh = open_unit(german, amplifier=Amplifier(levels), tuner=Tuner(frequency))
        check(fresh.frame == frames["german-day"], "German as after a boot in German")
        check_program(unit.process)
        check_program(system.process)
    finally:
        for program in (unit, system, fresh):
            if program:
                program.close()
    print("Passed live language and day or night changes")


def first_frame(drive, key):
    """Seconds from the press to the first changed screen, animating if it needs to."""
    unit, before = drive.unit, drive.unit.frame
    drive.inputs += 1
    begin = perf_counter()
    unit.key(KEYS.get(key, key))
    while unit.frame == before and perf_counter() - begin < 1:
        unit.tick(16)
    elapsed = perf_counter() - begin
    check(unit.frame != before, f"{key} redraws")
    return elapsed


def measure(resources):
    begin = perf_counter()
    unit = AVUnit(resources.image, resources, now=START)
    try:
        print(f"boot to FM pixels {perf_counter() - begin:.2f} s")
        drive = Drive(unit)
        latencies, ticks, background = [], [], []

        def round_trip():
            """Dial, footer, menus and lists: every press here changes the screen."""
            for key in ("right", "left"):
                latencies.append(first_frame(drive, key))
                for _ in range(100):
                    since = drive.count()
                    start = perf_counter()
                    unit.tick(16)
                    ticks.append(perf_counter() - start)
                    if any(command == CONFIRM for command, _ in drive.sent(since)):
                        break
                drive.wait(500)
            latencies.append(first_frame(drive, "down"))  # the footer
            drive.press("left", "left", "left", "left")
            for key in ("right", "right"):
                latencies.append(first_frame(drive, key))
            background.append(first_frame(drive, "enter"))  # Info
            background.append(first_frame(drive, "enter"))
            latencies.extend(first_frame(drive, key) for key in ("left", "enter"))  # Presets
            latencies.extend(first_frame(drive, "down") for _ in range(8))
            latencies.extend(first_frame(drive, "up") for _ in range(8))
            latencies.append(first_frame(drive, "back"))
            drive.wait()
            background.append(first_frame(drive, "up"))  # back to the dial
            drive.wait(500)

        round_trip()  # warm up
        latencies.clear(), ticks.clear(), background.clear()
        used = unit.process.heap_used
        first = drive.inputs
        while len(latencies) < 300 or drive.inputs - first < 700:
            round_trip()
        growth = unit.process.heap_used - used
        print(
            f"{len(latencies)} presses, first changed frame p95 {p95(latencies):.1f} ms "
            f"(median {sorted(latencies)[len(latencies) // 2] * 1000:.1f} ms)"
        )
        print(f"{len(ticks)} animation ticks p95 {p95(ticks):.1f} ms")
        print(f"{len(background)} Info and dial or footer changes p95 {p95(background):.1f} ms")
        idle = []
        drive.wait(2000)
        for _ in range(200):
            start = perf_counter()
            unit.tick(250)
            idle.append(perf_counter() - start)
        print(f"200 idle ticks p95 {p95(idle):.2f} ms")
        print(f"{drive.inputs - first} inputs, heap growth {growth} B")
        check(growth <= 64 << 10, "heap growth over 64 KiB")
    finally:
        unit.close()


if __name__ == "__main__":
    import ce

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    shots = Path(tempfile.mkdtemp(prefix="comand-av-"))
    started = perf_counter()
    check_av(loaded, shots)
    print(f"short checks {perf_counter() - started:.2f} s")
    check_dialogs(loaded, shots)
    check_settings(loaded, shots)
    measure(loaded)
    print(shots)
