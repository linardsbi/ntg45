"""Offline media checks. Only our own test components are varied.

With the DVD's ISO, run directly, it also checks the program's own start and stop and times
the headless one."""

import io
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

import ce
import hubin
import instrument
import pe
from dial_sample import (
    DLL,
    EXE,
    ORDINALS,
    ROM_DLL_BASE,
    STATE,
    VK_RIGHT,
    WM_APP,
    WM_KEYDOWN,
    WM_QUIT,
    Apps,
    Compass,
    CompassProgram,
    assemble,
    build,
    exercise,
    expected,
    from_disc,
    lap,
    run_dll,
)
from disc import SECTOR, Disc, synthetic
from instrument_checks import (
    SIZE,
    check_ended,
    check_media,
    check_quits,
    check_retained,
    check_window_lifecycle,
    handles,
    launch_program,
    post,
    quit_by,
    report,
    workers,
)
from machine import GuestError
from package import read_inventory, rebuild, rebuild_component
from rom import COMPRESSED, Rom, regions
from unit import BOOT_EVENTS


def refused(expected_text, call):
    try:
        call()
    except ValueError as error:
        assert expected_text in str(error), f"{expected_text}: {error}"
    else:
        raise AssertionError("accepted: " + expected_text)


def check_disc():
    image = synthetic({"TEST.ROM": b"test data"})  # Non-sector-sized file exercises padding.
    record = image.index("TEST.ROM;1".encode("ascii"), 24 * SECTOR) - 33

    def refused(what, *edits):
        bad = bytearray(image)
        for at, value in edits:
            bad[at : at + len(value)] = value
        try:
            Disc.read(io.BytesIO(bad)).emit()
        except ValueError as error:
            assert what in str(error), f"{what}: {error}"
        else:
            raise AssertionError("accepted: " + what)

    joliet = image.index("TEST.ROM;1".encode("utf-16-be"), 25 * SECTOR) - 33
    long = struct.pack("<I", 3 * SECTOR) + struct.pack(">I", 3 * SECTOR)
    refused("byte orders differ", (record + 2, struct.pack("<I", 99)))
    refused("trees list different", (record + 33, b"BEST"))
    refused("file version", (record + 33 + len("TEST.ROM;"), b"2"))
    refused("trees list different", (record + 10, long))
    refused("outside the image", (record + 10, long), (joliet + 10, long))
    refused("nonzero padding", (len(image) - 1, b"x"))
    refused("differs at byte", (5 * SECTOR, b"x"))  # unclaimed metadata byte
    refused("differs at byte", (20 * SECTOR + 2, b"\x63"))  # path table against the tree
    refused("volume size", (len(image), bytes(SECTOR)))  # longer than the volume says


def check_assembler():
    """A load or branch past its field's reach is refused, not cut to the field."""
    nop, bf, bra = 0x0009, 0x8B00, 0xA000
    load = (0, 0x12345678)  # its literal follows the code, at most 255 words on
    assert assemble([load] + [nop] * 511)[0][:2] == struct.pack("<H", 0xD0FF)
    refused("out of reach", lambda: assemble([load] + [nop] * 512))

    def boundary(left, count, right):
        assemble([left] + [nop] * count + [right])
        refused("out of reach", lambda: assemble([left] + [nop] * (count + 1) + [right]))

    for branch, reach in ((bf, 128), (bra, 2048)):
        # The farthest target forward is `reach - 1` halfwords, backward `reach`.
        boundary((branch, "to"), reach, "to")
        boundary("to", reach - 2, (branch, "to"))


