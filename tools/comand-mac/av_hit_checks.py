"""Clicks on the original AVUnit.exe, offline, silent and without a window.

`check_av_hit(resources)` is the short run: the English journey. `python3 -B av_hit_checks.py ISO`
adds German with extended equipment, checks fixed equipment, walks all twelve media controllers
and FM against a twin that takes plain keys, times first frame and responses and saves PNGs in a
new temporary folder. Clicks are independent
samples of native 800x480 frames. Every process is checked for the disc's own code before and after.
"""

import struct
import sys
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from time import perf_counter as clock

import amplifier
import menu
from av import AUDIO, DIGIT, SOUND_SCREEN, AVUnit
from av_checks import LIST_HOLD, START, SYSTEM_ROOT, SYSTEM_TAB, p95, png
from av_dab import SERVICES, Receiver
from av_hit import hit, rotary, send, tab_keys
from av_sources import AUX, BT_AUDIO, DAB, DISC, INTERFACE, RADIO, REAR, SD, USB
from process_checks import check, check_program
from resources import Resources
from tuner import FM, MW
from unit import KEY_EVENT, KEYS, SUBMIT, Screen

KEY = {name[0]: code for name, code in KEYS.items()}
KEY.update({str(n): DIGIT + n for n in range(10)})


def path(seq):
    return tuple(KEY[k] for k in seq)


class Display(Screen):
    def __init__(self):
        super().__init__()
        self.times = []

    def __call__(self, process, code, ib, il):
        started = clock()
        super().__call__(process, code, ib, il)
        if code == SUBMIT:
            self.times.append(clock() - started)


class Trace(AVUnit):
    """Observe the IPI input and simulated sub CPU boundaries only."""

    def __init__(self, resources, sources, services=SERVICES):
        self.edges = []
        self.events = []
        super().__init__(
            resources.image,
            resources,
            display=Display(),
            now=START,
            line_status=menu.line_status(sources),
            digital=Receiver(services),
        )

    def post(self, slot, *args):
        if slot == KEY_EVENT:
            self.edges.append(self.process.u32(args[0] + 20))
        super().post(slot, *args)

    def _sub_cpu(self, code, data):
        self.events.append(code)
        super()._sub_cpu(code, data)


@contextmanager
def boot(data, sources=menu.SOURCES, times=None, services=SERVICES):
    begin = clock()
    u = Trace(data, sources, services)
    try:
        if times is not None:
            times["first frame"].append(clock() - begin)
        boot_events = [0x9181, 0x9281, 0x9281, 0x9281, 0x9288, 0x9287, 0x928C, 0x8189]
        check(u.events == boot_events, f"boot events {u.events}")
        check(len(u.frame) == 800 * 480 * 4 and len(set(u.frame)) > 8, "FM pixels")
        check_program(u.process)
        yield u
        check_program(u.process)
        if times is not None:
            times["scanout"].extend(u.display.times)
    finally:
        u.close()


def report(what, data):
    if data:
        print(
            f"{what}: {len(data)} samples, median {median(data) * 1000:.2f} ms, "
            f"p95 {p95(data):.2f} ms, max {max(data) * 1000:.2f} ms"
        )


def wait(u, ms=750):
    while ms:
        step = min(250, ms)
        u.tick(step)
        ms -= step


def rgb(u, x, y):
    i = 4 * (800 * y + x)
    return tuple(u.frame[i : i + 3])


def stripe(u, x, y):
    check(rgb(u, x, y) == (248, 88, 0), f"selection at {x}, {y} is {rgb(u, x, y)}")


def codes(u, since):
    n = u._sequence - since
    check(0 <= n <= 64, "requests in the log")
    return list(u.sub_cpu_requests.requests)[-n:] if n else []


def actions(u, since):
    return [(v[3], v[4]) for k, v in codes(u, since) if k == 0x9402]


def app_focus(u):
    p = u.process
    return p.u16(p.u32(p.u32(u.manager + 0x344) + 0xE8) + 0xBC0)


def foreground(u):
    p = u.process
    return p.u32(u.manager + 0x2AC), u.mode, u.dialog, app_focus(u)


def on_fm(u, frequency):
    check(u.mode == 0 and u.tuner.band == FM, f"FM, not mode {u.mode}")
    tuned = u.tuner.frequency, u.shown_frequency
    check(tuned == (frequency, frequency), f"tuned {frequency}, not {tuned}")


