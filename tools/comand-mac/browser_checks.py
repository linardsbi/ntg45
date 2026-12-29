"""The original Browser.exe's carousel and settings, offline, silent and without a window.

`check_browser(resources)` is the short run. `python3 -B browser_checks.py ISO` adds timings, a
press cycle with the heap check and PNGs of the checked screens in a new temporary folder.
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from statistics import median
from time import perf_counter

from av_checks import SYSTEM_ROOT, p95, png
from browser import ROOT, Browser
from menu import ALL_SOURCES, SOURCES, line_status
from process import MAPPINGS
from process_checks import check, check_program
from unit import KEYS, SUBMIT

START = datetime(2013, 6, 26, 8, 53)
SYSTEM_TAB = 0x09000100  # what the System tab asks HMI Manager for
NAVIGATION, SYSTEM = 1000, 5000  # application line ids of two tabs


class Timed:
    """Time each scanout, and the first colour frame that differs after an input."""

    def __init__(self, display):
        self.display, self.scanouts = display, []
        self.before = self.since = self.first = None

    @property
    def frame(self):
        return self.display.frame

    def watch(self):
        self.before, self.since, self.first = self.frame, perf_counter(), None

    def __call__(self, process, code, ib, il):
        started = perf_counter()
        self.display(process, code, ib, il)
        if code == SUBMIT:
            finished = perf_counter()
            self.scanouts.append(finished - started)
            if self.before is not None and self.frame != self.before:
                self.first, self.before = finished - self.since, None


def press(unit, name, depth=1, focus=3, *, changes=True, target=None):
    frame, seen = unit.frame, unit.keys_seen
    unit.key(KEYS[name])
    check(unit.keys_seen == seen + 2, f"{name} reaches the program as press and release")
    check((unit.depth, unit.focus) == (depth, focus), f"{name} leaves {unit.state}")
    check((unit.frame != frame) == changes, f"{name} redraws the screen")
    check(unit.target == target, f"{name} asks for {unit.target}, not {target}")


def carousel(unit, shot):
    """Turn to the second card and back."""
    original = unit.frame
    check(unit.selection == 0, "the first card is in front")
    press(unit, "right")
    moving = unit.frame
    unit.tick(250)
    check(unit.selection == 1 and unit.frame != moving, "the carousel animates")
    shot("motion", moving)
    shot("second", unit.frame)
    press(unit, "left")
    unit.tick(250)
    check(unit.selection == 0 and unit.frame == original, "left restores the first card")


def choose(unit, shot):
    """Settings, automatic disconnect, the other of 5 and 15 minutes, and out again."""
    original, before = unit.frame, unit.timeout
    press(unit, "down", focus=5)
    press(unit, "enter", 2, 5)
    shot("settings", unit.frame)
    press(unit, "down", 2, 5)
    press(unit, "enter", 3, 5)
    shot("choices", unit.frame)
    press(unit, "down", 3, 5)
    if before == 15:
        press(unit, "up", 3, 5)
    press(unit, "enter", 3, 5, changes=False)
    unit.tick(50)  # the mark follows on the next refresh
    unit.tick(300)  # and the program closes the choices by itself
    after = 5 if before == 15 else 15
    check((unit.timeout, unit.depth) == (after, 2), f"{after} minutes chosen: {unit.state}")
    shot("chosen", unit.frame)
    press(unit, "back", 1, 5)
    press(unit, "up")
    check(unit.frame == original, "the settings close to the same carousel")
    return after


def system_tab(unit, shot):
    """Ask for System on the application line, hide the program and bring it back."""
    original = unit.frame
    press(unit, "up", focus=4)
    check(unit.tab == 6000, "COMAND Online is the current tab")
    shot("tabs", unit.frame)
    press(unit, "left", focus=4)
    check(unit.tab == SYSTEM, "the System tab")
    press(unit, "enter", focus=4, changes=False, target=SYSTEM_TAB)
    unit.show(SYSTEM_ROOT)
    unit.peer.target = None  # HMI Manager has handled the request
    unit.show(ROOT)
    check(unit.frame == original and unit.focus == 3, "shown again as it started")


def settings_of_system(unit, shot):
    """System's language and night state reach the hidden program."""
    original = unit.frame
    frames = {}
    for language, night, name in ((1, True, "night"), (4, True, "german-night")):
        unit.show(SYSTEM_ROOT)
        unit.apply_settings(language, night)
        unit.show(ROOT)
        frames[name] = unit.frame
        shot(name, unit.frame)
    unit.show(SYSTEM_ROOT)
    unit.apply_settings(1, False)
    unit.show(ROOT)
    check(len({original, *frames.values()}) == 3, "night and German differ")
    check(unit.frame == original, "English by day restores the first frame")


