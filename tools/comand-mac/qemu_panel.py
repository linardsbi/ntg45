"""Scan out ECE 13/22.00 at the drawing unit and display controller registers."""

import ctypes as c
import zlib

from dtd import BASE, PITCH, PLANE, TARGET, capture
from mac_panel import png
from machine import GuestError
from scanout import H, W, Scanout

# DTD_Init sets the list/asset aperture in INFO and the scanout buffers
# separately in MEMORY. The 2DG lists and operands use 29-bit addresses.
ASSETS, LENGTH = 0x1A000000, 18 << 20
RAM_BASE = 0x08000000
OFFSET = ASSETS - RAM_BASE
END = ASSETS + 0x5FE0
MASK = 0x1AF55800  # the active 832x480 opacity plane read by HMI's capture

ALPHA_TARGET = MASK - PLANE
MAP_TARGET = BASE + 6 * PLANE
MAP_SURFACES = {
    0x1852E000: (1600, 1280),
    0x18916000: (1600, 1280),
    0x18996000: (1600, 1280),  # second map canvas follows the compass textures
    MAP_TARGET: (PITCH, H),
    0x1830C000: (PITCH, H),  # compass background before MBX renders
    0x18401000: (448, H),  # split-screen junction diagram, 400 visible pixels
}


def startup_notice(frame):
    """Recognize the two ECE startup prompts that automated walks can acknowledge."""
    # The same dialog can cover FM, System or a blank screen between applications.
    # Compare its opaque interior, including the text and the selected OK button.
    pixels = memoryview(frame)

    def dialog(top, bottom):
        crc = 0
        for y in range(top, bottom):
            crc = zlib.crc32(pixels[y * 3200 + 74 * 4 : y * 3200 + 726 * 4], crc)
        return crc

    return (dialog(95, 411) == 0x20312EE0 or    # Insert the map data DVD
            dialog(154, 323) == 0xA547077C)     # Drive unavailable