def check_rom():
    """The generated ROM region: rebuild, PE equivalence, timing and malformed records."""

    def timed(budget, call, data):
        start = perf_counter()
        result = call(data)
        ms = 1000 * (perf_counter() - start)
        assert ms < budget, f"{ms:.2f} ms over the {budget} ms budget"
        return result, ms

    def generate(files):
        modules = [pe.Module(files["COMPASS.EXE"], EXE)]
        modules.append(pe.Module(files["DIAL.DLL"], DLL, ROM_DLL_BASE))
        return pe.rom(modules).emit()

    def load(blob):
        region = ce.Region(blob, 0)
        return region.module(EXE), region.module(DLL)

    turns = lap(150)
    for graphical in (False, True):
        files = build(150, graphical)

        blob, generated = timed(20, generate, files)
        assert blob == generate(files) == build(150, graphical, xip=True)["COMPASS.ROM"]
        assert list(regions(blob)) == [0]
        emitted, roundtrip = timed(20, lambda data: Rom.read(data, 0).emit(), blob)
        assert emitted == blob
        loaded, loading = timed(5, load, blob)
        print(
            f"ROM region  {len(blob):,} bytes, generate {generated:.2f}, "
            f"read and emit {roundtrip:.2f}, load {loading:.2f} ms"
        )
        for module, name, base in zip(loaded, (EXE, DLL), (None, ROM_DLL_BASE)):
            built = pe.Module(files[name.upper()], name, base)
            kept = [
                section
                for header, section in zip(built.headers, built.sections)
                if not header[2] & pe.DISCARDABLE
            ]
            # Only DIAL.DLL has a section to discard: its fixups, applied at build time.
            assert module.sections == kept and len(built.sections) - len(kept) == (name == DLL)
            for field in ("base", "entry", "exports", "names", "imports"):
                assert getattr(module, field) == getattr(built, field), field
        assert run_dll(loaded[1], turns) == expected(turns, 150)
        # The DLL's load word follows the EXE's image, which the screen makes larger.
        placed = [0x90000000, 0x90009000 if graphical else 0x90005000]
        for step in (150, 100):
            new = build(step, graphical, xip=True)["COMPASS.ROM"]
            earlier = build(step, graphical, xip=True, handshake=False)["COMPASS.ROM"]
            old = build(step, graphical, xip=True, placed=False, handshake=False)["COMPASS.ROM"]
            for rom in (new, earlier):
                assert [m.load for m in Rom.read(rom, 0).modules] == placed
            assert [m.load for m in Rom.read(old, 0).modules] == [0, 0]
            assert Rom.read(old, 0).emit() == old
            changed = sum(a != b for a, b in zip(earlier, old))
            assert len(earlier) == len(old) and changed == 3

        # The DVD check takes two regions in one package and reads the same words.
        def verified(data):
            return b"".join(part for part, _ in rebuild(data, "pair"))

        assert verified(blob + blob) == blob + blob
        refused("load word", lambda pair=blob + old: verified(pair))

    blob = build(xip=True)["COMPASS.ROM"]
    rom = Rom.read(blob, 0)
    assert rom.module(DLL).e32[-1] == 9
    code, at = rom.locate(DLL, 0x1000)
    assert code.psize > code.vsize == len(code.stored())
    assert blob[at : at + code.vsize] == code.stored()
    # The header and table of contents may sit elsewhere, here in the first page's padding.
    moved = Rom.read(blob, 0)
    moved.delta = 0x800
    moved = moved.emit()
    assert moved != blob and Rom.read(moved, 0).emit() == moved
    # A rounded size would read beyond the end of this region.
    edge = Rom.read(blob, 0)
    part = edge.module(DLL).sections[0]
    part.ptr = edge.base + edge.size - part.vsize
    assert Rom.read(edge.emit(), 0).emit() == edge.emit()
    part.ptr = 0
    refused("null pointer", edge.emit)

    def reject(text, offset, data):
        bad = bytearray(blob)
        bad[offset : offset + len(data)] = data
        refused(text, lambda: Rom.read(bad, 0))

    reject("unclaimed", len(blob) - 1, b"\1")
    reject("outside", rom.delta + 84 + 20, struct.pack("<I", rom.base + rom.size - 8))
    # A full set of valid descriptors, but only the first one is inside the region.
    dll = rom.module(DLL)
    table = rom.offset(dll.objects_ptr)
    bad = bytearray(blob[:-24] + blob[table : table + 24 * len(dll.sections)])
    row = rom.delta + 84 + 32 * rom.modules.index(dll)
    struct.pack_into("<I", bad, row + 24, rom.base + rom.size - 24)
    refused("outside", lambda: Rom.read(bad, 0))
    refused("ROM boundary", lambda: ce.Region(bad, 0).module(DLL))
    reject("outside", table + 12, bytes(4))
    reject("overlap", table + 24 + 12, struct.pack("<I", code.ptr + 2))
    reject("truncated page", table + 20, struct.pack("<I", code.flags | COMPRESSED))


