"""One original program of the unit as a long-lived process, and what surrounds it.

The host plays hardware and other processes only at their own interfaces: the boot processes,
the graphics and font drivers, the device queues in `peers.py` and peers on the program's own
IPI; its HMI Manager is in `ipi.py`. It writes no UI state and calls no menu handler. Addresses
here and in the programs read the guest, never change it.
"""

import struct
from collections import namedtuple

import ce
from dtd import ALPHA, BASE, LIST_END, SIZE, SUBMIT
from ipi import HMIManager
from machine import HEAP_SIZE, GuestError
from peers import Mailbox, Monitor, SubCPU, empty_store
from process import NO_HANDLE, Process, Tail
from scanout import Scanout

CORE_FONTS = ("dc204high-all.ttf", "dc204high-reg.ttf", "dc204high-rds.ttf")
BOOT_EVENTS = ("NDeviceLibInitializerProcWait", "CLS_LOGFILE_INITIALIZER", "CLS_FILE_INITIALIZER")

# Graphics memory, mapped through the unit's private physical-memory API set.
PHY = 112
# Extended memory, behind a second private API set. A program's `Bank` is the capacity the unit
# reports there, and the one window of it the program reserves at `address` and maps.
PHY2, BANK_BASE = 113, 0x30000000
Bank = namedtuple("Bank", "capacity address offset size")
# A program that ended itself: its status, and how many of its other threads were still live.
Exit = namedtuple("Exit", "status workers")
# Bounds on a requested quit, in guest milliseconds and instructions.
QUIT_MS, QUIT_STEPS = 4000, 5_000_000
# What only Navi.exe opens: the data disc's screens on its drive (`ce.NAVIGATION_RESOURCES`),
# assets of the ROM beside its own.
NAVI_ASSETS = {
    "com_belt_shaped_2d.png", "com_belt_shaped_3d.png", "com_direction_model.n3d", "flvoice.dat",
}  # fmt: skip
INFO, MEMORY, REGISTER = 0x80000020, 0x80000058, 0x8000000C
# Synchronous display completions that need no scanout here: code and output size.
ACKNOWLEDGED = {
    0x12090003: 0,
    0x80000008: 16,
    0x80000068: 16,
    0x8000002C: 0,
    0x80000030: 0,
    0x80000034: 0,
    0x80000060: 0,
    0x80000018: 12,
    0x80000064: 0,
}
# Font driver requests passed to the disc's own driver: code, input and output sizes.
FONT_REQUESTS = (
    # Online takes up to 255 UTF-16 units, in blocks of 16 with a 60-byte header.
    *((0, 60 + 32 * blocks, 124) for blocks in range(1, 17)),
    *((1, 8, size) for size in (28, 280, 536, 792)),
    (3, 124, 0),  # a program closing its fonts as it quits
)

# NGraphicsInitializer's constructor and Initialize, by name: ordinals move between releases.
GRAPHICS_BOOT = ("??0NGraphicsInitializer@@QAA@XZ", "?Initialize@NGraphicsInitializer@@QAAHXZ")
PAINTER_VTABLE = 0x4046E710
KEYS = {"up": 16, "down": 17, "left": 18, "right": 19, "enter": 1, "back": 50}
# Peer messages: slots of the program's IPI client.
KEY_EVENT, SCREEN_COMMAND, CHANGE_SCREEN, SYSTEM_PARAMETERS = 36, 16, 49, 70
# Application line status, shared by all programs: a size, then (id, status) pairs.
LINE_SHM, LINE_SIZE = "APPLINESHM", 2052


class Screen:
    """Scan each submitted list while its buffers still belong to the display."""

    def __init__(self):
        self.scan = Scanout()
        self.frame = None

    def __call__(self, process, code, ib, il):
        self.frame = self.scan.submit(
            process.read, BASE, SIZE, process.u32(ib), LIST_END, alpha=code == ALPHA
        )