class Steps:
    """Clicks and turns on one unit, with the time each takes to the settled screen."""

    def __init__(self, u, folder=None, timing=None):
        self.u, self.folder = u, folder
        self.timing = defaultdict(list) if timing is None else timing

    def shot(self, name):
        if self.folder:
            png(self.u.frame, self.folder / f"{name}.png")

    def lookup(self, x, y, expected=None):
        u, times = self.u, self.timing["hit only"]
        before = u.process.steps, u.process.heap_used, u.frame, len(u.edges)
        begin = clock()
        keys = hit(u, x, y)
        times.append(clock() - begin)
        check(
            before == (u.process.steps, u.process.heap_used, u.frame, len(u.edges)),
            "a click only reads",
        )
        if expected is not None:
            check(
                keys == path(expected), f"({x}, {y}) gives {keys}, not {expected}: {foreground(u)}"
            )
        return keys

    def act(self, keys, group, hold=0, changed=False):
        u = self.u
        before, count = u.frame, len(u.edges)
        begin = clock()
        send(u, keys, hold)
        if changed:
            for _ in range(18):
                if before != u.frame:
                    break
                u.tick(16)
            check(before != u.frame, f"{group} {keys} redraws: {foreground(u)}")
        self.timing[group].append(clock() - begin)
        edges = [v for k in keys for v in (k, 0)]
        check(u.edges[count:] == edges, f"press and release of {keys}: {u.edges[count:]}")

    def click(self, x, y, expected=None, *, group="click", hold=0, changed=False):
        keys = self.lookup(x, y, expected)
        check(keys, f"({x}, {y}) does nothing: {foreground(self.u)}")
        self.act(keys, group, hold, changed)
        self.timing[group][-1] += self.timing["hit only"][-1]
        return keys

    def press(self, seq):
        self.act(path(seq), "other keys")

    def wheel(self, delta, expected):
        code = rotary(self.u, delta)
        check(code == KEY[expected], f"wheel {delta} gives {code}")
        self.act((code,), "common input", changed=True)


def tabs(s, extended):
    u = s.u
    home = u.frame
    for x, y in [(-1, 90), (800, 89), (28, 12), (200, 480)]:
        s.lookup(x, y, "")
    # Samples on both sides of each measured seam, including the 120..135 and 372..388
    # columns that the old host bar attributed to the next item.
    edges = [0, 136, 286, 389, 538, 718, 800]
    for i, seq in enumerate(("ule", "ue", "ure", "urre", "urrre", "urrrre")):
        for x in (edges[i], edges[i + 1] - 1):
            check(s.lookup(x, 90, seq) == tab_keys(u, i), f"tab {i}")
    for x, route in [(65, 0x02000250), (330, 0x05000100), (608, SYSTEM_TAB), (750, 0x06000100)]:
        s.click(x, 90, group="route request")
        check(u.target == route, f"tab at {x} asks for {u.target}, not {route}")
        frozen = u.frame
        u.show(SYSTEM_ROOT)
        u.tick(250)
        check(u.frame == frozen, "a hidden program leaves the screen alone")
        u.show(AUDIO)
        wait(u, 250)
        check(u.frame == home, "the screen returns")
    s.click(201, 88, "ulllle")
    check(app_focus(u) == 2001, "the source list opens on FM")
    s.shot("sources")
    if extended:
        s.lookup(220, 32, "e")
        stripe(u, 200, 59)
    else:
        s.lookup(220, 32, "")
        s.lookup(220, 445, "")
        stripe(u, 200, 118)
    installed = menu.ALL_SOURCES if extended else menu.SOURCES
    ids = tuple(source for source in installed if source != DAB)  # DAB is in Bands
    source_frame = u.frame
    # Actual source IDs come from the AppLine object. Use all visible sources, including the
    # scrolled positions. No Enter on a source whose hardware peer is unavailable.
    for i, expected in enumerate(ids[1:], 1):
        if extended and i >= 8:
            s.click(475, 470, "d", group="common input", changed=True)
        else:
            s.wheel(1, "d")
        check(app_focus(u) == expected, f"source {expected}, not {app_focus(u)}")
        if not extended:
            s.lookup(240, 91 + 59 * i, "e")
    if extended:
        s.shot("sources-end")
        stripe(u, 200, 472)
        s.lookup(244, 31, "u" * 7 + "e")
    for j in range(len(ids) - 2, -1, -1):
        s.wheel(-1, "u")
        check(app_focus(u) == ids[j], f"source {ids[j]}, not {app_focus(u)}")
    check(u.frame == source_frame, "turning back restores the list")
    s.click(240, 32 if extended else 90, "e")
    check(u.frame == home, "FM returns")
    # Move over Video without activating the unserved media peer.
    s.press("u")
    s.wheel(1, "r")
    s.wheel(1, "r")
    check(app_focus(u) == 4000, "Video tab")
    s.wheel(-1, "l")
    s.wheel(-1, "l")
    s.press("d")
    check(u.frame == home, "FM returns")


def dial(s):
    u = s.u
    home = u.frame
    check(rgb(u, 300, 225) == (240, 72, 0), "dial needle")
    for x, y, sequence, frequency in [
        (466, 211, "r", 1038),
        (234, 328, "l", 1055),
        (120, 209, "ll", 1078),
        (638, 328, "rr", 1055),
    ]:
        n = u._sequence
        s.click(x, y, sequence, group="dial first changed frame", changed=True)
        check(u.tuner.frequency != frequency, "the dial has not arrived")
        s.lookup(460, 209, "")  # in flight
        wait(u, 1500)
        on_fm(u, frequency)
        requests = [k for k, _ in codes(u, n)]
        check(
            requests.count(0x9209) == 1 and requests.count(0x920A) == len(sequence),
            f"one arrival after {len(sequence)} turns: {requests}",
        )
        if frequency == 1055:
            check(u.frame == home, "the same station gives the same screen")
        else:
            s.shot(f"fm-{frequency}")
    s.click(390, 267, "e")
    check(u.mode == 4, "the centre opens Presets")
    s.click(793, 211, "b")
    wait(u)
    check(u.frame == home, "a click outside the list closes it")