def check_mapped():
    """The startup's rebuild from a mapping: the file starts inside a page, and a refusal
    keeps its reason while the mapping still closes."""
    blob = build(xip=True)["COMPASS.ROM"]
    old = build(xip=True, placed=False, handshake=False)["COMPASS.ROM"]
    stray = bytearray(blob)
    stray[-1] = 1
    files = {
        "A.BIN": b"x",  # one sector, so that the next file does not start a page
        "GOOD.HB2": b"\xffopaque" + blob + b"between\0" + blob + b"after",
        "LOAD.HB2": blob + old,
        "STRAY.HB2": blob + stray,
    }
    with TemporaryDirectory() as work:
        iso = Path(work) / "test.iso"
        iso.write_bytes(synthetic(files))
        assert rebuild_component(iso, "GOOD.HB2") == files["GOOD.HB2"]
        refused("load word", lambda: rebuild_component(iso, "LOAD.HB2"))
        where = f"unclaimed nonzero byte at region offset {len(blob) - 1:#x}"
        refused(where, lambda: rebuild_component(iso, "STRAY.HB2"))
        parts = Rom.parts
        Rom.parts = lambda rom: [bytes(rom.size)]  # a writer that emits something else
        try:
            refused("differs in the CE region at 0x7", lambda: rebuild_component(iso, "GOOD.HB2"))
            # The unwritten tail must not pass through as opaque data outside the region.
            Rom.parts = lambda rom: [rom.boot]
            refused("region length", lambda: rebuild_component(iso, "GOOD.HB2"))
        finally:
            Rom.parts = parts


def package_of(*groups):
    """A handcrafted HB2 package of (type, label, bodies) groups."""
    rows = sum(len(bodies) for _, _, bodies in groups)
    at = hubin.HEADER + hubin.GROUP * len(groups) + hubin.ROW * rows
    total = sum(len(body) for _, _, bodies in groups for body in bodies)
    head = struct.pack("<16sII72x", hubin.MAGIC, len(groups), total)
    table, payload = b"", b""
    for index, (kind, label, bodies) in enumerate(groups):
        size_sum = sum(map(len, bodies))
        head += struct.pack("<II16sI276x", kind, len(bodies), label.encode(), size_sum)
        for body in bodies:
            table += struct.pack("<I12xII72s", index, at, len(body), b"FILE.BIN")
            padded = body + bytes(-len(body) % 4)
            payload += padded
            at += len(padded)
    return head + table + payload


