"""The original Navi.exe with its own map-less off-road Compass, fed as its receiver and gyro.

The dial, the needle and the instruments are the guest's drawing. The host plays the devices at
their boundaries: GPS records, 100 ms motion records and the MBX chip (`mbx.py`). It writes no
guest state. Addresses here are specific to this ROM and are only read.

The program opens its dedicated Compass because the peer sends equipment byte 1 in the system
parameters. That is a simulated option whose physical source is unknown. No map is read and no
menu is claimed.

What the guest does with its sensors, measured, shapes the producer:
- The dial turns by the gyro, which the guest first has to calibrate at rest: 350 records at boot.
  Below about 4 m/s it takes no course from GPS at all. A Mac has no gyro, so the host turns the
  simulated one until the guest's own heading, read from its display event, is within 0.1 degree
  of the requested course.
- With a measured or estimated course and speed, `Drive` turns those into wheel pulses and
  a fed-forward gyro turn, and the guest itself then moves its position and height. It takes a
  height that climbs or falls steadily. One that jumps to and fro between fixes it ignores,
  keeping the last, and a host deadband of a few metres does not change that.
- A fix carries one synthetic satellite: macOS reports none.
- The first altitude is taken after about 5 s of records that repeat it, up to 11 s after lost
  fixes. The host holds it that long, and meanwhile starts no drive and turns no dial for a
  moving receiver. Without wheel pulses the guest accepts one later altitude, shown by a short
  burst of them.

For a window:
- Route: ask `show()` for `SCREEN`. The Navi tab asks HMI Manager for 0x02000250, which HMI
  Manager is inferred (not run) to translate to `SCREEN`.
- Input: `feed` each reading, `tick(100)` while visible (`hide` stops guest time). Left and right
  of a manual turn are `turn(-15)` and `turn(15)`. The guest ignores Back and NAV in this view, so
  leaving it is the host's.
- Clock: the guest reads the `now` given at boot or to `tick`, advanced by 100 ms per record.
- Position: `feed(None)` is no fix. The guest then dims its instruments and holds its heading.
- `frame` is the last complete 800x480 RGBA scanout. It stays valid while hidden and after
  `close`. A `GuestError` means the program must be closed; nothing falls back to another dial.
"""

import struct
from datetime import datetime, timedelta

import mbx
import menu
import unit
from location import FASTEST, LONGEST, REST
from machine import GuestError
from peers import Mailbox, empty_store
from process import NO_HANDLE
from settings_peer import MONITOR_DAY_NIGHT

SCREEN, TAB = 0x02000200, 0x02000250
# Device counts of a resting gyro and of 0.1 degree within one record, and the largest step.
NEUTRAL, GAIN, STEP = 131072, 1298, 90
CALIBRATION = 350  # records at rest before the guest turns without wheel pulses
CLIMB_LIMIT = 500  # records pulsed for an altitude at rest: the guest fails after far longer ones
# The drive between two fixes. Measured with 1 Hz GPS (navi-process-study/MOTION_PATH.md).
PULSES = 521 * 96 / 1000  # a metre, at the guest's initial wheel factors
TURN_GAINS = 1300, 1299  # counts for 0.1 degree, right and left. Empirical
COAST = 5  # records at the last speed while the next fix is late, repaid by its stretch
BLANK = bytes(800 * 480 * 4)
SUB_CPU = (
    (0x9609, 0), (0xB102, 2), (0xB103, 1), (0xB104, 8), (0xB105, 5),
    (0xB106, 8), (0xB107, 8), (0xB108, 8), (0xB109, 2), (0xB10B, 3),
)  # fmt: skip
# One synthetic satellite in use (number, used, elevation, azimuth, signal): macOS reports none,
# and with an empty table the guest keeps its instruments dimmed.
SATELLITE = (1, 2, 70, 10, 38)
ALTITUDE_FILTER = 0x416EDABC  # pointer to the guest's target and shown altitude
HEADING_EVENT = 0x40D47E02  # where the guest's display event has been queued


def arc(target, current):
    """Shortest signed turn in tenths of a degree."""
    return (target - current + 1800) % 3600 - 1800


