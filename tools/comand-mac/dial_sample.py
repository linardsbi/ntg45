"""Our compass control for the non-bootable test disc: COMPASS.EXE and DIAL.DLL, Windows CE, SH-4.

COMPASS.EXE runs its own loop from start to exit (`lifecycle.py`): it takes controller keys
and turns DIAL.DLL, whose DialStep export takes one step (-1 or +1) and a pointer to an
eight-byte record. Bearings and signed steps are in tenths of a degree. The record is shared
as the mapping "DialHeading", and the event "DialChanged" is set after every turn. The
programs built here in this module are the earlier ones, kept so that saved discs stay readable.

The graphical variant of COMPASS.EXE in `instrument.py` also draws the heading on request.
The interpreter and OS live outside both files. The XIP variant of the disc holds the same two
programs as module records in one CE ROM region, COMPASS.ROM. "XIP" is that record layout only:
our loader copies each section to its address and nothing executes from the region itself.
"""

import struct
import subprocess
from contextlib import redirect_stdout
from datetime import datetime
from functools import cache
from io import BytesIO, StringIO
from types import SimpleNamespace
from typing import NamedTuple

import ce
import machine
import pe
from disc import Disc, synthetic
from process import RETURN, Process, Tail
from unit import BOOT_EVENTS

EXE, DLL, CORE = "compass.exe", "dial.dll", "coredll.dll"
# Ordinals of the ECE 13/22.00 coredll, checked by name against the DVD before linking.
ORDINALS = {
    "ExitThread": 6,
    "EventModify": 494,
    "CreateEventW": 495,
    "CreateFileMappingW": 548,
    "MapViewOfFile": 549,
    "GetMessageW": 861,
    "memcpy": 1044,
    "MsgWaitForMultipleObjectsEx": 871,
    "PeekMessageW": 864,
    "TerminateProcess": 544,
    "CloseHandle": 553,
    "UnmapViewOfFile": 550,
}
EXE_BASE, DLL_BASE = 0x10000, 0x42000000
# Away from the preferred address, so building the ROM region applies real fixups.
ROM_DLL_BASE = 0x43210000
REGION = "COMPASS.ROM"
STATE, VK_LEFT, VK_RIGHT = 0x3000, 0x25, 0x27
WM_QUIT, WM_KEYDOWN, WM_APP = 0x12, 0x100, 0x8000