class Panel:
    """Observe the 800x480 display. The driver owns the buffers and IRQs."""

    def __init__(self, folder=None, window=False):
        self.folder = folder
        self.frames = 0
        self.scan = Scanout()
        self.mac = self.scan.lib if window else None
        self.frame = None
        self.alpha = False
        self.pending = None
        self.menu = None
        self.map_dirty = self.map_visible = False

    def __enter__(self):
        if self.folder:
            self.folder.mkdir(parents=True, exist_ok=True)
        if self.mac:
            self.mac.mac_texture.argtypes = [c.c_int, c.c_void_p, c.c_uint, c.c_int, c.c_int]
            self.mac.mac_paint.argtypes = [c.c_char_p]
            self.mac.mac_poll.argtypes = [c.c_int, c.POINTER(c.c_int), c.POINTER(c.c_int)]
            self.mac.mac_status.argtypes = [c.c_char_p]
            self.mac.mac_status.restype = self.mac.mac_close.restype = None
            if not self.mac.mac_start():
                raise GuestError("AppKit could not initialize")
        return self

    def __exit__(self, *exc):
        if self.mac:
            self.mac.mac_close()

    def poll(self):
        """Return 0 while idle, -1 on close, or an AppKit controller action."""
        if not self.mac or not self.frames:
            return 0
        return self.mac.mac_poll(0, c.byref(c.c_int()), c.byref(c.c_int()))

    def io(self, guest, packet):
        """Draw when 2DG starts a DMA list. Present only at a DU flip."""
        start, target, pitch = packet
        if not start:
            return self._flip(guest, target, pitch)
        start &= 0x1FFFFFFF
        target &= 0x1FFFFFFF
        if target not in (ALPHA_TARGET, TARGET) and target not in MAP_SURFACES:
            return False  # offscreen canvas
        width, height = MAP_SURFACES.get(target, (PITCH, H))
        if pitch != width or not ASSETS <= start < END or len(guest.mem) < OFFSET + LENGTH:
            raise GuestError(f"Unexpected 2DG list {start:#x}, target {target:#x}, pitch {pitch}")
        if target in MAP_SURFACES:
            with memoryview(guest.mem)[BASE - RAM_BASE : OFFSET + LENGTH] as graphics:
                self.scan.draw_map(graphics, BASE, start, END, target, width, height)
            if target == MAP_TARGET:
                self.map_dirty = True
            return False

        def read(addr, size):
            pos = addr - RAM_BASE
            return guest.mem[pos : pos + size]

        if target == ALPHA_TARGET or self.alpha:
            # HMI can read offscreen targets below the asset bank (the MBX compass).
            with memoryview(guest.mem)[BASE - RAM_BASE : OFFSET + LENGTH] as graphics:
                alpha = target == ALPHA_TARGET
                frame = self.scan.render(
                    (c.c_ubyte * len(graphics)).from_buffer(graphics), BASE, start, END, alpha=alpha
                )
                if not alpha:
                    self.pending = frame
                self.alpha = alpha
        else:
            # HMI's front-to-back capture uses a standalone colour list.
            with memoryview(guest.mem)[OFFSET : OFFSET + LENGTH] as commands:
                self.pending = capture(
                    self.scan,
                    read(BASE, 2 * PLANE),
                    read(MASK, PLANE),
                    start,
                    commands=commands,
                    base=ASSETS,
                    mask=MASK,
                )
        return False

    def _flip(self, guest, priority, target):
        # Menu on layer 1 (DU +0x200), scrolling map on layer 4 (+0x500).
        if priority & 0xF0 != 0x90 or target & 0x1FFFFFFF != TARGET:
            return False
        frame, self.pending = self.pending, None
        show_map = priority & 0xF0000 == 0xC0000
        if frame is not None and 255 in frame[3::4]:
            self.menu = frame
        elif self.menu is None or (self.map_visible == show_map and not (show_map and self.map_dirty)):
            return False
        frame = self.menu
        if show_map:
            layer = c.byref(c.c_ubyte.from_buffer(guest.mem, MAP_TARGET - RAM_BASE))
            self.scan.lib.scan_compose(self.scan.fb, frame, layer, PITCH, self.scan.opacity)
            frame = self.scan.fb.raw
            self.map_dirty = False
        self.map_visible = show_map
        if frame == self.frame:
            return False
        return self.present(frame, target)

    def present(self, frame, target):
        """Publish a complete 800 × 480 RGBA frame."""
        visible = self.frame is not None
        self.frame = frame
        if self.folder:
            png(frame, self.folder / f"{self.frames:04d}-{target:08x}.png")
        if self.mac:
            if not self.mac.mac_texture(1, frame, len(frame), W, H) or not self.mac.mac_paint(
                b'[["texture",0,0,800,480,1,1]]'
            ):
                raise GuestError("Failed to draw QEMU panel")
            if visible:
                self.mac.mac_present()
            elif not self.mac.mac_open():
                raise GuestError("Failed to open QEMU panel")
        self.frames += 1
        return True


def render_scene(mem, payload, words):
    """Render into the second RAM bank, behind the guest's physical 0x58000000."""
    import mbx_scene
    from dtd import SIZE
    from scanout import kernels

    def offset(address, size):
        if not BASE <= address <= BASE + SIZE - size or address + size - RAM_BASE > len(mem):
            raise GuestError("MBX access outside graphics RAM")
        return address - RAM_BASE

    def read(address, size):
        if address == mbx_scene.REGISTERS and size == mbx_scene.READY + 4:
            return payload[:size]
        start = offset(address, size)
        return mem[start : start + size]

    def put(address, data):
        start = offset(address, len(data))
        mem[start : start + len(data)] = data

    scene = mbx_scene.Scene(read, payload[mbx_scene.READY + 4 :], words)
    scene.store(put, scene.render(kernels()))
