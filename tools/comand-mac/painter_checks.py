"""Offline checks of the 2DG device and of the clocks CarConditioner.exe draws.

`check_painter` is the quick device check. `python3 -EsB painter_checks.py ISO` also runs the
original program through every minute, in both themes, and reads its dials from the pixels.
"""

import ctypes as C
import struct
import sys
from datetime import datetime
from math import cos, radians, sin
from time import perf_counter

from ccn import SUB_CPU_FORMAT, CarConditioner
from process_checks import check_program
from scanout import (
    BITS,
    BLIT,
    CALL,
    CLEAR_STENCIL,
    GLYPH,
    JUMP,
    PADDING,
    PATTERN,
    POLYGON,
    POLYLINE,
    QUAD,
    REGISTER,
    RETURN,
    ROP,
    SYNC,
    TILE,
    H,
    Scanout,
    W,
)
from unit import KEYS, Screen

SYSTEM, SET_TIME, FORMAT = 0, 9, 11
NIGHT = 2  # the design setting
# Hand positions of the main clock and of the smaller one in Set Time, in the program's
# animation variables, then each dial's centre, a radius clear of the numerals, and its art.
MAIN, INSET = (394, 395, 400.5, 266.5, 55), (396, 397, 652, 280.5, 45)
MAIN_ART, INSET_ART = 38, 10  # night follows each inset day art; the main art stays
# Midnight, noon, the hour hand's first step, 12-hour wrap and ordinary times.
EDGES = (0, 11, 12, 210, 533, 719, 720, 732, 945, 1439)
SAMPLES = frozenset(EDGES).union(range(0, 1440, 97))


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND painter check failed: {what}")


def raises(what, call):
    try:
        call()
    except ValueError:
        return
    check(False, what)