def check_inventory():
    """The HB2 directory walk and its CE region check. Needs no DVD."""
    groups = [(2, "SIXTEEN_LETTERS_", [b"abcde", b"f"]), (6, "DEL_OLD", [b"", b""])]
    groups += [(6, "DEL_NONE", []), (4, "LAST", [b"ghij"])]
    blob = bytearray(package_of(*groups))
    # The same basename may occur in multiple folders, especially across themes.
    for index, folder in [(0, b"day/"), (3, b"night/")]:
        at = 96 + 304 * index + 32
        blob[at : at + len(folder)] = folder
    package = hubin.walk(b"before" + blob, 6)
    assert package == hubin.walk(blob)
    assert [(g.type, g.label, [e.size for e in g.entries]) for g in package.groups] == [
        (kind, label, [len(body) for body in bodies]) for kind, label, bodies in groups
    ]
    first = package.directory
    assert first == 96 + 4 * 304 + 5 * 96 and package.length == len(blob) == first + 16
    assert [g.start - first for g in package.groups] == [0, 12, 12, 12]
    assert [g.folder for g in package.groups] == ["day/", "", "", "night/"]
    refused("group table", lambda: hubin.walk(package_of()))
    refused("empty body group", lambda: hubin.walk(package_of((2, "EMPTY", []))))

    row = 96 + 4 * 304
    for what, at, value in (
        ("header", 0, b"X"),
        ("group table", 16, struct.pack("<I", 1000)),
        ("row table", 96 + 4, struct.pack("<I", 1000)),
        ("wrong total", 20, struct.pack("<I", 11)),
        ("group total", 96 + 24, struct.pack("<I", 5)),
        ("wrong group", row, struct.pack("<I", 1)),
        ("gap or overlap", row + 96 + 16, struct.pack("<I", first + 12)),
        ("outside the file", row + 20, struct.pack("<I", 0xFFFFFFF0)),
        ("group type", row + 20, bytes(4)),
        ("group type", row + 2 * 96 + 20, struct.pack("<I", 1)),
        ("unreadable name", row + 24, b"\x1b"),
        ("unreadable name", 96 + 32, b"\x1b"),
    ):
        bad = bytearray(blob)
        bad[at : at + len(value)] = value
        refused(what, lambda bad=bad: hubin.walk(bad))
    refused("header", lambda: hubin.walk(blob[:95]))
    refused("outside the file", lambda: hubin.walk(blob[:-4]))
    refused("do not end", lambda: hubin.walk(blob + bytes(4)))

    rom = build(xip=True)["COMPASS.ROM"]
    # Keep both sizes valid but point the first member at the second one's CE header.
    cross = bytearray(rom)
    address, delta = struct.unpack_from("<II", rom, 68)
    struct.pack_into("<II", cross, 68, address + len(rom), delta + len(rom))
    files = {
        "A.BIN": b"x",  # so that the next file does not start a page
        "GOOD_C.HB2": package_of((0x21, "SWDL", [rom]), (0x20, "MAIN", [rom])),
        "LONG_C.HB2": package_of((0x21, "SWDL", [rom]), (0x20, "MAIN", [rom + bytes(4)])),
        "CROSS_C.HB2": package_of((0x21, "SWDL", [cross]), (0x20, "MAIN", [rom])),
        "NONE_C.HB2": blob,
        "SHORT_D.HB2": blob[:95],
    }
    with TemporaryDirectory() as work:
        iso = Path(work) / "test.iso"
        iso.write_bytes(synthetic(files))
        with iso.open("rb") as file:
            disc = Disc.read(file)
            assert read_inventory(file, disc, "GOOD_C.HB2")[1] == 2 * len(rom)
            refused("of its size", lambda: read_inventory(file, disc, "LONG_C.HB2"))
            refused("expected CE members", lambda: read_inventory(file, disc, "NONE_C.HB2"))
            refused("CROSS_C.HB2: member at", lambda: read_inventory(file, disc, "CROSS_C.HB2"))
            refused("SHORT_D.HB2: HB2 directory", lambda: read_inventory(file, disc, "SHORT_D.HB2"))


