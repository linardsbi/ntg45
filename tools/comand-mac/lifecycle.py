"""The current COMPASS.EXE: one loop that the program runs from its start to its exit.

It opens the three boot events one at a time, empties its message queue, then says it is ready by
setting `CompassReady`. Input before that is dropped. `ProcessQuitEvent` or `WM_QUIT` end it with
status 0, a failed call with status 1; either way it closes what it opened and ends its own
process. The headless program is this loop alone. The graphical one adds the screen routines of
`instrument.py`.

`strict=False` rebuilds the first program with this loop, for its saved discs. It took input that
arrived while the last startup event was still closed, left a half-opened window behind and
ignored a failed EventModify.
"""

from functools import cache
from struct import pack

import dial_sample as d
import instrument
import pe
from process import CURRENT_PROCESS, TIMED_OUT
from unit import BOOT_EVENTS

QUIT, READY = "ProcessQuitEvent", "CompassReady"
# MsgWaitForMultipleObjectsEx: every kind of input, including what is already queued.
WAKE_MASK, INPUT_AVAILABLE = 0x7F, 4
CALLS = (
    "CreateFileMappingW",
    "MapViewOfFile",
    "UnmapViewOfFile",
    "CreateEventW",
    "EventModify",
    "CloseHandle",
    "MsgWaitForMultipleObjectsEx",
    "PeekMessageW",
    "TerminateProcess",
)
# Stack slots in bytes, after the 16-byte home area and two stacked arguments. The two wait
# handles are adjacent: quit first, so that it wins over queued input, then the startup event.
QUIT_H, GATE_H, READY_H, MAP_H, NEXT_GATE, CODE, MSG, FRAME = 24, 28, 32, 36, 40, 44, 48, 80


def _store(register, at):  # mov.l Rm,@(at,r15)
    return 0x1F00 | register << 4 | at // 4


def _fetch(register, at):  # mov.l @(at,r15),Rn
    return 0x50F0 | register << 8 | at // 4


def _drain(call):
    """Drop what was queued before the program is ready, unless it ends the program. The quit
    event is looked at before each message, so a stream of them cannot hold it back."""
    BT, BF, BRA, NOP = 0x8900, 0x8B00, 0xA000, 0x0009
    return [
        "drain",
        0x65F3,  # mov r15,r5
        0x7500 | QUIT_H,  # add #24,r5
        *call("MsgWaitForMultipleObjectsEx", 1, None, 0, WAKE_MASK, INPUT_AVAILABLE),
        0x2008,  # tst r0,r0
        (BT, "quit"),
        0x8801,  # cmp/eq #1,r0: a message
        (BF, "drained"),
        0x64F3,  # mov r15,r4
        0x7400 | MSG,  # add #48,r4
        *call("PeekMessageW", None, 0, 0, 0, 1),  # PM_REMOVE
        0x2008,
        (BT, "drain"),
        _fetch(1, MSG + 4),  # message
        d.load(2, d.WM_QUIT),
        0x3120,  # cmp/eq r2,r1
        (BT, "quit"),
        (BRA, "drain"),
        NOP,
        "drained",
        d.load(1, TIMED_OUT),
        0x3010,  # cmp/eq r1,r0
        (BF, "fail"),
    ]