def check_scanout():
    base = 0x1000
    data = base + 0x800
    red, blue = 0xFC00, 0x801F

    def xy(x, y):
        return (x & 65535) << 16 | (y & 65535)

    def box(x, y, w, h):
        return xy(x, y), xy(x + w - 1, y), xy(x + w - 1, y + h - 1), xy(x, y + h - 1)

    def build(words, operand=b""):
        commands = struct.pack(f"<{len(words)}I", *words)
        return commands.ljust(data - base, b"\0") + operand, base + len(commands)

    def run(words, operand=b"", alpha=False, device=None):
        memory, end = build(words, operand)
        return (device or Scanout()).render(memory, base, base, end, alpha=alpha)

    def at(frame, x, y):
        return frame[4 * (y * W + x) : 4 * (y * W + x) + 4]

    clear, r, b = bytes(4), bytes((248, 0, 0, 255)), bytes((0, 0, 248, 255))
    frame = run((QUAD[0], red, *box(10, 20, 3, 2)))
    check(frame.count(r) == 6 and at(frame, 12, 21) == r and at(frame, 13, 21) == clear, "fill")
    # 2x2 source copy with one transparent texel.
    frame = run((BLIT, 0xCC, data, 1, 1, xy(5, 6)), struct.pack("<4H", red, 0, blue, red))
    got = [at(frame, x, y) for y in (6, 7) for x in (5, 6)]
    check(got == [r, clear, b, r], "16-bit copy")
    # Low bit leftmost, zero paper left untouched.
    frame = run((BITS, 0xCC, red << 16, data, 7, 0, xy(0, 0)), bytes((0x81,)))
    check([at(frame, x, 0) for x in (0, 1, 7)] == [r, clear, r], "one-bit copy")
    frame = run(
        (PATTERN, red << 16 | blue, data, 8 << 16 | 1, 0, *box(0, 0, 16, 2)), bytes((0x0F,))
    )
    check([at(frame, x, 1) for x in (0, 4, 8, 12)] == [r, b, r, b], "pattern")
    frame = run((TILE, data, 2 << 16 | 1, 0, *box(0, 0, 5, 2)), struct.pack("<2H", red, blue))
    check([at(frame, x, 1) for x in range(6)] == [r, b, r, b, r, clear], "16-bit tile")
    triangle = (xy(0, 0), xy(8, 0), xy(0, 8))
    frame = run(
        (CLEAR_STENCIL, xy(0, 0), xy(9, 9), POLYGON, 3, 0, 0, *triangle,
         QUAD[2], red, *box(0, 0, 10, 10))
    )  # fmt: skip
    check(at(frame, 1, 1) == r and at(frame, 8, 8) == clear, "polygon through the stencil")
    # A call, a synchronisation, a jump to the end, then the called list.
    sub = base + 4 * 6
    frame = run((CALL, sub, SYNC, 0, JUMP, base + 4 * 13, QUAD[0], red, *box(0, 0, 1, 1), RETURN))
    check(frame.count(r) == 1, "call and return")
    # One write fills registers 58 to 68, which the alpha copy reads.
    frame = run(
        (REGISTER[0], 4 << 16 | 0x58, 2, 0, 0, data + 4, 2, REGISTER[0], 0x4C, data,
         0xAA00A902, 0, 0, 1, 0, xy(0, 0)),
        struct.pack("<2H2B", red, red, 255, 0),
    )  # fmt: skip
    check([at(frame, x, 0) for x in (0, 1)] == [r, clear], "multi-register write")

    def glyph(x, y):
        return run((GLYPH, red, data, 1, 1, xy(x, y)), bytes((255, 255, 0, 255)))

    corners = (
        ((-1, -1), (0, 0)),
        ((W - 1, -1), None),
        ((-1, H - 1), (0, H - 1)),
        ((W - 1, H - 1), (W - 1, H - 1)),
    )
    for where, lit in corners:
        frame = glyph(*where)
        check(frame.count(r) == bool(lit), f"glyph clipped at {where}")
        check(not lit or at(frame, *lit) == r, f"glyph source at {where}")
    frame = run((BITS, 0xCC, red << 16, data, 7, 0, xy(-3, 0)), bytes((0x88,)))
    check([at(frame, x, 0) for x in (0, 4)] == [r, r] and frame.count(r) == 2, "clipped bits")
    frame = run((TILE, data, 2 << 16 | 1, 0, *box(-1, 0, 3, 1)), struct.pack("<2H", red, blue))
    check([at(frame, x, 0) for x in (0, 1, 2)] == [b, r, clear], "clipped tile keeps its phase")

    # Blended fills: 96 of 255 red over blue, clipped to the panel, black included.
    under = (QUAD[0], blue, *box(0, 0, W, H))
    blend = (REGISTER[0], 0x88, 96)
    mixed = bytes((93, 0, 154, 255))
    frame = run((*under, *blend, 0x80002002, red, *box(-5, H - 1, 559, 1)))
    check(at(frame, 0, H - 1) == mixed and at(frame, 553, H - 1) == mixed, "blended fill")
    check(frame.count(mixed) == 554 and at(frame, 554, H - 1) == b, "blended fill clipping")
    frame = run((*under, *blend, 0x80002002, 0, *box(0, 0, 1, 1)))
    check(at(frame, 0, 0) == bytes((0, 0, 154, 255)), "blended black fill")
    frame = run((*under, *blend, QUAD[0], red, *box(0, 0, 1, 1)))
    check(at(frame, 0, 0) == r, "plain fill ignores the weight")
    frame = run(
        (*under, *blend, CLEAR_STENCIL, xy(0, 0), xy(9, 9), POLYGON, 3, 0, 0, *triangle,
         0x80002222, red, *box(0, 0, 10, 10))
    )  # fmt: skip
    check(at(frame, 1, 1) == mixed and at(frame, 8, 8) == b, "blend through the stencil")

    # A child canvas at 100,50: register D4 holds its origin and SYNC selects it.
    origin = xy(100, 50)
    child = (REGISTER[0], 0xD4, origin, SYNC, origin, PADDING)
    drawn = (
        CLEAR_STENCIL, xy(0, 0), xy(9, 9), POLYGON, 3, 0, 0, *triangle,
        0x80002220, red, *box(0, 0, 10, 10), QUAD[0], red, *box(20, 0, 1, 1),
        POLYLINE[0], red << 16 | 2, 0, xy(30, 0), xy(31, 0),
        POLYLINE[1], red << 16 | 2, 0, data,
    )  # fmt: skip
    line = struct.pack("<2I", xy(40, 0), xy(41, 0))
    frame = run((*child, *drawn, SYNC, 0, QUAD[0], blue, *box(0, 0, 1, 1)), line)
    lit = [(101, 51), (120, 50), (130, 50), (131, 50), (140, 50), (141, 50)]
    check(all(at(frame, *p) == r for p in lit), "child canvas origin")
    check(at(frame, 1, 1) == clear and at(frame, 0, 0) == b, "origin ends with SYNC 0")
    frame = run((REGISTER[0], 0xD4, xy(-1, H - 1), SYNC, xy(-1, H - 1), QUAD[0], red,
                 *box(0, 0, 3, 3)))  # fmt: skip
    check(frame.count(r) == 2 and at(frame, 1, H - 1) == r, "child fill clipping")
    frame = run((0x1800000B, 0x88, 96, *under, 0x80002002, red, *box(0, 0, 1, 1)))
    check(at(frame, 0, 0) == mixed, "register write 1800000b")
    raises("synchronisation argument", lambda: run((SYNC, origin)))
    raises("copy in a child canvas", lambda: run((*child, BLIT, 0xCC, data, 0, 0, 0), bytes(2)))
    raises("other padding", lambda: run((PADDING + 1,)))

    fill = (ROP, 0xCC, 0xFFFF, 831, 479, xy(0, 0))
    device = Scanout()
    shown = run((ROP, 0xAA, 0, 831, 479, 0, QUAD[0], red, *box(0, 0, 1, 1)), device=device)
    check(shown.count(r) == 1, "raster operation that keeps the destination")
    check(run(fill, alpha=True, device=device) == shown, "alpha list keeps the colours")
    raises("empty alpha list", lambda: run((), alpha=True))
    raises("colour in an alpha list", lambda: run((*fill, QUAD[0], red, 0, 0, 0, 0), alpha=True))
    raises("alpha fill in a colour list", lambda: run(fill))

    # submit() copies a prefix and grows it until the operand is inside.
    far = base + (3 << 20)
    memory, end = build((BLIT, 0xCC, far, 0, 0, xy(0, 0)))
    memory = memory.ljust(far - base, b"\0") + struct.pack("<H", red)
    reads = []

    def read(address, n):
        reads.append(n)
        return memory[address - base :][:n]

    frame = Scanout().submit(read, base, 32 << 20, base, end)
    check(at(frame, 0, 0) == r and reads == [1 << 20, 2 << 20, 4 << 20], "growing prefix")
    raises("operand past the device", lambda: Scanout().submit(read, base, 2 << 20, base, end))

    raises("return without a call", lambda: run((RETURN,)))
    raises("endless calls", lambda: run((CALL, base)))
    raises("unknown packet", lambda: run((0x12345678,)))
    raises("bad pointer", lambda: run((BLIT, 0xCC, 0x10, 0, 0, 0)))
    raises("short operand", lambda: run((BLIT, 0xCC, data, 1, 1, xy(0, 0)), bytes(2)))
    raises("unterminated list", lambda: Scanout().render(struct.pack("<II", 0x28000000, base),
                                                          base, base, 0))  # fmt: skip


