"""The graphical COMPASS.EXE: our own instrument, drawn by the guest through GraphicsLib.

It keeps the headless program's mapping, event, keys and course message. WM_APP+1 opens
a window on the first request and draws it; later turns and courses redraw it. All shapes
below are our own and are stored in the program. The host draws nothing. The current
program's loop is in `lifecycle.py`; `exe` here is the earlier one.
"""

from functools import cache
from math import cos, radians, sin
from struct import pack

import dial_sample as d
import pe
from graphics_owner import start_graphics
from unit import Program, Screen

GFX = "graphicslib.dll"
SHOW = d.WM_APP + 1
# Exact public methods, imported by full name: ordinals move between releases. The keys are the ECE
# 13/22.00 ordinals that earlier builds linked to, still needed to recognize their discs.
SYMBOLS = {
    41: "??0NBrush@@QAA@ABVNColor@@@Z",
    64: "??0NColor@@QAA@HHH@Z",
    145: "??0NNaviWindow@@QAA@W4NGL_WINDOW_TYPE@@@Z",
    266: "??1NBrush@@UAA@XZ",
    275: "??1NColor@@UAA@XZ",
    310: "??1NNaviWindow@@UAA@XZ",
    654: "?Clear@NWindowCanvas@@UAAXXZ",
    689: "?Create@NNaviWindow@@QAAHH@Z",
    742: "?Destroy@NNaviWindow@@QAAHXZ",
    813: "?Ellipse@NCanvas@@QAAXHHHH@Z",
    848: "?Flush@NWindowCanvas@@QAAXHH@Z",
    879: "?GetCanvas@NNaviWindow@@QAAPAVNWindowCanvas@@XZ",
    1129: "?Hide@NNaviWindow@@QAAHXZ",
    1228: "?Lock@NWindowCanvas@@QAAXXZ",
    1318: "?Polygon@NCanvas@@QAAXPAUtagNPOINT@@H@Z",
    1355: "?Rectangle@NCanvas@@QAAXHHHH@Z",
    1401: "?SelectObject@NCanvas@@QAAXPAVNBrush@@@Z",
    1542: "?Show@NNaviWindow@@QAAHXZ",
    1566: "?Unlock@NWindowCanvas@@QAAXXZ",
}
# Our .data: the window object, six needle points, then a colour and a brush per ink.
WINDOW = d.EXE_BASE + 0x3000
POINTS = WINDOW + 128
INKS = WINDOW + 256
CONSTANTS = d.EXE_BASE + 0x4000

CENTRE = (236, 240)
INK, RIM, RING, FACE, CLEAR, RED, BLUE = range(7)
RGB = (
    (8, 16, 24),
    (64, 88, 104),
    (24, 40, 56),
    (16, 24, 32),
    (232, 240, 240),
    (248, 96, 64),
    (104, 208, 208),
)
DATA_SIZE = 256 + 128 * len(RGB)  # .data: up to the last ink's brush
# Seven segments per digit, and a top bit that enables every fixed shape.
SEGMENTS = (0x3F, 0x06, 0x5B, 0x4F, 0x66, 0x6D, 0x7D, 0x07, 0x7F, 0x6F)
FIXED = 1 << 31
# Letter outlines, one contour each, in a 10 by 14 grid.
GLYPHS = {
    "N": "0,14 0,0 2,0 8,10 8,0 10,0 10,14 8,14 2,4 2,14",
    "E": "0,0 10,0 10,2 2,2 2,6 8,6 8,8 2,8 2,12 10,12 10,14 0,14",
    "S": "0,0 10,0 10,2 2,2 2,6 10,6 10,14 0,14 0,12 8,12 8,8 0,8",
    "W": "0,0 2,0 3,10 5,5 7,10 8,0 10,0 9,14 7,14 5,10 3,14 1,14",
    "H": "0,0 2,0 2,6 8,6 8,0 10,0 10,14 8,14 8,8 2,8 2,14 0,14",
    "D": "0,0 7,0 10,3 10,11 7,14 0,14 0,0 2,2 2,12 6,12 8,10 8,4 6,2 2,2",
    "G": "0,0 10,0 10,2 2,2 2,12 8,12 8,8 5,8 5,6 10,6 10,14 0,14",
}


def _brush(ink):
    return INKS + 128 * ink + 32


def _direction(angle, distance, offset=0):
    a = radians(angle)
    return (
        round(distance * sin(a) + offset * cos(a)),
        round(-distance * cos(a) + offset * sin(a)),
    )


def _digits():
    """The segments to light for each whole degree."""
    for value in range(360):
        yield FIXED | sum(SEGMENTS[int(n)] << 7 * i for i, n in enumerate(f"{value:03d}"))