def check_files():
    """The PE files and their loader. Needs no DVD."""
    files = build()
    assert files == build() and set(files) == {"COMPASS.EXE", "DIAL.DLL"}
    image = synthetic(files)
    assert from_disc(image) == files
    exe, dll = files["COMPASS.EXE"], files["DIAL.DLL"]
    coredll = SimpleNamespace(exports=dict.fromkeys(ORDINALS.values()), names={})
    disc = SimpleNamespace(directory={"coredll.dll": None}, module=lambda name: coredll)

    def load(exe_data=exe, dll_data=dll, base=None):
        Apps(disc, [pe.Module(exe_data, EXE), pe.Module(dll_data, DLL, base)])

    load(base=ROM_DLL_BASE)

    def patched(data, at, value):
        return data[:at] + value + data[at + len(value) :]

    def renamed(data, old, new):
        assert data.count(old) == 1
        return data.replace(old, new)

    nt = 64
    refused("not SH-4", lambda: load(patched(exe, nt + 4, struct.pack("<H", 0x14C))))
    refused("Windows CE", lambda: load(patched(exe, nt + 24 + 68, b"\2")))
    refused("truncated section", lambda: load(exe[:-512]))
    refused("truncated", lambda: load(exe[:100]))
    refused("missing library", lambda: load(renamed(exe, b"dial.dll", b"dixl.dll")))
    refused("missing export", lambda: load(dll_data=renamed(dll, b"DialStep", b"DialStop")))
    fixups = dll.index(struct.pack("<II", 0x1000, 12))
    refused(
        "relocation outside",
        lambda: load(dll_data=patched(dll, fixups, struct.pack("<I", 0x9000))),
    )
    refused(
        "unknown relocation",
        lambda: load(dll_data=patched(dll, fixups + 8, struct.pack("<H", 0x5000))),
    )
    refused("cannot be relocated", lambda: pe.Module(exe, EXE, ROM_DLL_BASE))

    variant = build(100)
    assert variant["COMPASS.EXE"] == exe
    assert sum(a != b for a, b in zip(dll, variant["DIAL.DLL"])) == 1
    assert sum(a != b for a, b in zip(image, synthetic(variant))) == 1

    turns = lap(150)
    for base in (None, ROM_DLL_BASE):
        assert run_dll(dll, turns, base) == expected(turns, 150)
    assert run_dll(variant["DIAL.DLL"], [-1, 1, 1]) == expected([-1, 1, 1], 100)

    assert CompassProgram.read(io.BytesIO(image)) == CompassProgram(files, 150)
    # The first program with a handshake still reads as one.
    first = build(strict=False)
    assert first["COMPASS.EXE"] != exe
    assert CompassProgram.read(io.BytesIO(synthetic(first))) == CompassProgram(first, 150)
    assert CompassProgram.read(io.BytesIO(synthetic(variant))).step == 100
    # A recognized file with a different body must not enter the live VM.
    for unexpected in [synthetic(build(120)), synthetic(variant) + b"\0"]:
        refused(
            "compass test disc", lambda image=unexpected: CompassProgram.read(io.BytesIO(image))
        )


def check_process(image):
    """The running program, against the DVD's coredll."""
    compass = Compass(image, CompassProgram(build(), 150))
    try:
        p = compass.process
        step = p.core.address("MsgWaitForMultipleObjectsEx")
        assert p.main.block and step in p.callbacks
        assert all(p.objects[p.named[name]].set for name in BOOT_EVENTS)

        def state():
            dll = p.modules[DLL]
            return p.read(compass.record, 8), p.u32(dll.base + STATE), compass.changed.set

        assert [compass.move(compass.heading, t) for t in (-1, -1, 1)] == [3450, 3300, 3450]
        # A measured heading replaces the last turn and is the base of the next one.
        compass.post(WM_APP, 3124)
        assert compass.move(3124, 1) == 3274
        before = state()
        compass.post(WM_KEYDOWN, 0x41)
        compass.post(0x200, 0x25)
        assert state() == before
        used = p.heap_used, len(p.objects)
        for _ in range(2000):
            compass.move(compass.heading, 1)
        assert (p.heap_used, len(p.objects)) == used
        for name in (EXE, DLL):
            for start, data, mode in p.modules[name].sections:
                if mode & 2:
                    assert p.read(start, len(data)) == data, "program code changed"
                    assert not any(start <= at < start + len(data) for at in p.callbacks)
    finally:
        compass.close()
    assert compass.status == 0 and p.exit_code == 0 and not p.ptr


def check_first(image):
    """Only the first startup event is up: not ready, and ProcessQuitEvent alone ends it, with
    no posted message. The earlier programs, the negative control, stay blocked."""
    for graphical in (False, True):
        for handshake in (True, False):
            files = build(150, graphical, True, handshake=handshake)
            program = CompassProgram(files, 150, True, graphical, handshake)
            p = launch_program(image, program, BOOT_EVENTS[:1])
            try:
                posts = ("coredll.dll", "PostThreadMessageW")
                if handshake:
                    assert not p.objects[p.named["CompassReady"]].set
                    assert p.objects[p.main.waits[-1]].name == BOOT_EVENTS[1]
                    assert quit_by(p).status == 0
                    assert p.calls[("kernel", "TerminateProcess")] == 1
                else:
                    assert not {"CompassReady", "ProcessQuitEvent"} & p.named.keys()
                    p.create_event("ProcessQuitEvent", manual=True)  # another program's
                    try:
                        quit_by(p)
                    except GuestError:
                        pass
                    else:
                        raise AssertionError("an earlier program quit on the event")
                    assert p.exit_code is None and p.main.block and not p.main.done
                assert not p.calls[posts]
            finally:
                p.close()