def verify_scroll(s):
    u = s.u
    base = u.frame

    def scroll(group):
        for _ in range(8):
            s.click(443, 470, "d", group=group, changed=True)
        s.lookup(262, 31, "u" * 7 + "e")
        for _ in range(8):
            s.click(443, 10, "u", group=group, changed=True)
        # At logical slot 1 the view still starts at 1. Visit Autostore and come back to
        # restore the initial viewport, not just the selected station.
        s.lookup(262, 31, "e")
        s.click(443, 10, "u", group=group, changed=True)
        s.click(443, 470, "d", group=group, changed=True)
        check(u.frame == base, "scrolling back restores the list")

    scroll("common input")
    p = u.process
    used, handles = p.heap_used, len(p.objects)
    scroll("warm repeat")
    growth = p.heap_used - used, len(p.objects) - handles
    check(growth == (0, 0), f"warm scrolling grows heap and handles by {growth}")


def radio(s, german):
    u = s.u
    edges = [0, 175, 396, 535, 661, 800] if german else [0, 177, 381, 522, 650, 800]
    for i, seq in enumerate(("dlle", "dle", "de", "dre", "drre")):
        for x in (edges[i], edges[i + 1] - 1):
            s.lookup(x, 445, seq)
    s.click(70, 446, "dlle")
    check(u.mode == 2, "Radio options")
    shift = 118 if REAR in u.sources else 0  # two additional rear-output rows
    stripe(u, 48, 236 - shift)
    s.lookup(100, 42, "")
    s.lookup(100, 238 - shift, "e")
    s.lookup(100, 239 - shift, "de")
    s.shot("options")
    s.click(130, 212 - shift, "e")
    check(u.mode == 10, "Station list")
    stripe(u, 580, 236 - shift)
    s.shot("stations")
    # The same pixel is covered by the active pane in English and by its parent in German.
    s.lookup(486, 266 - shift, "bde" if german else "de")
    h = u.sub_cpu_requests.handlers
    pending = []
    original = h[0x9209, 4]

    def withheld(data):
        pending.append(data)
        return u._acknowledge()

    h[0x9209, 4] = withheld
    try:
        s.click(625, 267 - shift, "de", group="withheld tune")
        wait(u, 250)
        check(len(pending) == 1 and u.mode == 10, "waiting for the receiver")
        check(u.shown_frequency == u.tuner.frequency == 1055, "not tuned yet")
        s.shot("station-wait")
    finally:
        h[0x9209, 4] = original
    for ev in u.tuner.commands[0x9209, 4](pending[0]):
        u._sub_cpu(*ev)
    u._settle(tick=True)
    wait(u)
    on_fm(u, 1038)
    s.shot("station-reply")
    s.click(67, 442)
    s.click(132, 212 - shift, "e")
    s.click(200, 268 - shift, "bde", group="parent pane")
    check(u.mode == 7, "frequency entry")
    s.shot("frequency-entry")
    n = u._sequence
    s.press("985")
    s.click(364, 268, "e")
    wait(u)
    check((0xB2, 110) in actions(u, n), "entered frequency")
    on_fm(u, 985)
    s.click(60, 440)
    n = u._sequence
    s.click(167, 387 - shift, "ddde")
    s.click(118, 445 - shift, "de")
    check(u.tuner.flags == 0xC0 and [k for k, _ in actions(u, n)] == [0xD0, 0xD1], "switches")
    wait(u)  # The TA checkmark follows the receiver's report on a later guest refresh.
    s.shot("switches")
    s.click(790, 288, "b")
    wait(u)
    s.click(250, 445)
    check(u.mode == 4, "Presets")
    s.shot("presets")
    verify_scroll(s)
    n = u._sequence
    s.click(262, 211, "dde")
    wait(u)
    check((0x57, 3) in actions(u, n), "preset recalled")
    on_fm(u, 1055)
    s.click(243, 435)
    n = u._sequence
    s.click(278, 386, "ddddde", group="long press", hold=LIST_HOLD)
    wait(u)
    check((0x58, 6) in actions(u, n) and u.tuner.slots[5] == 1055, "long press stores")
    on_fm(u, 1055)
    s.click(254, 447)
    n = u._sequence
    s.click(257, 31, "ue")
    wait(u)
    check((0x54, 1) in actions(u, n), "Autostore")
    s.shot("autostore")
    if u.mode == 4:
        s.click(782, 202, "b")
        wait(u)
    s.click(433, 445)
    wait(u)
    check(u.process.u32(u.fm + 0x3424) == 1, "Info is open")
    s.shot("info")
    s.click(398, 268, "ub")
    wait(u)
    check(u.process.u32(u.fm + 0x3424) == 0, "Info is closed")
    s.click(568, 447)
    check(u.mode == 9, "FM bands")
    s.shot("bands")
    n = u._sequence
    s.click(582, 327, "dde" if DAB in u.sources else "de", group="band change")
    wait(u)
    check(u.mode == 1 and u.tuner.band == MW and (0x12, 0x92) in actions(u, n), "medium wave")
    s.shot("mw")
    s.click(520, 445)
    check(u.mode == 8, "medium wave bands")
    s.click(521, 268, group="band change")
    wait(u)
    check((0x12, 0x91) in actions(u, n), "back on FM")
    on_fm(u, 1055)


