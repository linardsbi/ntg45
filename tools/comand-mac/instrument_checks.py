"""The graphical compass program: media, then pixels through the DVD's GraphicsLib.

`python3 -B instrument_checks.py` checks the discs. With the DVD's ISO it also runs the
program on the Mac runtime that `run` builds. `--measure` times 2,000 keys, and
`--all-bearings` probes the pixels at every tenth of a degree. Use
`--compass-disc` to take those measurements on a saved graphical test ISO. `--all-releases`
runs one name-linked program on each of the DVD's 14 applications and compares every frame
with the European one; with `--all-bearings`, at every tenth of a degree too. Each release
also gets the quit cases of the headless program and five frames and both quits of the
graphical one. The program is GraphicsLib's client on every run; `check_client` checks that
and what the owner has to hand over. With the DVD, the four graphical builds also start on the
events its own libraries raise (`boot_events.py`), as does the graphical disc on each release.
"""

import argparse
import copy
import gc
import hashlib
import io
import struct
from contextlib import redirect_stdout
from math import ceil, cos, radians, sin
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import boot_events
import ce
import graphics_owner
import instrument
import package
import pe
import unit
from dial_sample import (
    ALL_VARIANTS,
    CORE,
    DLL,
    DLL_BASE,
    EXE,
    LENIENT_VARIANTS,
    ORDINALS,
    ROM_DLL_BASE,
    VARIANTS,
    WM_APP,
    WM_KEYDOWN,
    WM_QUIT,
    Apps,
    Compass,
    CompassProgram,
    build,
    expected,
    from_disc,
    lap,
    launch,
)
from disc import SECTOR, Disc, read_at, synthetic
from machine import GuestError
from process import Process, load_order
from process_checks import check_program
from rom import regions
from unit import ALPHA, BOOT_EVENTS, GRAPHICS_BOOT

SIZE = 800 * 480 * 4
# Where each digit's segments are probed, and which are lit for 0 to 9.
PROBES = [(0, 0), (26, 26), (26, 78), (0, 104), (-26, 78), (-26, 26), (0, 52)]
LIT = ["abcdef", "bc", "abdeg", "abcdg", "bcfg", "acdfg", "acdefg", "abc", "abcdefg", "abcdfg"]
# SHA-256 over the sorted SHA-256 of each released disc. Saved discs stay readable only while
# every one of them rebuilds exactly.
RELEASED = "5c6086a8e3e3e95ca375857e57aa48d9c3b0e9c5ed374dc1245ef06cb5b08d73"
# GraphicsLib waits for this boot event before the program's first frame.
LOGGING = "CLS_LOGFILE_INITIALIZER"
# SHA-256 over three frames of `check_client`, recorded while COMPASS.EXE still owned graphics.
OWNED = "ebf30932c0efe7de25d6f47e4a69ad70215534fd50bc33737b93e58788778ff8"
# The application region is the one with these; the other CE region holds no program.
APPLICATION = {"avunit.exe", "navi.exe", "navi_dll.dll"}


def check(ok, what):
    if not ok:
        raise RuntimeError("Instrument check failed: " + what)