def check_failures(image, graphical):
    """Each setup and wait call made to fail in turn: status 1 and nothing left open."""
    program = CompassProgram(build(150, graphical), 150, False, graphical)
    failing = [("CreateFileMappingW", 1, 0), ("MapViewOfFile", 1, 0)]
    failing += [("CreateEventW", n, 0) for n in range(1, 7)]
    failing += [("MsgWaitForMultipleObjectsEx", n, 0xFFFFFFFF) for n in range(1, 6)]
    for name, nth, result in failing:
        before, calls = {}, []

        def prepare(p, name=name, nth=nth, result=result, before=before, calls=calls):
            before.update(handles=handles(p), workers=workers(p))
            real = p.callbacks[p.core.address(name)]

            def served(*args):
                if p.current is p.main:
                    calls.append(args)
                    if len(calls) == nth:
                        return result
                return real(*args)

            p.service(name, served)

        p = launch_program(image, program, prepare=prepare)
        try:
            assert p.exit_code == 1 and len(calls) == nth, (name, nth, p.exit_code, len(calls))
            check_ended(p, before)
        finally:
            p.close()


def check_input(image):
    """Input before ready is dropped, later input keeps its order, a pending quit wins over a
    pending key, and every wait asks as the original programs do."""
    program = CompassProgram(build(), 150)
    waits = []

    def prepare(p):
        name = "MsgWaitForMultipleObjectsEx"
        real = p.callbacks[p.core.address(name)]
        p.service(name, lambda *args: (waits.append(args[2:5]), real(*args))[1])

    def start(raised=BOOT_EVENTS):
        p = launch_program(image, program, raised, prepare)
        record = p.objects[p.named["DialHeading"]].address
        return p, record, p.objects[p.named["DialChanged"]]

    p, record, changed = start(BOOT_EVENTS[:2])
    try:

        def state():
            return p.read(record, 8), p.u32(p.modules[DLL].base + STATE), changed.set

        before = state()
        post(p, WM_KEYDOWN, VK_RIGHT)
        post(p, WM_APP, 900)
        assert state() == before, "input taken before ready"
        p.signal(BOOT_EVENTS[2])
        p.run()
        post(p, WM_KEYDOWN, VK_RIGHT)
        assert p.u32(record) == 150, "key after ready"
        post(p, WM_APP, 0)
        for message in (*[(WM_KEYDOWN, VK_RIGHT)] * 5, (WM_QUIT, 0), (WM_KEYDOWN, VK_RIGHT)):
            post(p, *message, run=False)
        p.run()
        assert p.exit_code == 0 and p.u32(record) == 750, "order of queued input"
    finally:
        p.close()
    p, record, changed = start()
    try:
        p.signal("ProcessQuitEvent")
        post(p, WM_KEYDOWN, VK_RIGHT, run=False)
        p.run()
        assert p.exit_code == 0 and p.u32(record) == 0 and not changed.set, "quit waited"
    finally:
        p.close()
    # One look without waiting to empty the queue, otherwise the wait has no limit.
    assert set(waits) == {(0xFFFFFFFF, 0x7F, 4), (0, 0x7F, 4)}


