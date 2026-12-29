"""A system import restarts the unit and restores the assigned favourite, offline and without
a window. It drives the production replacement, `SystemMenu.restored`, with the real notices.

`python3 -B restore_checks.py ISO` also prints timings.
"""

import struct
import sys
from math import ceil
from time import perf_counter
from types import SimpleNamespace

from menu import ALL_SOURCES
from notices_checks import Measured, transfer
from process_checks import check_program
from resources import Resources
from settings_peer_checks import (
    FAVOURITE,
    FIXED,
    LANGUAGES,
    READER,
    SD,
    USB,
    Checked,
    choices,
    close,
    design,
    language,
    load,
    open_row,
)
from system_menu import SystemMenu

# The equipped car, as `settings_peer_checks.Checked` advertises it.
MENU = SimpleNamespace(sources=ALL_SOURCES, selected={2000: 2001, 3000: 3001, 4000: 4002})


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND restore check failed: {what}")


class Restoring(SystemMenu):
    press, reader, until_closed = Checked.press, Checked.reader, Measured.until_closed

    def __init__(self, *args, **kw):
        self.results, self.key_times = [], []
        super().__init__(*args, **kw)
        deliver = self.settings.on_transfer_result
        self.settings.on_transfer_result = lambda tag: (self.results.append(tag), deliver(tag))


def favourite(unit, row, select=False):
    """The Favourite list's pixels with the cursor on a row, optionally assigning it."""
    open_row(unit, FAVOURITE)
    unit.press(*["down"] * row)
    check(unit.active == 19 and unit.focus == row, "the Favourite list")
    pixels = unit.frame
    if select:
        unit.press("enter")
    close(unit)
    return pixels


def mark(unit):
    return struct.unpack("<II", unit.process.read(unit.manager + 2152, 8))


def imported(unit, medium, tag):
    """Import the system settings and let the result notice close."""
    check(transfer(unit, 0, medium) == tag, f"import result {tag:#x}")
    check(unit.restored() is None, "no restart while the notice is open")
    if unit.notices.panel.rows:
        unit.press("enter")
    else:
        unit.until_closed()


def main(path):
    image = load(path)
    resources = Resources(image)
    started = perf_counter()
    unit = Restoring(resources, MENU, FIXED)
    entry, keys, restarts = perf_counter() - started, [], []
    try:
        # A non-default profile makes a lost setting or a wrong restart visible.
        open_row(unit, 0)
        unit.press("enter", "down", "down", "enter")
        close(unit)
        design(unit, 2)
        language(unit, LANGUAGES.index(4))
        open_row(unit, READER)
        unit.press("down", "down", "enter")
        close(unit)
        saved = choices(unit)
        check(saved == {"language": 4, "design": 2, "brightness": 8, "reader": 2}, f"{saved}")

        exported = {}
        for medium, row, assigned in ((SD, 7, 12), (USB, 2, 5)):
            favourite(unit, row, select=True)
            check(mark(unit) == (assigned, 0), f"assigned {assigned}, not {mark(unit)}")
            root, original = unit.frame, favourite(unit, row)
            check(transfer(unit, 1, medium) == 0xF48, "export")
            unit.until_closed()
            close(unit)
            record = struct.pack("<II", assigned, 0)
            _, assignment, sector = unit.settings.storage[medium + 1]
            exported[medium + 1] = assignment
            check(sector[472:480] == assignment == record, "the sector holds the assignment")

            favourite(unit, 0, select=True)
            design(unit, 3)
            language(unit, LANGUAGES.index(1))
            if medium == SD:
                other, frame = choices(unit), unit.frame
                imported(unit, USB, 0xF44)
                close(unit)
                check(unit.restored() is None, "an empty device restarts nothing")
                check(mark(unit) == (1, 0) and choices(unit) == other, "nothing was imported")
                check(unit.frame == frame, "the screen is unchanged")

            imported(unit, medium, 0xF45)
            check(mark(unit) == (1, 0), "the running program keeps its mark")
            check(choices(unit) == saved, "the profile is imported at once")
            storage, old, clock = unit.settings.storage, unit, unit.now()
            keys += unit.key_times
            started = perf_counter()
            unit = old.restored()
            restarts.append(perf_counter() - started)
            check(unit and unit is not old, "one replacement")
            check(unit.restored() is None, "only one restart")
            check(mark(unit) == (assigned, 1), f"the guest validated {mark(unit)}")
            check(unit.settings.favourite == struct.pack("<II", *mark(unit)), "its report")
            check(unit.settings.storage is storage, "the media stay attached")
            check(
                {k: v[1] for k, v in storage.items()} == exported, "each device keeps its own data"
            )
            check(unit.now() == unit.local_time == clock, "the time is kept")
            check(choices(unit) == saved and unit.night, f"{choices(unit)}")
            check(unit.frame == root, "the System screen is restored")
            check(favourite(unit, row) == original, "the Favourite list is restored")
            check_program(unit.process)
        keys += unit.key_times
    finally:
        unit.close()
    keys.sort()
    print(
        f"restore checks passed: first entry {entry:.2f} s, "
        f"restarts {', '.join(f'{t:.2f}' for t in restarts)} s, "
        f"{len(keys)} keys p95 {keys[ceil(0.95 * len(keys)) - 1]:.0f} ms"
    )


if __name__ == "__main__":
    main(sys.argv[1])
