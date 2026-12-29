"""MBX, the 3D core of the graphics chip, for a program that draws with it.

The guest's own MBX.dll serves its requests. The host plays the chip behind it: the register
handshakes, the completion interrupt, the two write-only ports, and a renderer for the one
triangle profile the original daytime compass submits. Anything else is a named GuestError.

A program uses it in four places of `unit.Program`:

    super().__init__(..., display=mbx.Screen())   # panel and offscreen destinations
    _hardware:     super()._hardware(); self.gpu = mbx.Device(self.process)
    _graphics:     result = super()._graphics(...); self.gpu.describe(code, ob, ol)
    _open_drivers: self.gpu.start(); self.gpu.run(initialize, initializer)  # not process.call

It serves MBX1:, CreateFileW and CloseHandle for it, and VirtualAllocEx and the interrupt calls.
`reserve` answers the driver's VirtualAlloc calls, which the program's own handler hands on.
`run_guest` is why the initializer cannot run on the host thread: the driver's second open waits.
"""

import ctypes as C
import struct
from mbx_scene import (
    PHYSICAL,
    REGISTERS,
    REGISTER_BYTES,
    READY,
    STATUS,
    ENABLE,
    CLEAR,
    require,
    Scene,
)

import scanout
import unit
from machine import RETURN
from process import INFINITE, Tail, _Block

DATA_PORT, COMMIT_PORT = REGISTERS + 0x800000, REGISTERS + 0xC00000
CONTROLLER = 0xFF804000  # interrupt controller page the driver's thread reads
IRQ = 0x1A
PID = 0x42  # the process's GetCurrentProcessId
# The two memory areas as the driver maps them: virtual, physical and size.
MAPPINGS = {(unit.BASE, 0x580000, unit.SIZE), (REGISTERS, 0xFD0000, REGISTER_BYTES)}
# IOCTL codes: the ones whose handshake the chip answers, then every code seen.
WRITE, WRITE_TOO, POLL, SUBMIT_SCENE, WAIT_SCENE = 6, 10, 15, 31, 41
RELEASE = (26, 29)  # Navi withdraws a dialog with two 4-byte requests.
REQUESTS = frozenset(
    (0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 15, 16, 17, 18, 19, 20, 21, 24, 25, 27, 28, 31, 33, 35)
    + (36, 38, 39, 40, 41, 0x12090003)
)
# --- the display's destinations ---


class Screen(unit.Screen):
    """A display submission names its destination: the panel is scanned as usual, an
    offscreen surface takes its one opaque fill in graphics memory."""

    fills = 0

    def __call__(self, process, code, ib, il):
        if code == unit.SUBMIT:
            panel = process.u32(ib + 0x40)
            require(panel <= 1, f"unknown submission destination {panel}")
            if not panel:
                return self._fill(process, ib)
        super().__call__(process, code, ib, il)

    def _fill(self, process, ib):
        physical, pitch = struct.unpack("<2I", process.read(ib + 4, 8))
        at = unit.BASE + physical - PHYSICAL
        require(0 < pitch <= scanout.SIDE and unit.LIST_END < at, "offscreen surface")
        height, color = self.scan.submit(
            process.read, unit.BASE, unit.SIZE, process.u32(ib), unit.LIST_END, surface=pitch
        )
        require(at + 2 * pitch * height <= unit.BASE + unit.SIZE, "offscreen surface range")
        process.put(at, struct.pack("<H", color) * (pitch * height))
        self.fills += 1


# --- the chip and its driver ---


