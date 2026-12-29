"""MBX checks with synthetic data only. `python3 -B mbx_checks.py` after `run` built the library."""

import ctypes as C
import struct
import sys

import mbx
import mbx_scene as gpu
import scanout
import unit
from machine import VM, GuestError, U, load_library

BASE, REGISTERS = unit.BASE, mbx.REGISTERS
CODE = 0x20000
TARGET = 0x40000  # offset in graphics memory, a multiple of 128
TEXTURE = 0x1000
PITCH, RECT = 128, (8, 8, 64, 32)  # x, y, width and height in the target


def check(test, what):
    if not test:
        raise RuntimeError(f"MBX check failed: {what}")


def refuses(what, call):
    try:
        call()
    except (GuestError, ValueError):
        return
    raise RuntimeError(f"MBX check failed: {what} was accepted")


def address_space():
    """A VM with no program in it."""
    vm = VM.__new__(VM)
    vm.lib = load_library()
    vm._page_sources = []  # no image or deferred sections
    vm.ptr = vm.lib.vm_new()
    vm.lib.vm_ports.argtypes = (C.c_void_p, C.c_uint, C.c_uint)
    vm.lib.vm_take.argtypes = (C.c_void_p, C.c_void_p, C.c_uint, C.c_void_p)
    vm.lib.vm_take.restype = C.c_int
    return vm


def check_ports():
    vm = address_space()
    try:
        lib, ptr = vm.lib, vm.ptr
        data, commit = mbx.DATA_PORT, mbx.COMMIT_PORT
        check(lib.vm_ports(ptr, data, commit), "ports of unmapped registers accepted")
        vm.map(REGISTERS, mbx.REGISTER_BYTES)
        # mov.l r1,@r2 and r3,@r4 are the two ports, mov.w r1,@r2 a half store to the data port
        store, commits, half = 0x2212, 0x2432, 0x2211
        program = (store, store, commits, store, commits, half)
        vm.map(CODE, 4096, 2, struct.pack(f"<{len(program)}H", *program).ljust(4096, b"\0"))
        check(not lib.vm_ports(ptr, data, commit), "observe")
        check(lib.vm_ports(ptr, data, commit), "a second observer accepted")

        def run(count, start=0):
            regs = (U * 58)()
            regs[1], regs[2], regs[3], regs[4], regs[16] = 7, data, 1, commit, CODE + 2 * start
            lib.vm_regs(ptr, regs, 1)
            check(lib.vm_run(ptr, count) == 5, "stores ran")

        def take():
            split = C.c_uint()
            n = lib.vm_take(ptr, None, 0, None)
            if n < 0:
                return None
            out = (C.c_uint * max(n, 1))()
            check(lib.vm_take(ptr, out, n, C.byref(split)) == n, "take")
            return list(out)[: split.value], list(out)[split.value : n]

        run(5)
        check(take() == ([7, 7, 7], [2 * 2 + 1, 3 * 2 + 1]), "words and commits in order")
        check(vm.u32(data) == 7, "the store still reaches memory")
        check(take() == ([], []), "a take drains")
        run(1, 5)
        check(take() is None, "a half store is refused")
        run(1)
        check(take() == ([7], []), "the refusal does not stick")
        vm.put32(data, 1)
        check(take() is None, "a host write to a port is refused")
        check(not lib.vm_ports(ptr, 0, 0), "release")
        run(5)
        check(take() is None, "no observer after release")
        check(not lib.vm_ports(ptr, data, commit), "observe again")
        run(2)
        check(take() == ([7, 7], []), "stores after observing again, also to a written page")
    finally:
        vm.close()


def floats(*values):
    return list(struct.unpack(f"<{len(values)}I", struct.pack(f"<{len(values)}f", *values)))