def check_early_input(image):
    """Turns and courses queued while the last startup event is still closed are dropped by
    every build; the first program with a handshake, the negative control, takes the turn."""
    for xip in (False, True):
        for graphical in (False, True):
            for strict in (True, False):
                files = build(150, graphical, xip, strict=strict)
                program = CompassProgram(files, 150, xip, graphical)
                p = launch_program(image, program, BOOT_EVENTS[:-1])
                try:
                    screen = instrument.Display(p) if graphical else None
                    record = p.objects[p.named["DialHeading"]].address
                    changed = p.objects[p.named["DialChanged"]]
                    if strict:
                        post(p, WM_APP, 900, run=False)
                        if graphical:
                            post(p, instrument.SHOW, run=False)
                    post(p, WM_KEYDOWN, VK_RIGHT, run=False)
                    p.signal(BOOT_EVENTS[-1])
                    p.run()
                    assert p.objects[p.named["CompassReady"]].set and p.exit_code is None
                    if not strict:
                        assert p.u32(record) == 150, "the control did not take the early turn"
                        continue
                    assert p.u32(record) == 0 and not changed.set, "early input was taken"
                    assert not graphical or not screen.submissions, "drew for an early request"
                    post(p, WM_KEYDOWN, VK_RIGHT)
                    assert p.u32(record) == 150 and changed.set, "key after ready"
                finally:
                    p.close()
            check_early_quit(image, CompassProgram(build(150, graphical, xip), 150, xip, graphical))


def check_early_quit(image, program):
    """A quit that is queued or raised while the queue is emptied ends the program before it
    says it is ready, whatever else is still queued."""
    for how in ("message", "event", "event while emptying"):
        before, actions = {}, []

        def prepare(p, how=how, before=before, actions=actions):
            before.update(handles=handles(p), workers=workers(p))
            modify = p.callbacks[p.core.address("EventModify")]
            p.service("EventModify", lambda *a: (actions.append(a[1]), modify(*a))[1])
            if how == "event while emptying":
                peek = p.callbacks[p.core.address("PeekMessageW")]

                def raised(*args):
                    if p.current is p.main and len(p.messages[p.main.id]) == 3:
                        p.signal("ProcessQuitEvent")
                    return peek(*args)

                p.service("PeekMessageW", raised)

        p = launch_program(image, program, BOOT_EVENTS[:-1], prepare)
        try:
            post(p, WM_KEYDOWN, VK_RIGHT, run=False)
            post(p, WM_QUIT if how == "message" else WM_APP, run=False)
            post(p, WM_KEYDOWN, VK_RIGHT, run=False)
            if how == "event":
                p.signal("ProcessQuitEvent")
            p.signal(BOOT_EVENTS[-1])
            p.run()
            assert p.exit_code == 0, (how, p.exit_code)
            assert actions == [2], (how, "said it was ready", actions)
            check_ended(p, before)
        finally:
            p.close()


def check_window_failures(image):
    """A window that fails to open at any step is undone as far as it got: status 1, nothing
    sent to the screen, and no more kept than after a clean visit, which clears it."""
    program = CompassProgram(build(150, True), 150, False, True)
    clean = None
    for step in (None, "Create", "Show", "GetCanvas"):
        before = {}

        def prepare(p, step=step, before=before):
            stop = p.alloc(16)
            before.update(objects=len(p.objects), heap=sum(p.live.values()), workers=workers(p))
            if step:
                # Only our program's call fails: its import slot leads to a stop of ours.
                (slot,) = [
                    at
                    for at, _, symbol in p.modules[EXE].imports
                    if str(symbol).startswith(f"?{step}@NNaviWindow@@")
                ]
                p.put32(slot, p.hook(stop, lambda *_: 0))

        p = launch_program(image, program, prepare=prepare)
        try:
            screen = instrument.Display(p)
            post(p, instrument.SHOW)
            if not step:
                assert screen.submissions == 1 and quit_by(p).status == 0
            assert p.exit_code == bool(step) and workers(p) == before["workers"], step
            sent = screen.submissions, screen.frame
            assert sent == ((0, None) if step else (2, bytes(SIZE))), (step, "screen")
            kept = len(p.objects) - before["objects"], sum(p.live.values()) - before["heap"]
            clean = clean or kept
            assert kept[0] == clean[0] and kept[1] <= clean[1], (step, kept, clean)
        finally:
            p.close()