def sound(s):
    u, p = s.u, s.u.process
    keys = s.lookup(708, 447)
    check(keys[-1] == 1, "Sound ends with Enter")
    s.act(keys[:-1], "focus Sound")
    waiting = u.frame
    h = u.sub_cpu_requests.handlers
    original = h[amplifier.QUERY]
    n = u._sequence
    h[amplifier.QUERY] = lambda _: u._acknowledge()
    try:
        s.click(709, 444, "e", group="withheld sound")
        u.tick(100)
        check([k for k, _ in codes(u, n)] == [0x9102], "Sound asks the amplifier")
        check(u.frame == waiting and u.sound_page is None, "nothing is shown before the reply")
        s.shot("sound-wait")
    finally:
        h[amplifier.QUERY] = original
    u._sub_cpu(*u.amplifier.report())
    u._settle(tick=True)
    check(u.sound_page == ("main", 1) and u.frame != waiting, "Sound opens on the reply")
    s.shot("sound")
    s.lookup(655, 446, "")
    s.press("u")
    check(app_focus(u) == 2000 and u.sound_page == ("main", None), "focus in the tab bar")
    s.shot("sound-tab")
    s.wheel(1, "r")
    s.wheel(-1, "l")
    s.click(72, 237, "dle")
    check(u.sound_page.name == "treble" and rotary(u, -1) == 16, "treble turns vertically")
    n = u._sequence
    s.click(98, 144, "uuuu", group="adjustment", changed=True)
    check(u.levels[0] == 0, "a tone is written after a pause")
    wait(u)
    check(u.levels == (4, 0, 0, 0) and (0x2B, 14) in actions(u, n), "treble")
    s.shot("treble")
    s.click(75, 384, "e")
    check(u.sound_page == ("main", 0), "treble closes")
    s.click(213, 385, "re")
    check(u.sound_page.name == "bass", "bass opens")
    s.click(210, 242, "ddd", group="adjustment", changed=True)
    wait(u)
    check(u.levels == (4, -3, 0, 0) and (0x2A, 7) in actions(u, n), "bass")
    s.shot("bass")
    s.click(212, 391, "e")
    s.click(552, 252, "re", group="spatial open")
    check(u.sound_page.name == "balance-fader" and rotary(u, 1) == 19, "balance turns across")
    n = u._sequence
    s.click(554, 246, "rruu", group="adjustment", changed=True)
    wait(u, 250)
    check(u.levels == (4, -3, 2, 2), f"balance and fader {u.levels}")
    check(actions(u, n) == [(0x25, 4)] * 2 + [(0x24, 4)] * 2, "one step for each press")
    s.shot("spatial")
    s.lookup(554, 246, "")
    s.click(536, 264, "lllddd", group="adjustment", changed=True)
    wait(u, 250)
    check(u.levels == (4, -3, -1, -1), f"balance and fader {u.levels}")
    s.click(532, 446, "e")
    check(u.sound_page == ("main", 2), "balance closes")
    s.click(60, 446, "de", group="Sound close")
    wait(u)
    check(u.sound_page is None, "Sound closes")
    s.click(710, 440, "e", group="Sound open")
    check(u.sound_page.name == "main" and u.levels == (4, -3, -1, -1), "settings survive")
    check(struct.unpack("4b", p.read(u.sound + 0xE0, 4)) == u.levels, "the unit holds them")
    s.shot("sound-restored")
    sound_tabs(s)
    s.click(66, 442, "de", group="Sound close")
    wait(u)
    on_fm(u, 1055)


