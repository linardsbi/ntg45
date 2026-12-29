"""The 2DG display list subset, rasterised from graphics memory. Bytes in, pixels out.

scanout.cpp walks the list. The packet words here are the ones Python also reads or writes."""

import ctypes as C

import machine

W, H = 800, 480
JUMP, CALL, RETURN = 0x28000000, 0x30000000, 0x38000000
SYNC = 0x40000000
REGISTER = (0x18000000, 0x1800000A, 0x1800000B, 0x1800000E)
PADDING = 0x08000000  # one word
BLIT = 0xA2002800  # 16-bit source
BITS = 0xA1002800  # one-bit source
PATTERN = 0x81002840  # two colours from a repeating one-bit tile
TILE = 0x82002840  # a repeating 16-bit tile
SURFACE_COPY = 0x82002100  # an unscaled part of a 16-bit surface
ROP = 0xA0002000  # a fill with a raster operation
GLYPH = 0xA8002000  # one 16-bit ink through an 8-bit coverage plane
QUAD = (0x80002000, 0x80002002, 0x80002220, 0x80002222)
CLEAR_STENCIL = 0xE0002020
POLYGON = 0xD0002038
POLYLINE = (0xB0002000, 0xB0002400)  # points inline or by address
WEIGHT = 0x88  # the blend weight register
DEPTH, SIDE, PREFIX = 16, 1024, 1 << 20
SHORT = 1  # scan_list's code for an operand past the memory it was given
# What scan_list's codes mean, in the order of its Reason enum from 1.
REASONS = (
    None,
    "2DG operand {0:08x}+{1:x} is outside graphics memory",
    "2DG operand {0:08x}+{1:x} is outside graphics memory",
    "2DG quad is not axis-aligned",
    "2DG rectangle {0},{1} {2}x{3} is off screen",
    "2DG alpha list without its fill",
    "2DG surface list without its fill",
    "2DG packet at {0:08x} is not aligned",
    "2DG calls nest too deeply",
    "2DG return without a call",
    "2DG synchronisation argument",
    "2DG register count",
    "2DG packet {0:08x} in a child canvas",
    "2DG alpha fill is not uniform",
    "2DG raster operation {0:x}",
    "2DG packet {0:08x} in an alpha list",
    "2DG packet {0:08x} in a surface list",
    "2DG surface fill {0}x{1} at ({2}, {3}), pitch {4}",
    "2DG register {0:x} is not set",
    "2DG surface copy layout",
    "2DG source {0}x{1}",
    "2DG surface copy past its pitch",
    "2DG glyph ink {0:x}",
    "2DG alpha copy layout",
    "2DG tile phase",
    "2DG rectangle {0}x{1}",
    "2DG bit plane {0}x{1}",
    "2DG polygon of {0}",
    "2DG polyline",
    "unknown 2DG packet {0:08x} at {1:08x}",
    "unterminated 2DG list",
)


class _Short(ValueError):
    """An address past the end of the memory given to the device."""


def kernels():
    lib = C.CDLL(str(machine.NATIVE))
    P, I, U, L = C.c_void_p, C.c_int, C.c_uint, C.c_int64
    lib.scan_indexed.restype = None
    lib.scan_indexed.argtypes = (P, P, P)
    lib.scan_copy.restype = None
    lib.scan_copy.argtypes = (P, I, I, I, I, I, I, P, U, P, I)
    lib.scan_list.restype = I
    lib.scan_list.argtypes = (P, L, U, U, U, I, L, P, P, P, P, P)
    lib.scan_map.restype = I
    lib.scan_map.argtypes = (P, L, U, U, U, U, I, I, P, P, P)
    lib.scan_compose.restype = None
    lib.scan_compose.argtypes = (P, P, P, I, P)
    lib.scan_triangles.restype = I
    lib.scan_triangles.argtypes = (P, U, P, P, P, U, I, I, I, I, I, P, P)
    return lib


def _xy(word):
    return C.c_int16(word >> 16).value, C.c_int16(word).value


def _extents(xextent, yextent, xy):
    x, y = _xy(xy)
    left, top = xextent >> 16, yextent >> 16
    return x - left, y - top, left + (xextent & 65535) + 1, top + (yextent & 65535) + 1


class Scanout:
    def __init__(self):
        self.lib = kernels()
        self.fb = C.create_string_buffer(W * H * 4)
        self.mask = C.create_string_buffer(W * H)
        self.span = PREFIX
        self.copy = None  # a check's stand-in for scan_copy during walks
        # With W*H bytes here, a colour list also looks for the video aperture. They get 0 where
        # it stays uncovered, and `aperture` its (left, right); None without it.
        self.exposed = self.aperture = None
        self.canvas = self.stencil = None
        self.opacity = C.create_string_buffer(W * H)
        C.memset(self.opacity, 255, W * H)

    def draw_map(self, memory, base, start, end, target, width, height):
        """Run one 2DG list into a persistent RGB555 surface in graphics RAM."""
        if self.canvas is None:
            self.canvas = C.create_string_buffer(1600 * 1280 * 4)
            self.stencil = C.create_string_buffer(1600 * 1280)
        out = (C.c_int64 * 5)()
        why = self.lib.scan_map(
            C.byref(C.c_ubyte.from_buffer(memory)), len(memory), base, start, end,
            target, width, height, self.canvas, self.stencil, out,
        )
        if why:
            raise ValueError(REASONS[why].format(*out))

    def submit(self, read, base, size, start, end, **mode):
        """render() from a device of size bytes at base, copied by read(address, n).

        Only a prefix is copied. It grows when a list reaches past it, and stays grown.
        """
        while True:
            span = min(self.span, size)
            try:
                return self.render(read(base, span), base, start, end, **mode)
            except _Short:
                if span == size:
                    raise
                self.span = 2 * span

    def render(self, memory, base, start, end, *, alpha=False, surface=None):
        """Run the list from start to end. memory holds the addresses from base.

        Returns the panel as RGBA. An alpha list writes the opacity plane
        into self.opacity and returns the last colour result.

        `surface` is the pitch of an offscreen surface the list fills instead. The panel stays,
        nothing is written here and the fill's (height, colour) is returned.
        """
        out = (C.c_int64 * 5)()
        colour = not (alpha or surface)
        if colour:
            self.aperture = None
        why = self.lib.scan_list(
            memory, len(memory), base, start, end, alpha, surface or 0,
            self.fb, self.opacity if alpha else self.mask, out, self.copy, self.exposed,
        )  # fmt: skip
        if why:
            raise (_Short if why == SHORT else ValueError)(REASONS[why].format(*out))
        if colour and self.exposed is not None and out[0] >= 0:
            self.aperture = out[0], out[1]
        return (out[0], out[1]) if surface else self.fb.raw
