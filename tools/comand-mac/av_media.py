"""The signal processor's part while AVUnit plays a file of a synthetic SD card or USB stick.

It is silent. No file is opened or decoded and nothing reaches the Mac's audio: it takes the
track the program names, reports the position by the guest clock and ends the track after the
time its length stands for (`media.BYTE_RATE`). At the start of playback it reports that duration
and synthetic tags, and to index a medium for Search it is paused and asked the tags of each file.
Those reports go out one for each step of guest time, so that the scan can be watched and left.
Decoder backup is unavailable. Which track plays next and what is shown are AVUnit's own
decisions. Its request to resume names no position, so the decoder keeps the one at which it was
paused or stopped.

`attach_database` gives the program the private volume where it indexes what it finds.
"""

import struct
from collections import deque, namedtuple

import media
from machine import GuestError
from peers import Mailbox
from volume import Volume

# Where AVUnit keeps its index of a card's files, on the unit's own disk.
DATABASE = "hdd3\\mddb"

DONE = bytes(4)
UNAVAILABLE = struct.pack("<I", 0x80000001)
# The top bits of a track number say which slot it is in; the rest counts within its folder.
SLOTS = {0x4000: media.SD, 0x8000: media.USB}
NUMBER = 0x1FFF
FIRST_PORT, RESUME_PORTS = 11, (13, 14)
RESUME = 2  # the operation of a track request that continues where it was stopped
SEEKS = {3: 1, 4: -1}  # fast forward and rewind, with the speed as data and 0 to end
# Byte 25 of a status event.
POSITION, STOPPED, ENDED = 0, 2, 4
Track = namedtuple("Track", "port number slot path length")  # length in ms


def attach_database(process):
    """Give the program an empty, writable media database in memory. Without one each scan of
    a card fails to create it, and AVUnit leaks what it had allocated for it."""
    volume = Volume()
    volume.folders.update((DATABASE, DATABASE + "\\data"))
    volume.attach(process, (DATABASE,))


