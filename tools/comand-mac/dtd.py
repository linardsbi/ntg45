"""Display controller layout and HMI capture packets shared by both execution modes."""

import ctypes as C
import struct

import scanout as s
from machine import GuestError

BASE, SIZE = 0x18000000, 32 << 20
SUBMIT, ALPHA = 0x80000014, 0x8000005C  # display list submissions
LIST_END = BASE + 0x5FE0  # where the window canvas driver's lists end
PITCH = 832
PLANE = PITCH * s.H
TARGET = BASE + 2 * PLANE  # of a capture and of each ordinary frame
MASK = BASE + SIZE - PLANE  # the capture's opacity plane
OWN_LAYER = 1
COPY, FILL_ALL = 0xAA00A903, 0xCC
COPY_MAP = 0xA2002903


def require(ok, what):
    if not ok:
        raise GuestError("HMI display: " + what)


def capture(scan, pixels, opacity, pc, *, commands=None, base=BASE, mask=MASK):
    """Keep the destination, clear it, then copy the map (if present) and menu
    source planes with no weight. On the board the
    commands live in a separate bank from the source pixels."""

    if commands is None:
        commands = pixels
    end = base + (LIST_END - BASE)

    def words(address, count):
        offset = address - base
        require(not address % 4 and 0 <= offset <= len(commands) - 4 * count, "capture address")
        return struct.unpack_from(f"<{count}I", commands, offset)

    registers, stack, stage = {}, [], 0
    copied_map = False
    screen = (0, 0, PITCH, s.H)
    for _ in range(256):
        if pc == end and not stack:
            require(stage == 3, "incomplete capture")
            return scan.fb.raw
        (command,) = words(pc, 1)
        if command == s.PADDING:
            pc += 4
        elif command in (s.JUMP, s.CALL):
            if command == s.CALL:
                require(len(stack) < s.DEPTH, "calls nest too deeply")
                stack.append(pc + 8)
            (pc,) = words(pc + 4, 1)
        elif command == s.RETURN:
            require(stack, "return without a call")
            pc = stack.pop()
        elif command == s.SYNC:
            require(words(pc + 4, 1) == (0,), "synchronisation argument")
            pc += 8
        elif command in s.REGISTER:
            (spec,) = words(pc + 4, 1)
            count, first = (spec >> 16) + 1, spec & 65535
            require(count <= 256, "register count")
            for i, value in enumerate(words(pc + 8, count)):
                registers[first + 4 * i] = value
            pc += 8 + 4 * count
        elif command == COPY_MAP:
            operation, source, *extents = words(pc + 4, 5)
            planes = tuple(registers.get(at) for at in (0x4C, 0x58, s.WEIGHT))
            require(stage == 2 and not copied_map and (operation, source) == (FILL_ALL, 0)
                    and s._extents(*extents) == screen and planes == (BASE + 4 * PLANE, PITCH, 0),
                    "map capture")
            copied_map = True  # zero blend weight keeps the cleared target
            pc += 24
        elif command in (s.ROP, COPY):
            operation, source, *extents = words(pc + 4, 5)
            if stage == 0:
                require(command == s.ROP and operation == 0xAA, "first operation")
            elif stage == 1:
                expected = command == s.ROP and (operation, source) == (FILL_ALL, 0)
                require(expected and s._extents(*extents) == screen, "clear")
                C.memset(scan.fb, 0, len(scan.fb))
            else:
                expected = (stage, command, operation, source) == (2, COPY, 0, 0)
                require(expected and s._extents(*extents) == screen, "copy")
                planes = tuple(registers.get(at) for at in (0x4C, 0x64, 0x58, 0x68))
                require(planes == (BASE, mask, PITCH, PITCH), "source planes")
                empty = registers.get(s.WEIGHT) == 0 and opacity.count(0) == len(opacity)
                require(empty, "a capture with content")
                scan.lib.scan_copy(scan.fb, s.W, s.H, *screen, pixels, 0, opacity, 0)
            stage += 1
            pc += 24
        else:
            raise GuestError(f"HMI display: capture packet {command:#010x}")
    raise GuestError("HMI display: unbounded capture list")