def near_black(pixels):
    """Zero is the transparent key, so the guest writes black and near black as 0x8020."""
    words = memoryview(pixels).cast("H")
    return [0x8020 if word in (0x8000, 0x8001) else word for word in words]


def gif_555(raw):
    """The disc's GIF through ImageIO, as the guest's ARGB1555 words."""
    pointer, size = C.c_void_p, C.c_size_t

    def symbol(framework, name, result, *args):
        lib = C.CDLL(f"/System/Library/Frameworks/{framework}.framework/{framework}")
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
        return fn

    data = symbol("CoreFoundation", "CFDataCreate", pointer, pointer, pointer, size)(
        None, raw, len(raw)
    )
    source = symbol("ImageIO", "CGImageSourceCreateWithData", pointer, pointer, pointer)(data, None)
    image = symbol("ImageIO", "CGImageSourceCreateImageAtIndex", pointer, pointer, size, pointer)(
        source, 0, None
    )
    provider = symbol("CoreGraphics", "CGImageGetDataProvider", pointer, pointer)(image)
    payload = symbol("CoreGraphics", "CGDataProviderCopyData", pointer, pointer)(provider)
    length = symbol("CoreFoundation", "CFDataGetLength", size, pointer)(payload)
    rgba = C.string_at(
        symbol("CoreFoundation", "CFDataGetBytePtr", pointer, pointer)(payload), length
    )
    for obj in (payload, image, source, data):
        symbol("CoreFoundation", "CFRelease", None, pointer)(obj)
    words = [
        0x8000 | (r >> 3) << 10 | (g >> 3) << 5 | b >> 3 if a else 0
        for r, g, b, a in struct.iter_unpack("4B", rgba)
    ]
    return near_black(struct.pack(f"<{len(words)}H", *words))