class Player:
    """`unit` is the running AVUnit and `cards` the `media.Removable` it sees."""

    def __init__(self, unit, cards):
        self.unit, self.cards = unit, cards
        self.track = None  # the `Track` that plays
        self._played = self._since = 0  # ms into the track at this guest time
        self._speed = 1  # ms of the track in one ms, negative in a rewind
        self._second = 0  # the last position reported
        self._tag_path = None  # AVUnit matches the tag event against the exact path it sent
        self._held = None  # (slot, path, ms) of the last track that was paused or stopped
        self._stops = deque()  # tracks whose stop the program has not heard of
        self._queries = deque()  # (Track, path, medium) whose tags the program has asked for
        self._due = False  # a step of guest time has passed since the last tag report
        Mailbox(unit.process, "NDspHandler", self._answer)

    @property
    def playing(self):
        """A track plays, or there is something left to report."""
        return bool(self.track or self._stops or self._queries)

    def step(self):
        """A step of guest time begins: one asked tag report may go out in it."""
        self._due = bool(self._queries)

    def _answer(self, function, data):
        if function == 0 and len(data) >= 16:
            return self._start(FIRST_PORT, data, 0)
        if function == 12 and len(data) == 540:
            port = struct.unpack_from("<I", data)[0]
            if port not in RESUME_PORTS:
                raise GuestError(f"DSP resume on port {port}")
            return self._start(port, data, 4)
        if (function, len(data)) == (1, 0):
            self._halt(FIRST_PORT, "pause")
            return DONE
        if (function, len(data)) == (13, 4):
            self._halt(struct.unpack("<I", data)[0], "pause")
            return DONE
        if (function, len(data)) == (2, 0):
            return self._stop(FIRST_PORT)
        if (function, len(data)) == (14, 4):
            return self._stop(struct.unpack("<I", data)[0])
        if function in SEEKS and len(data) == 4:
            return self._seek(FIRST_PORT, SEEKS[function], struct.unpack("<I", data)[0])
        if function - 12 in SEEKS and len(data) == 8:  # the same, naming a resumed port
            port, speed = struct.unpack("<2I", data)
            return self._seek(port, SEEKS[function - 12], speed)
        if (function, len(data)) == (19, 548):
            return self._query(data)
        if (function, len(data)) == (18, 772):  # decoder backup
            return UNAVAILABLE
        raise GuestError(f"unserved DSP request {function}, {len(data)} bytes")

    def _position(self):
        """ms into the track, which a seek does not leave."""
        now = self.unit.process.now
        return min(max(0, self._played + (now - self._since) * self._speed), self.track.length)

    def _seek(self, port, direction, speed):
        if self.track:
            if port != self.track.port:
                raise GuestError(f"DSP seek of port {port}, {self.track.port} plays")
            self._played, self._since = self._position(), self.unit.process.now
            self._speed = direction * speed or 1
        return DONE

    @staticmethod
    def _path(data, start, size):
        """The NUL-terminated UTF-16 path of `size` bytes at `start`, without the NUL."""
        if not (2 <= size <= 520 and size % 2 == 0 and start + size <= len(data)):
            raise GuestError(f"DSP path of {size} bytes")
        path = data[start : start + size].decode("utf-16le")
        if path[-1] != "\0":
            raise GuestError(f"DSP path {path!r}")
        return path[:-1]

    def _file(self, port, number, slot, path):
        """The `Track` of the file at `path` on the medium in `slot`."""
        name = path.lower()
        content = self.cards.volumes[slot].files.get(name)
        if content is None:
            raise GuestError(f"DSP asked for {path!r}, which is not on the medium")
        return Track(port, number, slot, name, len(content) * 1000 // media.BYTE_RATE)

    def _start(self, port, data, base):
        """Operation, track number, a zero word, the path's size in bytes and the path."""
        operation, number, position, size = struct.unpack_from("<4I", data, base)
        slot = SLOTS.get(number & ~NUMBER)
        if position or slot is None or not number & NUMBER:
            raise GuestError(f"DSP track description {data[base : base + 16].hex()}")
        path = self._path(data, base + 16, size)
        self.track = self._file(port, number, slot, path)
        self._tag_path = path
        # A card is indexed with its decoder paused: playing it again ends the questions.
        self._queries = deque(query for query in self._queries if query[0].slot != slot)
        resumed = operation == RESUME and self._held and self._held[:2] == (slot, self.track.path)
        self._played = self._held[2] if resumed else 0
        self._since, self._speed = self.unit.process.now, 1
        self._second = self._played // 1000
        return DONE

    def _query(self, data):
        """Port, three words, a mask, a word, the path's size in bytes and the path. The
        answer is 1 and a tag report like the one of playback follows. Any other answer makes
        AVUnit ask again and list the file twice."""
        port, *_, size = struct.unpack_from("<7I", data)
        path = self._path(data, 28, size)
        root = path.lower().split("\\", 1)[0]
        kind = next((kind for kind, name in media.ROOTS.items() if name == root), None)
        if not kind or not self.cards.present(kind):
            return UNAVAILABLE
        medium = self.cards.volumes[kind].medium
        self._queries.append((self._file(port, 0, kind, path), path, medium))
        return struct.pack("<I", 1)

    def _halt(self, port, what):
        """Keep the position of what plays and silence it. The `Track`, or None."""
        track = self.track
        if track:
            if port != track.port:
                raise GuestError(f"DSP {what} of port {port}, {track.port} plays")
            self._held = track.slot, track.path, self._position()
            self.track = self._tag_path = None
        return track

    def _stop(self, port):
        if track := self._halt(port, "stop"):
            self._stops.append(track)
        return DONE

    def deliver(self):
        """Post the event that is due, if one is. True if there was one."""
        if self._stops:
            self._report(self._stops.popleft(), STOPPED, 0)
            return True
        while self._queries and self._due:
            track, path, medium = self._queries.popleft()
            if self.cards.volumes[track.slot].medium is medium:  # not taken out since
                self._due = False
                self._tags(track, path)
                return True
        track = self.track
        if not track or not self.cards.present(track.slot):
            return False
        if self._tag_path is not None:
            path, self._tag_path = self._tag_path, None
            self._tags(track, path)
            return True
        # A seek holds at the track's end until its key is released. A seek into the next
        # track is only partly understood, so the decoder never starts one.
        played = self._position()
        if played == track.length and self._speed == 1:
            self.track = None
            self._report(track, ENDED, track.length // 1000)
            return True
        if played // 1000 == self._second:
            return False
        self._second = played // 1000
        self._report(track, POSITION, self._second)
        return True

    def labels(self, track):
        """(title, artist, album) of a synthetic file, whose content holds no tags."""
        return track.path.rsplit("\\", 1)[-1].removesuffix(".mp3"), "Test Beacon", "Tones"

    def _tags(self, track, path):
        """Send the decoder's metadata: before the first position, also on resume, and for
        each file it is asked about."""
        data = bytearray(140)
        struct.pack_into("<3I", data, 0, 1, 0, 88)
        struct.pack_into("<2I", data, 48, 1, track.port)
        struct.pack_into("<I", data, 80, track.length // 1000)
        # Byte lengths in the header, then the strings in order, without terminators.
        for offset, text in zip((12, 20, 24, 32), (path, *self.labels(track))):
            raw = text.encode("utf-16le")
            struct.pack_into("<I", data, offset, len(raw))
            data.extend(raw)
        p = self.unit.process
        address = p.alloc(len(data))
        try:
            p.put(address, bytes(data))
            self.unit.device_event(144, 155, address, len(data))
        finally:
            p.free(address)

    def _report(self, track, reason, seconds):
        """NMultimediaStatusEvent, which the device library builds from the data and its size."""
        data = bytearray(108)
        struct.pack_into("<5I", data, 0, 1, 0, 176, 0, track.port)
        data[20], data[23], data[25] = reason != POSITION, 0xFF, reason
        clock = seconds // 3600, seconds // 60 % 60, seconds % 60
        struct.pack_into("<HBBB", data, 28, track.number, *clock)
        struct.pack_into("<ii", data, 96, -1, -1)
        p = self.unit.process
        address = p.alloc(len(data) + 4)
        try:
            p.put(address, bytes(data))
            p.put32(address + len(data), len(data))
            self.unit.device_event(112, 380, address, address + len(data))
        finally:
            p.free(address)