def sound_tabs(s):
    """A tab chosen while Sound is open: from a control, from Back, from an editor, from the bar."""
    u = s.u

    def reopen():
        s.click(710, 440, group="Sound open")
        check(u.sound_page == ("main", 1), f"Sound reopens: {u.sound_page}")

    def leave(keys):
        """System takes the screen. Audio comes back on FM, as after plain keys."""
        s.click(608, 90, keys, group="route request")
        check(u.target == SYSTEM_TAB, f"System from Sound asks for {u.target}")
        u.show(SYSTEM_ROOT)
        u.tick(250)
        u.show(AUDIO)
        wait(u, 250)
        check(u.sound_page is None, "Sound is closed on return")
        on_fm(u, 1055)

    check(u.sound_page == ("main", 1), "Sound controls have the focus")
    leave("urrre")
    reopen()
    s.press("d")
    check(u.sound_page == ("main", 3), "Back button")
    leave("uue")  # the bar now remembers System
    reopen()
    s.click(72, 237, group="common input")
    check(u.sound_page.name == "treble", "treble opens")
    check(tab_keys(u, 3) == path("b"), "a tab click closes the editor first")
    s.click(608, 90, "b", group="Sound close")
    check(u.sound_page.name == "main", "one Back closes the editor")
    wait(u, 750)
    s.press("u")
    s.click(201, 88, "llle")  # Audio from the bar opens the sources over Sound
    check(app_focus(u) == 2001, f"sources over Sound: {foreground(u)}")
    s.shot("sound-sources")
    s.click(720, 340, "b")
    wait(u)
    s.press("d")
    check(u.sound_page is not None, "Sound is still open")


def switch(data, folder):
    """Check fixed equipment across night and language changes, then withhold media replies."""
    for video in (False, True):
        start, new = (menu.SOURCES, menu.ALL_SOURCES) if video else (menu.ALL_SOURCES, menu.SOURCES)
        with boot(data, start) as u:
            s = Steps(u, folder)
            u.show(SYSTEM_ROOT)
            u.apply_settings(4 if video else 1, True)
            u.show(AUDIO)
            wait(u, 250)
            s.lookup(525, 445, "de" if video else "dre")
            s.click(201, 88, "ue")
            initial = u.frame
            s.lookup(210, 31, "" if video else "e")
            try:
                u.set_sources(menu.line_status(new))
            except ValueError as exc:
                check("equipment" in str(exc), "the equipment guard")
            else:
                check(False, "equipment changed on a running unit")
            wait(u, 250)
            check(u.frame == initial, "an open list keeps its sources")
            s.press("be")
            check(u.frame == initial, "reopening keeps the equipment")
            s.lookup(210, 31, "" if video else "e")
            s.shot("night-de-six" if video else "night-en-nine")
            if video:
                s.press("b")
            n = u._sequence
            h = u.sub_cpu_requests.handlers
            original = h[0x9402, 7]
            h[0x9402, 7] = lambda _: u._acknowledge()
            try:
                if video:
                    s.click(462, 90, "rre")
                else:
                    s.click(190, 91, "de")
                check(actions(u, n) == [(0x12, 0x34 if video else 0x32)], "media is asked for")
                check(app_focus(u) == (4000 if video else 2012), f"focus {app_focus(u)}")
                check(u.tuner.band == FM and u.target is None, "no media is claimed")
            finally:
                h[0x9402, 7] = original


class Pair(Steps):
    """Steps on one unit; a second long-lived unit takes the same keys one by one, each painted."""

    def __init__(self, u, plain, times):
        super().__init__(u, timing=times)
        self.plain = plain
        self.compare("boot")

    def compare(self, what):
        state = lambda u: (
            foreground(u),
            (u.source, u.audio, u.video, u.selection.rear, u.selection.boost),
            (u.levels, u.tuner.frequency, u.tuner.slots, u.tuner.flags, u.target),
            u.edges,
            list(u.sub_cpu_requests.requests),
        )
        check(state(self.u) == state(self.plain), f"selection, keys and peer traffic after {what}")
        check(len(self.u.frame) == 800 * 480 * 4, "a full frame")
        check(self.u.frame == self.plain.frame, f"pixels after {what}")

    def act(self, keys, group=None, hold=0, changed=False, *, delays=()):
        a, b = self.u, self.plain
        turn = len(keys) == 1 and keys[0] in (KEY["u"], KEY["d"], KEY["l"], KEY["r"])
        super().act(keys, group or ("single turn" if turn else "paired input"), hold, changed)
        for key in keys:
            b.key(key)
        # Single keys paint between turns. Match virtual time before comparing periodic
        # receiver requests.
        delta = a.process.now - b.process.now
        if delta:
            (b if delta > 0 else a).tick(abs(delta))
        for ms in delays:
            a.tick(ms)
            b.tick(ms)
        self.compare(f"{keys} on controller {foreground(a)}")

    def click(self, x, y, expected, *delays):
        keys = self.lookup(x, y, expected)
        check(keys, f"({x}, {y}) does nothing: {foreground(self.u)}")
        self.act(keys, delays=delays)

    def tab(self, x, index, expected, *delays):
        keys = self.lookup(x, 92, expected)
        check(keys == tab_keys(self.u, index), f"tab {index} gives {keys}")
        self.act(keys, delays=delays)

    def turn(self, seq):
        for code in seq:
            key = rotary(self.u, -1 if code in "lu" else 1)
            check(key == KEY[code], f"wheel {code} gives {key}")
            self.act((key,))

    def source(self, source, begin="ue"):
        self.tab(200, 1, begin)
        n = [s for s in self.u.sources if s != DAB].index(source)
        base = 32 if REAR in self.u.sources else 91
        if n < 8:
            self.click(243, base + n * 59, "d" * n + "e", 750)
        else:
            self.turn("d" * 7)
            for _ in range(7, n):
                self.click(475, 470, "d")
            self.click(243, 445, "e", 750)

    def show(self):
        for u in (self.u, self.plain):
            u.show(SYSTEM_ROOT)
            u.tick(1000)
            u.show(AUDIO)
            u.tick(750)
        self.compare("System and back")

    def front(self, expected):
        controller = foreground(self.u)[0]
        check(controller == expected, f"controller {controller}, not {expected}")