class Program:
    """A subclass names its executable and IPI library, finds its objects in `_objects`,
    registers what its peers can answer in `_peers` and reaches its first screen in `_start`."""

    EXE = PATH = SERVER = None
    IPI = None  # (library, ordinal of the client's constructor)
    HEAP = HEAP_SIZE
    BANK = None  # a `Bank`, for a program that asks for extended memory
    NAVIGATION = False  # link Navi's modules and mount its resources

    def __init__(self, image, resources, display=None, now=None, line_status=None):
        """`display(process, code, input, size)` runs at each display submission, while the
        guest's lists are still in graphics memory. True scans them into `frame`.

        `line_status` maps application ids to their status on the application line."""
        self.display = Screen() if display is True else display
        self.submissions = 0
        self.sleeping = False
        if self.NAVIGATION:
            image = image.navigation()
        self.process = p = Process(image, self.EXE, self.PATH, now)
        self.peer = HMIManager(p)
        try:
            p.reserve_heap(self.HEAP)
            self._files(image, resources)
            self._hardware()
            if line_status is not None:
                self._application_line(line_status)
            self._boot()
            self._start()
        except BaseException:
            Program.close(self)
            raise

    def close(self):
        """Dispose of the program's memory without asking it anything. See `shutdown`."""
        self.process.close()
        # A device callback can keep the program in a cycle until the next collection.
        self.display = None

    def shutdown(self, message=False, limit_ms=QUIT_MS, limit_steps=QUIT_STEPS):
        """Ask the program to quit and run it until it ends its own process with status 0.

        `message` posts WM_QUIT to the main thread instead of setting ProcessQuitEvent. The
        limits are checked between thread slices, so a run can pass them by one slice before
        it fails. Once the program has ended, this returns the same `Exit` and runs nothing."""
        p = self.process
        if p.exit_code is None:
            started, steps = p.now, p.steps

            def ended():
                if p.now - started > limit_ms or p.steps - steps > limit_steps:
                    raise GuestError("the program did not quit in time")
                return p.exit_code is not None

            if not message:
                p.signal("ProcessQuitEvent")
            elif not p.call(p.core.address("PostThreadMessageW"), p.main.id, 0x12, 0, 0):
                raise GuestError("WM_QUIT was not posted")
            p.run(until=ended)
        if p.exit_code:
            raise GuestError(f"the program exited with status {p.exit_code}")
        return Exit(p.exit_code, p.workers)

    # --- the program's own ---

    def _backup(self):
        """Serve the program's backup area, empty unless it keeps one."""
        Mailbox(self.process, "NBackupHandler", empty_store)

    def _peers(self):
        pass

    def _objects(self):
        """Read the program's objects from `handler` and set `keys`."""
        raise NotImplementedError

    def _start(self):
        pass

    def _service(self):
        """Do what a peer owes the program by now. True if it did, so the program runs again."""
        return False

    # --- surroundings ---

    def _files(self, image, resources):
        if self.NAVIGATION:
            resources.load_navigation()
        for name, data in resources.entries.items():
            self.process.add_file("\\disc on chip\\" + name, data)
        toc = ce.Directory(image.blob, image.start)
        for name, row in toc.entries(ce.FILE):
            name = name.decode("ascii")
            if name in CORE_FONTS:
                size, stored, _, pointer = row[3:]
                if not 0 < size == stored < 8 << 20:
                    raise GuestError("font storage " + name)
                self.process.add_file("Windows\\" + name, toc.take(pointer, size))
        if self.NAVIGATION:
            self._navigation_files(image, resources.entries)

    def _navigation_files(self, image, entries):
        add, assets = self.process.add_file, "\\disc on chip\\rdata\\"
        for name in ce.NAVIGATION_RESOURCES:
            add("\\HDD\\ScreenData\\Navi\\" + name, entries[name])
        for name, data in entries.items():
            if name.endswith(".N3D"):
                add(assets + name, data)
        found = set()
        for name, start, size in ce.manifest(image.blob, image.origin):
            name = name.lower()
            if name in NAVI_ASSETS:
                ce.check(0 < size < 1 << 20, "Navi asset range")
                add(assets + name, memoryview(image.blob)[start : start + size])
                found.add(name)
        ce.check(found == NAVI_ASSETS, "Navi assets")

    def _hardware(self):
        p = self.process
        self._phy = self._reserved = self._mapped = False
        self._phy2 = self._reserved2 = self._mapped2 = False
        self._log = 0
        p.devices.update(
            {
                "DTD1:": self._graphics,
                "FNT0:": self._fonts,
                "LGD1:": self._logging,
                "MBX1:": self._mailbox,
                "GSV0:": self._none,
            }
        )
        p.service("LoadKernelLibrary", self._load_library)
        p.service("QueryAPISetID", self._query_set)
        p.service("VirtualAlloc", self._reserve)
        p.hook(0xFFFFFE01 - 2 * ((PHY << 8) | 4), self._map_graphics, "map physical memory")
        if self.BANK:
            for ordinal, serve in ((6, self._physical_area), (4, self._map_bank)):
                p.hook(0xFFFFFE01 - 2 * ((PHY2 << 8) | ordinal), serve, ("Phy2", ordinal))

    def _application_line(self, status):
        p = self.process
        name = p.alloc(64)
        p.put_wide(name, LINE_SHM)
        mapping = p._mapping(NO_HANDLE, 0, 4, 0, LINE_SIZE, name)
        self.line = p._map_view(mapping, 2, 0, 0, LINE_SIZE)
        p.free(name)
        self.set_sources(status)

    def set_sources(self, status):
        """Publish the current source selections in the application line's shared memory."""
        if 8 + 4 * len(status) > LINE_SIZE:
            raise ValueError("too many applications for the application line")
        pairs = b"".join(struct.pack("<HH", key, value) for key, value in status.items())
        self.process.put(
            self.line, (struct.pack("<II", LINE_SIZE - 4, 0) + pairs).ljust(LINE_SIZE, b"\0")
        )

    def _load_library(self, name, *_):
        library = self.process.wide(name)
        if library == "PhysicalMemory2.dll" and self.BANK:
            self._phy2 = True
            return PHY2
        if library != "PhysicalMemory.dll":
            raise GuestError("unknown kernel library " + library)
        self._phy = True
        return PHY

    def _query_set(self, tag, *_):
        if self._phy2 and self.process.read(tag, 4) == b"Phy2":
            return PHY2
        if not self._phy or self.process.read(tag, 4) != b"Phy3":
            raise GuestError("unknown API set")
        return PHY

    def _reserve(self, address, size, flags, protect, *_):
        request = address, size, flags, protect
        if self._phy2 and not self._reserved2 and request == (0, self.BANK.size, 0x2000, 1):
            self._reserved2 = True
            return self.BANK.address
        if not self._phy or self._reserved or request != (0, SIZE, 0x2000, 1):
            raise GuestError(f"unserved VirtualAlloc {address:#x} {size:#x} {flags:#x}")
        self._reserved = True
        return BASE

    def _map_graphics(self, virtual, physical, size, *_):
        if not self._reserved or self._mapped or (virtual, physical, size) != (BASE, BASE, SIZE):
            raise GuestError("unexpected graphics mapping")
        self.process.map(BASE, SIZE)
        self._mapped = True
        return BASE

    def _physical_area(self, out, *_):
        self.process.put(out, struct.pack("<II", BANK_BASE, self.BANK.capacity))
        return 1

    def _map_bank(self, virtual, physical, size, mode, *_):
        bank = self.BANK
        wanted = (bank.address, BANK_BASE + bank.offset, bank.size, 1)
        if not self._reserved2 or self._mapped2 or (virtual, physical, size, mode) != wanted:
            raise GuestError("unexpected bank mapping")
        self.process.map(bank.address, bank.size)
        self._mapped2 = True
        return bank.address

    def _bad_read(self, start, size, *_):
        """IsBadReadPtr, for a program that asks."""
        if not size:
            return 0
        if start < 4096 or start + size > 1 << 32:
            return 1
        try:
            for address in (*range(start, start + size, 4096), start + size - 1):
                self.process.read(address, 1)
        except GuestError:
            return 1
        return 0

    def _graphics(self, code, ib, il, ob, ol):
        p = self.process
        if code == INFO and ol == 128:
            p.fill(ob, 0, ol)
            for offset, value in ((0, 3), (28, BASE), (32, SIZE), (60, 8), (64, 8)):
                p.put32(ob + offset, value)
        elif code == MEMORY and ol == 8:
            p.put(ob, struct.pack("<II", BASE, SIZE))
        elif (code, il, ol) == (REGISTER, 4, 4) and p.u32(ib) == 0x176:
            p.put32(ob, 0)  # the one register query seen
        elif (code, il, ol) in ((SUBMIT, 340, 4), (ALPHA, 20, 4)):
            p.fill(ob, 0, ol)
            self.submissions += code == SUBMIT
            if self.display:
                self.display(p, code, ib, il)
        elif ACKNOWLEDGED.get(code) == ol:
            if ol:
                p.fill(ob, 0, ol)
        else:
            raise GuestError(f"unknown graphics request {code:#x}, {il} in, {ol} out")

    def _fonts(self, code, ib, il, ob, ol):
        if (code, il, ol) not in FONT_REQUESTS:
            raise GuestError(f"unknown font request {code:#x}, {il} in, {ol} out")
        # FNT_IOControl takes the same arguments after its open context.
        raise Tail(self.process.modules["fontengine.dll"].address(19), self.font_context)

    def _logging(self, code, ib, il, ob, ol):
        # NStandardLib asks for a log identifier; nothing is logged here.
        if code or ol != 4:
            raise GuestError(f"unknown log request {code:#x}")
        self._log += 1
        self.process.put32(ob, self._log)

    def _mailbox(self, code, ib, il, ob, ol):
        if (code, il, ol) != (0x26, 8, 0):
            raise GuestError(f"unknown mailbox request {code:#x}")

    def _none(self, code, *_):
        raise GuestError(f"unexpected request {code:#x}")

    # --- boot ---

    def _expect(self, address, value, what):
        if self.process.u32(address) != value:
            raise GuestError(f"unexpected {what}: {self.process.u32(address):#x}, not {value:#x}")

    def _initialize_graphics(self, initialize, initializer):
        """NGraphicsInitializer::Initialize, on the host's thread. A display profile whose
        initialiser waits for driver threads runs it as a thread of the program instead."""
        return self.process.call(initialize, initializer)

    def _open_graphics(self):
        """NGraphicsInitializer, which one boot process of the unit runs for all others."""
        p = self.process
        graphics = p.modules["graphicslib.dll"]
        initializer = p.alloc(512)
        try:
            construct, initialize = (graphics.address(name) for name in GRAPHICS_BOOT)
        except KeyError as error:
            raise GuestError(f"graphicslib.dll does not export {error.args[0]}") from None
        if p.call(construct, initializer) != initializer:
            raise GuestError("graphics initializer")
        if self._initialize_graphics(initialize, initializer) != 1 or not self._mapped:
            raise GuestError("graphics initialisation failed")

    def _open_drivers(self):
        """The boot process that owns graphics, and the device manager that opens fonts."""
        self._open_graphics()
        p = self.process
        fonts = p.modules["fontengine.dll"]
        device = p.call(fonts.address(20), 0)
        self.font_context = p.call(fonts.address(21), device, 0xC0000000, 0)
        if not device or not self.font_context:
            raise GuestError("font driver did not open")

    def _boot(self):
        p = self.process
        # The other boot processes own these, so one signal reaches every waiter.
        for name in BOOT_EVENTS:
            p.create_event(name, manual=True)
        p.boot()
        self.peer.open()
        self.monitor, self.sub_cpu_requests = Monitor(p), SubCPU(p)
        self._backup()
        self._peers()
        self._open_drivers()
        for name in BOOT_EVENTS:
            p.run(until=lambda event=p.named[name]: p.main.waits == (event,))
            p.signal(name)
        p.run(until=lambda: p.named.get("ProcessQuitEvent") in p.main.waits)

        # The message handler the main loop is waiting in.
        self.handler = p.main.reg[8]
        self.ready = p.u32(self.handler + 8)
        self._objects()
        self.inbox = p.named[self.SERVER]
        self.client, self.event = p.alloc(512), p.alloc(24)
        library, ordinal = self.IPI
        if p.call(p.modules[library].address(ordinal), self.client) != self.client:
            raise GuestError("IPI client")
        self._client(1)
        if self._client(20) or p.u32(self.client + 300) != self.inbox:
            raise GuestError("IPI client is not connected")
        self.make_key = p.modules["ndevicelib.dll"].address(406)
        p.run()
        painters = [t for t in p.threads if not t.done and t.arg and p.u32(t.arg) == PAINTER_VTABLE]
        if len(painters) != 1:
            raise GuestError("painter thread")
        self.painter = painters[0]

    # --- peer messages ---

    def _client(self, slot, *args):
        p = self.process
        method = p.u32(p.u32(self.client) + 4 * slot)
        return p.call(method, self.client, *args)

    def post(self, slot, *args):
        """Queue one message through the program's own IPI client, without waiting."""
        status = self._client(slot, *args)
        if status:
            raise GuestError(f"IPI slot {slot} returned {status}")
        self.process.run()

    def send(self, slot, *args):
        """Post one message and let the program handle it."""
        self.post(slot, *args)
        self.process.run(until=self._handled)

    def command(self, code, payload=b"", arg=0, a=0, b=0):
        p = self.process
        ptr = p.alloc(len(payload)) if payload else 0
        try:
            if payload:
                p.put(ptr, payload)
            self.send(SCREEN_COMMAND, code, arg, a, b, len(payload), ptr)
        finally:
            if ptr:
                p.free(ptr)

    def _handled(self):
        """The server has passed the message on and the main loop waits for the next."""
        p = self.process
        return bool(
            p.main.block
            and p.main.waits
            and not p.objects[self.inbox].set
            and not p.objects[self.ready].set
            # A device reply that has not woken the main loop yet.
            and not any(getattr(p.objects.get(h), "set", False) for h in p.main.waits)
            and not any(mailbox.pending for mailbox in p.mailboxes)
        )

    def _settle(self, tick=False):
        """Bring the program to rest, answering its requests to HMI Manager on the way."""
        # Serve requests from a completed input before the next refresh. Otherwise
        # the painter can render the previous screen a second time.
        tick = self.peer.dispatch() or tick
        for _ in range(8):
            self._rest(tick)
            if not self.peer.dispatch() and not self._service():
                return
            tick = True
        raise GuestError("HMI Manager requests do not end")

    def _rest(self, tick):
        """Move virtual time to the painter's next deadline while it has work queued."""
        p = self.process
        for _ in range(64):
            p.run()
            if not (tick or p.u32(self.painter.arg + 380) or p.u32(self.painter.arg + 408)):
                return
            deadline = self.painter.block and self.painter.block[1]
            if not deadline or deadline <= p.now:
                raise GuestError("the painter has work and no deadline")
            p.now, tick = deadline, False
        raise GuestError("the painter does not come to rest")

    # --- device events ---

    def device_event(self, size, ordinal, *args):
        """Post an event that the unit's own device library builds. The program frees it."""
        p = self.process
        event = p.alloc(size)
        if p.call(p.modules["ndevicelib.dll"].address(ordinal), event, *args) != event:
            raise GuestError("device event")
        p.call(p.modules["neventbaselib.dll"].address(270), self.handler, event)
        p.run()
        p.run(until=self._handled)

    def _sub_cpu(self, code, data):
        """Post a sub CPU event to the program."""
        p = self.process
        raw = struct.pack("<4I", 0, code, 0, len(data)) + bytes(data)
        data_ptr = p.alloc(len(raw))
        p.put(data_ptr, raw)
        try:
            self.device_event(36, 464, data_ptr, len(raw))
        finally:
            p.free(data_ptr)

    # --- the unit's controls ---

    def key(self, code):
        """Press and release through the key event built by the unit's own device library.

        While the display is off, a key only switches it on again. `target` is the screen
        of another application if this key selected one."""
        self.peer.target = None
        if self.sleeping:
            self.sleeping = False
            return
        self._press(code)
        self._settle(tick=True)

    def _press(self, code):
        for value in (code, 0):
            if self.process.call(self.make_key, self.event, value) != self.event:
                raise GuestError("key event")
            self.post(KEY_EVENT, self.event)  # the release must not wait for the press
        self.process.run(until=self._handled)

    def tick(self, elapsed_ms, now=None):
        """Let guest time pass. `now` sets the wall clock the guest reads."""
        p = self.process
        if now:
            p.clock = now, p.now
        p.advance(elapsed_ms)
        self._settle()

    def show(self, route):
        """Ask for a screen. Another program's route takes this one off the display."""
        self.send(CHANGE_SCREEN, 1, route, 0, 0, 0, 0, 0)
        self._settle()

    # --- read-only state ---

    @property
    def frame(self):
        return getattr(self.display, "frame", None)

    @property
    def shown(self):
        """What the monitor displays: `frame`, unless the program's monitor adds a picture."""
        return self.frame

    @property
    def target(self):
        return self.peer.target

    @property
    def keys_seen(self):
        return self.process.u32(self.keys + 92)
