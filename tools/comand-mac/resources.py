"""Read the resource manifest, language tables and screen art from the in-memory image."""

import re
import struct
from functools import lru_cache

from ce import check, manifest


def words(buf, offset, n):
    return struct.unpack_from(f"<{n}I", buf, offset)


class Resources:
    def __init__(self, image, language="en"):
        self.image = image
        self.language = {"en": 1, "de": 4}[language]
        self.entries = {}
        self.table = lru_cache(maxsize=16)(self._table)
        self._text = lru_cache(maxsize=384)(self._lookup)
        # Read only the resource directory. Only explicit graphics and string
        # lookups below will access a member's content.
        for name, start, size in manifest(image.blob, image.origin):
            if name.endswith((".tbl", ".scrn", ".symb", ".iarc")) or name in (
                "Com_Base.N3D",
                "Com_Needle_Day.N3D",
                "Com_Needle_Night.N3D",
            ):
                self.entries[name] = memoryview(image.blob)[start : start + size]

    def load_navigation(self):
        """Only the navigation UI is needed from the separate 11/32 ECE data disc component."""
        self.entries.update(self.image.navigation_resources())

    def _table(self, kind, language):
        name = "Tel_Language.tbl" if kind == "tel" else f"Language_{kind}_eu.tbl"
        buf = self.entries[name]
        header, _, languages, count, _, _, loc, _, text, size, _, _ = words(buf, 0, 12)
        check(header == 48 and 1 < languages < 128 and 1 < count < 10000, "table")
        check(0 <= language < languages, "language number")
        offset, length = words(buf, loc + 8 * language, 2)
        check(
            count * 4 <= length and offset + length <= size and text + size <= len(buf),
            "language range",
        )
        buf = buf[text + offset : text + offset + length]
        return buf, words(buf, 0, count)

    def text(self, kind, i):
        return self._text(kind, self.language, i)

    def _lookup(self, kind, language, i):
        buf, positions = self.table(kind, language)
        base = positions[i]
        end = positions[i + 1] if i + 1 < len(positions) else len(buf)
        value = bytes(buf[base:end]).decode("utf-16le").split("\0")[0]
        return re.sub(r"\x1b\[[^]]*]", "", value).strip()

    def art(self, family, i):
        buf = self.entries[f"Image_NTG45_{family}.iarc"]
        header, version, count, table, _, base, total = words(buf, 0, 7)
        check(header == 36 and version == 1 and 0 <= i < count, "image index")
        kind, offset, size = words(buf, table + 12 * i, 3)
        check(base + total <= len(buf) and offset + size <= total, "image bounds")
        raw = bytes(buf[base + offset : base + offset + size])
        if kind == 1 and raw[:3] == b"GIF":
            w, h = struct.unpack_from("<HH", raw, 6)
        elif kind == 3 and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            w, h = struct.unpack_from(">II", raw, 16)
        else:
            raise ValueError(f"unknown image in {family} slot {i}")
        check(0 < w <= 2048 and 0 < h <= 2048, "image size")
        return raw, w, h

    def palette(self, family="AV"):
        buf = self.entries[family + ".scrn"]
        offset, n = words(buf, 16, 2)
        check(
            n == 772 and offset + n <= len(buf) and words(buf, offset, 1)[0] >> 16 == 128,
            "day and night palettes",
        )
        return [
            0xFF000000 | int.from_bytes(buf[j : j + 3], "big")
            for j in range(offset + 4, offset + n, 3)
        ]