class Panel(Screen):
    """The display, which keeps the art blocks of its latest frame. Scanning can be paused."""

    def __init__(self):
        super().__init__()
        self.on, self.blocks = True, []
        real = self.scan.lib.scan_copy

        def copy(*args):
            width, height, pixels = args[5], args[6], args[7]
            if pixels:  # a glyph has only coverage
                self.blocks.append((width, C.string_at(pixels, 2 * width * height)))
            real(*args)

        # The walk calls this in place of its own kernel, with the pixels as an address.
        self.scan.copy = C.CFUNCTYPE(None, *real.argtypes)(copy)

    def __call__(self, *args):
        if self.on:
            self.blocks.clear()
            super().__call__(*args)


class Clocks:
    def __init__(self, resources):
        self.panel = Panel()
        self.unit = CarConditioner(
            resources.image, resources, self.panel, now=datetime(2000, 1, 1, 8, 53)
        )
        self.art = {}
        for number in (MAIN_ART, INSET_ART, INSET_ART + 1):
            raw, width, _ = resources.art("ccn", number)
            self.art[number] = width, gif_555(raw)

    def press(self, *names):
        for name in names:
            self.unit.key(KEYS[name])

    def show(self, minute_of_day):
        self.unit.update_time(datetime(2000, 1, 1, *divmod(minute_of_day, 60)))

    def slot(self, number):
        process = self.unit.process
        return process.u32(process.u32(self.unit.painter.arg + 336) + 4 * number)

    def check_slots(self, dial):
        time = self.unit.local_time
        hands = time.minute, time.hour % 12 * 5 + time.minute // 12
        check((self.slot(dial[0]), self.slot(dial[1])) == hands, f"hand variables at {time:%H:%M}")
        return hands

    def check_dial(self, dial, art):
        """The dial is the disc's art, and white hands point where the time says, nowhere else."""
        width, words = self.art[art]
        drawn = b"".join(pixels for w, pixels in self.panel.blocks if w == width)
        time = self.unit.local_time
        check(near_black(drawn) == words, f"art {art} at {time:%H:%M}")
        _, _, x, y, radius = dial
        frame, lit = self.unit.frame, []
        for degree in range(360):
            at = 4 * (
                W * round(y - radius * cos(radians(degree)))
                + round(x + radius * sin(radians(degree)))
            )
            if min(frame[at : at + 3]) > 150:
                lit.append(degree)

        def off(degree, hand):
            return (degree - hand + 180) % 360 - 180

        first, second = hands = [6 * position for position in self.check_slots(dial)]
        what = f"hands drawn at {time:%H:%M}: {hands} degrees, lit {lit}"
        check(all(any(abs(off(d, h)) <= 6 for h in hands) for d in lit), what)
        # Hands this close share one lit run, so only a lone or exactly covered one is centred.
        apart = first == second or abs(off(first, second)) >= 18
        for hand in hands:
            near = [off(d, hand) for d in lit if abs(off(d, hand)) <= 8]
            # One minute or one hour-hand step is 6 degrees.
            check(near and (not apart or abs(sum(near)) < 3.5 * len(near)), what)

    def main(self, minutes):
        check(self.unit.active == SYSTEM, "System is in front")
        for minute in minutes:
            self.panel.on = minute in SAMPLES
            self.show(minute)
            self.check_slots(MAIN)
            if self.panel.on:
                self.check_dial(MAIN, MAIN_ART)
        self.panel.on = True

    def inset(self, minutes, night):
        """Set Time through ordinary keys, then back to System."""
        self.press("right", "enter", "enter")
        check(self.unit.active == SET_TIME, "Set Time")
        for minute in minutes:
            self.show(minute)
            self.check_dial(INSET, INSET_ART + night)
        self.press("back", "back", "left")

    def set_format(self, twelve):
        self.press("right", "enter", "down", "enter")
        check(self.unit.active == FORMAT, "Format")
        # The list stops at the first of three date formats; 24 hours and AM/PM follow them.
        self.press("up", "up", "up", "up", "up", *("down",) * (3 + twelve), "enter")
        command, data = self.unit.sub_cpu_requests.requests[-1]
        check((command, data) == (SUB_CPU_FORMAT, bytes((2 - twelve,))), "clock format")
        while self.unit.active != SYSTEM:
            self.press("back")
        self.press("left")

    def manual(self, night):
        """An offset set by hand moves both clocks."""
        self.show(690)
        self.press("right", "enter", "enter", "up", "enter")
        check(self.unit.local_time == datetime(2000, 1, 1, 12), "half an hour later, by hand")
        self.press("enter")  # Set Time again
        self.check_dial(INSET, INSET_ART + night)
        self.press("back", "back", "left")
        self.check_dial(MAIN, MAIN_ART)

    def night(self):
        self.press("enter", "enter", "down", "down", "enter")
        check(self.unit.state["design"] == NIGHT, "night design")
        self.press("back", "back")
        self.unit.tick(400)