def _loop(call, slot, routines, mapping, changed, quit_name, ready_name, gates, strict):
    """r8 = view, r9 = DialChanged, r10 = canvas or zero. The screen routines use r11 to r14,
    so the loop keeps nothing there across a call to one."""
    BT, BF, BRA, NOP = 0x8900, 0x8B00, 0xA000, 0x0009
    zero = d.load(0, 0)
    checked = [0x2008, (BT, "fail")] if strict else []  # tst r0,r0

    def jump(name):
        return [(0, routines[name]), 0x400B, NOP]  # jsr @r0

    def close(at):
        skip = f"closed{at}"
        return [_fetch(4, at), 0x2448, (BT, skip), *call("CloseHandle"), skip]  # tst r4,r4

    screen = bool(routines)
    return [
        0x7FB0,  # add #-80,r15
        zero,
        *(_store(0, at) for at in (QUIT_H, GATE_H, READY_H, MAP_H)),
        d.load(8, 0),
        d.load(9, 0),
        d.load(10, 0),
        *call("CreateFileMappingW", -1, 0, 4, 0, 8, mapping),
        0x2008,  # tst r0,r0
        (BT, "fail"),
        _store(0, MAP_H),
        *call("MapViewOfFile", "r0", 2, 0, 0, 0),
        0x2008,
        (BT, "fail"),
        0x6803,  # mov r0,r8
        *call("CreateEventW", 0, 0, 0, changed),
        0x2008,
        (BT, "fail"),
        0x6903,  # mov r0,r9
        *call("CreateEventW", 0, 1, 0, quit_name),
        0x2008,
        (BT, "fail"),
        _store(0, QUIT_H),
        *call("CreateEventW", 0, 1, 0, ready_name),
        0x2008,
        (BT, "fail"),
        _store(0, READY_H),
        (1, gates),
        _store(1, NEXT_GATE),
        "gate",  # open the next startup event, or say that we are ready
        _fetch(1, NEXT_GATE),
        0x6716,  # mov.l @r1+,r7: its name
        _store(1, NEXT_GATE),
        0x2778,  # tst r7,r7
        (BT, "ready"),
        *call("CreateEventW", 0, 1, 0, None),
        0x2008,
        (BT, "fail"),
        _store(0, GATE_H),
        (BRA, "wait"),
        NOP,
        "ready",
        *(_drain(call) if strict else []),
        _fetch(4, READY_H),
        *call("EventModify", None, 3),
        *checked,
        (BRA, "wait"),
        NOP,
        "quit",
        (BRA, "leave"),
        zero,
        "fail",
        d.load(0, 1),
        "leave",
        _store(0, CODE),
        _fetch(4, READY_H),
        0x2448,  # tst r4,r4
        (BT, "unready"),
        *call("EventModify", None, 2),
        *([0x2008, (BF, "unready"), d.load(1, 1), _store(1, CODE)] if strict else []),
        "unready",
        *(jump("close") if screen else []),
        *close(GATE_H),
        *close(READY_H),
        *close(QUIT_H),
        0x2998,  # tst r9,r9
        (BT, "no event"),
        *call("CloseHandle", "r9"),
        "no event",
        0x2888,  # tst r8,r8
        (BT, "no view"),
        *call("UnmapViewOfFile", "r8"),
        "no view",
        *close(MAP_H),
        "end",
        _fetch(5, CODE),
        *call("TerminateProcess", CURRENT_PROCESS, None),
        (BRA, "end"),  # it does not return; do not run on into the literals
        NOP,
        "wait",  # on the quit event, a startup event if one is open, and messages
        _fetch(1, GATE_H),
        0x2118,  # tst r1,r1
        0x0129,  # movt r1
        d.load(4, 2),
        0x3418,  # sub r1,r4
        0x6C43,  # mov r4,r12
        0x65F3,  # mov r15,r5
        0x7500 | QUIT_H,  # add #24,r5
        *call("MsgWaitForMultipleObjectsEx", None, None, -1, WAKE_MASK, INPUT_AVAILABLE),
        0x30C0,  # cmp/eq r12,r0: a message
        (BT, "message"),
        0x2008,
        (BT, "quit"),
        0x8801,  # cmp/eq #1,r0: the startup event
        (BF, "fail"),
        _fetch(4, GATE_H),
        *call("CloseHandle"),
        zero,
        _store(0, GATE_H),
        (BRA, "gate"),
        NOP,
        "message",
        0x64F3,  # mov r15,r4
        0x7400 | MSG,  # add #48,r4
        *call("PeekMessageW", None, 0, 0, 0, 1),  # PM_REMOVE, one message
        0x2008,
        (BT, "wait"),
        _fetch(1, MSG + 4),  # message
        _fetch(0, MSG + 8),  # wParam
        d.load(2, d.WM_QUIT),
        0x3120,  # cmp/eq r2,r1
        (BT, "quit"),
        _fetch(2, GATE_H),
        0x2228,  # tst r2,r2
        (BF, "wait"),  # not ready yet: drop it
        *([(2, instrument.SHOW), 0x3120, (BT, "open")] if screen else []),
        (2, d.WM_APP),
        0x3120,
        (BT, "course"),
        (2, d.WM_KEYDOWN),
        0x3120,
        (BF, "wait"),
        d.load(4, -1),
        0x8800 | d.VK_LEFT,  # cmp/eq #imm,r0
        (BT, "turn"),
        d.load(4, 1),
        0x8800 | d.VK_RIGHT,
        (BF, "wait"),
        "turn",
        *call("DialStep", None, "r8"),
        *call("EventModify", "r9", 3),
        *([0x2008, (BF, "changed"), (BRA, "fail"), NOP] if strict else [(BRA, "changed"), NOP]),
        "course",
        (2, 3600),
        0x3022,  # cmp/hs r2,r0: refuse a bearing outside 0..3599
        (BT, "wait"),
        (1, slot("DialHeading")),
        0x6112,  # mov.l @r1,r1
        0x2102,  # mov.l r0,@r1
        "changed",
        *(
            [0x2AA8, (BT, "wait"), *jump("draw")]  # tst r10,r10: draw once the window is open
            if screen
            else []
        ),
        (BRA, "wait"),
        NOP,
        *(
            [
                "open",
                0x2AA8,
                (BF, "wait"),
                *jump("open"),
                0x2008,
                (BF, "opened"),
                (BRA, "fail"),  # too far for a conditional branch
                NOP,
                "opened",
                *jump("draw"),
                (BRA, "wait"),
                NOP,
            ]
            if screen
            else []
        ),
    ]


