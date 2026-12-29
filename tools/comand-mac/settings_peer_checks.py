"""Boot CarConditioner with the settings peer and check it, offline and without a window.

`python3 -B settings_peer_checks.py ISO`.
"""

import sys
from datetime import datetime
from time import perf_counter
from types import SimpleNamespace

import ce
from ccn import CarConditioner
from machine import GuestError
from menu import ALL_SOURCES, line_status
from process_checks import check_program
from resources import Resources
from settings_peer import IMPORT
from unit import KEYS

FIXED = datetime(2013, 6, 26, 8, 53)


class Checked(CarConditioner):
    """The equipped car: every unit, language, camera and data transfer."""

    def __init__(self, image, resources):
        self.results, self.key_times = [], []
        super().__init__(image, resources, True, FIXED, line_status=line_status(ALL_SOURCES))
        self.settings.on_transfer_result = self.results.append

    def press(self, *names):
        """Press keys, then let each one's timers and notices finish."""
        for name in names:
            start = perf_counter()
            self.key(KEYS[name])
            self.key_times.append(1000 * (perf_counter() - start))

    @property
    def reader(self):
        return self.process.read(self.manager + 1256, 1)[0]


def load(path):
    return ce.Image(ce.read_iso(path), path)


# Rows of the Settings list and of the two transfer data lists.
READER, LANGUAGE, FAVOURITE, TRANSFER = 1, 4, 5, 7
LANGUAGES = (10, 4, 1, 6, 5, 8, 7, 14, 3, 17, 18)  # in the order of the list
SD, USB = 0, 1
DISPLAY_DIALOG, LANGUAGE_DIALOG = 3, 2


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND settings peer check failed: {what}")


def open_row(unit, row):
    """From the System screen into the dialog of one Settings row."""
    unit.press("enter", *["down"] * row, "enter")


def close(unit):
    for _ in range(4):
        if unit.active == 0 and unit.focus == 0:
            return
        unit.press("back")
    raise RuntimeError("COMAND settings peer check failed: the System screen")


def design(unit, row):
    """Choose night (2) or automatic (3) on the Display list."""
    open_row(unit, 0)
    check(unit.active == DISPLAY_DIALOG, "the Display list")
    unit.press(*["down"] * row, "enter")
    close(unit)


def language(unit, row):
    """Confirm one row of the language list. Returns the time until everything settled."""
    open_row(unit, LANGUAGE)
    check(unit.active == LANGUAGE_DIALOG, "the language list")
    unit.press(*["down"] * row)
    start = perf_counter()
    unit.press("enter")
    elapsed = 1000 * (perf_counter() - start)
    close(unit)
    return elapsed


def transfer(unit, export, medium, settings=True):
    """Run a transfer of the system settings only, returning the display request."""
    open_row(unit, TRANSFER)
    unit.press(*["down"] * export, "enter", *["down"] * medium, "enter")
    if export:  # everything is selected: clear it first
        unit.press("down", "enter", *["down"] * 5)
    else:
        unit.press(*["down"] * 6)
    if settings:
        unit.press("enter")
    seen = len(unit.results)
    unit.press(*["up"] * 6, "enter")
    for _ in range(20):
        if len(unit.results) > seen:
            break
        unit.tick(100)
    check(len(unit.results) == seen + 1, "one transfer result")
    close(unit)
    return unit.results[-1]


def choices(unit):
    return {**unit.state, "reader": unit.reader}


def main(path):
    start = perf_counter()
    image = load(path)
    unit = Checked(image, Resources(image))
    boot = perf_counter() - start
    try:
        peer = unit.settings
        check(unit.local_time == FIXED and unit.frame, "the clock is shown")
        default = peer.favourite
        root = unit.frame

        # Brightness, committed through a real profile request.
        open_row(unit, 0)
        unit.press("enter", "down", "down", "enter")
        close(unit)
        check(unit.state["brightness"] == 8, "brightness")
        root = unit.frame

        # Every language, including the longer notice of language 10.
        times = []
        for row, number in enumerate(LANGUAGES):
            times.append(language(unit, row))
            check(unit.state["language"] == number, f"language {number}")
            check(
                choices(unit) == {"language": number, "design": 0, "brightness": 8, "reader": 0},
                f"language {number} keeps the other choices",
            )
            check(peer.settings[3] == number and peer._notice is None, "language reply")
        language(unit, LANGUAGES.index(18))  # the current one: nothing to reply to
        check(unit.state["language"] == 18, "the current language again")
        language(unit, LANGUAGES.index(1))
        check(unit.state["language"] == 1 and unit.frame == root, "English again")

        # Night changes the pixels and automatic restores them.
        design(unit, 2)
        check(unit.state["design"] == 2 and peer._night, "night")
        check(unit.frame != root, "night pixels")
        night = unit.frame
        design(unit, 3)
        check(unit.state["design"] == 0 and not peer._night, "automatic")
        check(unit.frame == root, "day pixels are restored")

        # Settings to save: night, German, a faster text reader and another favourite.
        design(unit, 2)
        language(unit, LANGUAGES.index(4))
        open_row(unit, READER)
        unit.press("down", "down", "enter")
        close(unit)
        open_row(unit, FAVOURITE)
        unit.press("down", "enter")
        close(unit)
        saved, favourite = choices(unit), peer.favourite
        check(saved == {"language": 4, "design": 2, "brightness": 8, "reader": 2}, f"{saved}")
        check(favourite and favourite != default, "a new favourite assignment")
        saved_frame = unit.frame

        check(transfer(unit, export=1, medium=SD) == 0xF48, "export")
        check(set(peer.storage) == {1}, "only the memory card holds data")

        design(unit, 3)
        language(unit, LANGUAGES.index(1))
        open_row(unit, READER)
        unit.press("up", "up", "enter")
        close(unit)
        open_row(unit, FAVOURITE)
        unit.press("up", "enter")
        close(unit)
        other = choices(unit)
        check(other == {"language": 1, "design": 0, "brightness": 8, "reader": 0}, f"{other}")
        check(peer.favourite != favourite, "favourite changed again")
        frame = unit.frame

        check(transfer(unit, export=0, medium=USB) == 0xF44, "empty USB storage")
        check(choices(unit) == other and unit.frame == frame, "nothing was imported")
        try:
            peer._transfer(SimpleNamespace(code=IMPORT, arg=3 << 16 | 32))
        except GuestError as error:
            check("unknown transfer device 3" in str(error), str(error))
        else:
            check(False, "a transfer from a third device")
        check(transfer(unit, export=0, medium=SD) == 0xF45, "import")
        check(choices(unit) == saved, f"restored {choices(unit)}, not {saved}")
        check(peer.favourite == favourite and peer._night, "favourite and monitor restored")
        check(unit.frame == saved_frame and saved_frame != night, "restored pixels")
        check_program(unit.process)

        keys = sorted(unit.key_times)
        p95 = keys[int(len(keys) * 0.95)]
        print(
            f"settings peer checks passed: ISO to clock {boot:.2f}s; "
            f"{len(keys)} keys, p95 {p95:.0f}ms, max {keys[-1]:.0f}ms; "
            f"{len(times)} language switches, median {sorted(times)[len(times) // 2]:.0f}ms, "
            f"max {max(times):.0f}ms"
        )
    finally:
        unit.close()


if __name__ == "__main__":
    main(sys.argv[1])