class Drive:
    """Wheel pulses and gyro turns between received fixes, one 100 ms record at a time.

    A stretch runs between two fixes that have both arrived, so the guest is one fix behind: the
    gyro covers the short arc to the later course and the GPS record carries the earlier fix. The
    guest calibrates its wheel factor from the speed in each record against its pulses, so a
    record has a speed only here, once a second. At most one stretch waits behind the one played.
    Nothing here touches the guest.
    """

    def __init__(self):
        self.stop()

    def stop(self):
        """Forget the source too, as after a lost fix or while hidden."""
        self.last = self.target = None  # the previous fix and the latest course
        self.halt()

    def halt(self):
        """Stop moving at once."""
        self.legs, self.record = [], 0  # pairs of fixes, and the records played of the first
        self.course = None  # where the dial has been turned to
        self.owed = self.speed = 0.0  # pulses, and the speed to coast at
        self.coast = self.quiet = 0  # records

    @property
    def active(self):
        return bool(self.legs or self.coast)

    def receive(self, fix, heading=None):
        """Take the latest fix, any number of times. `heading` is what the dial is asked to show:
        a sensor or a hand overrides the course of travel, and then nothing is driven. Returns
        the course the dial must be turned to before a drive can start. A `pending` fix adds no
        road and forgets none: the next usable one still has to follow within `LONGEST`."""
        if not fix or fix.stamp is None or (fix.speed or 0) > FASTEST:
            return self.stop()
        if self.last and fix.track != self.last.track:
            self.stop()
        if not fix.pending and (fix.speed is None or fix.course is None and fix.speed >= REST):
            return self.stop()
        expected = self.target if fix.course is None else fix.course
        override = heading is not None and expected is not None and arc(heading, expected)
        if override:
            self.halt()
        if fix.pending or fix == self.last:
            return None
        last, self.last = self.last, fix
        if fix.course is not None:
            self.target = fix.course
        if override or not last:
            return None
        if not 0 < fix.stamp - last.stamp <= LONGEST:
            return self.halt()
        if max(last.speed, fix.speed) < REST:
            return None
        start = None
        if not self.active:
            start = self.course = fix.course if last.course is None else last.course
        self.coast = 0
        self.legs.append((last, fix))
        del self.legs[1:-1]  # a slow host drops road, not time. Later turns catch up
        return start

    def step(self):
        """One record's turn in tenths of a degree, its wheel pulses and the fix for a GPS
        record if one is due. None without a drive."""
        sent = None
        if self.legs:
            a, b = self.legs[0]
            records = max(1, round(10 * (b.stamp - a.stamp)))
            self.record += 1
            turn = 0
            if b.course is not None:
                turn = arc(b.course, self.course) / max(1, records - self.record + 1)
                turn = max(-STEP, min(STEP, turn))
                self.course = (self.course + turn) % 3600
            speed = a.speed + (b.speed - a.speed) * (self.record - 0.5) / records
            self.owed += speed * PULSES / 10
            pulses = max(0, round(self.owed))
            self.quiet += 1
            # The wheel calibration expects one speed report per second. Keep the end of
            # each leg for a slightly uneven 1 Hz receiver. Faster receivers still drive
            # every turn, but sending speed on every fix doubles the distance at 2 Hz.
            if records < 8:
                due = self.quiet >= 10
            else:
                due = self.record >= records or (self.quiet >= 10 and records - self.record >= 5)
            if due:
                sent, self.quiet = a, 0
            if self.record >= records:
                del self.legs[0]
                self.record, self.speed = 0, b.speed
                self.coast = COAST if b.speed >= REST and not self.legs else 0
        elif self.coast:
            self.coast -= 1
            turn, pulses = 0, round(self.speed * PULSES / 10)
            if not self.coast:
                self.halt()
                return turn, pulses, None
        else:
            return None
        self.owed -= pulses
        return turn, pulses, sent


