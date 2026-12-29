"""The shared renderer for submitted MBX scenes."""

import ctypes as C
import struct
from collections import namedtuple
import dtd
from machine import GuestError

PHYSICAL = 0x58000000  # graphics memory as the chip addresses it
REGISTERS, REGISTER_BYTES = 0x1A000000, 16 << 20  # as the driver maps them
# Register offsets: interrupt status, enable and clear, then the scissor, target and pitch.
STATUS, ENABLE, CLEAR = 0x12C, 0x130, 0x134
CLIP_X, CLIP_Y, TARGET, PITCH, READY = 0x654, 0x658, 0x65C, 0x660, 0x680
Batch = namedtuple("Batch", "vertices matrix viewport texture width height kind")


def require(cond, why):
    if not cond:
        raise GuestError("MBX: " + why)


# --- the submitted scene ---


def _transform(program, constants):
    """Four dot products: each names a constant vector and one destination lane."""
    low, high = program[0:8:2].tolist(), program[1:8:2].tolist()
    require(
        len(program) in (22, 52)
        and len(set(low)) == 1
        and len({word & ~(15 << 22 | 255 << 4) for word in high}) == 1
        and [word >> 22 & 15 for word in high] == [1, 2, 4, 8],
        "unsupported vertex program",
    )
    slots = [word >> 4 & 255 for word in high]
    require(all(slot in constants for slot in slots), "vertex program reads a missing constant")
    return b"".join(constants[slot] for slot in slots)


def decode(data, split, target, bounds):
    """The batches of one scene. `data` holds `split` words from the data port, then one word
    per commit, which ends a primitive. `target` and `bounds` (x, y, w, h) come from the
    registers. The background pass, which samples the target in place, adds no batch."""
    view = memoryview(data).cast("I")
    words, commits = view[:split], view[split:]
    i = j = 0
    batches, constants = [], {}
    program = viewport = None
    preserved = False

    def take(count, limit):
        nonlocal i
        require(i + count <= limit, "a primitive is cut short")
        i += count
        return words[i - count : i]

    while j < len(commits):
        limit = commits[j] >> 1
        require(i < limit <= len(words), "commit out of range")
        state = layout = None
        while True:
            require(i < limit, "a primitive without vertices")
            code = words[i]
            i += 1
            group = code >> 28
            if group == 9:  # instruction pairs
                count = 2 * ((code & 65535) + 1)
                require(count in (14, 22, 52), f"program of {count} words")
                program = take(count, limit)
            elif group == 8:  # program selection
                require(program is not None, "program selection without a program")
                take(1, limit)
            elif group == 10:  # inclusive range of four-float constant registers
                first, last = code >> 16 & 255, code & 255
                require(first <= last < 128, "constant range")
                for slot in range(first, last + 1):
                    constants[slot] = take(4, limit).tobytes()
            elif group == 1 and code & 255 == 0x80:
                viewport = take(6, limit).tobytes()
            elif group == 1 and code & 255 == 0x67:
                state = take(7, limit)
            elif group == 4:
                require(i < limit and words[i] >> 28 == 7, "vertex layout")
                layout = code
            elif group == 7:
                require(state is not None and viewport and program is not None, "missing state")
                break
            else:
                raise GuestError(f"MBX: unknown command {code:#010x}")
        texture = dtd.BASE + (state[3] << 7 & dtd.SIZE - 1)
        size = 8 << (state[2] >> 24 & 15), 8 << (state[2] >> 20 & 15)
        kind = state[3] >> 18 & 7
        if len(program) == 14:
            # One full-size triangle reads the target itself at 1:1. Its pixels stay.
            require(
                not (preserved or batches or layout or code & 1)
                and commits[j] & 1
                and limit - i == 19
                and words[i] == 1,
                "unsupported background pass",
            )
            require(
                texture == target
                and kind == 4
                and struct.unpack("<6f", viewport) == (0, 1, 0, 1, 0, 1),
                "unsupported background source",
            )
            v = words[i + 1 : limit].cast("B").cast("f")
            x, y, w, h = bounds
            require(
                not any(v[k] for k in (0, 1, 2, 4, 5, 7, 8, 11, 12, 14, 16))
                and v[6] == v[10] * size[0]
                and v[13] == v[17] * size[1]
                and v[6] >= 2 * (x + w)
                and v[13] >= 2 * (y + h),
                "the background does not keep its pixels",
            )
            preserved = True
            i, j = limit, j + 1
            continue
        require(preserved and layout is not None and code & 1, "unsupported triangle mode")
        require(dtd.BASE <= texture <= dtd.BASE + dtd.SIZE - 2 * size[0] * size[1], "texture range")
        if len(program) == 22:
            # The dashed line joining the vehicle to its route is a four-vertex strip.
            # Each vertex supplies XYZ, a packed white colour and repeating UV.
            require(
                (*size, kind) == (64, 32, 4)
                and layout == 0x40200000
                and commits[j] & 1
                and limit - i == 24,
                "unsupported route strip",
            )
            strip = take(24, limit)
            require(all(c == 0x7FFFFFFF for c in strip[3::6]), "route strip colour")
            vertices = b"".join(
                strip[k : k + 3].tobytes() + bytes(12) + strip[k + 4 : k + 6].tobytes()
                for k in (0, 6, 12, 12, 6, 18)
            )
            j += 1
        else:
            require((*size, kind) in ((32, 32, 2), (256, 256, 0)), "unsupported texture mode")
            start = i
            while True:  # one commit per triangle, three eight-float vertices each
                require(
                    j < len(commits) and commits[j] >> 1 == i + 24 <= len(words),
                    "expected a triangle",
                )
                i += 24
                j += 1
                if commits[j - 1] & 1:
                    break
            vertices = words[start:i].tobytes()
        batches.append(Batch(vertices, _transform(program, constants), viewport, texture, *size, kind))
    require(i + 1 == len(words) and words[i] == 15 << 28 and batches, "unterminated scene")
    return batches