def _routines(call, slot, palette, shapes, vectors, digits, strict):
    """The screen parts as functions; open answers 0 if the window does not open."""
    BT, BRA, NOP = 0x8900, 0xA000, 0x0009

    def function(*body):
        # Save pr and keep 24 bytes for the callees' arguments.
        return [0x4F22, 0x7F00 | -24 & 255, *body, 0x7F00 | 24, 0x4F26, 0x000B, NOP]

    failures = ("no window", "no show", "no canvas") if strict else ("failed",)
    return {
        "open": function(
            *instrument.open_window(call, palette, *failures),
            (BRA, "done"),
            d.load(0, 1),
            *(instrument.close_window(call) if strict else []),  # the steps that were done
            "failed",
            d.load(0, 0),
            "done",
        ),
        "draw": function(*instrument.draw_frame(call, slot, shapes, vectors, digits)),
        "close": function(
            0x2AA8,  # tst r10,r10
            (BT, "closed"),
            *instrument.release_window(call),
            "closed",
        ),
    }


@cache
def exe(graphical=False, strict=True):
    """COMPASS.EXE. The only addresses in it are those of its own sections and import slots."""
    data = bytearray()
    data_rva = instrument.CONSTANTS - d.EXE_BASE if graphical else 0x3000

    def add(blob):
        at = d.EXE_BASE + data_rva + len(data)
        data.extend(blob + bytes(-len(blob) % 4))
        return at

    def text(name):
        return add((name + "\0").encode("utf-16le"))

    mapping, changed, quit_name, ready_name = map(
        text, ("DialHeading", "DialChanged", QUIT, READY)
    )
    gates = add(pack(f"<{len(BOOT_EVENTS) + 1}I", *map(text, BOOT_EVENTS), 0))
    art = instrument.art(add) if graphical else None

    core = {name: d.ORDINALS[name] for name in CALLS}
    libraries = [(d.CORE, list(core.values())), (d.DLL, ["DialStep", "DialHeading"])]
    if graphical:
        libraries.append((instrument.GFX, list(instrument.SYMBOLS.values())))
    imports, slots = pe.import_table(0x2000, libraries)
    slot = instrument.slot_table(slots, core)
    call = d.caller(slot)

    # Routines and loop are assembled apart, each with its own literals.
    code, routines = b"", {}
    for name, body in (_routines(call, slot, *art, strict) if graphical else {}).items():
        routines[name] = d.EXE_BASE + 0x1000 + len(code)
        code += d.assemble(body)[0]
    entry = 0x1000 + len(code)
    loop = _loop(call, slot, routines, mapping, changed, quit_name, ready_name, gates, strict)
    code += d.assemble(loop)[0]

    sections = [(b".text", 0x1000, code, pe.CODE), (b".idata", 0x2000, imports, pe.DATA)]
    if graphical:
        rva = instrument.WINDOW - d.EXE_BASE
        sections.append((b".data", rva, bytes(instrument.DATA_SIZE), pe.DATA))
    sections.append((b".rdata", data_rva, bytes(data), pe.RDATA))
    directories = {pe.IMPORTS: (0x2000, 20 * (len(libraries) + 1))}
    return pe.write(d.EXE_BASE, entry, sections, directories, dll=False)