def journey(unit, shot):
    check((unit.depth, unit.focus, unit.selection, unit.tab) == (1, 3, 0, 0), f"{unit.state}")
    check(len(unit.frame) == 800 * 480 * 4, "RGBA frame")
    shot("globe", unit.frame)
    carousel(unit, shot)
    after = choose(unit, shot)
    system_tab(unit, shot)
    return after


def check_browser(resources, folder=None):
    def shot(name, frame):
        if folder:
            png(frame, folder / f"{name}.png")

    for sources in (SOURCES, ALL_SOURCES):
        sector = None
        for timeout in (15, 5):  # a fresh unit, then a restart with what it saved
            unit = Browser(
                resources.image, resources, now=START,
                line_status=line_status(sources), sector=sector,
            )  # fmt: skip
            try:
                check(unit.timeout == timeout, f"{timeout} minutes at boot, not {unit.timeout}")
                if timeout == 15:
                    check(journey(unit, shot) == 5, "five minutes chosen")
                    settings_of_system(unit, shot)
                else:
                    shot("restored", unit.frame)
                check_program(unit.process)
                active = [key for key, pc in unit.process.externs.items()
                          if unit.process.callbacks.get(pc)]  # fmt: skip
                check(active == [("winsock.dll", "WSAStartup")], f"bound imports {active}")
                sector = unit.sector
                folder = folder if timeout == 15 else None
            finally:
                unit.close()
        folder = None
    print("Passed original Browser.exe on both equipment profiles")


def report(name, samples, goal):
    if not samples:
        return
    value = p95(samples)
    print(
        f"{name:28} n={len(samples):4} median {median(samples) * 1000:7.1f} ms "
        f"p95 {value:7.1f} ms, goal <{goal} ms {'met' if value < goal else 'MISSED'}"
    )


def measure(resources, launches=3, presses=600):
    boots, keys, firsts, scanouts = [], [], [], []
    for i in range(launches):
        started = perf_counter()
        unit = Browser(resources.image, resources, now=START)
        boots.append(perf_counter() - started)
        try:
            unit.display = timed = Timed(unit.display)
            process = unit.process
            warm = 0
            for n in range(presses if i == 0 else 60):
                name = ("right", "left")[n % 2]
                timed.watch()
                begin = perf_counter()
                unit.key(KEYS[name])
                keys.append(perf_counter() - begin)
                check(timed.first is not None, "a changed frame")
                firsts.append(timed.first)
                unit.tick(250)
                if n == 99:
                    warm = process.heap_used
            check(unit.selection == 0, "back at the first card")
            if i == 0:
                growth = process.heap_used - warm
                print(
                    f"{presses} presses: heap {process.heap_used >> 10} KiB, growth after 100 "
                    f"{growth} B, handles {len(process.objects)}, threads {len(process.threads)}, "
                    f"mappings {(process.mapping_top - MAPPINGS) >> 10} KiB"
                )
                check(growth <= 64 << 10, "heap growth over 64 KiB")
            scanouts += timed.scanouts
        finally:
            unit.close()
    report("first screen, ISO already read", boots, 1000)
    report("key, first changed frame", firsts, 50)
    report("key, until settled", keys, 50)
    report("scanout", scanouts, 16)


if __name__ == "__main__":
    import resource

    import ce
    from resources import Resources

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    folder = Path(tempfile.mkdtemp(prefix="comand-online-"))
    print(f"Frames {folder}", flush=True)
    started = perf_counter()
    check_browser(loaded, folder)
    print(f"browser checks {perf_counter() - started:.2f} s", flush=True)
    measure(loaded)
    print(f"peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 20} MiB")