class Scene:
    """One submitted scene and what it reads from graphics memory when the chip starts."""

    def __init__(self, read, data, split):
        regs = memoryview(read(REGISTERS, READY + 4)).cast("I")
        target = regs[TARGET // 4] - PHYSICAL + dtd.BASE
        pitch = regs[PITCH // 4] * 2  # 16-bit pixels
        x, y = (regs[r // 4] & 65535 for r in (CLIP_X, CLIP_Y))
        w, h = (1 + (regs[r // 4] >> 16) - a for r, a in ((CLIP_X, x), (CLIP_Y, y)))
        require(
            w > 0 and h > 0 and x + w <= pitch <= 2048 and y + h <= 2048, "destination geometry"
        )
        self.target, self.pitch, self.rect = target, pitch, (x, y, w, h)
        self.at = target + 2 * (pitch * y + x)
        span = 2 * (pitch * (h - 1) + w)
        require(dtd.BASE <= target and self.at + span <= dtd.BASE + dtd.SIZE, "destination range")
        self.batches = decode(data, split, target, self.rect)
        self.textures = {}
        for batch in self.batches:
            require(
                struct.unpack("<6f", batch.viewport)
                == (x + (w - 1) / 2, (w - 1) / 2, y + (h - 1) / 2, -(h - 1) / 2, 0, 1),
                "viewport and scissor differ",
            )
            texture, length = batch.texture, 2 * batch.width * batch.height
            require(
                texture + length <= self.at or texture >= self.at + span,
                "sampling the target",
            )
            self.textures[texture, length] = read(texture, length)
        rows = read(self.at, span)
        self.background = b"".join(rows[i : i + 2 * w] for i in range(0, span, 2 * pitch))

    def render(self, lib):
        """The target rectangle after the triangles, as 16-bit rows."""
        x, y, w, h = self.rect
        pixels = (C.c_uint16 * (w * h)).from_buffer_copy(self.background)
        depth = (C.c_float * (w * h))()
        C.memset(depth, 0x7F, C.sizeof(depth))  # farther than any vertex
        for batch in self.batches:
            status = lib.scan_triangles(
                batch.vertices,
                len(batch.vertices) // 96,
                batch.matrix,
                batch.viewport,
                self.textures[batch.texture, 2 * batch.width * batch.height],
                batch.width << 16 | batch.height, batch.kind,
                x, y, w, h,
                pixels,
                depth,
            )  # fmt: skip
            require(not status, f"unsupported geometry, kind {status}")
        return bytes(pixels)

    def store(self, put, pixels):
        _, _, w, h = self.rect
        for row in range(h):
            put(self.at + 2 * self.pitch * row, pixels[2 * w * row : 2 * w * (row + 1)])