class Device:
    """MBX1: of one process, with its driver, ports and interrupt."""

    def __init__(self, process):
        self.p = p = process
        self.kernels = scanout.kernels()
        self.ports, self.take = p.lib.vm_ports, p.lib.vm_take
        self.ports.argtypes, self.ports.restype = (C.c_void_p, C.c_uint, C.c_uint), C.c_uint
        self.take.argtypes = (C.c_void_p, C.c_void_p, C.c_uint, C.c_void_p)
        self.take.restype = C.c_int
        self.module = self._load()
        self.thread = p._thread(RETURN, 0)  # runs the driver's host calls
        self.driver = self.event = None
        self.opens = {}
        self.mapped = self.observing = self.pending = False
        self.requests = self.submitted = self.completed = self.interrupts = 0
        p.map(CONTROLLER, 4096)
        p.devices["MBX1:"] = self.ioctl
        p.service("CreateFileW", self.open)
        p.service("CloseHandle", self.close_handle)
        p.service("GetCallerProcess", lambda *_: PID)
        p.service("VirtualAllocEx", self._reserve_ex)
        p.service("VirtualCopy", self._copy)
        p.service("VirtualCopyEx", self._copy_ex)
        p.service("InterruptInitialize", self._interrupt)
        p.service("InterruptDone", self._done)

    def _load(self):
        """Like the device manager, attach the driver outside the program's imports."""
        p = self.p
        module = p.image.module("mbx.dll")
        p.map_module(module)
        for address, library, ordinal in module.imports:
            require(library == "coredll.dll", f"unexpected driver dependency {library}")
            p.put32(address, p.core.address(ordinal))
        p.order.insert(-1, module.name)
        return module

    def close(self):
        """Stop observing the ports. Safe to repeat and after the process has closed."""
        if self.observing and self.p.ptr:
            self.ports(self.p.ptr, 0, 0)
        self.observing = False

    # --- what a program calls ---

    def start(self):
        """MBX_Init, as the device manager does before any process opens the device."""
        self.driver = self._call("MBX_Init", 0)
        require(self.driver, "MBX_Init failed")

    def run(self, address, argument):
        """Run a guest function on a CE thread of its own, waiting for the others."""
        task = self.p.create_thread(address, argument)
        self.p.run(until=lambda: task.done)
        return task.result

    def describe(self, code, ob, ol):
        """With 2 in the display information's surface word, the graphics library makes its
        offscreen surfaces through MBX."""
        if code == unit.INFO and ol == 128:
            self.p.put32(ob, 2)

    def reserve(self, address, size, flags, protection, *_):
        require(
            (address, flags, protection) == (0, 0x2000, 1) and size in (unit.SIZE, REGISTER_BYTES),
            "unexpected reservation",
        )
        if size == unit.SIZE:
            return unit.BASE  # already mapped for the graphics library
        if not self.mapped:
            self.p.map(REGISTERS, size)
            require(not self.ports(self.p.ptr, DATA_PORT, COMMIT_PORT), "cannot observe the ports")
            self.mapped = self.observing = True
        return REGISTERS

    def open(self, path, access, share, *rest):
        p = self.p
        name = p.wide(path)
        handle = p._create_file(path, access, share, *rest)
        if name != "MBX1:":
            return handle
        require(self.driver, "opened before initialisation")

        def opened(context):
            require(context, "MBX_Open failed")
            self.opens[handle] = context
            return handle

        if p.current is p.host:
            return opened(self._call("MBX_Open", self.driver, access, share))
        # The second open waits and starts the interrupt thread, so CE's other threads stay
        # runnable until the driver returns.
        task = p.create_thread(self.module.address("MBX_Open"), self.driver)
        task.reg[5], task.reg[6] = access, share
        raise _Block(lambda: opened(task.result) if task.done else None, INFINITE)

    def close_handle(self, handle, *_):
        if handle in self.opens:
            require(self._call("MBX_Close", self.opens.pop(handle)), "MBX_Close failed")
        return self.p.close_handle(handle)

    def ioctl(self, code, ib, il, ob, ol):
        p = self.p
        require(
            code in REQUESTS or (code in RELEASE and (il, ol) == (4, 4)),
            f"unknown request {code:#x}, {il} in, {ol} out",
        )
        context = self.opens.get(p.reg[4])
        require(context, "request on a closed device")
        self.requests += 1
        if code in (WRITE, WRITE_TOO) and il == 8:
            offset, value = p.u32(ib), p.u32(ib + 4)
            if offset in (0x814, 0x818, 0x81C) and value == 1:
                self._raise(0x100)
            elif (offset, value) == (0x800, 1):
                self.pending = True
            elif (offset, value) == (0x838, 1):
                self._raise(0x40)
            elif offset == CLEAR:
                self._lower(value)
        elif code == POLL and il == 8 and p.u32(ib) == 0x10 and self.pending:
            self.pending = False
            self._raise(0x10)
        elif code == SUBMIT_SCENE and il == 260:
            self.submitted += 1
        elif (
            code == WAIT_SCENE
            and self.submitted > self.completed
            and self.event
            and p.u32(REGISTERS + ENABLE) & 0x44 == 0x44
            and p.u32(REGISTERS + READY) & 1
        ):
            self._complete()
        # The driver handles the request and writes its own output.
        raise Tail(self.module.address("MBX_IOControl"), context)

    # --- internals ---

    def _call(self, name, *args):
        p = self.p
        prior = p.host
        if p.current is prior:
            # The graphics boot process may itself be in a call the host made.
            require(prior is not self.thread, "recursive driver call")
            p.host = self.thread
        try:
            return p.call(self.module.address(name), *args)
        finally:
            p.host = prior

    def _raise(self, bits):
        self.p.put32(REGISTERS + STATUS, self.p.u32(REGISTERS + STATUS) | bits)

    def _lower(self, bits):
        self.p.put32(REGISTERS + STATUS, self.p.u32(REGISTERS + STATUS) & ~bits)

    def drain(self):
        """The words and commits the ports took since the last drain, as `decode` expects."""
        ptr = self.p.ptr
        count = self.take(ptr, None, 0, None)
        require(count >= 0, "unsupported access to the ports, or too much data")
        data, split = (C.c_uint32 * max(count, 1))(), C.c_uint()
        require(self.take(ptr, data, count, C.byref(split)) == count, "ports moved while draining")
        return memoryview(data).cast("B")[: 4 * count].tobytes(), split.value

    def _complete(self):
        """Render before the guest hears of completion."""
        self.completed += 1
        scene = Scene(self.p.read, *self.drain())
        scene.store(self.p.put, scene.render(self.kernels))
        self._raise(0x44)
        self.p._event(self.event, 3)

    def _interrupt(self, irq, event, *_):
        self.p._object(event, "event")
        require(irq == IRQ, f"unexpected interrupt {irq:#x}")
        self.event = event
        return 1

    def _done(self, irq, *_):
        require(irq == IRQ and self.event, f"completion of unknown interrupt {irq:#x}")
        self._lower(self.p.u32(REGISTERS + CLEAR))
        self.interrupts += 1
        return 0

    def _reserve_ex(self, pid, *args):
        require(pid == PID, "unknown process")
        return self.reserve(*args)

    def _copy_ex(self, pid, target, source_pid, source, size, flags, *_):
        require(pid == PID == source_pid, "unexpected copy process")
        return self._copy(target, source, size, flags)

    def _copy(self, target, source, size, flags, *_):
        require((target, source, size) in MAPPINGS and flags == 0x604, "unexpected mapping")
        return 1
