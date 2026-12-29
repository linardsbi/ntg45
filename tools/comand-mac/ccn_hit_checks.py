"""Clicks on the System lists and bars of the original CarConditioner.exe, offline and without a window.

`python3 -B ccn_hit_checks.py ISO [--stress]`. One process takes the keys `ccn_hit.hit` returns
for a click, a second the keys written here, and every step must end in the same pixels and
state. `--stress` also repeats each click 1,000 times. The click coordinates are independent
samples of native 800x480 frames.
"""

import sys
from datetime import datetime
from math import ceil
from time import perf_counter

from ccn import CarConditioner
from ccn_hit import bar_index, hit
from menu import ALL_SOURCES, SOURCES, line_status
from process_checks import check, check_program
from unit import KEYS

UP, DOWN, ENTER, BACK = ((KEYS[name],) for name in ("up", "down", "enter", "back"))
LEFT, RIGHT = (KEYS["left"],), (KEYS["right"],)
ENGLISH, GERMAN = 1, 4


class Timings:
    """Seconds per `hit` call, per turn, per push or Back and per click with all its presses."""

    def __init__(self, stress):
        self.stress = stress
        self.hits, self.turns, self.pushes, self.clicks = [], [], [], []


def p95(samples):
    return sorted(samples)[ceil(0.95 * len(samples)) - 1] * 1000


def press(unit, codes, timings=None):
    for code in codes:
        seen = unit.keys_seen
        begin = perf_counter()
        unit.key(code)
        if timings:
            turn = code in (KEYS["up"], KEYS["down"])
            (timings.turns if turn else timings.pushes).append(perf_counter() - begin)
        check(unit.keys_seen == seen + 2, f"key {code} is pressed and released")
        if unit.active == 3 and code == KEYS["enter"]:
            unit.tick(50)  # the design selection can be painted one refresh later


def bars(unit, german):
    """Both bars of the three root screens, at every edge between two items."""
    footer = (0, 429, 563) if german else (0, 322, 579)
    screens = (0, 24, 25) if unit.extended else (0, 24)
    press(unit, UP)
    for index, dialog in enumerate(screens):
        if index:
            press(unit, LEFT)
        check(unit.active == dialog, f"root screen {dialog}, not {unit.active}")
        for top, starts in ((True, (0, 136, 286, 389, 538, 718)), (False, footer)):
            for item, (start, end) in enumerate(zip(starts, (*starts[1:], 800))):
                got = bar_index(unit, start, top=top), bar_index(unit, end - 1, top=top)
                check(got == (item, item), f"bar item {item} on {dialog}, top {top}: {got}")