@contextmanager
def pair(data, sources, times, services=SERVICES):
    with boot(data, sources, services=services) as a, boot(data, sources, services=services) as b:
        for u in (a, b):
            u.tick(500)
        yield Pair(a, b, times)


def compare(data, times):
    """FM, its lists and Sound against plain keys."""
    with pair(data, menu.SOURCES, times) as s:
        for seq, point, delay in [
            ("ue", (203, 90), 0),
            ("dd", None, 0),
            ("b", (720, 340), 0),
            ("ddlle", (72, 446), 0),
            ("e", (170, 212), 0),
            ("bde", (183, 270), 0),
            ("985", None, 0),
            ("e", (370, 268), 750),
            ("dre", (260, 440), 0),
            ("dde", (242, 211), 750),
            ("drrre", (694, 442), 0),
            ("le", (64, 231), 0),
            ("uuu", (116, 158), 750),
            ("e", (50, 390), 0),
            ("rre", (500, 377), 0),
            ("rruu", (554, 246), 250),
            ("e", (526, 444), 0),
            ("de", (65, 439), 750),
        ]:
            if point:
                s.click(*point, seq, delay)
            else:
                s.act(path(seq), delays=(delay,))


# Media journeys. Each starts and ends on FM and visits the controllers named in its title.


def removable(s, device):
    """CD (2), SD (10) or USB (11)."""
    home = s.u.frame
    s.source(device)
    s.front({DISC: 2, SD: 10, USB: 11}[device])
    body = s.u.frame
    check(body != home, "the device screen")
    s.lookup(405, 445, "")
    s.lookup(730, 445, "")
    s.lookup(400, 220, "")
    s.lookup(560, 445, "de")
    s.click(60, 445, "dle")
    s.lookup(60, 268, "")
    s.lookup(60, 386, "de" if REAR in s.u.sources else "")
    s.lookup(60, 445, "dde" if REAR in s.u.sources else "e")
    s.click(790, 180, "b", 250)
    s.click(400, 250, "u")
    check(s.u.frame == body, "options close")
    s.click(560, 445, "dre")
    s.lookup(500, 270, "dddde" if USB in s.u.sources else "")
    s.click(505, 32, "e", 500)
    s.click(505, 150, "de", 500)
    s.turn("ddu")
    s.click(786, 469, "d")
    s.turn("dddd")
    s.lookup(500, 32, "uuuuuuue")
    s.click(786, 9, "u")
    s.click(55, 200, "b", 250)
    s.tab(205, 1, "uue")
    s.click(242, 32 if USB in s.u.sources else 91, "e", 750)
    s.front(1)
    check(s.u.frame == home, "FM returns")


def register(s):
    """Media Interface (13), Music Register (12), capacity (27) and DVD (5)."""
    full = REAR in s.u.sources
    s.source(INTERFACE)
    s.front(13)
    root = s.u.frame
    s.lookup(395, 445, "")
    s.lookup(730, 445, "")
    s.lookup(565, 445, "dre")
    s.click(65, 445, "de")
    s.lookup(55, 386, "de" if full else "")
    s.lookup(55, 445, "dde" if full else "e")
    s.click(777, 225, "b", 250)
    s.click(565, 445, "re")
    s.click(505, 150, "dde", 750)
    s.front(12)
    s.lookup(410, 445, "")
    s.lookup(730, 445, "")
    s.click(85, 445, "dle")
    options = s.u.frame
    s.lookup(195, 270, "")
    s.lookup(195, 386, "")
    s.lookup(195, 445, "de")
    # The rear equipment adds two rows. Scrolling moves the painted slots.
    if full:
        s.lookup(591, 250, "")
        s.click(591, 469, "d")
        s.click(591, 469, "d")
        s.lookup(200, 327, "")
        s.lookup(200, 268, "uue")
        s.click(591, 9, "u")
        s.click(200, 268, "ue", 750, 750)
    else:
        s.turn("d")
        s.click(200, 327, "ue", 750, 750)
    s.front(27)
    info = s.u.frame
    check(options != info, "Memory info")
    s.lookup(10, 12, "b")
    s.lookup(790, 441, "b")
    s.click(399, 210, "e", 250)
    s.front(12)
    check((s.u.frame != options) == full, "options after Memory info")
    s.click(200, 268 if full else 327, "e", 750, 750)
    check(s.u.frame == info, "Memory info again")
    s.click(792, 210, "b", 250)
    s.front(12)
    s.click(570, 445, "re")
    row = 4 if USB in s.u.sources else 3
    s.click(500, 32 + 59 * row, "d" * row + "e", 750)
    s.front(13)
    check(s.u.frame == root, "Media Interface returns")
    s.tab(460, 3, "urre", 750)
    s.front(5)
    for x in (304, 381, 730):
        s.lookup(x, 445, "")
    if full:
        s.click(70, 445, "dle")
        s.lookup(110, 390, "")
        s.lookup(110, 445, "e")
        s.lookup(110, 478, "")
        s.lookup(545, 390, "")
        s.click(545, 470, "d")
        s.lookup(110, 385, "ue")
        s.lookup(110, 445, "e")
        s.click(781, 210, "b", 250)
    else:
        s.lookup(70, 445, "")
    s.click(560, 445, "re" if full else "de")
    s.click(55, 200, "b", 250)
    s.tab(205, 1, "uulle", 750)
    s.front(13)
    check(s.u.frame == root, "Audio returns")
    s.tab(620, 4, "urrre")
    check(s.u.target == SYSTEM_TAB, "System is asked for")
    s.show()
    check(s.u.frame == root, "Media Interface after System")
    s.source(RADIO, "ullle")
    s.front(1)