def scene_stream(triangles):
    """One background pass over the target and one batch of textured triangles."""
    x, y, w, h = RECT
    words, commits = [], []

    def program(n):
        lanes = [((1 << k) << 22 | (10 + k) << 4) for k in range(4)]
        ops = [0] * n
        ops[1:8:2] = lanes[: len(ops[1:8:2])]
        words.extend([0x90000000 | n // 2 - 1, *ops])

    def state(width, height, kind, offset):
        nibble = {32: 2, 512: 6, 1024: 7}
        size = nibble[width] << 24 | nibble[height] << 20
        words.extend([0x10000067, 0, 0, size, kind << 18 | offset >> 7, 0, 0, 0])

    def commit(last):
        commits.append(len(words) * 2 + last)

    # background: the target sampled at 1:1
    program(14)
    words.extend([0x10000080, *floats(0, 1, 0, 1, 0, 1)])
    state(1024, 512, 4, TARGET)
    background = [0.0] * 18
    background[6], background[10], background[13], background[17] = 1024.0, 1.0, 512.0, 1.0
    words.extend([0x70000000, 1, *floats(*background)])
    commit(1)
    # the textured draw: identity rows for X, Y and Z, and W = 1
    program(52)
    words.extend([0xA0000000 | 10 << 16 | 13])
    words.extend(floats(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))
    viewport = (x + (w - 1) / 2, (w - 1) / 2, y + (h - 1) / 2, -(h - 1) / 2, 0, 1)
    words.extend([0x10000080, *floats(*viewport)])
    state(32, 32, 2, TEXTURE)
    words.extend([0x40000000, 0x70000001])
    for n, corners in enumerate(triangles):
        for vertex in corners:  # position, three unused values, u and v
            words.extend(floats(*vertex[:3], 0, 0, 0, *vertex[3:]))
        commit(n == len(triangles) - 1)
    words.append(0xF0000000)
    return struct.pack(f"<{len(words) + len(commits)}I", *words, *commits), len(words)


def chip(vm):
    """Registers, a two-colour texture and a filled target."""
    x, y, w, h = RECT
    vm.map(REGISTERS, 4096)
    vm.map(BASE, 1 << 20)
    for offset, value in (
        (gpu.TARGET, mbx.PHYSICAL + TARGET),
        (gpu.PITCH, PITCH // 2),
        (gpu.CLIP_X, x | (x + w - 1) << 16),
        (gpu.CLIP_Y, y | (y + h - 1) << 16),
    ):
        vm.put32(REGISTERS + offset, value)
    row = struct.pack("<32H", *([0xF800] * 16 + [0x001F] * 16))  # RGB565 red, then blue
    vm.put(BASE + TEXTURE, row * 32)
    vm.put(BASE + TARGET, struct.pack("<H", 0x1234) * (PITCH * 64))


def check_board(vm, data, split, expected):
    """Run synthetic SH stores on the board and compare the entire destination."""
    from contextlib import closing
    from qemu_guest import Guest
    from qemu_sub import Sub

    # MBX.dll clears bit 4 after starting the geometry pass. It waits for
    # the bit to return at the end of the stream, then sets the destination.
    stores = [(1, 0xBD000800), (0x10, 0xBD000134)]
    words = memoryview(data).cast("I")
    commits = iter(words[split:])
    boundary = next(commits, None)
    for count, value in enumerate(words[:split], 1):
        stores.append((value, 0xBD800000))
        if boundary is not None and boundary >> 1 == count:
            stores.append((boundary & 1, 0xBDC00000))
            boundary = next(commits, None)
    geometry = len(stores)
    stores.extend([(0x10, 0xBD000134), (0x2000, 0xFF804044)])
    stores.extend(
        (vm.u32(REGISTERS + r), 0xBD000000 + r)
        for r in (gpu.TARGET, gpu.PITCH, gpu.CLIP_X, gpu.CLIP_Y)
    )
    stores.extend([(1, 0xBD000000 + gpu.READY), (0x44, 0xBD000130)])
    # Load r0 from a PC-relative literal. Each pair then runs
    # mov.l @r0+,r1 / mov.l @r0+,r2 / mov.l r1,@r2.
    pc = 0x88000000
    code = struct.pack("<4HI", 0xD001, 0xA003, 9, 9, pc + 0x4000)
    # Install VBR and drop BL/IMASK before feeding the ports.
    vbr = pc + 0x2000
    code += struct.pack("<6H", 0x6106, 0x412E, 0x6106, 0x6803, 0x410E, 0x6083)
    ready = pc + len(code) + geometry * 6
    code += struct.pack("<3H", 0x6106, 0x6206, 0x2212) * len(stores)
    code += struct.pack("<4H", 9, 9, 9, 9)
    pairs = struct.pack("<II", vbr, 0x40000000)
    pairs += b"".join(struct.pack("<II", *pair) for pair in stores)
    with closing(
        Guest(
            "qemu-board", "hu45", 512 << 20, "-device", f"loader,addr={pc:#x},cpu-num=0", sub=Sub()
        )
    ) as g:
        g.mem[: len(code)] = code
        g.mem[0x4000 : 0x4000 + len(pairs)] = pairs
        bank = 256 << 20
        g.mem[bank : bank + (1 << 20)] = vm.read(BASE, 1 << 20)
        # Clear enable through the P4 alias with a halfword store as
        # MAIN does, acknowledge both events, then RTE.
        handler = struct.pack(
            "<8H2I",
            0xD103,
            0xE000,
            0x2101,
            0xD103,
            0xE044,
            0x2102,
            0x002B,
            9,
            0xFD000130,
            0xBD000134,
        )
        g.mem[0x2600 : 0x2600 + len(handler)] = handler
        g.breakpoint(pc + len(code))
        g.breakpoint(vbr + 0x600)
        g.breakpoint(ready)
        check(g.resume()[16] == ready, "board MBX geometry")
        check(int.from_bytes(g.read(0xBD00012C, 4), "little") == 0x10, "geometry complete")
        g.breakpoint(ready, False)
        check(g.resume()[16] == vbr + 0x600, "board MBX interrupt")
        check(int.from_bytes(g.read(0xFF000028, 4), "little") == 0x7A0, "board MBX vector")
        check(int.from_bytes(g.read(0xBD00012C, 4), "little") & 0x44 == 0x44, "board MBX status")
        g.breakpoint(vbr + 0x600, False)
        g.step()
        g.breakpoint(vbr + 0x600)
        check(g.resume()[16] == pc + len(code), "board MBX interrupt acknowledged")
        check(g.read(0xBD00012C, 8) == bytes(8), "board MBX status and enable cleared")
        start = bank + TARGET
        check(g.mem[start : start + len(expected)] == expected, "board MBX destination")


def check_scene():
    vm = address_space()
    try:
        chip(vm)
        # A near triangle below the diagonal, red left half and blue right half. Then a far
        # one over the whole rectangle in red: it only shows where the near one did not draw.
        near = [(-1, -1, 0.25, 0, 0), (1, -1, 0.25, 1, 0), (-1, 1, 0.25, 0, 1)]
        far = [(-1, 1, 0.75, 0, 0), (1, -1, 0.75, 0, 0), (1, 1, 0.75, 0, 0)]
        data, split = scene_stream([near, far])
        scene = mbx.Scene(vm.read, data, split)
        kernels = scanout.kernels()
        pixels = scene.render(kernels)
        x, y, w, h = RECT
        rows = struct.unpack(f"<{w * h}H", pixels)
        at = lambda u, v: rows[v * w + u]
        check(at(2, h - 3) == 0x7C00, "red texel, converted to 555")
        check(at(w // 2 + 8, h - 3) == 0x001F, "blue texel")
        check(at(w - 2, 2) == 0x7C00, "the farther triangle above the diagonal")
        check(len(scene.batches) == 1, "the background pass draws nothing")
        if "--board" in sys.argv:
            target = bytearray(vm.read(BASE + TARGET, 2 * PITCH * 64))

            def write(addr, row):
                pos = addr - BASE - TARGET
                target[pos : pos + len(row)] = row

            scene.store(write, pixels)
            check_board(vm, data, split, target)
        scene.store(vm.put, pixels)
        memory = struct.unpack(f"<{PITCH * 64}H", vm.read(BASE + TARGET, 2 * PITCH * 64))
        inside = {(y + v) * PITCH + x + u for v in range(h) for u in range(w)}
        outside = (value for i, value in enumerate(memory) if i not in inside)
        check(all(value == 0x1234 for value in outside), "only the rect changes")

        refuses("a cut stream", lambda: mbx.Scene(vm.read, data[:-8], split))
        unknown = bytearray(data)
        unknown[:4] = struct.pack("<I", 0x30000000)
        refuses("an unknown command", lambda: mbx.Scene(vm.read, bytes(unknown), split))
        behind = [[(0, 0, 2, 0, 0), *near[1:]]]
        deep = scene_stream(behind)
        refuses("a vertex past the depth range", lambda: mbx.Scene(vm.read, *deep).render(kernels))
        vm.put32(REGISTERS + gpu.TARGET, mbx.PHYSICAL + unit.SIZE)
        refuses("a target past graphics memory", lambda: mbx.Scene(vm.read, data, split))
    finally:
        vm.close()


def quad(width, height, color):
    right, bottom = width - 1, height - 1
    corners = [x << 16 | y for x, y in ((0, 0), (right, 0), (right, bottom), (0, bottom))]
    return [scanout.QUAD[0], color, *corners]


def check_destinations():
    vm = address_space()
    try:
        vm.map(BASE, 1 << 20)
        screen = mbx.Screen()
        start, ib = BASE + 0x5000, BASE + 0x8000
        offscreen = [*quad(PITCH, 4, 0x2A), scanout.JUMP, unit.LIST_END]
        vm.put(start, struct.pack(f"<{len(offscreen)}I", *offscreen))
        vm.put(ib, struct.pack("<3I", start, mbx.PHYSICAL + TARGET, PITCH).ljust(340, b"\0"))
        screen(vm, unit.SUBMIT, ib, 340)
        check(screen.frame is None and screen.fills == 1, "an offscreen list leaves the panel")
        check(vm.read(BASE + TARGET, 2 * PITCH * 4) == b"\x2a\0" * (PITCH * 4), "the surface fill")
        check(vm.u16(BASE + TARGET + 2 * PITCH * 4) == 0, "nothing past the fill")

        vm.put(BASE + TARGET, struct.pack("<H", 0x7C00) * (PITCH * 4))
        source = [scanout.REGISTER[0], 0x4C, BASE + TARGET, scanout.REGISTER[0], 0x58, PITCH]
        at, size = (16, 1), (8, 2)
        corners = [x << 16 | y for x, y in ((10, 20), (17, 20), (17, 21), (10, 21))]
        copy = [scanout.SURFACE_COPY, at[0] << 16 | at[1], size[0] << 16 | size[1], 0, *corners]
        words = [*source, *copy, scanout.JUMP, unit.LIST_END]
        vm.put(start, struct.pack(f"<{len(words)}I", *words))
        vm.put32(ib + 0x40, 1)
        screen(vm, unit.SUBMIT, ib, 340)
        pixels = memoryview(screen.frame).cast("I")
        lit = {i for i, value in enumerate(pixels) if value not in (0, 0xFF000000)}
        rectangle = {y * 800 + x for y in (20, 21) for x in range(10, 18)}
        check(lit == rectangle, "surface copy rectangle")
        check(pixels[20 * 800 + 10] == 0xFF0000F8, "555 red on the panel")

        vm.put32(ib + 0x40, 2)
        refuses("an unknown destination", lambda: screen(vm, unit.SUBMIT, ib, 340))
    finally:
        vm.close()


if __name__ == "__main__":
    check_ports()
    check_scene()
    check_destinations()
    print("Passed MBX ports, scene decode and render, offscreen fill and surface copy")