def journey(unit, ref, extended, language, timings):
    """Click through System on `unit` and repeat the journey with keys on `ref`."""
    check_program(unit.process)
    german = language == GERMAN

    def click(x, y):
        count, steps = unit.keys_seen, unit.process.steps
        for _ in range(1000 if timings.stress else 1):
            begin = perf_counter()
            keys = hit(unit, x, y)
            timings.hits.append(perf_counter() - begin)
        check((unit.keys_seen, unit.process.steps) == (count, steps), "a click only reads")
        return keys

    def send(keys, dialog, focus, xy=None):
        planned = keys
        if xy:
            where = f"dialog {unit.active} row {unit.focus} at {xy}"
            planned = click(*xy)
            check(planned == keys, f"{where} gives {planned}, not {keys}")
        begin = perf_counter()
        if xy and planned:
            seen = unit.keys_seen
            unit.keys_to_row(planned)
            if unit.active == 3 and planned[-1] == KEYS["enter"]:
                unit.tick(50)
            check(unit.keys_seen == seen + 2 * len(planned), "press and release for every turn")
            timings.clicks.append(perf_counter() - begin)
        else:
            press(unit, planned, timings)
        press(ref, keys, timings)
        for process, name in ((unit, "clicks"), (ref, "keys")):
            got = process.active, process.focus
            check(got == (dialog, focus), f"{name} {xy} {keys} end at {got}, not {dialog, focus}")
        check(len(unit.frame) == 800 * 480 * 4 and unit.frame == ref.frame, f"pixels after {keys}")
        check(unit.state == ref.state, f"state after {keys}")
        check(unit.settings.settings == ref.settings.settings, f"profile after {keys}")

    def rgb(x, y):
        position = (800 * y + x) * 4
        return tuple(unit.frame[position : position + 3])

    def stripe(x, y):
        # A full-colour pixel on the orange underline of the selected row.
        check(rgb(x, y) == (248, 88, 0), f"selection at {x}, {y} is {rgb(x, y)}")

    language_row = 4 if extended else 2
    lower = 0 if extended else 118  # a short Settings list sits lower
    check(click(90, 90) is None and click(800, 0) == (), "instruments and outside the screen")
    send(ENTER, 1, 0)
    settings = unit.frame
    stripe(18, 59 + lower)
    check(click(80, 61 + lower) == ENTER, "upper row's last scanline")
    check(click(80, 62 + lower) == DOWN + ENTER, "lower row's first scanline")
    if extended:
        for row in range(1, 9):  # the lower scroll arrow
            send(DOWN, 1, row, (405, 470))
        stripe(18, 472)
        send(UP * 7 + ENTER, 15, 0, (110, 30))  # partial rows of a scrolled list
        send(BACK, 1, 1, (799, 330))
        send(UP, 1, 0, (405, 10))
        check(unit.frame == settings, "scrolling back restores Settings")
    else:
        for y in (30, 93, 387):
            send((), 1, 0, (75, y))
        check(click(85, 445) == DOWN * 4 + ENTER, "the disabled row is not a turn")
        send(DOWN * 4, 1, 5)
        stripe(18, 472)
        send(UP * 4, 1, 0)

    # Display: design, brightness, and a click on the parent pane.
    send(ENTER, 3, 0, (85, 31 + lower))
    stripe(580, 59 + lower)
    send(DOWN * 2 + ENTER, 3, 2, (590, 150 + lower))
    check(unit.state["design"] == 2, "night design")
    send(DOWN + ENTER, 3, 3, (590, 209 + lower))
    check(unit.state["design"] == 0, "automatic design")
    send(UP * 3 + ENTER, 8, -1, (590, 31 + lower))
    slider = 420 if german else 700
    check(rgb(slider, 65) == (240, 72, 0), "brightness scale")
    send(DOWN * 5, 8, -1, (slider, 205))
    check(rgb(slider, 205) == (240, 72, 0) and unit.state["brightness"] == 10, "preview only")
    send(ENTER, 3, 0, (slider, 378))
    check(unit.state["brightness"] == 5, "brightness committed")
    send(ENTER, 8, -1, (590, 31 + lower))
    send(UP * 5, 8, -1, (slider, 65))
    send(BACK * 2 + DOWN * language_row + ENTER, 2, 0, (90, 270))
    check(unit.state["brightness"] == 10, "restored brightness")
    stripe(578, 59)

    # Languages: scroll to the end, change the language and change it back.
    x = 785 if german else (672 if extended else 650)
    for row in range(1, 9):
        send(DOWN, 2, row, (x, 470))
    stripe(578, 472)
    other = 2 if german else 1
    send(UP * (8 - other) + ENTER, 2, other, (590, 90 if german else 30))
    check(unit.state["language"] == (ENGLISH if german else GERMAN), "language changed")
    stripe(579, 118 if german else 59)
    send((UP if german else DOWN) + ENTER, 2, 3 - other, (590, 30 if german else 90))
    check(unit.state["language"] == language, "language restored")
    send(BACK, 1, language_row, (799, 285))
    send(BACK, 0, 0, (799, 285))

    # Time: clock format and the manual time editor.
    send(RIGHT + ENTER, 4, 0)
    stripe(480, 354)
    for mode in (1, 0):
        if mode:
            send(ENTER, 9, -1, (480, 320))
        else:
            send(DOWN + ENTER, 11, 1, (480, 388))
            stripe(600, 236)
            send((), 11, 1, (560, 150))
            send(DOWN * 4 + ENTER, 11, 5, (620, 443))
            stripe(600, 472)
            check((0xB304, b"\x01") in unit.sub_cpu_requests.requests, "24 h clock format")
            if german:
                send(BACK, 4, 1, (79, 293))
                send(UP + ENTER, 9, -1, (480, 330))
            else:
                send(BACK + UP + ENTER, 9, -1, (350, 330))
        check(unit.process.u32(unit.dialog(9) + 0xB8) == mode, "12 or 24 h editor")
        stripe(640, 118)
        before = unit.frame
        send(UP, 9, -1, (653, 44))
        check(unit.frame != before, "the upper arrow changes the time")
        send(DOWN, 9, -1, (653, 138))
        check(unit.frame == before, "the lower arrow changes it back")
        send(ENTER, 4, 0, (653, 90))

    # Time zone: stacked country and region panes and the long transfer list.
    send(DOWN * 2 + ENTER, 12, 0, (480, 445))
    stripe(550, 59)
    send((), 12, 0, (785, 34))  # above the thumb of a list at its top
    for row in range(1, 9):
        send(DOWN, 12, row, (785, 470))
    stripe(550, 472)
    send(UP * 5 + ENTER, 13, 2, (600, 150))
    stripe(190, 177)
    send((), 13, 2, (440, 32))
    send(DOWN + ENTER, 14, 3, (90, 209))
    stripe(610, 236)
    send(BACK + UP + ENTER, 14, 2, (80, 150))  # another row of the parent pane
    stripe(610, 177)
    send(DOWN + ENTER, 4, 2, (610, 209))
    send(BACK, 0, 1, (55, 350))
    check_program(unit.process)


def check_hit(resources, stress=False):
    timings = Timings(stress)
    now = datetime(2013, 6, 26, 8, 53)
    for extended, language in ((True, ENGLISH), (False, GERMAN)):
        status = line_status(ALL_SOURCES if extended else SOURCES)
        units = []
        try:
            for _ in range(2):
                units.append(
                    CarConditioner(
                        resources.image,
                        resources,
                        display=True,
                        now=now,
                        language=language,
                        line_status=status,
                    )
                )
            journey(*units, extended, language, timings)
            bars(units[0], language == GERMAN)  # moves the root screen, so it comes last
        finally:
            for unit in units:
                unit.close()
    hits = p95(timings.hits)
    print(f"{len(timings.hits)} hit calls p95 {hits:.3f} ms")
    for what, samples in (
        ("turns", timings.turns),
        ("pushes and Backs", timings.pushes),
        ("clicks with all presses", timings.clicks),
    ):
        print(f"{len(samples)} {what} p95 {p95(samples):.1f} ms (key target 50 ms)")
    check(hits < 1, "hit p95 under 1 ms")
    print("Passed System list clicks against key navigation, standard and extended equipment")


if __name__ == "__main__":
    import ce
    from resources import Resources

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    started = perf_counter()
    check_hit(loaded, "--stress" in sys.argv[2:])
    print(f"click checks {perf_counter() - started:.2f} s")
