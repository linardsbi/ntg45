"""The original Navi.exe Compass with the local ISO, offline and without a window.

`python3 -B navi_checks.py ISO [--bench]` after `run` built the library. Not part of `--test`.
Every position, course and height here is synthetic. The night checks come last: at night the
guest takes an FPU form that needs the CPU to serve FNEG of an odd register.
"""

import gc
import os
import struct
import subprocess
import sys
import threading
from datetime import datetime
from math import ceil, cos, pi, radians, sin
from time import perf_counter, process_time

import ce
import mbx
import navi
import unit
from location import Location, Position
from process_checks import check_program
from resources import Resources

DAY = datetime(2013, 6, 26, 8, 53)
# The synthetic test grid, in the Position units of thousandths of an arc second.
HERE, THERE = (3_600_000, 7_200_000), (3_723_400, 7_154_400)
CHANGED = 63_828  # pixels the dial and needle paint over the empty surface, at north
ALTITUDE_LABEL = (645, 65, 800, 118)
ALTITUDE_SCALE = (633, 127, 800, 345)
NORTH = pi / 648_000_000 * 6_371_000  # metres in a Position unit of latitude
DIAL = (168, 90, 632, 330)  # where the guest copies its 3D surface
NO_FIX = 0xFFFF


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND Navi check failed: {what}")


def position(place=HERE, course=None, height=123):
    return Position(*place, course, height)


def crop(frame, box):
    x0, y0, x1, y1 = box
    return b"".join(frame[4 * (y * 800 + x0) : 4 * (y * 800 + x1)] for y in range(y0, y1))


class Guest:
    """What the guest holds, read only."""

    def __init__(self, unit_):
        self.n, p = unit_, unit_.process
        self.locator = next(a for a, size in p.live.items() if size == 336 and p.u32(a) == 0x413CC334)

    @property
    def record(self):
        """The position (ten times the packet), speed, course, fix type, satellites and height."""
        p = self.n.process
        a = p.u32(self.locator + 328)
        place = struct.unpack("<ii", p.read(a + 32, 8))
        speed, course, fix = (p.u16(a + at) for at in (40, 42, 46))
        return place, speed, course, fix, p.read(a + 78, 1)[0], p.u16(a + 114)

    @property
    def place(self):
        """The dialog's own coordinates, in Position units."""
        return struct.unpack("<ii", self.n.process.read(self.n.compass + 0x140, 8))


def until(n, test, limit=60_000):
    """Guest milliseconds until `test` holds, one record at a time."""
    for elapsed in range(0, limit + 1, 100):
        if test():
            return elapsed
        n.tick(100)
    check(False, "the guest did not get there in time")


def boot(resources, **kwargs):
    kwargs.setdefault("now", DAY)
    return navi.Navi(resources, **kwargs)


def scenes():
    """Record each scene the chip renders, with its pixels."""
    seen, render = [], mbx.Scene.render

    def recording(scene, lib):
        pixels = render(scene, lib)
        seen.append((scene, pixels))
        return pixels

    mbx.Scene.render = recording
    return seen, lambda: setattr(mbx.Scene, "render", render)


