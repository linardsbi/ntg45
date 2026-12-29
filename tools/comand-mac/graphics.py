"""Execute the screen and bitmap decompressors from HMBLib and GraphicsLib."""

import struct
from functools import lru_cache

from ce import check, u32
from machine import VM
from menu import GFX, HMB, STD
from resources import words

LIMIT = 256 * 1024


class Graphics(VM):
    def __init__(self, image, resources, modules=(HMB, GFX, STD)):
        super().__init__(image, modules)
        self.resources = resources
        self.screen = lru_cache(maxsize=24)(self._screen)
        self.bitmap = lru_cache(maxsize=64)(self._bitmap)
        self.palette = resources.palette()
        self.night_palette = self.palette[128:] * 2
        self.decoder = self.alloc(128)
        self.symbol = self.alloc(128)
        self.src, self.dst = self.alloc(LIMIT), self.alloc(LIMIT)
        self.invoke(self.modules[HMB].address(40), self.decoder)
        self.put32(self.symbol + 4, self.src)
        self.av = resources.entries["AV.scrn"]
        self.index = {}
        for group, filename in [
            ("av", "AV_BMP"),
            ("ccn", "CCN_BMP"),
            ("online", "BRO_Symb"),
            ("tel", "TEL_Symb"),
            ("address", "ADD_Symb"),
            ("hmi", "HMI_BMP"),
        ]:
            self.index[group] = self.icon_directory(resources.entries[filename + ".symb"])

    def load_navigation(self):
        if "navi" not in self.index:
            self.resources.load_navigation()
            self.index["navi"] = self.icon_directory(self.resources.entries["NAV_Symb.symb"])
            self.compass_backdrop = next(placements(self.screen(0, "NAVI"), 0x15, 0))

    @staticmethod
    def icon_directory(icons):
        header, packed, table, length, base, size = words(icons, 0, 6)
        check(header == table == 32 and length == (packed >> 16) * 4, "bitmap directory")
        check(base + size <= len(icons), "bitmap archive")
        offsets = words(icons, table, packed >> 16)
        starts = sorted({p for p in offsets if p < size})
        ends = dict(zip(starts, starts[1:] + [size]))
        return {
            i: icons[base + start : base + ends[start]]
            for i, start in enumerate(offsets)
            if start in ends
        }

    def _input(self, buf):
        n = u32(buf, 0)
        check(0 < n <= LIMIT - 64 and 4 < len(buf) <= LIMIT - 64, "compressed resource bounds")
        self.put(self.src, bytes(buf) + bytes(64))
        self.fill(self.dst + n, 0xA5, 64)
        return n

    def _result(self, n):
        check(self.read(self.dst + n, 64) == b"\xa5" * 64, "output length")
        return self.read(self.dst, n)

    def _screen(self, index, group="AV"):
        screen = self.resources.entries[group + ".scrn"]
        records = screen[72 : 72 + u32(screen, 12)]
        h = words(records, 0, 32)
        check(0 <= index < h[2] >> 16, "screen index")
        info = words(records, h[9] + index * 56, 14)
        offset, size = info[10:12]
        encoding = info[0] & 255
        check(encoding in (0, 2) and offset + size <= h[14], "screen compression type")
        payload = records[h[13] + offset : h[13] + offset + size]
        if not encoding:
            return bytes(payload)
        n = self._input(payload)
        table = self.u32(self.decoder)
        length = self.invoke(self.u32(table + 4), self.decoder, self.src)
        check(length == n, "screen byte count")
        self.invoke(self.u32(table + 8), self.decoder, self.dst)
        return self._result(n)

    def _bitmap(self, index, tint=0, group="av", night=False):
        record = self.index[group][index]
        width, height, flags = struct.unpack_from("<HHI", record)
        encoding, kind, layers = (flags >> 12) & 15, (flags >> 8) & 15, flags & 255
        check(0 < width <= 800 and 0 < height <= 480, "bitmap size")
        check(encoding in (0, 2, 3) and kind in (0, 2, 3, 4, 5), "bitmap mode")
        header = {0: 2, 2: 0, 3: 4, 4: 4, 5: 2}[kind]
        direct = kind in (2, 5)
        stride = width * 2 if direct else (width + 7) // 8
        length = stride * height
        size = (header + length) * layers
        if encoding:
            n = self._input(record[8:])
            check(n == size, "decoded plane size")
            decoder = self.modules[GFX].address(731 if encoding == 3 else 733)
            self.invoke(decoder, self.symbol, self.dst)
            data = self._result(n)
        else:
            data = bytes(record[8 : 8 + size])
        check(len(data) == size, "plane data")
        rgba = bytearray(width * height * 4)
        palette = self.night_palette if night else self.palette
        for i in range(layers):
            at = i * (header + length)
            alpha = data[at + header - 2] if kind in (3, 4, 5) else 255
            pixels = data[at + header : at + header + length]
            if direct:
                for pos, (p,) in enumerate(struct.iter_unpack("<H", pixels)):
                    if p:
                        rgba[4 * pos : 4 * pos + 4] = bytes(
                            ((p >> 7) & 248, (p >> 2) & 248, (p << 3) & 248, alpha)
                        )
            else:
                index = data[at]
                color = tint if not index and tint else palette[index]
                ink = bytes(((color >> 16) & 255, (color >> 8) & 255, color & 255, alpha))
                for pos, byte in enumerate(pixels):
                    if not byte:
                        continue
                    y, block = divmod(pos, stride)
                    for bit in range(min(8, width - block * 8)):
                        if byte & (1 << bit):
                            px = 4 * (y * width + block * 8 + bit)
                            rgba[px : px + 4] = ink
        return bytes(rgba), width, height


