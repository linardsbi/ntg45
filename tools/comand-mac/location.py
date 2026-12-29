"""Pass recent macOS location fixes to the foreground Navi compass."""

from __future__ import annotations

import os
from math import atan2, cos, degrees, hypot, isfinite, radians, sin
from subprocess import PIPE, Popen
from threading import Thread
from typing import NamedTuple

from machine import NATIVE

HELPER = NATIVE.parent / "COMAND Location.app/Contents/MacOS/location"
MAX_AGE = 30
# Limits of a drive between fixes, shared with `navi.Drive`.
REST = 0.5  # m/s, the least speed a course is taken from
FASTEST = 100  # m/s. A faster report is not driven
LONGEST = 2.5  # seconds between two fixes that still bound one stretch of road


class Position(NamedTuple):
    # Navi stores thousandths of an arc second, tenths of a degree and whole metres.
    longitude: int
    latitude: int
    heading: int | None  # for the dial, possibly held from an earlier fix
    altitude: int | None
    # Motion input in m/s, tenths of a degree and seconds.
    speed: float | None = None
    course: int | None = None
    stamp: float | None = None
    # A value is still missing, and it is too soon to tell: the drive neither uses nor resets.
    pending: bool = False
    estimated: bool = False  # the speed comes from two positions, not from the receiver
    track: int = 0  # consecutive fixes between losses of signal


def separation(start, end):
    """Course and metres from one fix to another, if their accuracy circles tell them apart."""
    lat, lon, error, _ = start
    new_lat, new_lon, uncertainty, _ = end
    a, b, delta = radians(lat), radians(new_lat), radians(new_lon - lon)
    east = sin(delta) * cos(b)
    north = cos(a) * sin(b) - sin(a) * cos(b) * cos(delta)
    metres = 6371000 * hypot(east, north)
    if metres > max(5, error + uncertainty):
        return degrees(atan2(east, north)) % 360, metres
    return None


class Location:
    def __init__(self):
        self.process = None
        self.buffer = b""
        self.track = 0
        self._status = ""
        self.clear()

    @property
    def status(self):
        if self.sensor and self._status != "Mac course":
            return self.sensor[2]
        return self._status

    def clear(self):
        self.position = self.anchor = self.timestamp = None
        self.sensor = None

    def _heading(self, now, stamp, true, magnetic, accuracy):
        if not -5 <= now - stamp <= MAX_AGE or (self.sensor and stamp <= self.sensor[0]):
            return
        self.sensor = None
        if not 0 <= accuracy <= 180:
            return
        for value, name in ((true, "True heading"), (magnetic, "Magnetic heading")):
            if 0 <= value < 360:
                self.sensor = stamp, round(value * 10) % 3600, name
                return

    def _fix(self, now, stamp, lat, lon, error, altitude, vertical, course, speed):
        if not (
            -5 <= now - stamp <= MAX_AGE
            and (self.timestamp is None or stamp > self.timestamp)
            and -90 <= lat <= 90
            and -180 <= lon <= 180
            and isfinite(error)
            and error >= 0
        ):
            return
        self.timestamp = stamp
        point = lat, lon, error, stamp
        if not isfinite(speed):
            speed = -1  # no report
        # Core Location can provide a position without speed or course. Keep
        # the reference point across small steps until movement is measurable.
        moving = speed < 0 or speed >= REST
        direction = course if moving and 0 <= course < 360 else None
        velocity = speed if speed >= 0 else None
        # What the drive takes as the course of travel, unlike what the dial may show.
        travel = direction
        missing = moving and (velocity is None or direction is None)
        apart = separation(self.anchor, point) if missing and self.anchor else None
        pending = estimated = False
        if apart:
            angle, metres = apart
            elapsed = stamp - self.anchor[3]
            if direction is None:
                direction = angle
            # Only a recent and plausible pair fills in what the drive is missing.
            if elapsed <= LONGEST and metres <= FASTEST * elapsed:
                if velocity is None:
                    velocity, estimated = metres / elapsed, True
                travel = direction
        elif missing and self.anchor:
            pending = stamp - self.anchor[3] <= LONGEST
        if not self.anchor or not missing or apart or error < self.anchor[2]:
            self.anchor = point
        if direction is not None:
            heading = round(direction * 10) % 3600
            self._status = "Mac course"
        else:
            heading = self.position.heading if self.position else None
            self._status = "Last course" if heading is not None else "Waiting for movement"
        height = round(altitude) if vertical > 0 and -32768 <= altitude <= 32767 else None
        measured = None if travel is None else round(travel * 10) % 3600
        place = round(lon * 3600000), round(lat * 3600000)
        self.position = Position(
            *place, heading, height, velocity, measured, stamp, pending, estimated, self.track
        )

    def _read(self, now):
        if self.sensor and now - self.sensor[0] > MAX_AGE:
            self.sensor = None
        if self.timestamp is not None and now - self.timestamp > MAX_AGE:
            self.position = self.anchor = self.timestamp = None
            self._status = "Waiting for location"
        if not self.process:
            return
        data = self.process.stdout.read(8192)
        if data is None:  # no new events
            return
        if not data:
            self._stop()
            self._status = "Location unavailable"
            return
        *lines, self.buffer = (self.buffer + data).split(b"\n")
        for line in lines:
            fields = line.split()
            try:
                if len(fields) == 9 and fields[0] == b"fix":
                    self._fix(now, *map(float, fields[1:]))
                elif len(fields) == 5 and fields[0] == b"heading":
                    self._heading(now, *map(float, fields[1:]))
            except ValueError:
                continue
            if line == b"denied":
                self._stop()
                self._status = "Location denied"
                return
            if line == b"unavailable":
                # A batch may also include fresh fixes. Only the last reaches the dial.
                self.track += 1
                self.clear()
                self._status = "Location unavailable"
            elif line == b"waiting" and not self.position:
                self._status = "Waiting for location"

    def poll(self, now):
        if not self.status:
            try:
                self.process = Popen([HELPER], stdin=PIPE, stdout=PIPE, bufsize=0)
                os.set_blocking(self.process.stdout.fileno(), False)
                self._status = "Waiting for location"
            except OSError:
                self._stop()
                self._status = "Location unavailable"
        self._read(now)

    def snapshot(self, timeout=5):
        """Wait briefly for one valid fix before starting a stationary VM."""
        from time import monotonic, sleep, time

        deadline = monotonic() + timeout
        try:
            while monotonic() < deadline:
                self.poll(time())
                if self.position or not self.process:
                    return self.position
                sleep(0.05)
        finally:
            self.close()

    def sync(self, compass, now):
        if compass is None:
            if self.status:
                self.close()
            return False
        self.poll(now)
        if self.sensor and self.status != "Mac course":
            return compass.update_position(self.position, self.sensor[1], self.sensor[2])
        course = self.position.heading if self.position else None
        return compass.update_position(self.position, course, self.status)

    def _stop(self):
        if self.process:
            self.process.stdin.close()  # EOF stops location updates and exits the helper.
            self.process.stdout.close()
            # A pending system prompt must never hold up the next menu.
            if self.process.poll() is None:
                Thread(target=self.process.wait, daemon=True).start()
            self.process = None
        self.buffer = b""
        self.clear()

    def close(self):
        self._stop()
        self._status = ""