def check_event_failures(image):
    """An EventModify that fails, on saying ready, on reporting a turn or on taking readiness
    back, ends the program with status 1 and nothing left open."""
    key, stop = (WM_KEYDOWN, VK_RIGHT), (WM_QUIT, 0)
    cases = (
        ("ready", 1, None, [3, 2]),
        ("changed", 2, key, [3, 3, 2]),
        ("unready", 2, stop, [3, 2]),
    )
    for graphical in (False, True):
        program = CompassProgram(build(150, graphical), 150, False, graphical)
        for what, nth, message, expected_actions in cases:
            before, actions = {}, []

            def prepare(p, nth=nth, before=before, actions=actions):
                before.update(handles=handles(p), workers=workers(p))
                real = p.callbacks[p.core.address("EventModify")]

                def served(*args):
                    if p.current is not p.main:
                        return real(*args)
                    actions.append(args[1])
                    return 0 if len(actions) == nth else real(*args)

                p.service("EventModify", served)

            p = launch_program(image, program, prepare=prepare)
            try:
                if message:
                    post(p, *message)
                assert p.exit_code == 1 and actions == expected_actions, (what, actions)
                check_ended(p, before)
            finally:
                p.close()


def check_lifecycle(image):
    """The program's own start and stop, against the DVD's libraries."""
    start = perf_counter()
    check_first(image)
    for xip in (False, True):
        for graphical in (False, True):
            check_quits(image, graphical, xip)
    for graphical in (False, True):
        check_failures(image, graphical)
    check_input(image)
    check_early_input(image)
    check_window_lifecycle(image)
    check_window_failures(image)
    check_event_failures(image)
    check_retained(image)
    print(
        "Lifecycle  negative controls, 32 quits, 35 failed calls, early input and quits, input "
        f"order and window, {perf_counter() - start:.2f} s of 3 s"
    )


def measure_lifecycle(image):
    """The headless program's timings and its memory over 2,000 keys."""
    program = CompassProgram(build(), 150)
    ready, quits = [], []
    for i in range(80):
        waiting = i % 4 >= 2
        before = perf_counter()
        p = launch_program(image, program, BOOT_EVENTS[: 0 if waiting else None])
        try:
            if not waiting:
                ready.append(1000 * (perf_counter() - before))
            before = perf_counter()
            quit_by(p, i % 2 == 1)
            quits.append(1000 * (perf_counter() - before))
        finally:
            p.close()
    assert report("Launch to ready, headless", ready, 50) < 50
    assert report("Quit to exit, headless, ready and waiting", quits, 10) < 10
    compass = Compass(image, program)
    try:
        p = compass.process
        compass.move(compass.heading, 1)
        memory = p.heap_used, sum(p.live.values()), len(p.objects)
        keys = []
        for _ in range(2000):
            before = perf_counter()
            compass.move(compass.heading, 1)
            keys.append(1000 * (perf_counter() - before))
        assert report("Key to heading, headless", keys, 2) < 2
        assert memory == (p.heap_used, sum(p.live.values()), len(p.objects)), "guest memory grew"
    finally:
        compass.close()


def check_package(resources=None):
    check_media()
    check_assembler()
    check_disc()
    check_rom()
    check_mapped()
    check_inventory()
    check_files()
    for xip in (False, True):
        exercise(synthetic(build(xip=xip)), resources)
    # `main.py --test` passes on the files of the disc it read, an earlier ROM one included.
    for graphical in (False, True):
        old = synthetic(build(100, graphical, xip=True, placed=False, handshake=False))
        program = CompassProgram.read(io.BytesIO(old))
        assert synthetic(program.files) == old
        exercise(synthetic(program.files), step=program.step)
    refused("Unexpected test program", lambda: exercise(old, step=150))
    if resources:
        check_process(resources.image)
        print("Passed DVD process start and exit")
    print("Passed ISO readback, PE loading, relocation and malformed records")


if __name__ == "__main__":
    import sys

    from package import portable

    with portable():
        resources = None
        if len(sys.argv) > 1:
            from ce import Image, read_iso
            from resources import Resources

            resources = Resources(Image(read_iso(sys.argv[1]), sys.argv[1]))
        check_package(resources)
        if resources:
            check_lifecycle(resources.image)
            measure_lifecycle(resources.image)