# The index above is little-endian. Individual graphics commands use big-endian
# signed edge coordinates. Only consume validated commands needed by the adapter.
def rectangles(buf):
    for pos in range(len(buf) - 13):
        if buf[pos] == 0x12 and buf[pos + 1] in (0, 3):
            x, y, right, bottom, ink, stop = struct.unpack_from(">6h", buf, pos + 2)
            if stop == -1 and 0 <= ink < 256 and -8 <= x < right <= 808 and 0 <= y < bottom <= 480:
                yield x, y, right - x, bottom - y, ink


def placements(buf, tag, slot):
    for pos in range(len(buf) - 7):
        if buf[pos] == tag and buf[pos + 1] <= 6:
            item, x, y = struct.unpack_from(">Hhh", buf, pos + 2)
            if item == slot and 0 <= x < 800 and 0 <= y < 480:
                yield x, y


class Layout:
    """Read the fixed part of the ECE day layout. Variable text is composed by AppKit."""

    def __init__(self, gfx):
        head = gfx.screen(23)
        tuning = gfx.screen(2)
        self.levels = tuple(placements(head, 0x16, 118))
        self.tuner = tuple(rectangles(tuning))
        self.needle_y = next(placements(tuning, 0x16, 178))[1]
        self.points = tuple(placements(tuning, 0x16, 227))[:5]
        self.bands = tuple(
            y
            for x, y, w, h, ink in rectangles(gfx.screen(43))
            if x == 178 and w == 44 and ink == 40
        )[:8]
        self.bar_y = next(y for x, y, w, h, ink in rectangles(head) if x == -8 and h == 60)
        self.dividers = tuple(
            rect for rect in rectangles(gfx.screen(7, "TEL")) if rect[2] == 800 and rect[3] <= 3
        )
        check(len(self.dividers) == 4, "content dividers")
        check(len(self.points) == 5 and len(self.levels) == 5 and len(self.bands) == 8, "layout")
        offset, n = words(gfx.av, 56, 2)
        styles = gfx.av[offset : offset + n]
        start, length = words(styles, 16, 2)
        check(length % 120 == 0 and start + length <= n, "text styles")
        self.styles = []
        for at in range(start, start + length, 120):
            name = bytes(styles[at + 56 : at + 120]).decode("utf-16le").rstrip("\0")
            check(name in gfx.image.fonts, "font family")
            self.styles.append((u32(styles, at + 4), name, u32(styles, at + 24)))
        surround = gfx.screen(9, "CCN")
        self.arrows = [
            (slot, x, y) for slot in (231, 232) for x, y in placements(surround, 0x16, slot)
        ]
        check(len(self.arrows) == 4, "System arrows")