def assemble(source):
    """SH-4 little endian. Items are opcodes, "labels", (branch, "label") and (register,
    literal) loads from a pool after the code. Returns the bytes and {literal: offset}."""
    labels, items = {}, []
    for item in source:
        if isinstance(item, str):
            labels[item] = len(items)
        else:
            items.append(item)
    pool = len(items) * 2 + 3 & ~3
    literals, words = {}, []
    for i, item in enumerate(items):
        if not isinstance(item, tuple):
            word = item
        elif isinstance(item[1], str):
            op, target = item
            mask = 0xFFF if op == 0xA000 else 0xFF
            distance = labels[target] - i - 2
            if not -(mask // 2) - 1 <= distance <= mask // 2:
                raise ValueError(f"branch to {target} is out of reach")
            word = op | distance & mask
        else:
            register, value = item
            at = literals.setdefault(value & 0xFFFFFFFF, pool + 4 * len(literals))
            # mov.l @(disp,PC) counts up to 255 words on from the aligned PC.
            distance = (at - ((2 * i + 4) & ~3)) // 4
            if distance > 0xFF:
                raise ValueError(f"literal {value:#x} is out of reach")
            word = 0xD000 | register << 8 | distance
        words.append(word)
    words += [0x0009] * (pool // 2 - len(words))
    code = struct.pack(f"<{len(words)}H{len(literals)}I", *words, *literals)
    return code, literals


def load(register, value):
    """A register named "rN" is copied; a number is loaded."""
    if isinstance(value, str):
        return 0x6003 | register << 8 | int(value[1:]) << 4
    return 0xE000 | register << 8 | value & 255 if -128 <= value < 128 else (register, value)


def caller(slot):
    """A call through the import slot that `slot` names. `this` or the first argument goes in
    r4; None leaves a register as it is. Arguments from the fifth follow the 16-byte home area
    on the stack."""

    def call(target, *args):
        ops = [load(4 + i, value) for i, value in enumerate(args[:4]) if value is not None]
        for i, value in enumerate(args[4:], 4):
            ops += [load(0, value), 0x1F00 | i]
        return ops + [(0, slot(target)), 0x6002, 0x400B, 0x0009]  # load the slot, jsr @r0, nop

    return call


def _code(step, state, iat):
    """DialStep. It is called as a DLL export, never as a system entry point."""
    return assemble(
        [
            0x4F22,  # sts.l pr,@-r15
            0x7FF0,  # add #-16,r15
            (1, step),
            0x0147,  # mul.l r4,r1
            0x011A,  # sts macl,r1
            (2, state),
            (3, 3600),
            0x6022,  # mov.l @r2,r0
            0x301C,  # add r1,r0
            0x4011,  # cmp/pz r0
            0x8900,  # bt nonnegative
            0x303C,  # add r3,r0
            0x3033,  # nonnegative: cmp/ge r3,r0
            0x8B00,  # bf wrapped
            0x3038,  # sub r3,r0
            0x2202,  # wrapped: mov.l r0,@r2
            0x1211,  # mov.l r1,@(4,r2)
            0x6453,  # mov r5,r4
            0x6523,  # mov r2,r5
            (0, iat),
            0x6002,  # mov.l @r0,r0
            0x400B,  # jsr @r0  (memcpy)
            0xE608,  #  mov #8,r6
            0x6002,  # mov.l @r0,r0
            0x7F10,  # add #16,r15
            0x4F26,  # lds.l @r15+,pr
            0x000B,  # rts
            0x0009,  #  nop
        ]
    )


def _dll(step):
    imports, slots = pe.import_table(0x3010, [(CORE, [ORDINALS["memcpy"]])])
    iat = DLL_BASE + slots[CORE, ORDINALS["memcpy"]]
    code, literals = _code(step, DLL_BASE + STATE, iat)
    exports = pe.export_table(0x2000, DLL, {"DialStep": 0x1000, "DialHeading": STATE})
    fixups = pe.relocation_table([0x1000 + literals[v] for v in (DLL_BASE + STATE, iat)])
    data = bytes(16) + imports
    return pe.write(
        DLL_BASE,
        0,
        [
            (b".text", 0x1000, code, pe.CODE),
            (b".rdata", 0x2000, exports, pe.RDATA),
            (b".data", STATE, data, pe.DATA),
            (b".reloc", 0x4000, fixups, pe.DISCARD),
        ],
        {
            pe.EXPORTS: (0x2000, len(exports)),
            pe.IMPORTS: (0x3010, 40),
            pe.RELOCATIONS: (0x4000, len(fixups)),
        },
        dll=True,
    )


@cache
def _exe():
    core = ["CreateFileMappingW", "MapViewOfFile", "CreateEventW", "EventModify", "GetMessageW"]
    core = {name: ORDINALS[name] for name in core + ["ExitThread"]}
    libraries = [(CORE, list(core.values())), (DLL, ["DialStep", "DialHeading"])]
    imports, slots = pe.import_table(0x2000, libraries)
    text = ["DialHeading", "DialChanged"]
    strings = b"".join((s + "\0").encode("utf-16le") for s in text)
    mapping, event = EXE_BASE + 0x3000, EXE_BASE + 0x3000 + 2 * (len(text[0]) + 1)

    def slot(name):
        return EXE_BASE + slots[(CORE, core[name]) if name in core else (DLL, name)]

    call = caller(slot)

    code, _ = assemble(
        [
            0x4F22,  # sts.l pr,@-r15
            0x7FC8,  # add #-56,r15: 16 for callees, 8 for arguments, the MSG at 24
            load(0, 8),
            0x1F04,  # mov.l r0,@(16,r15): size
            (0, mapping),
            0x1F05,  # mov.l r0,@(20,r15): name
            load(4, -1),
            load(5, 0),
            load(6, 4),  # PAGE_READWRITE
            load(7, 0),
            *call("CreateFileMappingW"),
            0x2008,  # tst r0,r0
            (0x8900, "fail"),
            0x6403,  # mov r0,r4
            load(0, 0),
            0x1F04,
            load(5, 2),  # FILE_MAP_WRITE
            load(6, 0),
            load(7, 0),
            *call("MapViewOfFile"),
            0x2008,
            (0x8900, "fail"),
            0x6803,  # mov r0,r8: view
            load(4, 0),
            load(5, 0),  # auto reset
            load(6, 0),
            (7, event),
            *call("CreateEventW"),
            0x2008,
            (0x8900, "fail"),
            0x6903,  # mov r0,r9: event
            "loop",
            0x64F3,  # mov r15,r4
            0x7418,  # add #24,r4
            load(5, 0),
            load(6, 0),
            load(7, 0),
            *call("GetMessageW"),
            0x4015,  # cmp/pl r0
            (0x8B00, "quit"),  # bf
            0x51F7,  # mov.l @(28,r15),r1: message
            0x50F8,  # mov.l @(32,r15),r0: wParam
            (2, WM_APP),
            0x3120,  # cmp/eq r2,r1
            (0x8900, "set"),
            (2, WM_KEYDOWN),
            0x3120,
            (0x8B00, "loop"),
            load(4, -1),
            0x8800 | VK_LEFT,  # cmp/eq #imm,r0
            (0x8900, "turn"),
            load(4, 1),
            0x8800 | VK_RIGHT,
            (0x8B00, "loop"),
            "turn",
            0x6583,  # mov r8,r5
            *call("DialStep"),
            0x6493,  # mov r9,r4
            load(5, 3),  # EVENT_SET
            *call("EventModify"),
            (0xA000, "loop"),  # bra
            0x0009,
            "set",
            (1, slot("DialHeading")),
            0x6112,  # mov.l @r1,r1
            0x2102,  # mov.l r0,@r1
            (0xA000, "loop"),
            0x0009,
            "fail",
            (0xA000, "exit"),
            load(4, 1),  #  delay slot
            "quit",
            load(4, 0),
            "exit",
            *call("ExitThread"),
        ]
    )
    return pe.write(
        EXE_BASE,
        0x1000,
        [
            (b".text", 0x1000, code, pe.CODE),
            (b".idata", 0x2000, imports, pe.DATA),
            (b".rdata", 0x3000, strings, pe.RDATA),
        ],
        {pe.IMPORTS: (0x2000, 60)},
        dll=False,
    )


def build(
    step=150,
    graphical=False,
    xip=False,
    ordinal=False,
    placed=True,
    handshake=True,
    strict=True,
):
    """The files by their names on the disc. Only DIAL.DLL depends on the step.

    `handshake=False` is the earlier program, which the host could only post to, and
    `strict=False` the first one with a handshake (see `lifecycle.py`). `ordinal` and
    `placed=False` are options of earlier builds alone: GraphicsLib linked by number, and a ROM
    region whose load words were zero.
    """
    if handshake:
        if ordinal or not placed:
            raise ValueError("A program with a handshake has one form")
        import lifecycle

        program = lifecycle.exe(graphical, strict)
    elif graphical:
        import instrument

        program = instrument.exe(ordinal)
    else:
        program = _exe()
    if not xip:
        return {"COMPASS.EXE": program, "DIAL.DLL": _dll(step)}
    modules = [pe.Module(program, EXE), pe.Module(_dll(step), DLL, ROM_DLL_BASE)]
    return {REGION: pe.rom(modules, placed).emit()}


VARIANTS = [
    (step, graphical, xip)
    for xip in (False, True)
    for graphical in (False, True)
    for step in (150, 100)
]
# Saved discs of the earlier builds stay readable. The arguments of `build` for each: the first
# programs with a handshake, those without one, graphical ones linked by number, and ROM regions
# with zero load words.
LENIENT_VARIANTS = [(*v, False, True, True, False) for v in VARIANTS]
EARLIER_VARIANTS = [(*v, False, True, False) for v in VARIANTS]
ORDINAL_VARIANTS = [(step, True, xip, True, True, False) for step, on, xip in VARIANTS if on]
UNPLACED_VARIANTS = [(*v[:4], False, False) for v in EARLIER_VARIANTS + ORDINAL_VARIANTS if v[2]]
ALL_VARIANTS = VARIANTS + LENIENT_VARIANTS + EARLIER_VARIANTS + ORDINAL_VARIANTS
ALL_VARIANTS += UNPLACED_VARIANTS


class CompassProgram(NamedTuple):
    files: dict
    step: int
    xip: bool = False
    graphical: bool = False
    handshake: bool = True  # sets CompassReady when it can take input

    def modules(self, base=None):
        """COMPASS.EXE and DIAL.DLL, loaded from the files or from the ROM region."""
        if self.xip:
            if base is not None:
                raise ValueError("The ROM region fixes the DLL address")
            region = ce.Region(self.files[REGION], 0)
            return [region.module(EXE), region.module(DLL)]
        files = {name.lower(): data for name, data in self.files.items()}
        return [pe.Module(files[EXE], EXE), pe.Module(files[DLL], DLL, base)]

    @classmethod
    def read(cls, media):
        # This second disc is a development input. Check it against our
        # complete reproducible builds before giving bytes to any loader.
        image = media.read(1 << 20)  # every build is far smaller, so more cannot match
        # Compare whole discs newest first. The matched build tells us which
        # options to use. The executable bytes come from the supplied image.
        for variant in ALL_VARIANTS:
            files = build(*variant)
            if image == synthetic(files):
                step, graphical, xip = variant[:3]
                handshake = variant[5:6] != (False,)  # `build` defaults it to True
                return cls(_payloads(image), step, xip, graphical, handshake)
        raise ValueError("Expected a compass test disc from package.py demo")


def _payloads(image):
    disc = Disc.read(BytesIO(image))
    disc.emit()
    if set(disc.files) not in ({EXE.upper(), DLL.upper()}, {REGION}):
        raise ValueError("Unexpected contents in test disc")
    return {name: image[offset : offset + size] for name, (offset, size) in disc.files.items()}


def from_disc(image):
    """Cross-check the loader's extents with an independent reader in the disc tests."""
    files = _payloads(image)
    for name, data in files.items():
        extracted = subprocess.run(
            ["bsdtar", "-xOf", "-", name], input=image, stdout=subprocess.PIPE, check=True
        ).stdout
        if data != extracted:
            raise ValueError("The two ISO readers disagree")
    return files


class Apps:
    """Our modules beside the DVD's, as one image for `Process`."""

    def __init__(self, image, modules):
        self.image, self.modules = image, {m.name: m for m in modules}
        self.directory = {**image.directory, **self.modules}
        pe.resolve(modules, self)

    def module(self, name):
        return self.modules.get(name) or self.image.module(name)


def launch(apps, raised=BOOT_EVENTS, prepare=None):
    """Start COMPASS.EXE and run it until it first waits.

    The unit's boot processes own `BOOT_EVENTS`, so they exist before any build starts. Those in
    `raised` are set already; a test can hold one back and signal it later. `prepare` gets the
    process before the program's first instruction.
    """
    p = Process(apps, EXE, "\\Storage Card\\COMPASS.EXE", datetime(2026, 1, 1))

    def exit_thread(code, *_):
        p.current.reg[0] = code
        raise Tail(RETURN, code)

    try:
        p.service("ExitThread", exit_thread)
        for name in BOOT_EVENTS:
            p.create_event(name, manual=True)
            if name in raised:
                p.signal(name)
        p.boot()
        if prepare:
            prepare(p)
        p.run()
    except BaseException:
        p.close()
        raise
    return p


class Compass:
    """COMPASS.EXE running as a process, linked to the DVD's coredll."""

    def __init__(self, image, program, base=None, raised=BOOT_EVENTS):
        core = image.module(CORE)
        if any(core.by_ord.get(n) != name for name, n in ORDINALS.items()):
            raise ValueError("Unexpected coredll export ordinals")
        modules = program.modules(base)
        self.step, self.heading = program.step, 0
        self.graphical, self._screen = program.graphical, None
        p = self.process = launch(Apps(image, modules), raised)
        try:
            if self.status is not None:
                raise machine.GuestError(f"compass program ended with {self.status}")
            if program.handshake:
                ready = p.named.get("CompassReady")
                if not ready or not p.objects[ready].set:
                    # The startup event it waits for is the second of its two wait handles.
                    waiting = p.objects[p.main.waits[-1]].name
                    raise machine.GuestError(f"compass program waits for {waiting}")
            self.record = p.objects[p.named["DialHeading"]].address
            self.changed = p.objects[p.named["DialChanged"]]
        except BaseException:
            p.close()
            raise

    @property
    def status(self):
        """How the program ended: by ending its process, or by returning from its main thread.
        None while it runs."""
        p = self.process
        if p.exit_code is not None:
            return p.exit_code
        return p.main.result if p.main.done else None

    def post(self, message, wparam=0, lparam=0):
        """Deliver one message and run the program until it waits again."""
        p = self.process
        if not p.call(p.core.address("PostThreadMessageW"), p.main.id, message, wparam, lparam):
            raise machine.GuestError("compass program takes no messages")
        p.run()

    def show(self):
        """Have the graphical program open its window and draw. Later calls do nothing."""
        if not self.graphical:
            raise ValueError("This compass program has no screen")
        if not self._screen:
            import instrument

            self._screen = instrument.Display(self.process)
            self.post(instrument.SHOW)
            if not self._screen.frame or self.status is not None:
                raise machine.GuestError("compass program drew nothing")

    @property
    def frame(self):
        """The latest 800x480 RGBA scanout, or None before `show`."""
        return self._screen.frame if self._screen else None

    def course(self, heading):
        """Give the program a measured or restored course, in tenths of a degree."""
        if not 0 <= heading < 3600:
            raise ValueError("Expected a bearing below 360 degrees")
        if heading != self.heading:
            self.post(WM_APP, heading)
            self.heading = heading

    def move(self, heading, direction):
        if direction not in (-1, 1):
            raise ValueError("Expected one detent at a time")
        # A fresh position or a measured course replaced the last manual turn.
        self.course(heading)
        self.post(WM_KEYDOWN, VK_LEFT if direction < 0 else VK_RIGHT)
        if not self.changed.set:
            raise machine.GuestError("compass program did not report the turn")
        self.changed.set = False
        self.heading, _ = struct.unpack("<Ii", self.process.read(self.record, 8))
        return self.heading

    def close(self):
        p = self.process
        try:
            if p.ptr and self.status is None:
                self.post(WM_QUIT)  # every build ends on it
                if self.status != 0:
                    raise machine.GuestError("compass program did not exit cleanly")
        finally:
            p.close()


def run_dll(data, turns, base=None):
    """Call DialStep alone, one detent at a time, with memcpy simulated and no DVD.

    `data` is the DLL file, or the DLL already loaded from a ROM region.
    """
    module = data if isinstance(data, ce.Module) else pe.Module(data, DLL, base)
    stub = SimpleNamespace(by_ord={ORDINALS["memcpy"]: "memcpy"})
    vm = machine.VM(SimpleNamespace(module={DLL: module, CORE: stub}.get), (DLL,))
    try:
        out = vm.alloc(8)
        records = []
        for turn in turns:
            heading = vm.invoke(module.address("DialStep"), turn, out)
            records.append(struct.unpack("<Ii", vm.read(out, 8)))
            if records[-1][0] != heading:
                raise ValueError("Guest result and compass state differ")
        return records
    finally:
        vm.close()


def lap(step):
    """One full turn across north in both directions, visiting every octant."""
    first = 450 // step
    return [-1] * first + [1] * (3600 // step + first)


def expected(turns, step, heading=0):
    records = []
    for turn in turns:
        heading = (heading + turn * step) % 3600
        records.append((heading, turn * step))
    return records


def exercise(image, resources=None, step=150):
    """Run the disc's program over one full turn and optionally feed the original Navi dialog."""
    program = CompassProgram.read(BytesIO(image))
    if program.step != step:
        raise ValueError("Unexpected test program")
    exercise_program(program, resources)


def exercise_program(program, resources):
    """Use the same loaded files as the window, without creating a second disc."""
    step = program.step
    files = program.files
    turns = lap(step)
    dll = program.modules()[1] if program.xip else files["DIAL.DLL"]
    if run_dll(dll, turns) != expected(turns, step):
        raise ValueError("Wrong direction or heading")
    print(f"DialStep  {len(turns)} detents of {step / 10:g} degrees, simulated memcpy")
    if not resources:
        return
    # PE files run at the preferred address, then another: they do not depend on the one we
    # chose. The ROM region has its one address built in.
    for base in (None,) if program.xip else (None, ROM_DLL_BASE):
        compass = Compass(resources.image, program, base)
        try:
            for turn, record in zip(turns, expected(turns, step)):
                if compass.move(compass.heading, turn) != record[0]:
                    raise ValueError("Wrong direction or heading")
        finally:
            compass.close()
    where = f"ROM, DLL at {ROM_DLL_BASE:#x}" if program.xip else "both DLL addresses"
    print(f"COMPASS.EXE  {len(turns)} keys, {where}, DVD coredll")
    if program.graphical:
        from instrument_checks import check_screen

        check_screen(resources.image, program)
        print("Instrument  drawn through the DVD's GraphicsLib, pixels match course and key")

    from navigation import Navigation

    resources.load_navigation()
    nav = Navigation(resources, host_location=True, compass_program=program)
    try:
        nav.dispatch(2)
        nav.pick(nav.panel.cursor)
        if not nav.fullscreen:
            raise ValueError("Navi did not open the compass")
        labels = []
        first = 450 // step
        marks = {first, 2 * first} | {2 * first + round(i * 450 / step) for i in range(1, 9)}
        for i, (turn, record) in enumerate(zip(turns, expected(turns, step)), 1):
            nav.body(18 if turn < 0 else 19)
            if nav.heading != record[0] or nav.u16(nav.menu + 0x586CC + 8) != record[0]:
                raise ValueError("Navi and the compass program disagree")
            if i in marks:
                labels.append(nav.translate(nav.strings[92]))
        if labels != ["NW", "N", "NE", "E", "SE", "S", "SW", "W", "NW", "N"]:
            raise ValueError(f"Unexpected compass labels {labels}")
        # A measured heading goes to Navi alone. The next turn starts from the last course.
        from location import Position

        fix = Position(-444240, 185407200, 3124, 25)
        nav.update_position(fix, 900, "True heading")
        nav.update_position(fix, 3124, "Last course")
        nav.body(19)
        if (nav.heading, nav.direction) != ((3124 + step) % 3600, "Manual"):
            raise ValueError("The turn did not start from the measured course")
        nav.dial.post(WM_QUIT)
        with redirect_stdout(StringIO()):  # the fault report under test
            nav.body(19)
        if nav.dial or nav.heading != (3124 + step) % 3600 or "failed" not in nav.direction:
            raise ValueError("A stopped program was not reported")
        print("Navi compass  " + " → ".join(labels))
    finally:
        nav.close()