def revisit(s):
    """The changer list: each source owns one, and a hidden one keeps another cursor."""
    s.source(INTERFACE)
    s.front(13)
    for footer, y, sequence, destination in (
        ("dre", 327, "ddddde", 14),
        ("dre", 268, "dddde", 13),
        ("dre", 150, "dde", 12),
        ("de", 91, "de", 10),
        ("de", 209, "ddde", 11),
        ("de", 327, "ddddde", 14),
        ("de", 268, "dddde", 13),
    ):
        s.click(550, 445, footer)
        s.lookup(505, 32, "e")
        s.click(505, y, sequence, 750)
        s.front(destination)
    s.source(RADIO)
    s.front(1)


def auxiliary(s, source):
    """AUX (15) or rear AUX (17)."""
    s.source(source)
    s.front(17 if source == REAR else 15)
    s.lookup(215, 92, "ue")
    s.lookup(375, 250, "")
    if source == AUX:
        s.click(460, 445, "e")
        s.lookup(410, 385, "e")
        s.lookup(410, 445, "de")
        s.turn("du")
        s.click(410, 445, "de", 500)
        check(s.u.selection.boost, "boost")
        s.click(60, 445, "le")
        s.lookup(60, 325, "e" if REAR in s.u.sources else "")
        s.lookup(60, 445, "dde" if REAR in s.u.sources else "e")
    else:
        s.click(75, 445, "e")
        s.lookup(60, 385, "")
        s.lookup(60, 445, "e")
    s.click(775, 250, "b")
    s.click(740, 445, "re" if source == REAR else "rre", 750)
    s.front(SOUND_SCREEN)
    s.click(60, 445, "de", 750)
    s.front(17 if source == REAR else 15)
    s.source(RADIO)
    s.front(1)


def bluetooth(s):
    """Bluetooth audio (14)."""
    s.source(BT_AUDIO)
    s.front(14)
    s.lookup(375, 445, "")
    s.lookup(720, 445, "")
    s.lookup(550, 445, "dre")
    s.click(65, 445, "de")
    s.lookup(195, 330, "")
    s.lookup(195, 385, "e")
    s.lookup(195, 445, "de")
    s.click(195, 385, "e")
    s.lookup(670, 385, "e")
    s.click(670, 445, "de", 500)
    check(s.u.selection.boost, "boost")
    s.click(550, 445, "dre")
    s.click(510, 32, "e", 500)
    s.click(510, 150, "de", 500)
    s.click(40, 290, "b", 250)
    s.click(320, 210, "u")
    s.lookup(550, 445, "de")
    s.source(RADIO)
    s.front(1)


def video(s):
    """DVD (5), TV (6) and video AUX (16) with its picture adjustments."""
    s.tab(450, 3, "urre", 750)
    s.front(5)
    s.tab(450, 3, "ue")
    s.click(510, 91, "e", 750)
    s.front(6)
    for x in (70, 190, 360, 516, 717):
        s.lookup(x, 445, "")
    s.tab(206, 1, "ulle", 750)
    s.front(1)
    s.tab(450, 3, "urre", 750)
    s.front(6)
    s.tab(450, 3, "ue")
    s.lookup(510, 32, "")
    s.lookup(510, 91, "e")
    s.click(510, 209, "dde", 750)
    s.front(16)
    blank = s.u.frame
    s.click(302, 211, "e", 750)
    check(s.u.frame != blank, "the controls appear")
    s.lookup(550, 445, "re")
    s.lookup(725, 445, "rre")
    s.click(352, 221, "u", 250)
    s.click(352, 221, "e", 750)
    check(s.u.frame == blank, "the controls hide")
    s.click(301, 210, "e", 750)
    s.click(70, 445, "e")
    full = REAR in s.u.sources
    s.lookup(180, 32 if full else 150, "e")
    s.lookup(180, 91 if full else 209, "de")
    s.turn("du")
    origin = 32 if full else 150
    slider = 541 if full else 395
    for i, operation in enumerate((18, 25, 29)):  # monitor calls of the three adjustments
        s.click(180, origin + 59 * i, "de" if i else "e", 250)
        s.u.monitor.calls.clear()
        s.click(slider, 151, "ueeu", 250)
        check(list(s.u.monitor.calls).count(operation) == 2, "two picture steps")
        s.lookup(slider, 151, "")
        s.click(slider, 235, "eed" * 3, 250)
        s.lookup(slider, 235, "")
        s.click(slider, 392, "e", 250)
    s.click(768, 220, "b")
    s.click(470, 445, "re")
    s.click(400, 445, "de", 500)
    check(s.u.selection.boost, "boost")
    s.tab(210, 1, "uulle", 750)
    s.front(1)