def _shapes():
    """(mask, brush, count, points) polygons in drawing order, ended by a zero mask."""
    out = bytearray()
    x, y = CENTRE

    def poly(ink, points, mask=FIXED):
        out.extend(pack("<III", mask, _brush(ink), len(points)))
        for px, py in points:
            out.extend(pack("<hh", round(px), round(py)))

    def disc(ink, r, cx=x, cy=y, n=96):
        rim = (_direction(i * 360 / n, r) for i in range(n))
        poly(ink, [(cx + dx, cy + dy) for dx, dy in rim])

    def mark(ink, angle, points):
        turned = (_direction(angle, r, w) for r, w in points)
        poly(ink, [(x + dx, y + dy) for dx, dy in turned])

    def letter(ink, name, left, top, k):
        points = (map(int, p.split(",")) for p in GLYPHS[name].split())
        poly(ink, [(left + (i - 5) * k, top + (j - 7) * k) for i, j in points])

    disc(RIM, 217)
    disc(RING, 215)
    disc(FACE, 176)
    # Five-degree ticks and the index over north.
    for a in range(0, 360, 5):
        h, w = (20, 2) if a % 30 == 0 else (12, 1) if a % 10 == 0 else (6, 1)
        ink = RED if a == 0 else CLEAR if a % 30 == 0 else BLUE if a % 10 == 0 else RIM
        mark(ink, a, [(204, -w), (204, w), (204 - h, w), (204 - h, -w)])
    mark(RED, 0, [(184, -7), (184, 7), (176, 0)])
    for a in (45, 135, 225, 315):
        mark(RIM, a, [(160, 0), (142, 3), (125, 0), (142, -3)])
    for i, name in enumerate("NESW"):
        dx, dy = _direction(90 * i, 152)
        letter(RED if i == 0 else CLEAR, name, x + dx, y + dy, 2)

    # The heading readout. The program chooses the lit segments on each draw.
    for i, name in enumerate("HDG"):
        letter(BLUE, name, 518 + 26 * i, 152, 1.5)
    for left, top, width in ((592, 151, 154), (510, 344, 236)):
        poly(RIM, [(left, top), (left + width, top), (left + width, top + 2), (left, top + 2)])
    disc(BLUE, 10, 736, 200, 24)
    disc(INK, 6, 736, 200, 24)
    across = [(0, 0), (5, -5), (43, -5), (48, 0), (43, 5), (5, 5)]
    down = [(0, 0), (5, 5), (5, 43), (0, 48), (-5, 43), (-5, 5)]
    # Top, upper and lower right, bottom, lower and upper left, middle.
    segments = (
        (-24, 0, across),
        (26, 2, down),
        (26, 54, down),
        (-24, 104, across),
        (-26, 54, down),
        (-26, 2, down),
        (-24, 52, across),
    )
    for i in range(3):
        for j, (sx, sy, points) in enumerate(segments):
            left, top = 542 + 74 * i + sx, 196 + sy
            poly(CLEAR, [(left + dx, top + dy) for dx, dy in points], 1 << 7 * i + j)
    out.extend(bytes(12))
    return bytes(out)


def art(add):
    """Our drawing data, in the order every build lays it out: (palette, shapes, vectors,
    digits), where `add` places bytes and returns their address."""
    palette = add(b"".join(pack("<3I", *rgb) for rgb in RGB))
    shapes = add(_shapes())
    # One signed unit vector per tenth of a degree, for the two needle triangles.
    vectors = add(b"".join(pack("<bb", *_direction(i / 10, 127)) for i in range(3600)))
    digits = add(pack("<360I", *_digits()))
    return palette, shapes, vectors, digits


def slot_table(slots, core, ordinal=False):
    """The address of an import slot, by the symbol a call names."""

    def slot(name):
        if isinstance(name, int):
            return d.EXE_BASE + slots[GFX, name if ordinal else SYMBOLS[name]]
        return d.EXE_BASE + slots[(d.CORE, core[name]) if name in core else (d.DLL, name)]

    return slot


# The screen's three parts, as items for `assemble`. They share r8 = view and r10 = canvas, or
# zero until the window is open, and use r11 to r14.
BT, BF, BRA, NOP = 0x8900, 0x8B00, 0xA000, 0x0009


