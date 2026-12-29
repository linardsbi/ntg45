"""PIM.exe's solo journeys on an empty book, offline and without a window.

`check_pim(resources)` is the short run. `python3 -B pim_checks.py ISO` adds timings and PNGs
of the checked screens in a new temporary folder. Saving a name needs CarConditioner's
keyboard and HMI Manager's notices, which this file does not run.
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter

import ce
from av_checks import p95, png
from pim import BOOK, EDITOR_VIEW, PIM
from process_checks import check, check_program
from resources import Resources
from unit import KEYS

START = datetime(2013, 6, 26, 8, 53)
ENGLISH, GERMAN = 1, 4


def open_unit(resources, **storage):
    return PIM(resources.image, resources, now=START, **storage)


def check_empty_book(unit):
    check(unit.ready_book and unit.stack == [0] and not unit.names, "empty book")
    databases = unit.volume.files.values()
    check(len(databases) == 12, "the program made its databases")
    check(all(data.startswith(b"SQLite format 3\0") for data in databases), "SQLite files")
    frame = unit.frame
    check(frame and len(frame) == 800 * 480 * 4 and len(set(frame)) > 4, "PIM pixels")
    return frame


def check_pim(resources, folder=None):
    def shot(unit, name):
        if folder:
            png(unit.frame, folder / f"{name}.png")

    unit = open_unit(resources)
    try:
        check_program(unit.process)
        book = check_empty_book(unit)
        shot(unit, "book")
        submitted = unit.submissions
        for _ in range(20):
            unit.tick(250)
        check(unit.submissions == submitted and unit.frame == book, "an idle book draws nothing")

        unit.apply_settings(GERMAN, True)
        check(unit.frame != book, "System's night and German reach the book")
        shot(unit, "german-night")
        unit.apply_settings(ENGLISH, False)
        check(unit.frame == book, "and back")
        unit.hide()
        unit.show(BOOK)
        check(unit.frame == book, "hidden and shown again")

        unit.key(KEYS["enter"])
        request = unit.keyboard_request
        check(unit.stack == [0, EDITOR_VIEW] and request, "New opens the editor")
        check(len(request.payload) == 90 and not unit.refresh, "and asks for the keyboard")
        shot(unit, "editor")
        check_program(unit.process)
        volume, sector = unit.volume, unit.sector
    finally:
        unit.close()

    unit = open_unit(resources, volume=volume, sector=sector)
    try:
        check(check_empty_book(unit) == book, "a restarted program reads its book back")
        check_program(unit.process)
    finally:
        unit.close()


def main():
    iso = Path(sys.argv[1])
    resources = Resources(ce.Image(ce.read_iso(iso), iso))
    folder = Path(tempfile.mkdtemp(prefix="pim-checks-"))
    start = perf_counter()
    check_pim(resources, folder)
    print(f"PIM checks passed in {perf_counter() - start:.1f} s, pictures in {folder}")

    start = perf_counter()
    unit = open_unit(resources)
    try:
        print(f"first frame {1000 * (perf_counter() - start):.0f} ms")
        idle = []
        for _ in range(200):
            start = perf_counter()
            unit.tick(250)
            idle.append(perf_counter() - start)
        unit.key(KEYS["back"])
        unit.key(KEYS["up"])
        unit.key(KEYS["enter"])  # the Telephone item's menu
        keys = []
        for key in ("down", "up") * 30:
            start = perf_counter()
            unit.key(KEYS[key])
            keys.append(perf_counter() - start)
        print(f"idle 250 ms p95 {p95(idle):.1f} ms, warm key p95 {p95(keys):.1f} ms")
        check_program(unit.process)
    finally:
        unit.close()


if __name__ == "__main__":
    main()