def digital(s):
    """DAB (9) with nothing to receive."""
    s.click(581, 445, "dre")
    s.click(583, 209, "e", 750)
    s.front(9)
    s.lookup(728, 445, "")
    s.lookup(435, 445, "dllllrre")
    s.lookup(578, 445, "dllllrrre")
    s.click(91, 445, "dlllle")
    s.lookup(170, 151, "")
    s.lookup(170, 211, "e")
    s.click(785, 258, "b")
    s.click(260, 445, "re")
    s.lookup(257, 32, "ue")
    s.lookup(257, 91, "e")
    s.turn("du")
    s.click(785, 258, "b")
    s.click(437, 445, "re", 500)
    s.click(387, 269, "ub", 500)
    s.click(575, 445, "dllllrrre")
    s.lookup(578, 210, "e")
    s.click(578, 268, "de", 750)
    s.front(1)


def services(s):
    """DAB (9) with its services, the station list and the arrows in its heading."""
    s.click(581, 445, "dre")
    s.click(583, 209, "e", 750)
    s.front(9)
    s.lookup(437, 445, "dllllrre")
    s.lookup(720, 445, "dllllrrrre")
    s.click(91, 445, "dlllle")
    s.click(222, 155, "e", 750)
    listed = s.u.frame
    s.lookup(129, 32, "")
    s.lookup(400, 32, "")
    s.click(745, 32, "r", 750)
    s.lookup(745, 32, "")
    s.click(129, 32, "l", 750)
    check(s.u.frame == listed, "the current programmes return")
    s.click(235, 245, "de", 1500)
    check(s.u.selection.digital.service == 0x4ABC, "BETA is tuned from the list")
    s.click(260, 445, "dllllre")  # the list left the focus in the body
    s.lookup(240, 90, "e")
    s.lookup(240, 150, "de")
    s.click(240, 35, "ue", 1500)  # Autostore
    s.click(785, 258, "b", 750)
    s.click(575, 445, "rre")
    s.click(578, 268, "de", 750)
    s.front(1)


def media(data, sources, times):
    """Every media controller the equipment has, each journey on a fresh pair of units."""
    journeys = [(removable, d) for d in (DISC, SD, USB) if d in sources]
    journeys += [(register,), (video,), (auxiliary, AUX)]
    if REAR in sources:
        journeys += [(auxiliary, REAR), (bluetooth,), (digital,), (services,), (revisit,)]
    for exercise, *args in journeys:
        with pair(data, sources, times, {} if exercise is digital else SERVICES) as s:
            exercise(s, *args)


def journey(data, german, folder=None, times=None):
    """FM, tabs, dial, options, lists and Sound with one language and equipment set."""
    with boot(data, menu.ALL_SOURCES if german else menu.SOURCES, times) as u:
        s = Steps(u, folder, times)
        s.shot("fm")
        tabs(s, german)
        dial(s)
        radio(s, german)
        sound(s)


def check_av_hit(resources, folder=None):
    journey(resources, False, folder)
    print("Passed clicks on original AVUnit")


if __name__ == "__main__":
    import ce

    iso = sys.argv[1]
    begin = clock()
    image = ce.Image(ce.read_iso(iso), iso)
    loaded = {code: Resources(image, code) for code in ("en", "de")}
    print(f"read and index {clock() - begin:.2f} s")
    times = defaultdict(list)
    for code, german in (("en", False), ("de", True)):
        folder = Path(tempfile.mkdtemp(prefix=f"comand-av-hits-{code}-"))
        journey(loaded[code], german, folder, times)
        print(folder)
    switch(loaded["en"], Path(tempfile.mkdtemp(prefix="comand-av-hits-switch-")))
    compare(loaded["en"], times)
    media(loaded["en"], menu.SOURCES, times)
    media(loaded["de"], menu.ALL_SOURCES, times)
    shown = ("first frame", "hit only", "single turn", "common input", "warm repeat", "scanout")
    for what in shown:
        report(what, times[what])
    for what, samples in times.items():
        if what not in shown:
            report(what, samples)
    print(f"passed {clock() - begin:.2f} s")