def check_boot(resources):
    """G0 and G6: the dedicated dialog, pointing north, with the guest's own dial on the panel."""
    seen, restore = scenes()
    try:
        n = boot(resources)
    finally:
        restore()
    try:
        check_program(n.process)
        check(n.heading == 0 and n.panel == (0, 0, NO_FIX, 0), f"north without a fix {n.panel}")
        check(len(n.frame) == 800 * 480 * 4 and n.frame != bytes(len(n.frame)), "a frame")
        check(len(seen) == 1, "one scene at boot")
        scene, pixels = seen[0]
        x, y, w, h = scene.rect
        rows = n.process.read(scene.at, 2 * (scene.pitch * (h - 1) + w))
        live = b"".join(rows[2 * scene.pitch * i :][: 2 * w] for i in range(h))
        check(live == pixels == scene.render(n.gpu.kernels), "the target equals a replay")
        before, after = (memoryview(b).cast("H") for b in (scene.background, pixels))
        changed = [i for i in range(w * h) if before[i] != after[i]]
        xs, ys = [x + i % w for i in changed], [y + i // w for i in changed]
        box = min(xs), min(ys), max(xs), max(ys)
        check(len(changed) == CHANGED and box == (207, 121, 592, 328), f"dial {len(changed)} {box}")
        panel = memoryview(n.frame).cast("I")
        for i, value in zip(changed, (after[i] for i in changed)):
            rgba = (value >> 7 & 248) | (value << 6 & 0xF800) | (value << 19 & 0xF80000)
            check(panel[(y + i // w) * 800 + x + i % w] == 0xFF000000 | rgba, "dial on the panel")
    finally:
        n.close()
    print(f"G0 G6  north, {CHANGED} dial pixels, the panel shows the replayed target")


def check_rotations(n):
    """Known courses, the wrap to north and both directions, each exact to a tenth."""
    north, frames = n.frame, {}
    for course in (900, 1870, 3599, 0, 1800, 0, 900, 3599):
        n.set_course(course)
        check(n.heading == n.panel[0] % 3600 == course, f"course {course} reads {n.heading}")
        check(n.panel[1:] == (0, NO_FIX, 0), "a course needs no fix")
        check(frames.setdefault(course, n.frame) == n.frame, "a course looks the same again")
    check(frames[0] == north, "north again is the boot frame")
    check(len(set(frames.values())) == len(frames), "each whole degree draws its own dial")
    for step in (15, -30, 15, -0.3, 0.3, 180, -180):
        want = (n.heading + round(step * 10)) % 3600
        n.turn(step)
        check(n.manual and n.desired == want, "a manual turn is asked for")
        check(abs(navi.arc(want, n.heading)) <= 1, f"turn {step} reads {n.heading} for {want}")
    check(not n.set_course(n.heading) and not n.manual, "the present course changes nothing")
    print("Turns  90°, 187°, 359.9°, wrap to north and both directions, within 0.1°")


def check_fix(n, guest):
    """A synthetic fix, its changes and its loss. Steering stays straight throughout."""
    n.set_course(0)
    check(not n.feed(position()), "a fix without a course turns nothing")
    acquired = until(n, lambda: n.panel[1] == 123)
    packet = tuple(v // 100 for v in HERE)
    check(guest.record == (tuple(v * 10 for v in packet), 0, 0, 4, 1, 123), str(guest.record))
    check(guest.place == HERE and n.panel == (0, 123, 1, 0), f"fix {guest.place} {n.panel}")
    print(f"Fix    position and 123 m after {acquired} ms, one synthetic satellite, steering 0")

    scale = crop(n.frame, ALTITUDE_SCALE)
    n.tick(100, now=datetime(2013, 6, 27, 9, 30))
    n.tick(500)
    check(crop(n.frame, ALTITUDE_SCALE) == scale, "the first altitude has settled on the scale")
    stamp = tuple(n.process.read(n.gps + 31, 6))
    check(stamp[:5] == (13, 6, 27, 9, 30), f"the record's time follows the guest clock {stamp}")

    moved = position(THERE, 900, 231)
    n.feed(moved)
    check(n.heading == 900 and not n.manual, "the fix's course turns the dial")
    elapsed = until(n, lambda: n.panel[1] == 231 and guest.place == THERE)
    check(guest.record[2:] == (900, 4, 1, 231), str(guest.record))
    check(n.heading == 900 and n.panel[3] == 0, "course held while the altitude climbs")
    print(f"Fix    new position and 231 m after {elapsed} ms, course kept through the pulses")

    changed = crop(n.frame, ALTITUDE_SCALE)
    check(changed != scale, "the altitude scale moved with the climb")
    n.tick(500)
    check(crop(n.frame, ALTITUDE_SCALE) == changed, "the altitude scale has settled after the climb")
    lit, height = crop(n.frame, ALTITUDE_LABEL), n.panel[1]
    n.feed(None)
    lost = until(n, lambda: n.panel[2] == NO_FIX)
    n.tick(500)
    check(lost <= 1000, f"dimmed {lost} ms after the fix was lost")
    check(n.heading == 900 and n.panel[1] == height, "heading and altitude held")
    check(crop(n.frame, ALTITUDE_LABEL) != lit, "the altitude indicator dims")
    dial, climbed = crop(n.frame, DIAL), n._climbed
    n.tick(35_000)
    still = n.heading, crop(n.frame, DIAL) == dial, n._climbed - climbed
    check(still == (900, True, 0), f"a long loss is still: {still}")
    for step in (-30, 30, -45):
        n.turn(step)
    check(n.heading == 450 and n.panel[2] == NO_FIX and guest.record[3] == 1, "turns, no fix")
    print(f"Loss   dimmed after {lost} ms, held for 35 s, turns both ways without a fix")

    check(not n.feed(position(THERE, 900, 231), held=True), "a held course keeps the manual one")
    check(n.manual and n.heading == 450, "still manual")
    n.feed(position(THERE, 900, 231))
    check(not n.manual and n.heading == 900, "a live course takes over")
    n.feed(None, heading=2700)
    n.tick(600)
    check(n.heading == 2700 and n.panel[2] == NO_FIX, "a sensor course without a fix")


def check_drive():
    """The rules of a drive between fixes, without the guest."""

    def fix(stamp, speed=10.0, course=900):
        return Position(0, 0, course, 100, speed, course, stamp)

    def play(drive, records=200):
        return [r for r in (drive.step() for _ in range(records)) if r]

    def started(*fixes):
        drive = navi.Drive()
        return drive, [drive.receive(f) for f in fixes]

    for bad in (None, position(), fix(1, None), fix(1, 101.0), fix(1)._replace(course=None)):
        drive, _ = started(fix(0), bad)
        check(not drive.active and drive.receive(fix(2)) is None and not drive.active, f"{bad}")
    for later in (fix(3), fix(0), fix(1, 0.0)._replace(stamp=None)):
        check(not started(fix(0), later)[0].active, f"no drive across {later}")
    check(not started(fix(0, 0.2, None), fix(1, 0.0, None))[0].active, "nothing moves at rest")
    drive, _ = started(fix(0), fix(1))
    check(drive.receive(fix(1), 2700) is None and not drive.active, "a sensor or hand overrides")

    # Fixes 1.1, 0.9, 1 and 2 s apart, each a little early or late. The road is all driven.
    drive, turned = started(fix(0), fix(1.1))
    records = play(drive, 10)
    for stamp, wait in ((2.0, 12), (3.0, 8), (5.0, 21)):
        drive.receive(fix(stamp))
        records += play(drive, wait)
    drive.receive(fix(6, 0.0, None))
    records += play(drive)
    total = sum(pulses for _, pulses, _ in records)
    road = 10 * 5 + 5  # metres, the last second braking
    check(turned == [None, 900] and abs(total - road * navi.PULSES) <= 1, f"{total} pulses")
    sent = [at for at, (_, _, f) in enumerate(records) if f]
    gaps = [b - a for a, b in zip(sent, sent[1:])]
    check(len(sent) == 6 and 5 <= min(gaps) <= max(gaps) <= 12, f"GPS once a second {gaps}")
    drive, _ = started(fix(0), fix(1))
    late = play(drive)
    check(len(late) == 10 + navi.COAST and not drive.active, "a late fix is bridged, not replaced")

    drive, turned = started(fix(0, course=3500), fix(1, course=100))
    turns = [turn for turn, _, _ in play(drive, 10)]
    check(turned[1] == 3500 and abs(sum(turns) - 200) < 1e-6 and min(turns) > 0, f"wrap {turns}")
    drive.receive(fix(2, course=100))
    check(not any(turn for turn, _, _ in play(drive)), "a finished turn holds")
    drive.stop()
    check(drive.receive(fix(9)) is None and drive.receive(fix(10)) == 900, "a fix reappears")
    drive, _ = started(*(fix(n) for n in range(5)))
    check(len(play(drive)) == 20 + navi.COAST, "a slow host queues two stretches at most")
    print("Drive  invalid, uneven, late and returning fixes, north wrap and a held turn")


def road():
    """A synthetic drive, one row each second: speed, course, height and whether there is a
    fix. Pull away before the guest has its first altitude, cruise, turn left through north,
    climb, stop, wait, lose the fix, return. The height climbs steadily: the guest ignores one
    that jumps to and fro between fixes."""
    speeds = [0] * 4 + [2, 4, 6, 8] + [10] * 22 + [8, 6, 4, 2] + [0] * 7 + [3, 6, 9] + [10] * 14
    speeds += [6, 2] + [0] * 6
    for second, speed in enumerate(speeds):
        course = 30 - 15 * max(0, min(4, second - 13))
        height = 120 + max(0, min(20, second - 10))
        yield second, speed, course % 360, height, not 46 <= second < 52


def check_road(resources):
    """The window's own path for a moving source, with real defaults: readings pass through
    `Location`, nothing is switched on by hand, and the guest drives its instruments itself."""
    receiver = Location()  # only its parser. The helper never runs
    n = boot(resources)
    try:
        check_program(n.process)
        guest = Guest(n)
        east = north = bearing = 0.0
        heading, before, held, arrival = 0, None, [], 0
        errors, speeds, heights, rest, moves, dials, astray = [], set(), [], [], [], set(), []
        for second, speed, course, height, seen in road():
            # A fix is measured up to 100 ms off the second and arrives up to 200 ms late.
            if before is not None:
                step = (before + speed) / 2
                middle = radians(bearing + navi.arc(10 * course, 10 * bearing) / 20)
                east, north = east + step * sin(middle), north + step * cos(middle)
            before, bearing = speed, course
            if seen:
                latitude = 58 + north / NORTH / 3_600_000
                longitude = 1 + east / (NORTH * cos(radians(58))) / 3_600_000
                stamp = 1000 + second + (0, 0.08, -0.1, 0.05)[second % 4]
                receiver._fix(stamp, stamp, latitude, longitude, 5, height, 5,
                              course if speed else -1, speed)  # fmt: skip
            else:
                receiver.clear()
            fix = receiver.position
            if fix and fix.heading is not None:
                heading = fix.heading
            late = (0, 1, 2, 0, 1)[second % 5]
            n.tick(100 * (10 * second + late - arrival))
            arrival = 10 * second + late
            was = guest.place
            n.feed(fix, heading=heading)
            for _ in range(5):
                n.tick(100)
                arrival += 1
                if (value := guest.record[1]) != 0xFFFF:
                    speeds.add(value)
                if speed and seen and second >= 20:  # straight on 330 from here
                    astray.append(abs(navi.arc(3300, n.heading)))
            samples = list(struct.iter_unpack("<Bxhi12x", n.process.read(n.sns + 12, 100)))
            if not speed and second in (2, 3, 39, 40, 71, 72):
                rest += [(pulses, gyro - navi.NEUTRAL) for _, pulses, gyro in samples]
            # One fix behind, and nothing to drive until two have arrived after a stop or loss.
            if speed and seen and fix and second not in (4, 41, 52, 53, 54):
                x, y = guest.place
                dx = (x / 3_600_000 - 1) * 3_600_000 * NORTH * cos(radians(58)) - east
                dy = (y - 208_800_000) * NORTH - north
                errors.append((dx**2 + dy**2) ** 0.5)
                moves.append(was != guest.place)
            if second in (12, 29, 40, 45, 51, 65):
                held.append((second, n.heading, n.panel[1], n.panel[2]))
                dials.add(crop(n.frame, DIAL))
                heights.append(crop(n.frame, ALTITUDE_LABEL))
        worst = max(errors) if errors else 0
        print(f"Road   dialog moved in {sum(moves)}/{len(moves)} moving seconds, "
              f"{worst:.0f} m at worst from the source, speeds read {sorted(speeds)}")
        print(f"       second, dial, altitude, satellites {held}")
        check(sum(moves) >= len(moves) - 3 and worst < 30, "the position follows the road")
        check({60, 100} <= speeds, "the guest reads the speed")
        check(not any(p or g for p, g in rest), "wheel and gyro rest when the car does")
        check(max(astray) <= 20, f"the dial keeps the road, {max(astray) / 10} degrees off")
        courses = {second: dial for second, dial, _, _ in held}
        check(all(abs(navi.arc(want, courses[at])) <= 20 for at, want in
                  ((12, 300), (29, 3300), (40, 3300), (65, 3300))), f"the dial {courses}")
        shown = {second: (altitude, sats) for second, _, altitude, sats in held}
        check(shown[51] == (shown[45][0], NO_FIX) and shown[65][1] == 1, "lost and returned")
        check(shown[12][0] == 120 and shown[29][0] >= 134 and abs(shown[65][0] - 140) <= 1
              and len(set(heights)) >= 3 and len(dials) >= 2,
              f"the instruments {shown}")
        was = n.heading
        n.turn(30)
        check(n.manual and abs(navi.arc(was + 300, n.heading)) <= 1, "a hand turns it at rest")
        check_program(n.process)
    finally:
        n.close()


def check_late_height(resources):
    """Drive east at 10 m/s. After ten seconds the first altitude arrives and GPS goes to 2 Hz."""
    n = boot(resources)
    try:
        guest, receiver = Guest(n), Location()
        east = NORTH * cos(radians(58))
        stamp = worst = 0.0
        while stamp < 32:
            lon = 1 + 10 * stamp / east / 3_600_000
            receiver._fix(stamp, stamp, 58, lon, 5, 120, 5 if stamp >= 10 else -1, 90, 10)
            n.feed(receiver.position)
            step = 1 if stamp < 10 else 0.5
            n.tick(int(step * 1000))
            stamp += step
            if stamp >= 12:
                distance = (guest.place[0] - 3_600_000) * east
                worst = max(worst, abs(distance - 10 * stamp))
        check(worst < 30 and n.panel[1] == 120, f"late altitude and fast fixes: {worst:.1f} m")
    finally:
        n.close()


def check_estimates():
    """What `Location` derives when the receiver omits speed or course, without the guest."""
    degree = NORTH * cos(radians(58)) * 3_600_000

    def receiver():
        def fix(stamp, metres, speed=-1, course=-1, error=3):
            location._fix(stamp, stamp, 58, 1 + metres / degree, error, 0, 0, course, speed)
            return location.position

        location = Location()  # only its parser. The helper never runs
        return location, fix

    def motion(p):
        return p.speed and round(p.speed), p.course, p.pending

    location, fix = receiver()
    fix(1, 0)
    check(motion(fix(2, 10)) == (10, 900, False), "a separated pair gives speed and course")
    check(motion(fix(2.5, 15)) == (None, None, True), "too soon to tell")
    check(motion(fix(3, 20)) == (10, 900, False), "the pair a second apart")
    check(motion(fix(4, 20)) == (None, None, True), "a stop is not extrapolated")
    check(motion(fix(6, 20)) == (None, None, False), "standing gives no motion")
    check(motion(fix(20, 30)) == (None, None, False), "a stale pair gives no speed")
    check(location.position.heading == 900, "but still a bearing for the dial")
    check(motion(fix(21, 40)) == (10, 900, False), "and movement is measured again")
    check(motion(fix(22, 400)) == (None, None, False), "an implausible jump")
    location.clear()
    check(motion(fix(23, 410)) == (None, None, False), "nothing bridges a lost fix")

    for error, speed in ((30, -1), (3, 0.2)):
        location, fix = receiver()
        read = [motion(fix(s, 10 * s, speed, error=error))[1] for s in range(3)]
        check(read == [None] * 3, f"no course from accuracy {error}, speed {speed}: {read}")
    location, fix = receiver()
    fix(1, 0, 7)
    check(motion(fix(2, 10, 7)) == (7, 900, False), "the reported speed stays")
    check(motion(fix(3, 20, course=45)) == (10, 450, False), "the reported course stays")
    check(motion(fix(4, 30, float("nan"), float("inf"))) == (10, 900, False), "not a number")
    print("Gaps   missing speed and course from recent separate fixes only")


def check_coordinates(resources):
    """Coordinates alone, east at 10 m/s and climbing: 1 Hz, then 2 Hz with overlapping steps."""
    n = boot(resources)
    try:
        guest, receiver = Guest(n), Location()
        east = NORTH * cos(radians(58))
        stamp, errors, moves, height = 0.0, [], 0, 0
        while stamp < 30:
            lon = 1 + 10 * stamp / east / 3_600_000
            receiver._fix(stamp, stamp, 58, lon, 3, 120 + max(0, int(stamp) - 8), 5, -1, -1)
            n.feed(receiver.position)
            step = 1 if stamp < 20 else 0.5
            was = guest.place
            n.tick(int(step * 1000))
            stamp += step
            if stamp > 10:
                errors.append(abs((guest.place[0] - 3_600_000) * east - 10 * stamp))
                moves += guest.place != was
            if stamp == 20:
                height = n.panel[1]
        median = sorted(errors)[len(errors) // 2]
        check(
            median < 30
            and max(errors) < 40
            and moves >= len(errors) - 3
            and 120 < height < n.panel[1]
            and abs(navi.arc(900, n.heading)) <= 20,
            f"coordinates only: median {median:.0f} m, worst {max(errors):.0f}, "
            f"{moves}/{len(errors)} moved, {height} then {n.panel[1]} m high",
        )
        print(f"Coords {median:.0f} m median, {max(errors):.0f} m worst, {moves}/{len(errors)} moved")
    finally:
        n.close()


def check_hidden(n):
    n.feed(position(THERE, 2700, 231))
    n.tick(600)
    shown = n.frame
    n.hide()
    before = n.process.steps, n.process.now
    n.tick(5_000)
    n.feed(position(THERE, 2700, 231))
    n.turn(10)
    check((n.process.steps, n.process.now) == before, "hidden: the guest stands")
    check(n.frame == shown and n.heading == 2700, "the frame stays and the turn waits")
    n.show()
    check(n.heading == 2800 and n.frame != shown, "shown again, turned")
    frame, dialog = n.frame, n.compass
    for key in (0x30, unit.KEYS["back"], unit.KEYS["enter"], unit.KEYS["left"]):
        seen = n.keys_seen
        n.key(key)
        check(n.keys_seen == seen + 2 and n.frame == frame and n.compass == dialog, "keys")
    print("Hidden no guest time, frame kept. NAV, Back and the rotary keep the Compass")


def check_evidence(resources):
    """G1 to G3 ask what the guest does; they print it and claim nothing about real units."""
    n = boot(resources)
    try:
        guest = Guest(n)
        n.position = position(course=900)  # the course in the GPS record only, the gyro at rest
        n.tick(60_000)
        print(f"G1     course 90° for 60 s of GPS records, gyro at rest: dial {n.heading / 10}°")

        original = n._gps_record

        def with_speed(speed):
            def record(*args):
                original(*args)
                n.process.put(n.gps + 20, struct.pack("<h", speed))

            return record

        read = []
        for speed in (10, 500):
            n._gps_record = with_speed(speed)
            n.tick(1_000)
            read.append((speed, guest.record[1]))
        print(f"G2     speed sent, speed in the locator: {read}. Sent only with its pulses")

        def without_satellites(*args):
            original(*args)
            n.process.put(n.gps + 30 + 11, b"\0")
            n.process.put(n.gps + 44, bytes(100))

        n._gps_record = without_satellites
        n.tick(2_000)
        print(f"G3     fix with an empty table: fix type {guest.record[3]}, shown {n.panel[2]}")
    finally:
        n.close()


def check_close(resources):
    """G7: close during a turn and during boot leaves no thread or descriptor behind."""
    gc.collect()
    threads, files = threading.active_count(), len(os.listdir("/dev/fd"))

    class Stop(Exception):
        pass

    def stop_after(count, function, seen):
        def wrapped(self, *args, **kwargs):
            seen.append(self)
            if len(seen) >= count:
                raise Stop
            return function(self, *args, **kwargs)

        return wrapped

    record = navi.Navi._record
    n = boot(resources)
    navi.Navi._record = stop_after(3, record, [])
    try:
        n.set_course(900)
        check(False, "the turn was interrupted")
    except Stop:
        pass
    finally:
        navi.Navi._record = record
    n.close()
    n.close()
    check(not n.process.ptr, "closed during a turn")

    seen = []
    navi.Navi._record = stop_after(100, record, seen)
    try:
        boot(resources)
        check(False, "the boot was interrupted")
    except Stop:
        pass
    finally:
        navi.Navi._record = record
    check(not seen[0].process.ptr, "closed during boot")
    del seen, n
    gc.collect()
    check((threading.active_count(), len(os.listdir("/dev/fd"))) == (threads, files), "leftovers")
    print("G7     closed during a turn and during boot, no thread or descriptor left")


def check_night(resources):
    """Night after a fix held long enough to be filtered, a turn and both languages."""
    n = boot(resources)
    try:
        n.feed(position())
        n.tick(35_000)  # 350 records with a true fix
        n.turn(90)
        day = n.frame
        for language in (4, 1):
            n.apply_settings(language, False)
        check(n.frame == day, "back in English")
        check(n.apply_settings(1, True) and n.frame != day, "night redraws")
        night = n.frame
        check(n.heading == 900 and n.panel == (900, 123, 1, 0), f"night keeps the state {n.panel}")
        n.turn(-45)
        check(n.heading == 450 and n.frame != night, "turns at night")
        check(n.apply_settings(1, False), "day again")
        n.tick(1_000)
        check_program(n.process)
    finally:
        n.close()
    n = boot(resources, now=datetime(2013, 12, 27, 2, 0), night=True)
    try:
        check(n.heading == 0 and n.frame, "boot at night")
    finally:
        n.close()
    print("Night  35 s of fix, 90° turn, DE and back, night, turns, and a boot at night")


def p95(samples):
    """Wall and CPU milliseconds at the 95th percentile."""
    at = ceil(0.95 * len(samples)) - 1
    wall, cpu = (sorted(column)[at] * 1000 for column in zip(*samples))
    return f"{wall:.1f} ms (CPU {cpu:.1f})"


def timed(function, *args, **kwargs):
    start, cpu = perf_counter(), process_time()
    function(*args, **kwargs)
    return perf_counter() - start, process_time() - cpu


def measured(owner, name, samples):
    """Time every call of a method until the returned undo is called."""
    function = getattr(owner, name)

    def timing(*args, **kwargs):
        start, cpu = perf_counter(), process_time()
        result = function(*args, **kwargs)
        samples.append((perf_counter() - start, process_time() - cpu))
        return result

    setattr(owner, name, timing)
    return lambda: setattr(owner, name, function)


def bench_road(resources):
    """The road test's own 100 ms samples while driving, and how far a host that runs them in
    real time would fall behind."""
    tick, samples, turning, lag = navi.Navi.tick, [], [], [0, 0]

    def timing(self, ms, now=None):
        spent = timed(tick, self, ms, now)
        lag[0] = max(0, lag[0] + spent[0] * 1000 - ms)
        lag[1] = max(lag)
        if ms == 100 and self.drive.active:
            turned = struct.unpack_from("<i", self._motion[-1], 4)[0] != navi.NEUTRAL
            (turning if turned else samples).append(spent)

    navi.Navi.tick = timing
    try:
        check_road(resources)
    finally:
        navi.Navi.tick = tick
    for name, taken in (("straight", samples), ("turning", turning)):
        wall, cpu = (1000 * sum(column) / len(taken) for column in zip(*taken))
        print(f"drive  {name} p95 {p95(taken)}, mean {wall:.1f} ms (CPU {cpu:.1f}), n={len(taken)}")
    print(f"       (budget 40 straight, 120 turning). Worst backlog {lag[1]:.0f} ms (budget 1000)")


def bench(resources):
    """Timings against the design's budgets. Numbers are reported, not asserted."""
    bench_road(resources)
    boots = []
    for _ in range(5):
        start, cpu = perf_counter(), process_time()
        n = boot(resources)
        boots.append(f"{perf_counter() - start:.2f} (CPU {process_time() - cpu:.2f})")
        n.close()
    print(f"boot   5 starts {', '.join(boots)} s (budget 3 s)")
    n = boot(resources)
    try:
        n.feed(position())
        n.tick(6_000)
        neutral = [timed(n.tick, 100) for _ in range(300)]
        print(f"packet neutral p95 {p95(neutral)} over 300 (budget 40)")

        records, redraws, renders, scans = [], [], [], []
        undo = [
            measured(n, "_record", records),
            measured(n, "_refresh", redraws),
            measured(n.gpu, "_complete", renders),
            measured(n.display.scan, "submit", scans),
        ]
        presses = [timed(n.turn, 15 if i % 8 < 4 else -15) for i in range(50)]
        for restore in undo:
            restore()
        print(f"packet turning p95 {p95(records)} over {len(records)} (budget 120 with its scene)")
        print(f"redraw with its one scene p95 {p95(redraws)}")
        print(f"render decode, raster and store p95 {p95(renders)}, a list's scanout {p95(scans)}")
        print("       (budget 20 together)")
        print(f"press  50 x 15° p95 {p95(presses)} through the drawn dial (budget 300)")
        keys = [timed(n.key, unit.KEYS[k]) for k in ("left", "right", "enter", "back") * 25]
        print(f"keys   100 presses p95 {p95(keys)} (budget 50)")
        n.feed(None)
        print(f"loss   dimmed after {until(n, lambda: n.panel[2] == NO_FIX)} guest ms (budget 1000)")
        n.hide()
        steps = n.process.steps
        idle = [timed(n.tick, 100) for _ in range(100)]
        print(f"hidden {n.process.steps - steps} guest steps, tick p95 {p95(idle)}")
        used = subprocess.run(
            ["/usr/bin/footprint", str(os.getpid())], capture_output=True, text=True, check=False
        ).stdout
        line = next((row.strip() for row in used.splitlines() if "Footprint:" in row), "unknown")
        print(f"memory {line} (450 MB for all programs)")
    finally:
        n.close()


def check_compass(resources):
    check_boot(resources)
    n = boot(resources)
    try:
        check_rotations(n)
        check_fix(n, Guest(n))
        check_hidden(n)
        check_program(n.process)
    finally:
        n.close()
    check_drive()
    check_road(resources)
    check_late_height(resources)
    check_estimates()
    check_coordinates(resources)
    check_evidence(resources)
    check_close(resources)
    check_night(resources)


if __name__ == "__main__":
    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    loaded.load_navigation()
    started = perf_counter()
    check_compass(loaded)
    print(f"Passed the original Navi.exe Compass in {perf_counter() - started:.1f} s")
    if "--bench" in sys.argv:
        bench(loaded)