def open_window(call, palette, failed, no_show=None, no_canvas=None):
    """Create the window and its brushes. Branches to `failed` if the window does not open,
    or to `no_show` or `no_canvas`, if given, when that later step is the one that fails."""
    return [
        *call(145, WINDOW, 2),
        *call(689, WINDOW, 0),
        0x2008,
        (BT, failed),
        *call(1542, WINDOW),
        0x2008,
        (BT, no_show or failed),
        *call(879, WINDOW),
        0x2008,
        (BT, no_canvas or failed),
        0x6A03,  # mov r0,r10
        (11, palette),
        (12, INKS),
        d.load(13, len(RGB)),
        "palette",
        0x65B6,  # mov.l @r11+,r5
        0x66B6,
        0x67B6,
        *call(64, "r12"),
        0x64C3,  # mov r12,r4
        0x7420,  # add #32,r4
        *call(41, None, "r12"),
        0x7C40,  # add #64,r12
        0x7C40,
        0x4D10,  # dt r13
        (BF, "palette"),
    ]


def draw_frame(call, slot, shapes, vectors, digits):
    """Draw and submit one frame of the current heading."""
    x, y = CENTRE

    def point(axis, value, sign, at):
        """mov axis,r0; add or sub value,r0; mov.w r0,@(2*at,r4)"""
        return [d.load(0, axis), (0x300C if sign > 0 else 0x3008) | value << 4, 0x8140 | at]

    return [
        *call(1228, "r10"),
        *call(654, "r10"),
        *call(1401, "r10", _brush(INK)),
        *call(1355, "r10", 0, 0, 800, 480),
        (0, slot("DialHeading")),
        0x6002,  # mov.l @r0,r0
        0x6002,  # r0 = heading
        0x6103,  # mov r0,r1
        0x4100,  # shll r1
        (2, vectors),
        0x312C,  # add r2,r1
        0x6214,  # mov.b @r1+,r2
        0x6310,  # mov.b @r1,r3
        (1, 6554),  # whole degrees = tenths * 6554 >> 16
        0x201E,  # mulu.w r1,r0
        0x001A,  # sts macl,r0
        0x4029,  # shlr16 r0
        0x4008,  # shll2 r0
        (1, digits),
        0x0E1E,  # mov.l @(r0,r1),r14: the lit segments
        (4, POINTS),
        (5, x),
        (6, y),
        *point("r5", 2, 1, 0),  # tip
        *point("r6", 3, 1, 1),
        *point("r5", 2, -1, 6),  # tail
        *point("r6", 3, -1, 7),
        d.load(1, -3),
        0x421C,  # shad r1,r2
        0x431C,  # shad r1,r3
        *point("r5", 3, 1, 2),  # both ends of the shared waist
        *point("r6", 2, -1, 3),
        *point("r5", 3, -1, 4),
        *point("r6", 2, 1, 5),
        (11, shapes),
        "shapes",
        0x60B6,  # mov.l @r11+,r0: mask
        0x65B6,  # brush
        0x6CB6,  # count
        0x2CC8,  # tst r12,r12
        (BT, "needle"),
        0x2E08,  # tst r0,r14
        (BT, "skip"),
        *call(1401, "r10"),
        *call(1318, "r10", "r11", "r12"),
        "skip",
        0x4C08,  # shll2 r12
        (BRA, "shapes"),
        0x3BCC,  # add r12,r11
        "needle",
        *call(1401, "r10", _brush(RED)),
        *call(1318, "r10", POINTS, 3),
        *call(1401, "r10", _brush(BLUE)),
        *call(1318, "r10", POINTS + 4, 3),
        *call(1401, "r10", _brush(CLEAR)),
        *call(813, "r10", x - 12, y - 12, x + 13, y + 13),
        *call(1401, "r10", _brush(INK)),
        *call(813, "r10", x - 6, y - 6, x + 7, y + 7),
        *call(848, "r10", 0, 0),
        *call(1566, "r10"),
    ]


def close_window(call):
    """Hide, which submits an empty frame, destroy and destruct the window. An opening that
    failed part way enters at the label of its failed step, to undo only the earlier ones."""
    return [
        "no canvas",
        *call(1129, WINDOW),
        "no show",
        *call(742, WINDOW),
        "no window",
        *call(310, WINDOW),
    ]


def release_window(call):
    """Close the window and release its brushes. The display driver stays with the system."""
    return [
        *close_window(call),
        (12, INKS),
        d.load(13, len(RGB)),
        "release",
        0x64C3,
        0x7420,
        *call(266),
        *call(275, "r12"),
        0x7C40,
        0x7C40,
        0x4D10,
        (BF, "release"),
    ]


