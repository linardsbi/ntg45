"""CarConditioner with all six tabs and its HMI Manager peer, offline and without a window.

`python3 -B ccn_checks.py ISO` adds timings for clock updates, keys and idle time.
"""

import struct
import sys
from datetime import datetime, timedelta
from math import ceil
from time import perf_counter

from ccn import DISPLAY_OFF, HISTORY, SAVE_TIME, SET_CLOCK, CarConditioner, consumption
from menu import ALL_SOURCES, SOURCES, line_status
from process_checks import Screen, check, check_program
from unit import KEYS

START = datetime(2026, 6, 13, 8, 53)
TAB_3 = 0x03000432  # application screen behind the fourth tab
TIME_ENABLED = 0xF34  # in the program's UI object


def received(unit, command):
    return [m for m in unit.peer.messages if (m.kind, m.code) == command]


def check_peer(resources):
    screen = Screen()
    unit = CarConditioner(
        resources.image, resources, display=screen, now=START, line_status=line_status()
    )
    try:
        process = unit.process

        def press(*names):
            for name in names:
                unit.key(KEYS[name])

        check(process.u32(unit.ui + TIME_ENABLED) == 1, "the answer enables Time")
        before = screen.frame
        unit.peer.messages.clear()
        unit.update_time(START + timedelta(hours=1, minutes=10))
        check(len(received(unit, SET_CLOCK)) == 1, "the program asks to set the clock")
        check(screen.frame != before, "a new time redraws the clock")

        unit.peer.messages.clear()
        live = screen.frame
        for _ in range(5):
            unit.tick(5000)
            check(process.u32(unit.ui + TIME_ENABLED) == 1, "idle clock stays enabled")
        check(screen.frame == live, "the running clock stays visible within the same minute")

        press("right")
        for date in (datetime(2012, 12, 31, 23, 30), datetime(2024, 2, 28, 23, 30)):
            unit.update_time(date)
            press("enter", "enter")  # Time, Set Time
            original = screen.frame
            for key, expected in (("up", date + timedelta(minutes=30)), ("down", date)):
                unit.peer.messages.clear()
                press(key, "enter")
                check(len(received(unit, SAVE_TIME)) == 1, "manual clock request")
                check(unit.active == 4 and not unit.pending, "save returns to Time")
                check(unit.local_time == expected == process.clock[0], "local and CE clocks agree")
                press("back", "enter", "enter")
                check((screen.frame == original) == (expected == date), "reopened time")
            press("back", "back")

        press("right", "enter")
        check(unit.sleeping and len(received(unit, DISPLAY_OFF)) == 1, "display off")
        submitted = unit.submissions
        press("enter")
        check(not unit.sleeping and unit.submissions == submitted, "a key only wakes")
        check(unit.active == 0 and unit.focus == 2, "System stays as it was")

        press("up", "up", "enter")  # the tab bar, on System
        check(unit.focus == 4 and unit.target is None, "System's own tab asks for nothing")
        press("left")
        check(unit.focus == 3 and unit.target is None, "the tab left of System")
        press("enter")
        check(unit.target == TAB_3, f"its application screen, not {unit.target}")
        check(all(not m.payload for m in unit.peer.messages), "no payload is kept")
        unit.resume()
        unit.tick(100)
        check(unit.active == 0 and unit.focus == 1 and not unit.target, "return to System")
        press("enter")
        check(unit.active == 4, "Time accepts the next press after reactivation")
        print("Passed six System tabs, clock rollovers, display wake and application change")
    finally:
        unit.close()


def check_instruments(resources):
    for sources in (SOURCES, ALL_SOURCES):
        unit = CarConditioner(
            resources.image, resources, True, START, line_status=line_status(sources)
        )
        try:
            instruments(unit)
            check_program(unit.process)
        finally:
            unit.close()
    print("Passed the original clock, both consumption charts and live energy readings")


def instruments(unit):
    p, manager = unit.process, unit.manager

    def press(*names):
        for name in names:
            unit.key(KEYS[name])

    def full_screen(value):
        unit.tick(400)
        check(p.read(manager + 0x8B0, 1)[0] == value, "full screen flag")
        check(not p.read(manager + 0x84C, 1)[0], "transition finished")

    def animation(slot):
        return p.u32(p.u32(unit.painter.arg + 336) + 4 * slot)

    def battery():
        # Read the HMB label the renderer consumed, including its length.
        strings = p.u32(unit.painter.arg + 340)
        text = p.u32(strings + 39 * 12 + 4)
        return p.read(text + 12, 2 * p.u32(text + 8)).decode("utf-16le")

    press("up", "enter")
    full_screen(True)
    check(unit.active == 0 and animation(360) == 1, "full clock")
    if unit.extended:
        press("right")
        check(unit.active == 25 and battery() == "67", "parked with 67 percent charge")
        parked = unit.frame
        unit._sub_cpu(0xA981, (1, 0, 2, 0, 1, 0, 110, 0, 0))
        unit.tick(200)
        check(battery() == "55" and unit.frame != parked, "driving with 55 percent charge")
    press("right")
    check(unit.active == 24 and animation(402) == 2, "consumption chart")
    check(
        (animation(521), animation(551)) == ((17, 68) if unit.extended else (0, 99)), "bar heights"
    )
    chart = unit.frame
    unit._sub_cpu(0xA982, consumption(HISTORY[::-1]))
    unit._settle(True)
    readings = tuple(struct.iter_unpack("<HH", p.read(unit.ui + 0x12AA, 60)))
    check(readings == HISTORY[::-1] and chart != unit.frame, "new instrument samples")
    check(animation(551) == (77 if unit.extended else 112), "bars follow the samples")
    press("back")
    full_screen(False)
    press("enter")
    check(unit.active == 0 and unit.focus == 1, "Time restores the clock")
    press("enter")
    check(unit.active == 4, "Time opens")
    press("back", "up", "left")
    check(unit.active == 24, "clock wraps to consumption")


def p95(samples):
    return sorted(samples)[ceil(0.95 * len(samples)) - 1] * 1000


def timed(action, count):
    samples = []
    for i in range(count):
        begin = perf_counter()
        action(i)
        samples.append(perf_counter() - begin)
    return samples


def measure(resources):
    begin = perf_counter()
    unit = CarConditioner(resources.image, resources, now=START, line_status=line_status())
    try:
        print(f"open {perf_counter() - begin:.2f} s")

        def minute(i):
            unit.update_time(START + timedelta(minutes=i + 1))

        minute(0)
        used = unit.process.heap_used
        print(f"200 clock updates p95 {p95(timed(minute, 200)):.1f} ms")
        print(f"heap growth {unit.process.heap_used - used} B")
        keys = timed(lambda i: unit.key(KEYS["down" if i % 2 == 0 else "up"]), 200)
        print(f"200 keys p95 {p95(keys):.1f} ms")
        print(f"200 idle ticks p95 {p95(timed(lambda _: unit.tick(250), 200)):.2f} ms")
        check(unit.process.heap_used - used <= 64 << 10, "heap growth over 64 KiB")
    finally:
        unit.close()


if __name__ == "__main__":
    import ce
    from resources import Resources

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    started = perf_counter()
    check_peer(loaded)
    check_instruments(loaded)
    print(f"peer checks {perf_counter() - started:.2f} s")
    measure(loaded)