def pose(frame, tenths):
    """Read both needle halves and the three digits from the scanout itself."""
    check(frame and len(frame) == SIZE, "frame size")

    def pixel(x, y):
        at = 4 * (800 * round(y) + round(x))
        return frame[at : at + 3]

    x, y = instrument.CENTRE
    a = radians(tenths / 10)
    for r, ink in ((72, instrument.RED), (-72, instrument.BLUE)):
        seen = pixel(x + r * sin(a), y - r * cos(a))
        check(seen == bytes(instrument.RGB[ink]), f"needle at {tenths / 10:g}")
    value = 0
    for left in (542, 616, 690):
        lit = "".join(
            name
            for name, (dx, dy) in zip("abcdefg", PROBES)
            if pixel(left + dx, 196 + dy) == bytes(instrument.RGB[instrument.CLEAR])
        )
        check(lit in LIT, f"digit at {tenths / 10:g}")
        value = value * 10 + LIT.index(lit)
    check(value == tenths // 10, f"readout {value} for {tenths / 10:g}")


def launch_program(image, program, raised=BOOT_EVENTS, prepare=None):
    return launch(Apps(image, program.modules()), raised, prepare)


def post(p, message, wparam=0, run=True):
    """Queue a message as another program would, and run unless it shall stay queued."""
    check(p.call(p.core.address("PostThreadMessageW"), p.main.id, message, wparam, 0), "post")
    if run:
        p.run()


def quit_by(p, message=False):
    """Ask for a quit by ProcessQuitEvent or WM_QUIT; the program has to end its process."""
    return unit.Program.shutdown(SimpleNamespace(process=p), message)


def workers(p):
    return {t.id for t in p.threads if t is not p.main and not t.done}


def handles(p):
    return {handle: obj.refs for handle, obj in p.objects.items()}


def open_window(p):
    screen = instrument.Display(p)
    post(p, instrument.SHOW)
    check(screen.submissions == 1, "window did not draw")
    return screen


def check_ended(p, before, screen=None):
    """Nothing runs after the exit, only the workers from before the program's first
    instruction are left, and every handle it opened is closed."""
    steps = p.steps
    p.advance(100)
    check(p.steps == steps, "guest instructions after the exit")
    check(workers(p) == before["workers"], "workers left")
    if screen is None:
        check(handles(p) == before["handles"], "handles left open")
    else:  # the display driver stays with the system, see check_retained
        check(screen.frame == bytes(SIZE), "screen left after exit")
        own = {"DialHeading", "DialChanged", "ProcessQuitEvent"}
        check(not own & p.named.keys(), "handles left open")
        held = [p.objects[p.named[n]].refs for n in (*BOOT_EVENTS, "CompassReady")]
        check(held == [1] * len(held), "handles left open")


def check_quits(image, graphical, xip=False):
    """Quit before each startup event and when ready, by the event and by WM_QUIT."""
    program = CompassProgram(build(150, graphical, xip), 150, xip, graphical)
    for state in range(len(BOOT_EVENTS) + 1):
        for message in (False, True):
            before = {}

            def prepare(p, before=before):
                p.create_event("CompassReady", manual=True)  # held by a watcher
                before.update(handles=handles(p), workers=workers(p))

            p = launch_program(image, program, BOOT_EVENTS[:state], prepare)
            try:
                ready = p.objects[p.named["CompassReady"]]
                waiting = [p.objects[h].name for h in p.main.waits]
                wanted = ["ProcessQuitEvent", *BOOT_EVENTS[state : state + 1]]
                check(ready.set == (state == len(BOOT_EVENTS)) and waiting == wanted, "startup")
                screen = open_window(p) if graphical and ready.set else None
                check(quit_by(p, message).status == 0, "quit status")
                check(not ready.set, "still says it is ready")
                check_ended(p, before, screen)
            finally:
                p.close()


class QuitInFrame(unit.Screen):
    """Raise the quit event as the first frame is submitted."""

    def __init__(self):
        super().__init__()
        self.shown = None

    def __call__(self, process, code, ib, il):
        super().__call__(process, code, ib, il)
        if code != ALPHA and self.shown is None:
            self.shown = self.frame
            process.signal("ProcessQuitEvent")


def check_window_lifecycle(image):
    """A draw request before ready is dropped, and a quit during a frame lets it finish."""
    program = CompassProgram(build(150, True), 150, False, True)
    p = launch_program(image, program, BOOT_EVENTS[:2])
    try:
        screen = instrument.Display(p)
        post(p, instrument.SHOW)
        check(screen.frame is None and not screen.submissions, "drew before ready")
        p.signal(BOOT_EVENTS[2])
        p.run()
        screen.display = slow = QuitInFrame()
        post(p, instrument.SHOW)
        check(p.exit_code == 0 and screen.submissions == 2, "quit during a frame")
        pose(slow.shown, 0)
        check(slow.frame == bytes(SIZE), "screen left after exit")
    finally:
        p.close()


def check_retained(image):
    """With the window opened, GraphicsLib and the driver setup keep what they kept after the
    earlier program."""
    kept = []
    for handshake in (True, False):
        before = {}

        def prepare(p, before=before):
            before.update(objects=len(p.objects), heap=sum(p.live.values()), workers=workers(p))

        files = build(150, True, handshake=handshake)
        program = CompassProgram(files, 150, False, True, handshake)
        p = launch_program(image, program, prepare=prepare)
        try:
            open_window(p)
            if handshake:
                check(quit_by(p).status == 0, "quit status")
            else:
                post(p, WM_QUIT)
                check(p.main.done and p.main.result == 0, "earlier program's exit")
            check(workers(p) == before["workers"], "workers left")
            kept.append((len(p.objects) - before["objects"], sum(p.live.values()) - before["heap"]))
        finally:
            p.close()
    check(kept[0] == kept[1], f"retained {kept[0]}, the earlier program {kept[1]}")
    print(f"Kept after the window  {kept[0][0]} handles, {kept[0][1]:,} heap bytes")


def check_screen(image, program):
    """One short visit: lazy drawing, a key, a course and a quit."""
    compass = Compass(image, program)
    try:
        check(compass.frame is None, "drawn before it was shown")
        compass.show()
        pose(compass.frame, 0)
        compass.course(3124)
        pose(compass.frame, 3124)
        turned = (3124 + program.step) % 3600
        check(compass.move(3124, 1) == turned, "turn from a course")
        pose(compass.frame, turned)
    finally:
        compass.close()
    check(compass.frame == bytes(SIZE), "screen left after exit")


def check_live(image, program, plan, reference, message):
    """One start on the events the DVD's libraries raise, one frame and one quit. Returns the
    milliseconds the producer and the whole visit took."""
    start = perf_counter()
    before, made = {}, []

    class Recorded(Process):
        def __init__(self, *args):
            super().__init__(*args)
            made.append(self)

    def prepare(p):
        p.create_event("CompassReady", manual=True)  # held by a watcher
        before.update(handles=handles(p), workers=workers(p))

    p = launch_program(image, program, (), prepare)
    try:
        produced = perf_counter()
        try:
            with patch.object(boot_events, "Process", Recorded):
                boot_events.produce(image, plan, p)
        finally:
            check(len(made) == 1 and not made[0].ptr, "producer left open")
        produced = 1000 * (perf_counter() - produced)
        ready = p.objects[p.named["CompassReady"]]
        check(ready.set and graphics_owner.READY not in p.named, "live startup")
        screen = open_window(p)
        check(screen.frame == reference, "live events drew another frame")
        check(quit_by(p, message).status == 0 and not ready.set, "live quit")
        check_ended(p, before, screen)
        check_program(p)
    finally:
        p.close()
    return produced, 1000 * (perf_counter() - start)


def check_locator(image):
    """The plan, and a refusal of a watcher that reads as another program would."""
    start = perf_counter()
    plan = boot_events.locate(image)
    located = 1000 * (perf_counter() - start)
    real = ce.Region(image.blob, image.start, {boot_events.WATCHER}).module(boot_events.WATCHER)
    cell = next(c for c, lib, sym in real.imports if (lib, sym) == plan[1][:2])

    def refused(**observed):
        watcher = copy.copy(real)  # what the locator sees; the guest's bytes stay as they are
        vars(watcher).update(observed)
        seen = SimpleNamespace(
            directory={boot_events.WATCHER: None},
            module=lambda name: watcher if name == boot_events.WATCHER else image.module(name),
        )
        try:
            boot_events.locate(seen)
        except GuestError:
            return True
        return False

    unused = [row for row in real.imports if row[2] != GRAPHICS_BOOT[0]]
    check(refused(imports=unused), "located without the watcher's graphics import")
    check(refused(sections=real.sections * 2), "located among equal call sites")
    elsewhere = lambda rva: real.word(rva) + 4 * (rva == cell - real.base)
    check(refused(word=elsewhere), "located through an import bound elsewhere")
    return plan, located


def check_media():
    programs = {}
    discs = [synthetic(build(*variant)) for variant in ALL_VARIANTS]
    earlier = discs[len(VARIANTS) :]
    check(len(set(discs)) == 34, "variants are not distinct")
    hashes = "".join(sorted(hashlib.sha256(disc).hexdigest() for disc in earlier))
    released = hashlib.sha256(hashes.encode()).hexdigest()
    check(released == RELEASED, "a released disc is no longer reproduced")
    times = []
    for variant, disc in zip(ALL_VARIANTS, discs):
        step, graphical, xip = variant[:3]
        start = perf_counter()
        read = CompassProgram.read(io.BytesIO(disc))
        times.append(1000 * (perf_counter() - start))
        identified = (read.step, read.graphical, read.xip, read.handshake)
        waits = variant in VARIANTS or variant in LENIENT_VARIANTS
        check(identified == (step, graphical, xip, waits), "disc identified wrongly")
        check(read.files == build(*variant) == from_disc(disc), "disc readback")
        if graphical and variant in VARIANTS:
            programs[step, xip] = read
    # The same import slots, by name in place of number. Nothing else differs.
    named, numbered = (pe.Module(instrument.exe(old), EXE) for old in (False, True))
    linked = [
        (ptr, lib, instrument.SYMBOLS[sym] if lib == instrument.GFX else sym)
        for ptr, lib, sym in numbered.imports
    ]
    check(named.imports == linked, "named import slots")
    same = [a == b for a, b in zip(named.sections, numbered.sections)]
    check(same == [True, False, True, True], "more than the imports differ")
    wide, narrow = discs[2:4]
    check(sum(a != b for a, b in zip(wide, narrow)) == 1, "step is more than one byte")
    rom = discs[-1]
    # The region starts the first data sector with a boot prefix of zeros.
    changed = rom[: 26 * SECTOR] + b"\1" + rom[26 * SECTOR + 1 :]
    wrong_discs = [synthetic(build(120, True)), narrow + b"\0", rom + b"\0", rom[:-1], changed]
    # Each ROM load word on both program sizes: one left zero beside a placed one, and one off
    # by a page. The region is the disc's first file.
    for placed in (discs[4], discs[6]):
        for i in range(2):
            at = 26 * SECTOR + pe.ROM_DELTA + 84 + 32 * i + 28
            word = struct.unpack_from("<I", placed, at)[0]
            check(word >= pe.ROM_BASE, "load word not found")
            for value in (0, word + pe.PAGE):
                wrong_discs.append(placed[:at] + struct.pack("<I", value) + placed[at + 4 :])
    for wrong in wrong_discs:
        try:
            CompassProgram.read(io.BytesIO(wrong))
        except ValueError:
            continue
        raise RuntimeError("Instrument check failed: unknown disc accepted")
    compass = SimpleNamespace(graphical=False)
    try:
        Compass.show(compass)
    except ValueError:
        pass
    else:
        raise RuntimeError("Instrument check failed: headless program shown")
    sizes = [f"{len(discs[i]):,}" for i in (2, 0, 6, 4)]
    print(
        f"Discs  {sizes[0]} bytes graphical, {sizes[1]} headless, "
        f"{sizes[2]} and {sizes[3]} in ROM, eight current variants and {len(earlier)} earlier ones"
    )
    check(report("Identify a test disc", times, 50) < 50, "identify budget")
    return programs


def check_abi(image):
    """The full signature of every function we or the display call, each in executable code."""
    core, graphics = (image.module(n) for n in (CORE, instrument.GFX))
    wanted = [(core, name, n) for name, n in ORDINALS.items()]
    wanted += [(graphics, name, None) for name in (*instrument.SYMBOLS.values(), *GRAPHICS_BOOT)]
    for library, name, number in wanted:
        ordinal = library.names.get(name)
        at = library.exports.get(ordinal)
        check(
            ordinal is not None
            and number in (None, ordinal)
            and library.by_ord.get(ordinal) == name
            and any(mode & 2 and a <= at < a + len(b) for a, b, mode in library.sections),
            f"{library.name} export {name}",
        )


def check_objects(p):
    """Nothing wrote past what the ECE library uses of the storage we give its objects."""
    graphics = p.modules[instrument.GFX]

    def live(at, cls, used, capacity):
        check(p.u32(at) == graphics.address(f"??_7{cls}@@6B@"), cls + " vtable")
        check(not any(p.read(at + used, capacity - used)), cls + " grew")

    # The owner is another process: this one never built an initializer.
    vtable = graphics.address("??_7NGraphicsInitializer@@6B@")
    check(not any(p.u32(at) == vtable for at in p.live), "program owns graphics")
    window, points, inks = instrument.WINDOW, instrument.POINTS, instrument.INKS
    live(window, "NNaviWindow", 56, points - window)
    check(not any(p.read(points + 24, inks - points - 24)), "six needle points")
    for i in range(len(instrument.RGB)):
        live(inks + 128 * i, "NColor", 8, 32)
        live(inks + 128 * i + 32, "NBrush", 72, 96)
    # The library allocates its own canvas: 1340 or 7072 bytes, depending on the release.
    canvas = p.u32(window + 8)
    check(p.live.get(canvas) in (1344, 7072), "canvas allocation")
    check(p.u32(canvas) == graphics.address("??_7NWindowCanvas@@6B@"), "canvas type")


def release_frames(image, program, reference, sweep, times):
    """One visit on one release: a lap, four courses and a quit, against the reference frames."""
    check_abi(image)
    start = perf_counter()
    compass = Compass(image, program)
    seen = []
    try:
        p = compass.process
        order = load_order(SimpleNamespace(directory=p.modules, module=p.modules.get), EXE)

        def bound():
            for name in order:
                for at, library, symbol in p.modules[name].imports:
                    check(p.u32(at) == p.modules[library].address(symbol), name + " import")

        # The DVD's libraries arrive bound to each other: we rebind nothing of theirs.
        for name in set(order) - {EXE, DLL}:
            for at, library, symbol in p.modules[name].imports:
                target = image.module(library).address(symbol)
                check(image.module(name).word(at - image.module(name).base) == target, "prebound")
        bound()
        compass.show()
        times["first"].append(1000 * (perf_counter() - start))
        screen = compass._screen
        timed = Timed()
        timed.frame = screen.frame
        screen.display = timed

        def capture(heading, digest=False):
            pose(compass.frame, heading)
            check(screen.submissions == len(seen) + 1, "one frame per input")
            frame = hashlib.sha256(compass.frame).digest() if digest else compass.frame
            check(reference is None or reference[len(seen)] == frame, f"frame at {heading}")
            seen.append(frame)

        def turn(heading, direction):
            before = perf_counter()
            reached = compass.move(heading, direction)
            times["key"].append(1000 * (perf_counter() - before))
            check(reached == (heading + direction * program.step) % 3600, "key heading")
            capture(reached)

        capture(0)
        turns = lap(program.step)
        for direction, record in zip(turns, expected(turns, program.step)):
            turn(compass.heading, direction)
            check(struct.unpack("<Ii", p.read(compass.record, 8)) == record, "record")
        for bearing, direction in ((1, -1), (3599, 1), (900, 1), (3124, 1)):
            compass.course(bearing)
            check(not compass.changed.set, "course reported as a turn")
            capture(bearing)
            turn(bearing, direction)
        if sweep:
            for tenths in range(3600):
                compass.course(tenths)
                capture(tenths, digest=True)
        # The first frame preceded the timer. Include every later submission, even the sweep.
        check(len(timed.scans) == len(seen) - 1, "one scanout sample per redraw")
        times["scanout"].extend(timed.scans)
        check(reference is None or len(seen) == len(reference), "frame count")
        check_objects(p)
        compass.post(WM_QUIT)
        check(compass.status == 0, "exit code")
        check(compass.frame == bytes(SIZE), "screen left after exit")
        check("DialChanged" not in p.named and "DialHeading" not in p.named, "handles left open")
        bound()
        check_program(p)
    finally:
        compass.close()
    return seen


def release_lifecycle(image, reference):
    """Every quit case of the headless program; five frames of the graphical one, equal to the
    European release's, and its quit by each signal. Returns the frames."""
    check_quits(image, False)
    program = CompassProgram(build(150, True), 150, False, True)
    for message in (False, True):
        compass = Compass(image, program)
        try:
            compass.show()
            frames = [compass.frame]
            for bearing in (1, 900, 3124, 3599):
                compass.course(bearing)
                pose(compass.frame, bearing)
                frames.append(compass.frame)
            check(reference is None or frames == reference, "frames differ from the European")
            check(quit_by(compass.process, message).status == 0, "quit status")
            check(compass.frame == bytes(SIZE), "screen left after exit")
        finally:
            compass.close()
    return frames


def check_releases(iso, program, sweep):
    """Every application of the DVD in turn, one in memory at a time."""
    imports = program.modules()[0].imports
    if any(isinstance(symbol, int) for _, lib, symbol in imports if lib == instrument.GFX):
        raise ValueError("--all-releases needs a program that links GraphicsLib by name")
    start = perf_counter()
    times = {"first": [], "key": [], "scanout": []}
    reference = quits = None
    lifecycle = 0
    live = []
    with open(iso, "rb") as dvd:
        disc = Disc.read(dvd)
        others = package.applications(disc) - {ce.COMPONENT}
        for name in [ce.COMPONENT, *sorted(others)]:
            blob = read_at(dvd, *disc.files[name])
            found = [
                image
                for image in (ce.Region(blob, at) for at in regions(blob))
                if APPLICATION <= image.directory.keys()
            ]
            check(len(found) == 1, "application region of " + name)
            frames = release_frames(found[0], program, reference, sweep, times)
            reference = reference or frames
            if program.handshake:
                plan = boot_events.locate(found[0])
                live.append(check_live(found[0], program, plan, frames[0], len(live) % 2 == 1)[1])
            before = perf_counter()
            quits = release_lifecycle(found[0], quits)
            lifecycle += perf_counter() - before
            del blob, found
            gc.collect()
            print(
                f"{Path(name).name}  {len(frames)} frames, first pixels {times['first'][-1]:.0f} ms"
            )
    print(f"Lifecycle on 14 releases  {lifecycle:.2f} s, budget 10 s")
    if program.handshake:
        report("Live startup events per release", live, 250)
    else:
        print("Selected disc predates startup events, tested its frames and WM_QUIT")
    check(report("First pixels per release", times["first"], 1000) < 1000, "first pixels budget")
    check(report("Key to pixels, all releases", times["key"], 50) < 50, "key budget")
    check(report("Scanout, all releases", times["scanout"], 16) < 16, "scanout budget")
    print(f"14 releases drew identical frames in {perf_counter() - start:.2f} s")


def check_missing(image, program, earlier):
    directory = {k: v for k, v in image.directory.items() if k != instrument.GFX}
    missing = SimpleNamespace(directory=directory, module=image.module)
    try:
        Compass(missing, program)
    except ValueError as error:
        check("missing library " + instrument.GFX in str(error), str(error))
    else:
        raise RuntimeError("Instrument check failed: ran without GraphicsLib")
    held = [n for n in BOOT_EVENTS if n != LOGGING]
    try:
        Compass(image, program, raised=held)
    except GuestError as error:
        check(LOGGING in str(error), str(error))
    else:
        raise RuntimeError("Instrument check failed: ready without logging")
    # The earlier program does not wait, so GraphicsLib's own wait shows.
    compass = Compass(image, earlier, raised=held)
    try:
        p = compass.process
        screen = instrument.Display(p)
        compass.post(instrument.SHOW)
        check(p.main.waits == (p.named[LOGGING],), "did not wait for logging")
        check(screen.frame is None and not screen.submissions, "drew before logging")
        p.signal(LOGGING)
        p.run()
        check(screen.submissions == 1, "did not draw once logging was up")
        pose(screen.frame, 0)
    finally:
        compass.close()


def check_client(image):
    """Two visits, one per quit signal, draw what the owner itself drew. Then what the owner
    hands over is withheld, one part at a time."""
    program = CompassProgram(build(150, True), 150, False, True)
    for message in (False, True):
        compass = Compass(image, program)
        try:
            compass.show()
            frames = [compass.frame]
            compass.move(0, 1)
            frames.append(compass.frame)
            compass.course(3124)
            frames.append(compass.frame)
            check(hashlib.sha256(b"".join(frames)).hexdigest() == OWNED, "frames differ")
            check_objects(compass.process)
            check(quit_by(compass.process, message).status == 0, "quit status")
            check(compass.frame == bytes(SIZE), "screen left after exit")
        finally:
            compass.close()
    for part in ("event", "view", "page"):
        compass = Compass(image, program)
        try:
            p = compass.process
            screen = instrument.Display(p)
            # The owner has finished before the program can be asked to draw.
            ready = p.objects[p.named[graphics_owner.READY]]
            check(ready.set, "event not raised")
            if part == "event":
                ready.set = False
                post(p, instrument.SHOW)
                check(p.main.waits == (p.named[ready.name],), "did not wait for the owner")
                # The program cannot act on a quit while it waits, hence the order above.
                p.signal("ProcessQuitEvent")
                p.run()
                check(p.exit_code is None and not screen.submissions, "ran without the owner")
                p.signal(ready.name)
                p.run()
                check(p.exit_code == 0 and screen.submissions == 2, "stuck after the owner")
                continue
            if part == "view":
                del p.named[graphics_owner.VIEW]
                expected_error = GuestError, "RaiseException"
            else:
                screen.shared.pages.clear()
                expected_error = ValueError, "alpha list"
            try:
                post(p, instrument.SHOW)
            except expected_error[0] as error:
                check(expected_error[1] in str(error), str(error))
            else:
                raise RuntimeError("Instrument check failed: drew without the " + part)
        finally:
            compass.process.close()  # a faulted program cannot take WM_QUIT
    check_owner_failures(image, program)


def check_owner_failures(image, program):
    """An owner that fails says so and is closed; the program stays ready and can still draw
    and quit."""
    made = []

    class Recorded(Process):
        def __init__(self, *args):
            super().__init__(*args)
            made.append(self)

    def event_alone(owner, *_):
        owner.process.create_event(graphics_owner.READY, manual=True)
        owner.process.signal(graphics_owner.READY)
        return 1

    initialize = unit.Program._initialize_graphics

    def no_view(owner, *call):
        result = initialize(owner, *call)
        del owner.process.named[graphics_owner.VIEW]
        return result

    faults = (
        (unit, "GRAPHICS_BOOT", (GRAPHICS_BOOT[0], "?Absent@@"), "does not export ?Absent@@"),
        (graphics_owner.Owner, "_initialize_graphics", event_alone, "initialisation failed"),
        (graphics_owner.Owner, "_initialize_graphics", no_view, "no event and view"),
    )
    compass = Compass(image, program)
    try:
        with patch.object(graphics_owner, "Process", Recorded):
            for target, name, fault, message in faults:
                with patch.object(target, name, fault):
                    try:
                        compass.show()
                    except GuestError as error:
                        check(message in str(error), str(error))
                    else:
                        raise RuntimeError("Instrument check failed: accepted, " + message)
                check(not made[-1].ptr, "owner left open")
                p = compass.process
                ready = p.objects[p.named["CompassReady"]]
                check(ready.set and compass.frame is None, "program hurt by its owner")
            compass.show()
        pose(compass.frame, 0)
        check(len(made) == len(faults) + 1 and not made[-1].ptr, "owner left open")
        check(quit_by(compass.process).status == 0, "quit status")
    finally:
        compass.close()
    print("Graphics owner  apart from the program, its frames unchanged, six faults refused")


def check_program_run(image, program, base):
    step = program.step
    compass = Compass(image, program, base)
    try:
        p = compass.process
        dll = p.modules[DLL]
        address = ROM_DLL_BASE if program.xip else base or DLL_BASE
        check(dll.base == address, "DLL load address")
        targets = {name: p.u32(ptr) for ptr, lib, name in p.modules[EXE].imports if lib == DLL}
        check(
            targets == {name: dll.address(name) for name in ("DialStep", "DialHeading")},
            "DLL imports",
        )
        check(p.core is image.module(CORE), "DVD library")
        compass.show()
        screen = compass._screen
        north = compass.frame
        pose(north, 0)
        check(north[3::4] == b"\xff" * (800 * 480) and screen.submissions == 1, "first frame")
        compass.show()
        for message, value in (
            (WM_KEYDOWN, 0x41),
            (0x200, 0x27),
            (instrument.SHOW, 0),
            (WM_APP, 3600),
        ):
            compass.post(message, value)
        check(screen.submissions == 1 and not compass.changed.set, "ignored input drew")
        turns = lap(step)
        for i, (turn, record) in enumerate(zip(turns, expected(turns, step)), 2):
            check(compass.move(compass.heading, turn) == record[0], "heading")
            check(struct.unpack("<Ii", p.read(compass.record, 8)) == record, "record")
            check(screen.submissions == i, "one frame per turn")
            pose(compass.frame, record[0])
        check(compass.frame == north, "north differs after a lap")
        # A course redraws without reporting a detent, and the next key starts from it.
        for bearing in (1, 3599, 3124):
            compass.course(bearing)
            pose(compass.frame, bearing)
            check(not compass.changed.set, "course reported as a turn")
        check(compass.move(compass.heading, 1) == (3124 + step) % 3600, "key after course")
        pose(compass.frame, compass.heading)
        check_program(p)
    finally:
        compass.close()
    check(compass.status == 0 and not p.ptr, "unclean exit")
    check(compass.frame == bytes(SIZE), "screen left after exit")
    check("DialChanged" not in p.named and "DialHeading" not in p.named, "handles left open")
    kind = "ROM" if program.xip else "PE"
    print(f"{kind} {step / 10:g} degrees, DLL at {address:#x}  {len(turns)} keys match")
    return north


def check_navi(image, programs):
    from location import Position
    from navigation import Navigation
    from resources import Resources

    resources = Resources(image)
    for program in programs:
        step = program.step
        nav = Navigation(resources, host_location=True, compass_program=program)
        try:
            nav.dispatch(2)
            nav.pick(nav.panel.cursor)
            check(nav.fullscreen and nav.dial.graphical, "Navi compass did not open")
            nav.dial.show()
            turns = lap(step)
            for turn, record in zip(turns, expected(turns, step)):
                nav.body(18 if turn < 0 else 19)
                check(nav.heading == record[0], "Navi and program disagree")
                pose(nav.dial.frame, record[0])
            fix = Position(-444240, 185407200, 3124, 25)
            nav.update_position(fix, 900, "True heading")
            nav.dial.course(nav.heading)
            pose(nav.dial.frame, 900)
            nav.update_position(fix, 3124, "Last course")
            nav.dial.course(nav.heading)
            pose(nav.dial.frame, 3124)
            nav.body(19)
            check(nav.heading == (3124 + step) % 3600, "turn from the course")
            pose(nav.dial.frame, nav.heading)
            nav.dial.post(WM_QUIT)
            with redirect_stdout(io.StringIO()):
                nav.body(19)
            check(nav.dial is None and "failed" in nav.direction, "stopped program not reported")
        finally:
            nav.close()
    print("Navi with the screen shown  both step sizes, course handover, stopped program")


def report(title, samples, budget):
    ordered = sorted(samples)
    p95 = ordered[ceil(len(ordered) * 0.95) - 1]
    over = sum(ms >= budget for ms in ordered)
    print(
        f"{title}  n={len(ordered)}  median {ordered[len(ordered) // 2]:.2f}  p95 {p95:.2f}  "
        f"max {ordered[-1]:.2f} ms, {over} at or above {budget} ms"
    )
    return p95


class Timed(unit.Screen):
    """Time the alpha and colour scanout of each frame together."""

    def __init__(self):
        super().__init__()
        self.scans, self.alpha = [], 0

    def __call__(self, process, code, ib, il):
        start = perf_counter()
        super().__call__(process, code, ib, il)
        ms = 1000 * (perf_counter() - start)
        if code == ALPHA:
            self.alpha = ms
        else:
            self.scans.append(self.alpha + ms)


def lap_frames(image, program):
    compass = Compass(image, program)
    try:
        compass.show()
        frames = [compass.frame]
        for turn in lap(program.step):
            compass.move(compass.heading, turn)
            frames.append(compass.frame)
        return frames
    finally:
        compass.close()


def measure(image, program):
    ready, first, quits = [], [], []
    for i in range(40):
        before = perf_counter()
        compass = Compass(image, program)
        try:
            ready.append(1000 * (perf_counter() - before))
            compass.show()
            first.append(1000 * (perf_counter() - before))
            before = perf_counter()
            if program.handshake:
                quit_by(compass.process, i % 2 == 1)
            else:
                compass.post(WM_QUIT)  # early builds end the main thread without a process signal
            check(compass.status == 0, "measured exit")
            quits.append(1000 * (perf_counter() - before))
        finally:
            compass.close()
    check(report("Launch to ready", ready, 100) < 100, "launch budget")
    report("Launch to first frame, first run included", first, 1000)
    check(max(first) < 1000, "first frame budget")
    how = "by either signal" if program.handshake else "by WM_QUIT"
    check(report(f"Quit to exit, window open, {how}", quits, 50) < 50, "quit budget")
    compass = Compass(image, program)
    try:
        p = compass.process
        compass.show()
        timed = compass._screen.display = Timed()

        def spin(n):
            times = []
            for _ in range(n):
                before = perf_counter()
                compass.move(compass.heading, 1)
                times.append(1000 * (perf_counter() - before))
            return times

        spin(24)
        heap = p.heap_used, sum(p.live.values()), len(p.objects)
        timed.scans.clear()
        check(report("Key to pixels", spin(2000), 50) < 50, "key budget")
        check(report("Scanout, alpha and colour", timed.scans, 16) < 16, "scanout budget")
        check(heap == (p.heap_used, sum(p.live.values()), len(p.objects)), "heap grew")
        print(f"Heap stayed at {heap[0]:,} bytes, {heap[1]:,} live, {heap[2]} handles")
    finally:
        compass.close()


def check_bearings(image, program, reference):
    compass, other = Compass(image, program), Compass(image, reference)
    try:
        compass.show()
        other.show()
        for tenths in range(3600):
            compass.course(tenths)
            other.course(tenths)
            pose(compass.frame, tenths)
            check(compass.frame == other.frame, f"pixels differ from reference at {tenths}")
    finally:
        compass.close()
        other.close()
    print("Needle and digits match at all 3,600 bearings, pixel for pixel with the reference")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", nargs="?", help="the European 13/22.00 DVD")
    parser.add_argument("--measure", action="store_true")
    parser.add_argument("--all-bearings", action="store_true")
    parser.add_argument("--all-releases", action="store_true")
    parser.add_argument("--compass-disc", type=Path, help="graphical disc to time and probe")
    args = parser.parse_args()
    programs = check_media()
    selected = programs[150, True]
    if args.compass_disc:
        if not args.iso:
            parser.error("--compass-disc needs the European DVD")
        with args.compass_disc.open("rb") as media:
            selected = CompassProgram.read(media)
        if not selected.graphical:
            parser.error("--compass-disc needs a graphical disc")
    if not args.iso:
        return
    image = ce.Image(ce.read_iso(args.iso), args.iso)
    check_abi(image)
    # A disc linked by number is only right where the numbers still name the same functions.
    graphics = image.module(instrument.GFX)
    check(
        all(graphics.by_ord.get(n) == name for n, name in instrument.SYMBOLS.items()),
        "GraphicsLib ordinals",
    )
    step, xip = selected.step, selected.xip
    # Exercise the actual disc. Compare it with a build using the other startup protocol.
    if selected.handshake:
        files = build(step, True, xip, handshake=False)
        reference = CompassProgram(files, step, xip, True, False)
        check_missing(image, selected, reference)
    else:
        reference = programs[step, xip]
        check_missing(image, reference, selected)
    programs[step, xip] = selected
    check_client(image)
    check_screen(image, reference)
    check(lap_frames(image, selected) == lap_frames(image, reference), "pixels differ over a lap")
    plan, located = check_locator(image)
    live = []
    for program in programs.values():
        for base in (None,) if program.xip else (None, ROM_DLL_BASE):
            north = check_program_run(image, program, base)
        if program.handshake:
            live.extend(check_live(image, program, plan, north, msg) for msg in (False, True))
        else:
            check_screen(image, program)  # early builds never open the three events
    try:  # the file library's calls in the device's place
        ready = selected if selected.handshake else reference
        check_live(image, ready, plan[::-1], None, False)
    except GuestError as error:
        check("not raised: " + BOOT_EVENTS[0] in str(error), str(error))
    else:
        raise RuntimeError("Instrument check failed: woke on another library's calls")
    produced, visits = zip(*live)
    print(f"Startup events from the DVD's libraries  {len(live)} starts, both quits")
    print(f"Locate {located:.1f} ms, budget 50")
    report("Producer", produced, 50)
    report("Live start to quit", visits, 250)
    check_navi(image, programs.values())
    if args.measure or args.all_bearings:
        print("Probing", args.compass_disc or "in-memory 15-degree ROM")
    if args.measure:
        measure(image, selected)
    if args.all_bearings:
        check_bearings(image, selected, reference)
    if args.all_releases:
        del image, graphics
        gc.collect()
        check_releases(args.iso, selected, args.all_bearings)
    print(f"Passed graphical checks of {DLL} and compass.exe")


if __name__ == "__main__":
    main()
