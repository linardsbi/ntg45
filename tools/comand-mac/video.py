"""The monitor's Video AUX input, with a synthetic test signal.

The emulator has no video receiver. While AVUnit has Video AUX on the monitor, eight static
colour bars fill what its display list leaves uncovered in the video window, so that its picture
settings have something to change. The guest, its list and its frame stay as they are: `picture`
returns a copy with the bars. How the settings bend them is an illustration, and signal lock,
scaling and pillar timing are not modelled.
"""

import ctypes
import struct

from av_sources import VIDEO_AUX_PAIRS
from hmi_display import SET_REGISTERS, UNUSED
from scanout import H, W
from unit import SUBMIT

AUX_PAIRS = frozenset(VIDEO_AUX_PAIRS.values())
# Monitor functions AVUnit sets the input up with. The last arguments of a picture setting are
# 1 and 7.
CHANNEL, INPUT, ASPECT, LEVELS = 2, 33, 23, (18, 25, 29)  # LEVELS: brightness, contrast, colour
ASPECTS = (1, 2, 4)  # 4:3, optimised 16:9, widescreen
# The video plane is the fourth layer of a colour submission: 1 shows it, -1 hides it, 0 keeps it.
LAYER_ROW = 20 + 3 * 40
# Registers of the video window: x, y, width, height and two offsets, and the windows seen.
WINDOW = (463, 464, 461, 462, 468, 469)
WINDOWS = ((0, 0, W, H), (80, 0, 640, H))


class AuxPicture:
    """What the monitor shows of AVUnit's picture. `program` gives it the graphics requests and
    state reports, and reads `picture`."""

    def __init__(self, program):
        self.program = program
        self.signal = True  # the synthetic signal; False unplugs it
        self.layer = False
        self.pair = self.window = None
        self._aperture = None  # (left, right, mask) of the list that drew the frame
        self._composed = None  # (window and levels, the picture for them)

    def source(self, pair):
        """The sub CPU's state report."""
        if pair != self.pair:
            self.pair = pair
            for function in (ASPECT, *LEVELS):  # AVUnit sets these again for a new source
                self.program.monitor.settings.pop(function, None)
            self._drop()

    def before(self, code, ib, il):
        """A graphics request, before it runs."""
        if code == SET_REGISTERS:
            self._registers(ib, il)
        elif code == SUBMIT and (scan := getattr(self.program.display, "scan", None)):
            self._drop()
            row = struct.unpack("<10i", self.program.process.read(ib + LAYER_ROW, 40))
            if row[1:] != UNUSED[1:] or row[0] not in (-1, 0, 1):
                self.layer = False
            elif row[0]:
                self.layer = row[0] == 1
            # Only the input's lists are searched. Everything else may still arrive later.
            if self.pair not in AUX_PAIRS:
                scan.exposed = None
            elif scan.exposed is None:
                scan.exposed = ctypes.create_string_buffer(W * H)

    def after(self, code):
        """A graphics request that has run."""
        scan = getattr(self.program.display, "scan", None)
        if code == SUBMIT and scan and scan.aperture:
            self._aperture = *scan.aperture, scan.exposed.raw

    def picture(self):
        """The frame with the signal in it, or None while the monitor does not show it."""
        if not self._aperture:
            return None
        if not self.program.in_front:
            self._drop()  # the frame can outlive the screen
            return None
        wanted = self._wanted()
        if not self._composed or self._composed[0] != wanted:
            self._composed = wanted, wanted and self._compose(*wanted)
        return self._composed[1]

    def _drop(self):
        self._aperture = self._composed = None

    def _registers(self, ib, il):
        p = self.program.process
        if il < 4 or il != 4 + 12 * p.u32(ib):
            return
        values = {r: v for r, v, _ in struct.iter_unpack("<3I", p.read(ib + 4, il - 4))}
        if not values.keys() & set(WINDOW):
            return
        *window, dx, dy = (values.get(r) for r in WINDOW)
        self.window = tuple(window) if not (dx or dy) and tuple(window) in WINDOWS else None
        if not self.window:
            self._drop()

    def _setting(self, function):
        data = self.program.monitor.settings.get(function, b"")
        return struct.unpack(f"<{len(data) // 4}I", data)

    def _wanted(self):
        """(window, levels) while everything that shows the signal holds, else None."""
        aspect, levels = self._setting(ASPECT), [self._setting(f) for f in LEVELS]
        if not (
            self.signal and self.layer and self.window
            and self.pair in AUX_PAIRS
            and self._setting(CHANNEL) == (7,) and self._setting(INPUT) == (1, 0)
            and all(s[1:] == (1, 7) for s in (aspect, *levels)) and aspect[0] in ASPECTS
        ):  # fmt: skip
            return None
        return self.window, tuple(s[0] for s in levels)

    def _compose(self, window, levels):
        left, right, mask = self._aperture
        left, right = max(left, window[0]), min(right, window[0] + window[2])
        if left >= right:
            return None
        if (left, right) != (0, W):
            mask = bytearray(mask)
            for row in range(0, len(mask), W):
                mask[row : row + left] = b"\xff" * left
                mask[row + right : row + W] = b"\xff" * (W - right)
        start = mask.find(0)
        if start < 0:
            return None
        picture = bytearray(self.program.frame)
        to, bars = memoryview(picture), memoryview(_bars(window, *levels))
        while start >= 0:
            end = mask.find(255, start)
            end = len(mask) if end < 0 else end
            to[4 * start : 4 * end] = bars[4 * start : 4 * end]
            start = mask.find(0, end)
        return bytes(picture)


def _bars(window, brightness, contrast, colour):
    """Eight bars across the window on a whole panel. 60, 50 and 50 are what AVUnit sets for
    the middle of its sliders."""
    x, _, width, _ = window
    row = bytearray(4 * W)
    for i in range(8):
        rgb = [48 if i & bit else 196 for bit in (2, 4, 1)]
        luma = sum(k * v for k, v in zip((77, 150, 29), rgb)) / 256
        sample = bytes(
            max(0, min(255, round(128 + (luma - 128 + (v - luma) * colour / 50) * contrast / 50
                                  + 2 * (brightness - 60))))
            for v in rgb
        ) + b"\xff"  # fmt: skip
        start = 4 * (x + i * width // 8)
        row[start : start + width // 2] = sample * (width // 8)
    return bytes(row) * H