def check_clocks(resources):
    clocks = Clocks(resources)
    try:
        for night in (0, 1):
            if night:
                clocks.night()
            check(clocks.slot(359) == night, "theme")
            clocks.main(range(1440))
            clocks.inset(sorted(SAMPLES), night)
            clocks.set_format(1)
            clocks.main(EDGES)
            clocks.inset(EDGES, night)
            clocks.set_format(0)
            clocks.manual(night)
        check_program(clocks.unit.process)
    finally:
        clocks.unit.close()


def check_aperture():
    """Where a colour list leaves the video aperture uncovered. It never changes the frame."""
    base, red = 0x1000, 0xFC00

    def box(x, y, w, h):
        return tuple(u << 16 | v for u, v in (
            (x, y), (x + w - 1, y), (x + w - 1, y + h - 1), (x, y + h - 1)))  # fmt: skip

    keep = ROP, 0xAA, 0, 0, 0, 0
    panel = QUAD[0], 0x20, *box(0, 0, W, H)
    hole = QUAD[0], 0, *box(100, 0, 200, H)
    ink = QUAD[0], 0, *box(150, 10, 2, 1), QUAD[0], red, *box(290, 0, 20, 1)

    def run(words, tail=(), exposed=True):
        device = Scanout()
        if exposed:
            device.exposed = C.create_string_buffer(W * H)
        memory = struct.pack(f"<{len(words) + len(tail)}I", *words, *tail)
        end = base + 4 * len(words)
        frame = device.render(memory, base, base, end)
        return frame, device.aperture, device.exposed

    words = (*keep, *panel, *hole, *ink)
    frame, aperture, exposed = run(words)
    want = bytearray(b"\xff" * (W * H))
    for y in range(H):
        want[y * W + 100 : y * W + 300] = bytes(200)
    want[10 * W + 150 : 10 * W + 152] = b"\xff\xff"  # black ink covers too
    want[290:300] = b"\xff" * 10
    check(aperture == (100, 300) and exposed.raw == want, "video aperture")
    check(frame == run(words, exposed=False)[0], "the aperture leaves the frame")
    caller = (*keep, *panel, CALL, 0, *ink)
    nested = (*keep, *panel, CALL, base + 4 * len(caller), *ink)
    for what, args in (
        ("late", ((*ink, *words),)),
        ("no kept fill", ((*panel, *hole),)),
        ("narrow base", ((*keep, QUAD[0], 0x20, *box(0, 0, W - 1, H), *hole),)),
        ("nested", (nested, (*hole, RETURN))),
    ):
        got, plain = run(*args), run(*args, exposed=False)
        check(got[1] is None, f"no video aperture: {what}")
        check(got[0] == plain[0], f"same frame: {what}")
    # A refused list still leaves every pixel opaque.
    device = Scanout()
    device.exposed = C.create_string_buffer(W * H)
    bad = struct.pack(f"<{len(words) + 1}I", *words, 0x12345678)
    raises("unknown packet", lambda: device.render(bad, base, base, base + len(bad)))
    check(device.fb.raw == frame and device.aperture is None, "refused list")


def check_painter(resources):
    check_scanout()
    check_aperture()


if __name__ == "__main__":
    from ce import Image, read_iso
    from resources import Resources

    image = Image(read_iso(sys.argv[1]), sys.argv[1])
    loaded = Resources(image)
    start = perf_counter()
    check_painter(loaded)
    print(f"painter smoke passed in {perf_counter() - start:.3f} s")
    start = perf_counter()
    check_clocks(loaded)
    print(f"1440 minutes on both themes passed in {perf_counter() - start:.1f} s")