@cache
def exe(ordinal=False):
    """The earlier COMPASS.EXE, which the host can only post to. The only addresses in it are
    those of its own sections and import slots. `ordinal` linked GraphicsLib by number."""
    data = bytearray()

    def add(blob):
        at = CONSTANTS + len(data)
        data.extend(blob + bytes(-len(blob) % 4))
        return at

    mapping = add("DialHeading\0".encode("utf-16le"))
    event = add("DialChanged\0".encode("utf-16le"))
    palette, shapes, vectors, digits = art(add)

    names = ("ExitThread", "EventModify", "CreateEventW", "CreateFileMappingW", "MapViewOfFile")
    core = {name: d.ORDINALS[name] for name in (*names, "GetMessageW")}
    core.update({name: name for name in ("CloseHandle", "UnmapViewOfFile")})
    libraries = [
        (d.CORE, list(core.values())),
        (d.DLL, ["DialStep", "DialHeading"]),
        (GFX, list(SYMBOLS if ordinal else SYMBOLS.values())),
    ]
    imports, slots = pe.import_table(0x2000, libraries)
    slot = slot_table(slots, core, ordinal)
    call, load = d.caller(slot), d.load

    # r8 = view, r9 = event, r10 = canvas, or zero until the window is opened.
    source = [
        0x4F22,  # sts.l pr,@-r15
        0x7FC4,  # add #-60,r15: the MSG is at 24, the mapping handle at 56
        *call("CreateFileMappingW", -1, 0, 4, 0, 8, mapping),
        0x2008,  # tst r0,r0
        (BT, "fail"),
        0x1F0E,  # mov.l r0,@(56,r15)
        *call("MapViewOfFile", "r0", 2, 0, 0, 0),
        0x2008,
        (BT, "fail"),
        0x6803,  # mov r0,r8
        *call("CreateEventW", 0, 0, 0, event),
        0x2008,
        (BT, "fail"),
        0x6903,  # mov r0,r9
        (BRA, "loop"),
        load(10, 0),
        "fail",
        *call("ExitThread", 1),
        "loop",
        0x64F3,  # mov r15,r4
        0x7418,  # add #24,r4
        *call("GetMessageW", None, 0, 0, 0),
        0x4015,  # cmp/pl r0
        (BT, "message"),
        (BRA, "quit"),
        NOP,
        "message",
        0x51F7,  # mov.l @(28,r15),r1: message
        0x50F8,  # mov.l @(32,r15),r0: wParam
        (2, SHOW),
        0x3120,  # cmp/eq r2,r1
        (BT, "open"),
        (2, d.WM_APP),
        0x3120,
        (BT, "course"),
        (2, d.WM_KEYDOWN),
        0x3120,
        (BF, "loop"),
        load(4, -1),
        0x8800 | d.VK_LEFT,  # cmp/eq #imm,r0
        (BT, "turn"),
        load(4, 1),
        0x8800 | d.VK_RIGHT,
        (BF, "loop"),
        "turn",
        *call("DialStep", None, "r8"),
        *call("EventModify", "r9", 3),
        (BRA, "changed"),
        NOP,
        "course",
        (2, 3600),
        0x3022,  # cmp/hs r2,r0: refuse a bearing outside 0..3599
        (BT, "loop"),
        (1, slot("DialHeading")),
        0x6112,  # mov.l @r1,r1
        0x2102,  # mov.l r0,@r1
        "changed",
        0x2AA8,  # tst r10,r10: nothing to draw before the window is open
        (BT, "loop"),
        (BRA, "draw"),
        NOP,
        "open",
        0x2AA8,
        (BF, "loop"),
        *open_window(call, palette, "fail"),
        "draw",
        *draw_frame(call, slot, shapes, vectors, digits),
        (BRA, "loop"),
        NOP,
        "quit",
        0x2AA8,
        (BT, "close"),
        *release_window(call),
        "close",
        *call("CloseHandle", "r9"),
        *call("UnmapViewOfFile", "r8"),
        0x54FE,  # mov.l @(56,r15),r4
        *call("CloseHandle"),
        *call("ExitThread", 0),
    ]
    code, _ = d.assemble(source)
    return pe.write(
        d.EXE_BASE,
        0x1000,
        [
            (b".text", 0x1000, code, pe.CODE),
            (b".idata", 0x2000, imports, pe.DATA),
            (b".data", 0x3000, bytes(DATA_SIZE), pe.DATA),
            (b".rdata", 0x4000, bytes(data), pe.RDATA),
        ],
        {pe.IMPORTS: (0x2000, 20 * (len(libraries) + 1))},
        dll=False,
    )


class Display(Program):
    """What the unit's system does for a drawing program, on an already running process.

    The program is GraphicsLib's client, never its owner, and opens no fonts. The owner has
    ended before the program can be asked to draw: while GraphicsLib waits for one, the
    program cannot act on a quit."""

    def __init__(self, process):
        self.shared = start_graphics(process.image)
        self.process = process
        self.display, self.submissions = Screen(), 0
        self._hardware()
        del process.devices["FNT0:"]
        self.shared.join(process)

    def _map_graphics(self, *request):
        address = super()._map_graphics(*request)
        for at, page in self.shared.pages.items():
            self.process.put(at, page)
        return address