class Navi(unit.Program):
    EXE = "navi.exe"
    PATH = r"\Windows\Navi.exe"
    SERVER = "NMSG_WAIT_ipi_Navigation_server"
    IPI = ("ipi_navigation.dll", 152)
    NAVIGATION = True
    HEAP = 32 << 20
    BANK = unit.Bank(151 << 20, 0x28000000, 48 << 20, 18 << 20)

    desired = position = _aimed = None
    manual = visible = _has_driven = False
    _altitude = None  # the height in the GPS record

    def __init__(self, resources, now=None, line_status=None, night=False):
        """Boot to the Compass, pointing north as the guest does, and calibrate its gyro.
        `now` is the guest's wall clock."""
        self.language, self.night = resources.language, False
        self.reading = self.reports = self.index = self._backlog = self._climbed = 0
        self._frame, self._motion = None, []
        self.drive = Drive()
        super().__init__(
            resources.image,
            resources,
            mbx.Screen(),
            now or datetime.now(),
            menu.line_status() if line_status is None else line_status,
        )
        try:
            for _ in range(CALIBRATION):
                self._record()
            self.visible = True
            self.apply_settings(resources.language, night)
            self._publish()
        except BaseException:
            self.close()
            raise

    def close(self):
        if getattr(self, "gpu", None):
            self.gpu.close()
        super().close()

    # --- input ---

    def feed(self, position, heading=None, held=False):
        """Take a reading. `position` is a `location.Position`, or None without a fix, which is
        sent with the next GPS record. `heading`, in tenths of a degree, replaces the position's
        course, for example from a compass sensor. A `held` course does not undo a manual turn.
        True if the frame changed."""
        self.position = position
        if heading is None and position:
            heading = position.heading
        start = self.drive.receive(position, heading) if self.visible else self.drive.stop()
        # If the first fixes had no height, we may already be driving. Taking the wheel
        # pulses away then can leave the height filter waiting indefinitely.
        waiting = (
            not self._has_driven
            and position is not None
            and position.altitude is not None
            and self._acquiring()
        )
        if waiting:
            self.drive.halt()  # a drive's records would keep the guest from its first altitude
        if self.drive.active:
            # The drive turns the dial itself. Only its first course is turned to beforehand.
            self.manual, self.desired = False, start
            changed = self._steer()
            self.desired = None
            return changed
        # A dial turned by hand while the receiver moves, before that first altitude, is taken
        # back some 30 degrees at a later start. The drive turns it once it can begin.
        # An estimated speed leaves the dial following the course, as coordinates alone did: the
        # guest then dips it for some seconds when the drive starts.
        reported = None if position is None or position.estimated else position.speed
        moving = reported is not None and reported >= REST
        if heading is not None and not (held and self.manual) and not (waiting and moving):
            self.desired, self.manual = heading % 3600, False
        return self._steer()

    def set_course(self, heading):
        """Point the dial at a course in tenths of a degree. True if the frame changed."""
        self.drive.halt()
        self.desired, self.manual = heading % 3600, False
        return self._steer()

    def turn(self, degrees):
        """Turn the simulated car by hand, with or without a fix. True if the frame changed."""
        base = self.heading if self.desired is None else self.desired
        self.drive.halt()
        self.desired, self.manual = (base + round(degrees * 10)) % 3600, True
        return self._steer()

    def tick(self, elapsed_ms, now=None):
        """Let time pass while visible: one motion record per 100 ms, a GPS record every fifth.
        Nothing runs, and guest time stands, while hidden."""
        p = self.process
        if now:
            p.clock = now, p.now
        if not self.visible:
            return
        self._backlog += elapsed_ms
        while self._backlog >= 100:
            self._backlog -= 100
            shown = self.panel[1]
            if drive := self.drive.step():
                self._has_driven = True
                self._record(drive=drive)
            else:
                self._record(pulses=self._pulses())
            p.advance(100)
            self._settle()
            # The first wheel pulses after turns by hand move the guest's heading; hold ours.
            turned = self._steer()
            # The scale can trail the label for over a minute at the GPS update rate.
            # Redraw once when Navi accepts the height, unless the turn did it already. During a
            # drive the guest animates its heights itself.
            accepted = shown != self.panel[1] == self._altitude
            if accepted and not turned and not drive:
                self._refresh()
        self._publish()

    def show(self, route=SCREEN):
        """Ask for a screen. Guest time runs only while `SCREEN` was the last one asked for."""
        super().show(route)
        self.visible = route == SCREEN
        if self.visible and not self._steer():
            self._publish()

    def hide(self):
        self.visible = False
        self.drive.stop()
        self.send(unit.CHANGE_SCREEN, 0, SCREEN, 0, 0, 0, 0, 0)
        self._settle()

    def key(self, code):
        super().key(code)
        self._publish()

    def apply_settings(self, language, night):
        """Take System's language number and night state. True if the frame changed."""
        if (language, night) == (self.language, self.night):
            return False
        if language != self.language:
            self.language = language
            self._parameters()
        if night != self.night:
            self.night = night
            self.send(MONITOR_DAY_NIGHT, int(night))
        if not self.visible:
            return False
        self._refresh()  # redraws the needle and the text at the same heading
        return True

    # --- read-only state ---

    @property
    def heading(self):
        """The guest's own heading in tenths of a degree, clockwise from north."""
        return self.reading % 3600

    @property
    def panel(self):
        """Heading, shown altitude in metres, satellites (65535 without a fix) and steering."""
        return struct.unpack("<HhHh", self.process.read(self.compass + 0x148, 8))

    @property
    def frame(self):
        return self._frame

    # --- the sensors ---

    def _steer(self):
        if not self.visible or self.desired is None:
            return False
        off = abs(arc(self.desired, self.heading))
        if not off or off == 1 and self.desired == self._aimed:  # as close as a turn came
            return False
        self._turn_to(self.desired)
        self._aimed = self.desired
        self._refresh()
        return True

    def _turn_to(self, target):
        """Queue gyro records, without letting time pass, until the guest reads `target`, or
        a tenth beside it when no record brings it closer."""
        previous, stalled = None, 0
        for _ in range(48):
            here = self.heading
            d = arc(target, here)
            size, sign = abs(d), 1 if d > 0 else -1
            if not d:
                self._record()  # the gyro rests again
                if self.heading == target:
                    return
                continue
            if self.index % 5 == 4 and size <= 120:  # the fifth record settles the interval
                self._record()
                continue
            stalled = stalled + 1 if previous == here else 0
            if stalled:  # small steps fall in the guest's dead band; cross it and come back
                step = (-72 if stalled % 4 in (1, 2) else 72) * sign
            elif size > 150:
                step = sign * STEP
            elif size > 90:
                step = sign * 65
            elif size > 50 or (size > 10 and previous is not None):
                step = d
            else:
                step = sign * 74
            self._record(step)
            previous = here
        self._record()
        if abs(arc(target, self.heading)) > 1:
            raise GuestError(f"the gyro did not bring the heading to {target}")

    def _pulses(self):
        """Wheel pulses a second while the guest has taken a new altitude it does not yet show.
        A source that reports standing still gets none."""
        if self.position and self.position.speed is not None and self.position.speed < REST:
            return 0
        p = self.process
        target, shown = struct.unpack("<hh", p.read(p.u32(ALTITUDE_FILTER), 4))
        if target == shown or self._climbed >= CLIMB_LIMIT:
            return 0
        self._climbed += 1
        return 2

    def _acquiring(self):
        """The guest has not taken a first altitude yet."""
        p = self.process
        return p.u16(p.u32(ALTITUDE_FILTER)) == 0x8000

    def _record(self, step=0, pulses=0, drive=None):
        """Publish one 100 ms motion record, and on every fifth the GPS record and the satellite
        state. `step` is the turn within it in tenths of a degree. A record of a `drive` takes
        all three from `Drive.step`, which also says when the GPS record is due."""
        p, sns = self.process, self.sns
        if p.u32(self.shared + 152) != p.u32(self.shared + 156):
            raise GuestError("unread motion sample")
        gyro = NEUTRAL + (round((step + 0.5) * GAIN) if step else 0)
        fix, due = self.position, self.index % 5 == 4
        if drive:
            turn, count, fix = drive
            gyro, pulses = NEUTRAL + round(turn * TURN_GAINS[turn < 0]), 10 * count
            due = fix is not None
        for j in range(5):  # five 20 ms samples
            k = self.index * 5 + j
            pulse = (k + 1) * pulses // 50 - k * pulses // 50
            p.put(sns + 12 + 20 * j, struct.pack("<Bxhi", 0, pulse, gyro))
            p.put(sns + 108 + 8 * j, bytes(8))
            self._motion.append(p.read(sns + 12 + 20 * j, 16))
        p.put(sns + 148, bytes(2))  # steering straight ahead
        del self._motion[:-25]
        if due:
            self._gps_record(fix, bool(drive))
            self._announce()
            p.call(self.entry(2510), self.owner, self.gps)
        reports = self.reports
        p.call(self.entry(2389), self.owner, 1, sns)
        p.run()
        self.index += 1
        if self.reports != reports + 1:
            raise GuestError("the guest did not report its heading")

    def _gps_record(self, fix, driven):
        p = self.process
        x, y, course, speed = 0, 0, 0, 0
        if fix:
            # A packet counts tenths of an arc second, a Position thousandths. The course is in
            # whole degrees. Timed fixes send the course of travel, never a held heading.
            x, y = round(fix.longitude / 100), round(fix.latitude / 100)
            course = fix.heading if fix.stamp is None else fix.course
            course = round((course or 0) / 10) % 360
            speed = round(10 * fix.speed) if driven else 0  # tenths of a m/s
            if fix.altitude is not None and (self._altitude is None or not self._acquiring()):
                self._altitude = fix.altitude
        base, at = p.clock
        t = base + timedelta(milliseconds=p.now - at)
        p.put(self.gps + 4, bytes((6,)))
        height = self._altitude or 0
        p.put(self.gps + 8, struct.pack("<ii7h", x, y, course, height, speed, 10, 10, 10, 10))
        p.put(
            self.gps + 30,
            bytes((7, t.year - 2000, t.month, t.day, t.hour, t.minute, t.second,
                   8 if fix else 1, 0, 0, 0, int(bool(fix)), 0, int(bool(fix)))),
        )  # fmt: skip
        table = bytearray(100)
        if fix:
            table[0] = SATELLITE[0]  # the satellites in use
            struct.pack_into("<BBHHH", table, 4, *SATELLITE)
        p.put(self.gps + 44, bytes(table))

    def _announce(self):
        """The satellite state reaches the guest separately, as an NSensorEvent."""
        p, entry = self.process, self.entry
        source, packet = p.alloc(652), p.alloc(508)
        try:
            if p.call(entry(434), source) != source:
                raise GuestError("sensor event source")
            p.call(entry(2509), source, self.gps)
            p.call(entry(2511), source, 1)
            for j, data in enumerate(self._motion):
                p.put(source + 152 + 20 * j, data)
            p.put32(packet, 0)
            size = p.call(entry(2671), source, packet + 4)
            if not 0 < size <= 501:
                raise GuestError("serialized sensor data")
            self.device_event(20, 437, packet, size + 4)
        finally:
            p.call(entry(812), source)
            p.free(source)
            p.free(packet)

    # --- the screen ---

    def _refresh(self):
        """Withdraw and show the Compass before its next paint: the guest restarts its dial
        animation at the current heading and draws it once."""
        self.post(unit.CHANGE_SCREEN, 0, SCREEN, 0, 0, 0, 0, 0)
        self.post(unit.CHANGE_SCREEN, 1, SCREEN, 0, 0, 0, 0, 0)
        self._settle()
        self._publish()

    def _publish(self):
        """Keep the finished scanout. A withdrawal blanks the panel before the redraw."""
        frame = self.display.frame
        if self.visible and frame and frame != BLANK:
            self._frame = frame

    # --- surroundings ---

    def _hardware(self):
        super()._hardware()
        p = self.process
        self.gpu = mbx.Device(p)
        p.devices["\\DVD1:"] = None
        p.service("IsBadReadPtr", self._bad_read)
        # The weather volume the program looks for is not fitted.
        p.service("FindFirstFileW", self._no_volume)
        p.service("CreateDirectoryW", self._no_path)
        p.service("FlushFileBuffers", self._no_handle)

    def _no_volume(self, *_):
        self.process.error = 2
        return NO_HANDLE

    def _no_path(self, *_):
        self.process.error = 3
        return 0

    def _no_handle(self, *_):
        self.process.error = 6
        return 0

    def _reserve(self, address, size, flags, protect, *rest):
        if self._mapped and size in (unit.SIZE, mbx.REGISTER_BYTES):
            return self.gpu.reserve(address, size, flags, protect)
        return super()._reserve(address, size, flags, protect, *rest)

    def _graphics(self, code, ib, il, ob, ol):
        super()._graphics(code, ib, il, ob, ol)
        self.gpu.describe(code, ob, ol)

    def _open_drivers(self):
        self.gpu.start()
        super()._open_drivers()

    def _initialize_graphics(self, initialize, initializer):
        return self.gpu.run(initialize, initializer)

    def _peers(self):
        p = self.process
        self.entry = p.modules["ndevicelib.dll"].address
        self.owner = p.alloc(48)  # the producer's NSensorDataAccess
        if p.call(self.entry(435), self.owner, 1, 1) != self.owner or not p.u32(self.owner + 40):
            raise GuestError("sensor queue did not open")
        self.shared = p.u32(self.owner + 40)
        self.gps, self.sns = p.alloc(144), p.alloc(152)
        for ordinal, record in ((219, self.gps), (432, self.sns)):
            if p.call(self.entry(ordinal), record) != record:
                raise GuestError("sensor record")
        Mailbox(p, "NSensorHandler", self._sensor)
        self.sequence = 0
        for shape in SUB_CPU:
            self.sub_cpu_requests.handlers[shape] = self._acknowledge

    def _sensor(self, function, arguments):
        if (function, len(arguments)) != (2, 2):
            raise GuestError(f"unserved sensor call {function}, {len(arguments)} bytes")
        return struct.pack("<I", 1)

    def _acknowledge(self, _data):
        self.sequence += 1
        return struct.pack("<II", self.sequence, 0)

    def _backup(self):
        def answer(function, arguments):
            if (function, len(arguments)) == (1, 44):
                return bytes(4)
            return empty_store(function, arguments)

        Mailbox(self.process, "NBackupHandler", answer)

    # --- boot ---

    def _objects(self):
        p = self.process
        self._expect(self.handler, 0x41201694, "EventHandlerNR204")
        self.ui = p.u32(self.handler + 0x1C0)
        self._expect(self.ui, 0x41203AFC, "UserInterfaceNR204")
        self.keys = p.u32(self.ui + 8)
        self._expect(self.keys, 0x41221CB4, "UI_KeyManagerNR204")
        p.service("EventModify", self._signal)

    def _signal(self, handle, action, *_):
        """Read the heading from the guest's own 176-byte display event as it is signalled."""
        p = self.process
        if action == 3 and p.reg[17] == HEADING_EVENT:
            event = p.reg[9]
            if p.live.get(event) == 176 and p.u32(event) == 0x4132A8A0:
                self.reading = p.u16(event + 160)
                self.reports += 1
        return p._event(handle, action)

    def _start(self):
        p = self.process
        initial = p.alloc(24)
        p.call(p.modules["ipi.dll"].address(183), initial)
        self.send(62, initial)
        self._settings = p.alloc(256), p.alloc(260)
        self._parameters()
        self.command(149, struct.pack("<6I", *(1,) * 6))  # all six tabs
        self.command(0x103, arg=3)  # ignition on
        self._report_disk()
        self._settle(tick=True)
        super().show(SCREEN)
        dialogs = [a for a, size in p.live.items() if size == 896 and p.u32(a) == 0x412E4C04]
        if len(dialogs) != 1:
            raise GuestError("expected one UI_MenuOffRoadCompassDialog")
        self.compass = dialogs[0]
        self._expect(self.compass + 0x78, 14, "Compass screen index")

    def _parameters(self):
        p = self.process
        settings, extra = self._settings
        p.put(settings + 3, bytes((self.language,)))
        p.put(settings + 8, b"\x0a")  # brightness
        p.put(settings + 31, b"\x01\x01")
        p.call(p.modules["ipi.dll"].address(317), extra)
        # 0x55 selects the dedicated Compass with its richer instruments.
        for offset, value in ((0x24, 1), (0x36, 2), (0x38, 1), (0x55, 1), (0x92, self.language)):
            p.put(extra + offset, bytes((value,)))
        self.send(unit.SYSTEM_PARAMETERS, settings, extra)

    def _report_disk(self):
        """The storage report: the screens' partition is mounted, no map drive is."""
        report = struct.pack(
            "<7I10B2xIII", 1, 0, 96, 0, 0, 0, 0,
            4, 1, 3, 3, 3, 3, 3, 3, 3, 3, 0, 0xFFFFFFFF, 0x80000000,
        )  # fmt: skip
        p = self.process
        pointer = p.alloc(len(report))
        try:
            p.put(pointer, report)
            self.device_event(56, 233, pointer, len(report))
        finally:
            p.free(pointer)
