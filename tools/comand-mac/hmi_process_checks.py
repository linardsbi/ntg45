"""HMIManager.exe with CarConditioner and PIM behind `hmi_process.Session`, offline and without
a window.

`python3 -B hmi_process_checks.py ISO` after `run` has built the native library runs one journey:
boot, refusals, a tab round trip, the keyboard over PIM, the Save question with its default, the
other button and Back, the timed notice, the speller's OK, a notice with a count and every way
back. PIM closes the keyboard itself. All names are synthetic and stay in memory. `--measure
[VISITS]` then times a fresh session: boot, tabs, the keyboard, presses, idle time, the relay and
scanout.

`--short` runs the smoke of the window's surface alone.

`--gates [NAME...]` runs the gate trials of the design instead of the journey, all of them if none
is named. Each boots its own sessions and reports passed, partial or failed for what the guests
did; `error` means something changed and exits with 1.
"""

import os
import resource
import struct
import sys
from contextlib import contextmanager
from datetime import datetime
from math import ceil
from time import perf_counter, process_time
from types import SimpleNamespace

import ccn
import ce
import hmi
import hmi_process as hp
import media as removable
import menu
import painter_checks as paint
from av import AUDIO, BUSY_NOTICE
from av import NOTHING_FOUND as NOTHING_FOUND_AV
from av import SEARCH_NOTICE as SEARCH_NOTICE_AV
from av_checks import traffic
from av_media_checks import CHOOSE as CARD_KEYS
from av_media_checks import SOURCE as CARD_SOURCE
from av_sources import BT_AUDIO, DISC, DVD, RADIO, REGISTER, TV
from av_sources_checks import CAPACITY_CONTROLLER
from ccn import (
    AWAITING_CLOCK,
    CONSUMPTION_SCREEN,
    ENERGY_SCREEN,
    SAVE_TIME,
    SET_CLOCK,
    SUB_CPU_FORMAT,
    TIME_REPLY,
    CarConditioner,
)
from hmi_display import SHOWN, UNUSED
from ipi import COMMAND
from machine import GuestError
from peers import SECTOR
from pim import PHONE_LIST, PHONE_MENU, PHONE_VIEW
from pim_link_checks import OFF, RECEIVING, Run
from process import KDATA, Process
from process_checks import check, check_program
from resources import Resources
from settings_peer import (
    EXPORTED,
    IMPORTED,
    LANGUAGE_NOTICE,
    NOTHING_IMPORTED,
    NOTICE_HEADER,
    PROFILE,
    PROFILE_REPLY,
)
from settings_peer_checks import FAVOURITE, LANGUAGE, LANGUAGES, SD, TRANSFER, USB
from telephone import INQUIRY_MS, NOTHING_FOUND, SEARCH_NOTICE, TELEPHONE
from unit import KEYS, LINE_SHM, SUBMIT
from volume import Volume

NOW = datetime(2026, 1, 1, 12)
SYSTEM_TAB, SYSTEM_ROOT, TEL_TAB = 0x09000100, 0x09000B00, 0x05000100
BOOK_TAB, BOOK = 0x07000400, 0x07000001
QUESTION, SAVED, COUNTED = 0xC0E, 0xC07, 0xC1E
BACK_RESULT, SAVE_RESULT, DISCARD_RESULT, EXPIRED_RESULT = 6, 9, 10, 5
KEYBOARD_ROWS = 123  # opaque rows at the bottom of the keyboard's frame
ABSENT = [
    "avunit.exe",
    "navi.exe",
    "telephone.exe",
    "commmanager.exe",
    "browser.exe",
    "diag.exe",
    "dataserver.exe",
]
NOTICE_REPLY = struct.Struct("<IBBIHI")  # kind, show, flags, tag, token, result


LABELS = {
    "hmimanager.exe": "HMI",
    "carconditioner.exe": "CCN",
    "pim.exe": "PIM",
    "telephone.exe": "TEL",
    "browser.exe": "WEB",
    "avunit.exe": "AV",
}


class Log:
    """Every packet the bridge copies, as (sender, receiver, kind, packet)."""

    def __init__(self, session):
        self.packets = []
        session.bridge.watch = self

    def __call__(self, sender, receiver, queue, packet):
        (kind,) = struct.unpack_from("<I", packet)
        self.packets.append((LABELS[sender.EXE], LABELS[receiver.EXE], kind, packet))

    def of(self, sender, receiver, kind, start=0):
        return [p for s, r, k, p in self.packets[start:] if (s, r, k) == (sender, receiver, kind)]

    def commands(self, sender, receiver, code, start=0):
        """(info, data) of each command of that code, whether request or notification."""
        found = []
        for kind in (13, 15):
            for packet in self.of(sender, receiver, kind, start):
                *_, number, info, _ = COMMAND.unpack_from(packet)
                if number == code:
                    found.append((info, packet[COMMAND.size :]))
        return found

    def screens(self, sender, receiver, kind):
        """(flag, route) of show commands and their answers."""
        return [struct.unpack_from("<BI", p, 4) for p in self.of(sender, receiver, kind)]

    @property
    def results(self):
        """(tag, result) of each notice reply to PIM, matched to the request it answers."""
        asked = [
            (*NOTICE_HEADER.unpack_from(p, 4)[2:], struct.unpack_from("<H", p, 17)[0])
            for p in self.of("PIM", "HMI", 0xA0D)
        ]
        replies = [NOTICE_REPLY.unpack(p)[1:] for p in self.of("HMI", "PIM", 0xA06)]
        check([reply[:4] for reply in replies] == asked, "each reply names its own request")
        return [(reply[2], reply[4]) for reply in replies]

    def asked(self, client, start=0):
        """(show, tag) of each notice request of `client`."""
        requests = self.of(client, "HMI", 0xA0D, start)
        return [NOTICE_HEADER.unpack_from(p, 4)[2::2] for p in requests]

    def answered(self, client, start=0):
        """(tag, result) of each notice reply to `client`."""
        replies = self.of("HMI", client, 0xA06, start)
        return [(r[3], r[5]) for r in map(NOTICE_REPLY.unpack, replies)]


def host_replies(hmi):
    """Take what HMI Manager answered its own public client."""
    p = hmi.process
    api = p.modules["nstandardlib.dll"].address
    queue, buffer = hmi.client + 28, p.alloc(68)
    found = []
    while p.call(api(477), queue):
        check(not p.call(api(910), queue, buffer, 64, buffer + 64, 0), "public client reply")
        found.append(p.read(buffer, p.u32(buffer + 64)))
    return found


def changes(a, b):
    """How many pixels differ, and their inclusive bounds."""
    pixels = zip(memoryview(a).cast("I"), memoryview(b).cast("I"))
    changed = [i for i, (x, y) in enumerate(pixels) if x != y]
    xs = [i % 800 for i in changed]
    return len(changed), (min(xs), changed[0] // 800, max(xs), changed[-1] // 800)


def refused(hmi, layers):
    """A window operation the device does not serve."""
    p = hmi.process
    table = [layers.get(i, UNUSED) for i in range(8)]
    ib, ob = p.alloc(340), p.alloc(4)
    p.put(ib, bytes(20) + b"".join(struct.pack("<10i", *row) for row in table))
    try:
        p.devices["DTD1:"](SUBMIT, ib, 340, ob, 4)
    except GuestError:
        return True
    return False


def overlay_rows(session):
    """CarConditioner's frame is transparent above the keyboard and opaque in its rows."""
    above = bytes(800 * (480 - KEYBOARD_ROWS))
    check(session.system.frame[3::4] == above + b"\xff" * (800 * KEYBOARD_ROWS), "123 rows")


def boot(session, log):
    hmi, system, book = session.units
    check(session.absent == ABSENT, f"absent programs {session.absent}")
    check(hmi.invalid_reads == 1, "one read of a file that did not open")
    check(len({unit.process.pid for unit in session.units}) == 3, "distinct process ids")
    for unit in session.units:
        check(unit.process.u32(KDATA + 0x80C) == unit.process.pid, "identity in kernel data")
        check_program(unit.process)
    for unit in (system, book):
        name = f"NMSG_WAIT_ipi_HMIManager_observer_{unit.process.pid:X}_0"
        check(name in unit.process.named, "observer named for its own process")
    check(refused(hmi, {1: SHOWN}), "a flip without a capture fails")
    check(refused(hmi, {2: SHOWN}), "an unknown layer fails")

    # What HMI Manager sent as it booted waits for the first tick.
    queues = {
        hmi.shadows["ipi_CarCon_server"].wait: "CCN",
        hmi.shadows["ipi_PIM_server"].wait: "PIM",
    }
    backlog = [queues[wait] for wait in hmi.sent if wait in queues]

    # Refusals that the original code makes before anything is ready.
    session.select(SYSTEM_TAB)
    hmi.send(56, 1, 0, 0, QUESTION, 0, 71)
    refusal = [NOTICE_REPLY.unpack(b) for b in host_replies(hmi)]
    check(refusal == [(0xA06, 1, 0, QUESTION, 71, 0xFFFFFFFF)], f"notice refused: {refusal}")
    session.tick(50)
    unready = [struct.unpack("<IIBBHBI", p) for p in log.of("HMI", "CCN", 0x109)]
    check([(r[1], r[5]) for r in unready] == [(SYSTEM_TAB, 10)], "route refused: not ready")
    check(not system.submissions, "nothing shown")
    check(not log.of("CCN", "PIM", 15), "no keys yet")
    got = [receiver for sender, receiver, _, _ in log.packets if sender == "HMI"]
    check(set(backlog) == {"CCN", "PIM"}, "both programs were told something at boot")
    check(got[: len(backlog)] == backlog, "and get it in the order sent")
    print(f"boot backlog: {backlog.count('CCN')} to CCN, {backlog.count('PIM')} to PIM")

    session.equip()
    for name, group in (("CCN", 0x900), ("PIM", 0x700)):
        states = [struct.unpack_from("<II", p, 4) for p in log.of(name, "HMI", 0x100)]
        check((group, 1) in states, f"{name} reports ready")


def tab_round_trip(session, log):
    hmi, system, book = session.units
    session.select(BOOK_TAB)
    session.tick(100, 150)
    check(hmi.route == BOOK and session.front is book, "HMI Manager shows the Address Book")
    check(book.stack == [0] and not book.names and len(set(book.frame)) > 4, "its empty list")

    for program, other, arrow, route in (
        (book, system, "right", SYSTEM_ROOT),
        (system, book, "left", BOOK),
    ):
        # A key sent to HMI Manager with no notice and no keyboard reaches neither program.
        before = program.frame, program.keys_seen, len(log.packets)
        session.press(hmi, KEYS["right"], 50)
        check((program.frame, program.keys_seen) == before[:2], "HMI Manager keeps no keys")
        check(not any(k == 1 for _, _, k, _ in log.packets[before[2] :]), "no key message")
        for name in ("up", "up", arrow, arrow):
            session.key(KEYS[name], 50)
        session.key(KEYS["enter"], 100, 100, 100)
        check(program.keys_seen == before[1] + 10, "the program in front took its five keys")
        check(hmi.route == route and session.front is other, f"tab leads to {route:#010x}")
        if other is system:
            check(system.frame[3::4].count(255) == 800 * 480, "an opaque System screen")
    check(SYSTEM_TAB in [r for r, in _routes(log.of("PIM", "HMI", 0xA0B))], "PIM asked")
    check(TEL_TAB in [r for r, in _routes(log.of("CCN", "HMI", 0xA0B))], "CCN asked")
    check(log.screens("HMI", "CCN", 0x106).count((1, SYSTEM_ROOT)) == 1, "shown on request")


def _routes(packets):
    return [struct.unpack_from("<I", p, 4) for p in packets]


def keyboard_and_notices(session, log):
    hmi, system, book = session.units
    blank = hmi.frame
    check(not any(blank[3::4]), "HMI Manager's idle plane is transparent")

    def new_entry():
        session.key(KEYS["enter"], 100, 100, 100)  # to PIM, whose New is selected
        check(session.bridge.overlay and hmi.route == BOOK, "keyboard over PIM")
        check(book.stack == [0, 14], "New opens the editor")
        overlay_rows(session)

    def question():
        session.key(KEYS["enter"], 50)  # to HMI Manager: the letter under the cursor
        session.key(KEYS["back"], 100, 100, 100)
        check(hmi.notice_open, "Save?")
        return hmi.frame

    new_entry()
    opened = log.of("PIM", "HMI", 0xA17)[-1]
    check(log.commands("HMI", "CCN", 105)[-1][1] == opened[4:], "the request goes unchanged")
    first = question()

    session.key(KEYS["back"], 100, 100, 100)
    check(hmi.frame == blank and session.bridge.overlay, "Back returns to typing")
    check(book.stack == [0, 14] and not hmi.notice_open, "still editing")
    default = question()
    check(default == first, "the default button again")
    other = None
    for i in range(21):  # ends on the other button
        session.key(KEYS["left" if i % 2 else "right"], 50)
        other = other or hmi.frame
        check(hmi.frame == (default if i % 2 else other), "the selection moves and returns exactly")
    pixels = changes(blank, default), changes(default, other)
    wanted = (196798, (68, 89, 732, 389)), (11235, (300, 299, 500, 355))
    check(pixels == wanted, f"question and selection pixels {pixels}")
    session.key(KEYS["enter"], 100, 100, 100)
    check(book.stack == [0] and not book.names, "No discards the entry")
    check(not any(system.frame[3::4]) and hmi.frame == blank, "the keyboard is gone")
    check(not session.bridge.overlay, "and takes no keys")
    check(log.of("PIM", "HMI", 0xA18) and log.of("HMI", "PIM", 0xA08), "PIM closed it")

    new_entry()
    question()
    session.key(KEYS["enter"], 100, 100, 100)  # Yes is the default
    check(hmi.notice_open, "Data saved")
    closes = len(log.of("PIM", "HMI", 0xA18))
    session.tick(3000, 300, 100)
    saved(session, log, closes + 1, ["M"], blank)

    # The speller's OK saves without a question and closes the same way.
    new_entry()
    session.key(KEYS["enter"], 50)
    for _ in range(15):
        session.key(KEYS["right"], 50)
    session.key(KEYS["enter"], 100, 100, 100)
    check(hmi.notice_open and book.names == ["M", "M"], f"saved by OK {book.names}")
    session.tick(3000, 300, 100)
    saved(session, log, closes + 2, ["M", "M"], blank)

    results = log.results
    check(
        results
        == [
            (QUESTION, BACK_RESULT),
            (QUESTION, DISCARD_RESULT),
            (QUESTION, SAVE_RESULT),
            (SAVED, EXPIRED_RESULT),
            (SAVED, EXPIRED_RESULT),
        ],
        f"notice results {results}",
    )
    typed = [info for info, _ in log.commands("CCN", "PIM", 123)]
    check(typed == [1, 6] * 3 + [1, 3], f"CarConditioner tells PIM {typed}")
    check(not log.of("HMI", "PIM", 1), "no key messages for PIM")
    shown = hmi.display.transitions
    counts = tuple(shown[k] for k in ("pair", "capture", "flip", "loader", "read", "changed"))
    check(counts == (39, 13, 13, 1, 13, 5), f"display transitions {counts}")
    check(sum(counts[:4]) == 66 and hmi.display.weight_register == 0x700, "all submissions")


def saved(session, log, closes, names, blank):
    """PIM asked HMI Manager to close the keyboard, and the list is back."""
    hmi, system, book = session.units
    check(not hmi.notice_open and book.names == names, f"saved {book.names}")
    check(len(log.of("PIM", "HMI", 0xA18)) == closes, "PIM's own close")
    check(len(log.of("HMI", "PIM", 0xA08)) == closes, "each close answered")
    check(book.stack == [0] and not session.bridge.overlay, "back on the list")
    check(not any(system.frame[3::4]) and hmi.frame == blank, "keyboard and notices gone")


def count_notice(session):
    """A notice with a count, asked for as the public client does: HMI Manager writes the number."""
    hmi = session.hmi
    p, blank, frames = hmi.process, hmi.frame, []
    for token, text in ((501, "27"), (502, "83")):
        buffer = p.alloc(16)
        p.put_wide(buffer, text)
        hmi.send(56, 1, 0, buffer, COUNTED, 0, token)
        p.free(buffer)
        session.tick(150)
        frames.append(hmi.frame)
        session.tick(3200, 100)
        replies = [NOTICE_REPLY.unpack(b) for b in host_replies(hmi)]
        check(replies == [(0xA06, 1, 0, COUNTED, token, EXPIRED_RESULT)], f"timed {replies}")
        check(hmi.frame == blank, "the notice expires")
    pixels = changes(*frames)
    check(pixels == (439, (381, 196, 425, 223)), f"27 and 83 differ by {pixels}")


def journey(resources):
    started = perf_counter()
    session = hp.Session(resources.image, resources, now=NOW)
    try:
        log = Log(session)
        boot(session, log)
        tab_round_trip(session, log)
        keyboard_and_notices(session, log)
        count_notice(session)
        hmi = session.hmi
        for unit in session.units:
            check_program(unit.process)
        waits = {hmi.ready, hmi.process.named["ProcessQuitEvent"]}
        check(set(hmi.process.main.waits) == waits, "HMI Manager still waits in its main loop")
        check(hmi.process.main.reg[16] == hp.MAIN_WAIT, "at the same place")

        # Stop with the keyboard and a notice up. No guest code runs.
        session.key(KEYS["enter"], 100, 100, 100)
        session.key(KEYS["enter"], 50)
        session.key(KEYS["back"], 100, 100, 100)
        check(hmi.notice_open and session.bridge.overlay, "stop while busy")
        steps = [unit.process for unit in session.units]
        before = perf_counter()
        session.close()
        stopped = perf_counter() - before
        check(stopped < 1 and not any(p.ptr for p in steps), "a bounded stop")
    finally:
        session.close()
    print(
        f"Passed HMIManager with CarConditioner and PIM: {len(log.packets)} packets, "
        f"{len(log.of('HMI', 'PIM', 0xA06))} notice results, stop {1000 * stopped:.0f} ms, "
        f"{perf_counter() - started:.2f} s"
    )


# --- timings ---


def p95(values):
    return sorted(values)[ceil(len(values) * 0.95) - 1]


class Timed:
    """A display that also records how long each submission takes."""

    def __init__(self, display, samples):
        self._display, self._samples = display, samples

    def __call__(self, *args):
        start = perf_counter()
        self._display(*args)
        self._samples.append(perf_counter() - start)

    def __getattr__(self, name):
        return getattr(self._display, name)


def instrument():
    """Time the bridge's own host work: taking and sending, without the guest's run after."""
    relay, running = [], [0.0]
    run, send, take = Process.run, hp.Queue.send, hp.Queue.take

    def timed_run(self, until=None):
        start = perf_counter()
        try:
            run(self, until)
        finally:
            running[0] += perf_counter() - start

    def timed_send(self, packet):
        start, before = perf_counter(), running[0]
        send(self, packet)
        relay.append(perf_counter() - start - (running[0] - before))

    def timed_take(self):
        packets = take(self)
        while True:
            start = perf_counter()
            packet = next(packets, None)
            if packet is None:
                return
            relay.append(perf_counter() - start)
            yield packet

    Process.run, hp.Queue.send, hp.Queue.take = timed_run, timed_send, timed_take
    return relay


def report(name, samples, extra=""):
    wall, cpu = zip(*samples)
    print(
        f"{name}: n={len(wall)}, wall median {1000 * sorted(wall)[len(wall) // 2]:.1f} "
        f"p95 {1000 * p95(wall):.1f} ms, CPU p95 {1000 * p95(cpu):.1f} ms{extra}"
    )


def idle_ticks(session):
    """(wall, CPU) seconds of 200 quarter-second ticks."""
    samples = []
    for _ in range(200):
        start, cpu = perf_counter(), process_time()
        session.tick(250)
        samples.append((perf_counter() - start, process_time() - cpu))
    return samples


def measure(resources, visits):
    print(f"load {os.getloadavg()[0]:.2f} at start")
    for _ in range(3):
        start, cpu = perf_counter(), process_time()
        session = hp.Session(resources.image, resources, now=NOW)
        print(
            f"boot of HMI Manager, CarConditioner and PIM {1000 * (perf_counter() - start):.0f} ms"
            f" wall, {1000 * (process_time() - cpu):.0f} ms CPU, "
            + "/".join(f"{u.process.steps / 1e6:.1f}" for u in session.units)
            + " M instructions"
        )
        session.close()

    relay, scans = instrument(), []
    session = hp.Session(resources.image, resources, now=NOW)
    try:
        book = session.children[hp.Book.EXE]
        for unit in session.units:
            unit.display = Timed(unit.display, scans)
        session.equip()
        for name, route in (("first PIM", BOOK_TAB), ("first System", SYSTEM_TAB)):
            start = perf_counter()
            session.select(route)
            session.tick(100, 150)
            print(f"{name} frame {1000 * (perf_counter() - start):.0f} ms")
        session.select(BOOK_TAB)
        session.tick(100, 150)

        timings, work = {}, {}

        def timed(op, action):
            before = [(u.process.steps, u.submissions) for u in session.units]
            start, cpu = perf_counter(), process_time()
            action()
            timings.setdefault(op, []).append((perf_counter() - start, process_time() - cpu))
            work.setdefault(op, []).append(
                [
                    (u.process.steps - steps, u.submissions - paints)
                    for u, (steps, paints) in zip(session.units, before)
                ]
            )

        def key(name, *steps):
            session.key(KEYS[name], *(steps or (100,)))

        def switch(arrow):
            for name in ("up", "up", arrow, arrow):
                timed("press", lambda name=name: key(name, 50))
            timed("tab change", lambda: key("enter", 100, 100, 100))

        start_load = os.getloadavg()[0]
        for _ in range(visits):
            switch("right")
            switch("left")
            timed("keyboard open", lambda: key("enter", 100, 100, 100))
            timed("keyboard key", lambda: key("right", 50))
            timed("keyboard key", lambda: key("left", 50))
            timed("keyboard close", lambda: key("back", 100, 100, 100))
            check(not session.bridge.overlay and book.stack == [0], "measured visit ends")
        for op, samples in timings.items():
            steps = [[w[i][0] for w in work[op]] for i in range(3)]
            paints = [[w[i][1] for w in work[op]] for i in range(3)]
            median = sorted
            extra = ", median M instructions HMI/CCN/PIM " + "/".join(
                f"{median(s)[len(s) // 2] / 1e6:.2f}" for s in steps
            )
            extra += ", paints " + "/".join(f"{median(p)[len(p) // 2]}" for p in paints)
            report(op, samples, extra)

        report("idle 250 ms tick", idle_ticks(session))
        print(f"relay host work per packet p95 {1000 * p95(relay):.3f} ms, n={len(relay)}")
        print(f"scanout p95 {1000 * p95(scans):.2f} ms, n={len(scans)}")
        print(f"load {start_load:.2f} to {os.getloadavg()[0]:.2f}")
    finally:
        session.close()
    print(f"peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 20} MiB")


# --- gates ---

TEL_DIAL, WEB_TAB, WEB_ROOT = TELEPHONE, 0x06000100, 0x06000000
AV_ROUTE = 0x03000431  # what PIM asks for as its Audio tab
RESET_QUESTIONS, SPINNER = (0xF21, 0xF22, 0xF23), 0xF26
LINE = menu.line_status(selected=(2001, 3002, 4002))  # the session's own


@contextmanager
def opened(resources, *programs, select=None, cls=hp.Session, fit=True, **options):
    """A session that has booted and been equipped, and its log. Every program's code is checked
    before and after."""
    session = cls(
        resources.image, resources, now=NOW, programs=programs or (hp.System, hp.Book), **options
    )
    try:
        units = session.units
        log = Log(session)
        for unit in units:
            check_program(unit.process)
        session.equip(fit)
        if select:
            visit(session, select)
        yield session, log
        for unit in session.units:
            check_program(unit.process)
    finally:
        session.close()


def visit(session, route):
    session.select(route)
    session.tick(100, 150, 500)


def keys(session, *names):
    for name in names:
        session.key(KEYS[name], 100, 100, 100)


class Watched(dict):
    """A process's handle table that records who looked up the stand-ins' handles."""

    def __init__(self, table):
        super().__init__(table)
        self.handles, self.touched = set(), []

    def __getitem__(self, handle):
        if handle in self.handles:
            self.touched.append(handle)
        return super().__getitem__(handle)

    def get(self, handle, default=None):
        if handle in self.handles:
            self.touched.append(handle)
        return super().get(handle, default)


class Watcher(hp.Manager):
    def _create_process(self, path, *args):
        started = super()._create_process(path, *args)
        p = self.process
        if started and p.wide(path).lower().endswith(("pim.exe", "carconditioner.exe")):
            if not isinstance(p.objects, Watched):
                p.objects = Watched(p.objects)
            information = p.u32(p.reg[15] + 36)
            p.objects.handles |= {p.u32(information), p.u32(information + 4)}
        return started


class Lazy(hp.Session):
    manager = Watcher


def lazy(resources):
    """L: a child booted at its first show is the same as one booted with HMI Manager."""

    def journey(session, late):
        shown, held = [], {}
        if late:
            held = {name: len(packets) for name, packets in session.bridge.held.items()}
        for program, route in ((hp.Book, BOOK_TAB), (hp.System, SYSTEM_TAB), (None, BOOK_TAB)):
            if late and program:
                session.start(program)
            visit(session, route)
            shown.append((session.hmi.route, session.front.frame))
        keys(session, "enter")
        shown.append((session.bridge.overlay, session.book.stack, session.system.frame))
        return shown, held

    with opened(resources) as (session, _):
        eager, _ = journey(session, False)
    with opened(resources, cls=Lazy, lazy=(hp.System, hp.Book)) as (session, _):
        later, held = journey(session, True)
        check(len(session.hmi.process.objects.handles) == 4, "two stand-ins")
        check(not session.hmi.process.objects.touched, "HMI Manager leaves their handles alone")
    check(later == eager, "the same screens and keyboard")
    check(max(held.values()) <= hp.HELD, "within the limit")
    return "passed", (
        f"System and Address Book identical to eager, handles untouched, held {held} "
        f"(limit {hp.HELD})"
    )


def telephone(resources):
    """G-Tel: Telephone as a child, its search notice and Name with PIM."""
    with opened(resources, hp.System, hp.Book, hp.Phone) as (session, log):
        hmi, _, book, phone = session.units
        visit(session, TEL_TAB)
        check(hmi.route == TEL_DIAL and session.front is phone, "the Tel tab is Telephone")
        visit(session, BOOK_TAB)
        visit(session, TEL_TAB)
        check(hmi.route == BOOK, "after the Address Book the Tel tab stays there")
        keys(session, "up", "enter", "enter")  # PIM's Telephone item
        session.tick(500, 500)
        check(hmi.route == TEL_DIAL, "and its Telephone item goes back")
        keys(session, "enter")  # Name
        session.tick(300, 500)
        check(hmi.route == PHONE_LIST and book.phone_stack == [PHONE_VIEW], "PIM's phone list")
        check(book.stack == [0], "not its book")
        keys(session, "enter")
        check(book.phone_stack == [PHONE_VIEW, PHONE_MENU], "the list's menu")
        menu_ = book.phone_view(PHONE_MENU) + 60
        row = book.process.u32(book.process.u32(menu_ + 0x8C))
        count = book.process.u32(row + 0x54)
        items = [book.process.u32(book.process.u32(row + 0x4C) + 4 * i) for i in range(count)]
        check(items == [5], f"only New, no card, USB or telephone to import from: {items}")
        keys(session, "back", "back")
        session.tick(300, 500)
        check(hmi.route == TEL_DIAL, "Back to Telephone")

        def search():
            keys(session, "down", "enter", "enter", "enter")
            session.tick(100)
            check(hmi.notice_open and phone.pending_inquiry, "searching")
            check((1, SEARCH_NOTICE) in log.asked("TEL"), "asked of HMI Manager")

        search()
        start = len(log.packets)
        keys(session, "enter")  # Cancel
        session.tick(500)
        check(not phone.pending_inquiry and not hmi.notice_open, "cancelled")
        cancelled = log.answered("TEL", start)
        check(cancelled == [(SEARCH_NOTICE, 8)], f"Cancel {cancelled}")
        search()
        session.tick(INQUIRY_MS, 500, 500)
        check(hmi.notice_open and log.asked("TEL")[-1] == (1, NOTHING_FOUND), "no devices")
        keys(session, "enter")
        check(not hmi.notice_open and log.answered("TEL")[-1] == (NOTHING_FOUND, 7), "dismissed")
        check(log.of("TEL", "PIM", 13) and log.of("PIM", "TEL", 4), "Telephone asks PIM itself")
    return "passed", (
        "Tel tab, PIM's Telephone item, Name and Back, search, Cancel 8, nothing found 7"
    )


ORDERS = (
    (),
    (hp.Phone,),
    (hp.Book,),
    (hp.Book, hp.Phone),
    (hp.Phone, hp.Book),
    (hp.Phone, hp.Book, hp.System),
)
DIAL_REQUEST, UNAVAILABLE = 0x1001, 0xC57
LETTERS = {"U": "up", "D": "down", "L": "left", "R": "right", "E": "enter", "B": "back"}


def play(session, keys_):
    """The controller's keys as letters, and a second's wait for a dot."""
    for letter in keys_:
        if letter == ".":
            session.tick(500, 500)
        else:
            keys(session, LETTERS[letter])


def fresh(session, *names):
    """Telephone holds PIM's address book, byte for byte, and counts what PIM holds."""
    seen = SimpleNamespace(phone=session.phone, book=session.book)
    seen.counts, seen.view = lambda: Run.counts(seen), lambda: Run.view(seen)
    Run.fresh(seen, *names)


def saved_entry(session, log):
    """Name from Telephone's dial: a new entry in PIM's list, selected ten times, and back."""
    hmi_, book, phone = session.hmi, session.book, session.phone
    visit(session, TEL_TAB)
    play(session, "E.EEE.")
    play(session, "EUDDEEB.E.")
    session.tick(3000, 500)
    check(book.names == ["M"] and not hmi_.notice_open and not session.bridge.overlay, "saved")
    check(hmi_.route == PHONE_LIST and session.front is book, "PIM's phone list")
    fresh(session, "M")
    p, restored = book.process, None
    for n in range(10):
        if n == 1:
            restored = p.heap_used, len(p.objects), book.frame
        keys(session, "enter")
        check(hmi_.notice_open and log.asked("PIM")[-1] == (1, UNAVAILABLE), f"dial {n}")
        session.tick(3000, 500)
        check(not hmi_.notice_open and session.front is book, f"closed {n}")
    check((p.heap_used, len(p.objects), book.frame) == restored, "the same entry, nothing kept")
    sent = len(log.of("PIM", "TEL", DIAL_REQUEST)), len(log.of("TEL", "PIM", DIAL_REQUEST))
    check(sent == (10, 10), f"each way once {sent}")
    check(not log.of("PIM", "HMI", DIAL_REQUEST), "none reaches HMI Manager")
    play(session, "B.")
    check(session.front is phone and hmi_.route == TEL_DIAL, "Back to Telephone")


def receive_both_ways(session):
    """The empty Receive screen from each program, and Back shutting the receiver down."""
    book = session.book
    for keys_ in ("DEDE", "LEE"):  # Telephone's menu, then PIM's
        visit(session, TEL_TAB)
        if keys_ == "LEE":
            visit(session, BOOK_TAB)
        play(session, keys_ + "E.")
        state = book.process.u32(book.handler + 0x2A0)
        check(state == RECEIVING, f"{keys_}: receiving, not {state:#x}")
        play(session, "B.")
        check(book.process.u32(book.handler + 0x2A0) == OFF, f"{keys_}: the receiver is off")
        play(session, "BB")


def paired(resources):
    """PAIR: the real Telephone and PIM in each launch order, then editing and deletion."""
    for order in ORDERS:
        with opened(resources, hp.System, hp.Book, hp.Phone, lazy=order) as (session, log):
            for program in order:
                session.start(program)
            check(all(x is not None for x in (session.book, session.phone)), "both run")
            saved_entry(session, log)
            for unit in session.units:
                check_program(unit.process)
    with opened(resources, hp.System, hp.Book, hp.Phone) as (session, _):
        receive_both_ways(session)
    with opened(resources, hp.System, hp.Book, hp.Phone) as (session, log):
        saved_entry(session, log)
        play(session, "DEDDE")
        play(session, "EE")
        fresh(session, "M")
        play(session, "ELE")
        session.tick(1050, 3500, 100)
        fresh(session)
        check(session.book.names == [] and not session.hmi.notice_open, "deleted by Telephone")
    cards = removable.Removable()
    options = {exe: {"media": cards} for exe in (hp.Book.EXE, hp.Phone.EXE)}
    with opened(resources, hp.System, hp.Book, hp.Phone, options=options) as (session, log):
        visit(session, BOOK_TAB)
        cards.toggle(removable.SD)
        session.tick(500, 500)
        play(session, "LEEE.DEU")  # the import menu, the card, all folders, Continue
        keys(session, "enter")
        for _ in range(20):
            if (1, 0xC1E) in log.asked("PIM"):
                break
            session.tick(100)
        check((1, 0xC1E) in log.asked("PIM"), f"imported {log.asked('PIM')}")
        session.tick(3500, 500)
        check(session.book.names == ["Synthetic"], f"names {session.book.names}")
        fresh(session, "Synthetic")
    return "passed", (
        "six launch orders, Name, a new entry, ten selections answered once each way with 0xc57, "
        "Receive from each program, Telephone's deletion and an SD import, "
        "Telephone's copy of the book byte for byte"
    )


def online(resources):
    """G-Online: the www editor through CarConditioner's keyboard."""
    history = r"hdd4\browser\free\urlinput_data\ifurlhistory.data"
    with opened(resources, hp.System, hp.Book, hp.Web) as (session, log):
        hmi, web = session.hmi, session.web
        visit(session, WEB_TAB)
        check(hmi.route == WEB_ROOT and session.front is web, "Online")
        keys(session, "down", "right", "enter")  # www
        session.tick(500, 500)
        check(session.bridge.overlay, "the keyboard over Online")
        codes = {c for c in (12, 13, 14) if log.commands("HMI", "CCN", c)}
        check(14 in codes and codes == {c for c in (12, 13, 14) if log.commands("WEB", "HMI", c)},
              f"field commands {codes}")  # fmt: skip
        keys(session, "enter", *["right"] * 15, "enter")  # a letter, then OK
        session.tick(300)
        check(hmi.notice_open and not session.bridge.overlay, "OK closes it and HMI says why")
        check(log.asked("WEB")[-1] == (1, 0xBD1), f"message 3025 {log.asked('WEB')}")
        check(len(web.volume.files.get(history, b"")) == 51200, "Browser keeps its history")
        keys(session, "enter")
        session.tick(300)
        check(not hmi.notice_open, "dismissed")
        keys(session, "enter")
        session.tick(500)
        check(session.bridge.overlay, "the field again")
        keys(session, "back")
        session.tick(500, 3000)
        check(not session.bridge.overlay and not hmi.notice_open, "Back closes it")
    return "passed", f"www, field commands {sorted(codes)}, OK, message 3025, Back"


def system(resources):
    """G-Sys: System's root against a CarConditioner of its own, full screen, reset and
    Bluetooth."""
    standalone = CarConditioner(
        resources.image, resources, True, NOW, resources.language, line_status=LINE
    )
    try:
        root = standalone.frame
    finally:
        standalone.close()
    with opened(resources, select=SYSTEM_TAB, fit=False) as (session, _):
        keys(session, "left")
        count, box = changes(root, session.system.frame)
        # What is left are the two instrument arrows: HMI Manager's own profile fits none.
        check((count, box) == (434, (27, 257, 772, 278)), f"root differs by {count} at {box}")
    with opened(resources, select=SYSTEM_TAB) as (session, log):
        hmi_, unit = session.hmi, session.system
        check(hmi_.route == SYSTEM_ROOT, "System")
        focus = unit.focus
        keys(session, "left")  # the footer's Settings, as a CarConditioner of its own starts
        check(unit.frame == root, "root equals a CarConditioner of its own, arrows and all")
        keys(session, "up", "enter")
        session.tick(500)  # a key during the transition is lost
        check(unit.fullscreen, "full screen")
        keys(session, "back")
        session.tick(500)
        check(not unit.fullscreen, "Back")
        keys(session, "left", "enter", *["down"] * 8, "enter")  # Settings, Reset
        for tag in RESET_QUESTIONS[:2]:
            check(hmi_.notice_open and log.asked("CCN")[-1] == (1, tag), f"question {tag:#x}")
            keys(session, "left", "enter")
        check(log.asked("CCN")[-1] == (1, RESET_QUESTIONS[2]), "the last message")
        early = unit.notices.restart and hmi_.notice_open
        session.tick(500, 3000, 500)
        results = log.answered("CCN")
        check(results == list(zip(RESET_QUESTIONS, (9, 9, 5))), f"reset {results}")
        check(not hmi_.notice_open and unit.notices.restart, "a restart is asked for")

    def bluetooth(*programs):
        with opened(resources, *programs, select=SYSTEM_TAB) as (session, log):
            unit = session.system
            keys(session, "left", "enter", *["down"] * 6)  # Bluetooth, below the favourite
            check(unit.bluetooth, "on")
            keys(session, "enter")
            session.tick(1000, 1000)
            check(not unit.bluetooth and not session.hmi.notice_open, "switched off")
            check((1, SPINNER) in log.asked("CCN"), "behind HMI Manager's spinner")
            return len(log.commands("CCN", "TEL", 200))

    check(bluetooth() == 0, "its stand-in confirms")
    check(bluetooth(hp.System, hp.Book, hp.Phone) == 1, "a child Telephone confirms")
    return "partial", (
        f"reset 0xf21-23 and Bluetooth 0xf26 pass; unfitted root lacks only the two instrument "
        f"arrows (434 px), fitted root equals a standalone run; footer focus {focus} not 0"
        + ("; the restart flag is set before the last message closes" if early else "")
    )


# The window's programs: AVUnit eager, the others started when first wanted.
WINDOW = (hp.Audio, hp.System, hp.Book, hp.Phone, hp.Web)
AUDIO_TAB, VIDEO_TAB = 0x03000431, 0x03000432  # HMI Manager's requests for the two AV tabs
AUDIO_CODE, VIDEO_CODE = 0x10000000, 0x10000007  # and what it asks AVUnit for them
SCREEN_OF = {RADIO: 1, DISC: 2, DVD: 5, TV: 6, BT_AUDIO: 14}  # AVUnit's controllers
BLANK_ROUTE = 0xFFFFFFFF


@contextmanager
def windowed(resources, sources=menu.SOURCES, **options):
    line = menu.line_status(sources, selected=())
    lazy_ = WINDOW[1:]
    with opened(resources, *WINDOW, lazy=lazy_, line_status=line, **options) as found:
        yield found


def sources_of(session):
    """What the application line marks as chosen."""
    data = session.hmi.appline.read(LINE_SHM)
    return {k for k, v in struct.iter_unpack("<HH", data[8 : 8 + 4 * 66]) if v == 3}


def on_screen(session, source):
    """AVUnit shows `source`, in front, and HMI Manager's line agrees."""
    audio = session.audio
    shown = audio.process.u32(audio.manager + 0x2AC)
    check(shown == SCREEN_OF[source], f"controller {shown}, not {SCREEN_OF[source]}")
    check(session.hmi.route == AUDIO and session.front is audio, f"{session.hmi.route:#x}")
    check(audio.source == source and source in sources_of(session), f"source {audio.source}")
    check(not session.hmi.notice_open and audio.frame[3::4].count(255) == 800 * 480, "opaque")


def handoff(log, start):
    """(kind, show, route) of each screen packet since `start`."""
    return [
        (k, *struct.unpack_from("<BI", p, 4))
        for _, _, k, p in log.packets[start:]
        if k == 0x106 or (k == 0x102 and len(p) == 13)
    ]


def switch(session, log, tab, source=None):
    """Ask HMI Manager for a tab and check the hide and show, each acknowledged."""
    prev, start = session.hmi.route, len(log.packets)
    session.select(tab)
    for _ in range(40):
        session.tick(100)
        if session.hmi.route not in (prev, BLANK_ROUTE) and not session.bridge.wanted:
            break
    session.tick(150, 250)
    route = {AUDIO_TAB: AUDIO, VIDEO_TAB: AUDIO, TEL_TAB: TEL_DIAL, BOOK_TAB: BOOK,
             SYSTEM_TAB: SYSTEM_ROOT, WEB_TAB: WEB_ROOT}[tab]  # fmt: skip
    check(session.hmi.route == route, f"{tab:#x} leads to {session.hmi.route:#x}")
    hidden = [] if prev == BLANK_ROUTE else [(0x106, 0, prev), (0x102, 0, prev)]
    packets = handoff(log, start)
    check(packets == hidden + [(0x106, 1, route), (0x102, 1, route)], f"handoff {packets}")
    if source:
        code = AUDIO_CODE if tab == AUDIO_TAB else VIDEO_CODE
        check(log.commands("HMI", "AV", code, start), "HMI Manager asks AVUnit")
        replies = [struct.unpack_from("<II", p, 52) for p in log.of("AV", "HMI", 4, start)]
        check((code, 0) in replies, f"accepted {replies}")
        on_screen(session, source)


def presses(session, letters):
    for letter in letters:
        session.key(KEYS[LETTERS[letter]], *((100, 100, 100) if letter == "E" else (50,)))


def tabs(resources):
    """TABS: AVUnit's two tabs from every foreground, FM first and each selection restored."""
    for sources in (menu.SOURCES, menu.ALL_SOURCES):
        with windowed(resources, sources) as (session, log):
            check(session.hmi.route == AUDIO and not log.of("HMI", "AV", 13), "FM by itself")
            on_screen(session, RADIO)
            check(list(session.hmi.monitor.calls) == [35, 35, 34, 37], "the monitor")
            start = len(log.packets)
            session.tick(*[250] * 104)
            on_screen(session, RADIO)
            check(not log.of("HMI", "AV", 0x106, start), "26 s idle leave FM alone")
            for parent in (TEL_TAB, SYSTEM_TAB, WEB_TAB, BOOK_TAB):
                for tab, source in ((AUDIO_TAB, RADIO), (VIDEO_TAB, DVD)):
                    switch(session, log, parent)
                    switch(session, log, tab, source)
            for tab, source in ((AUDIO_TAB, RADIO), (AUDIO_TAB, RADIO), (VIDEO_TAB, DVD),
                                (AUDIO_TAB, RADIO)):  # fmt: skip
                switch(session, log, tab, source)
            presses(session, "UEDE")  # FM's source list, then Disc
            session.tick(*[250] * 5)
            on_screen(session, DISC)
            switch(session, log, VIDEO_TAB, DVD)
            presses(session, "UUEE")
            session.tick(*[250] * 6)
            on_screen(session, TV)
            for home, tab, source in (
                (SYSTEM_TAB, AUDIO_TAB, DISC),
                (WEB_TAB, VIDEO_TAB, TV),
                (BOOK_TAB, AUDIO_TAB, DISC),
                (SYSTEM_TAB, VIDEO_TAB, TV),
            ):
                switch(session, log, home)
                switch(session, log, tab, source)
            for unit in session.units:
                check_program(unit.process)
    return "passed", "FM by itself, Audio and Video from each tab, Disc and TV restored"


def av_telephone(resources):
    """AVTEL: a sleeping Telephone is started before its screen is asked for, whether by
    AVUnit's keys or the window, and before the request reaches HMI Manager."""
    with windowed(resources) as (session, log):
        check(session.phone is None, "asleep")
        start = len(log.packets)
        presses(session, "URE")  # AVUnit's own Tel entry
        for _ in range(30):
            session.tick(100)
            if session.phone and session.front is session.phone:
                break
        check(session.front is session.phone and not session.hmi.notice_open, "Telephone")
        asked = [r for (r,) in _routes(log.of("AV", "HMI", 0xA0B, start))]
        check(asked == [TEL_TAB], f"asked once {asked}")
        presses(session, "UURE")  # Telephone's Video entry
        for _ in range(30):
            session.tick(100)
            if session.front is session.audio:
                break
        session.tick(150, 250)
        on_screen(session, DVD)
        check([r for (r,) in _routes(log.of("TEL", "HMI", 0xA0B, start))] == [VIDEO_TAB], "asked")
    with windowed(resources) as (session, log):
        switch(session, log, TEL_TAB)
        check(session.phone and session.front is session.phone, "the window's Tel tab")
    return "passed", "AVUnit's Tel entry, Telephone's Video entry and the window's Tel tab"


def av_bluetooth(resources):
    """AVBT: choosing Bluetooth Audio starts Telephone, and AVUnit and Telephone handle the
    search themselves."""
    with windowed(resources, menu.ALL_SOURCES) as (session, log):
        check(session.phone is None, "asleep")
        presses(session, "UEDDDDDDE")  # FM's source list, the sixth row
        session.tick(*[250] * 6)
        check(session.phone is not None, "Telephone runs")
        on_screen(session, BT_AUDIO)
        check(log.commands("AV", "TEL", 706) and log.of("TEL", "AV", 4), "AVUnit asks Telephone")
        presses(session, "DLEEE")
        session.tick(250)
        check(session.hmi.notice_open and session.phone.pending_inquiry, "searching")
        check(log.commands("AV", "TEL", 701), "AVUnit asks for the search")
        presses(session, "E")  # Cancel
        session.tick(500)
        check(not session.hmi.notice_open and not session.phone.pending_inquiry, "cancelled")
        check((SEARCH_NOTICE_AV, 8) in log.answered("AV"), f"{log.answered('AV')}")
        check(log.commands("AV", "TEL", 702), "and to stop")
    return "passed", "Telephone starts with the source; search and Cancel go between the two"


def av_notices(resources):
    """AVN: the Register's busy notice and AVUnit's device search while the screen stays or
    leaves for Telephone."""
    for mode in ("away", "edge", "fast", "empty", "cancel", "busy", "busy-switch"):
        with windowed(resources, menu.ALL_SOURCES) as (session, log):
            notice_case(session, log, mode)
            for unit in session.units:
                check_program(unit.process)
    return "passed", "away, edge, fast, empty, cancel, busy and busy-switch"


def same_but_clock(old, new):
    """Equal, or different only in the header's clock."""
    if old == new:
        return True
    _, (_, _, right, bottom) = changes(old, new)
    return right < 130 and bottom < 56


def notice_case(session, log, mode):
    hmi, audio = session.hmi, session.audio
    busy = mode.startswith("busy")
    which = REGISTER if busy else BT_AUDIO
    blank = hmi.frame

    def shown():
        return audio.process.u32(audio.manager + 0x2AC)

    def pixels():
        return 800 * 480 - hmi.frame[3::4].count(0)

    def clean():
        check(not hmi.notice_open and hmi.frame == blank, "no notice")
        check(not session.bridge.overlay and audio.frame[3::4].count(255) == 800 * 480, "clean")

    data = hmi.appline.read(LINE_SHM)[8 : 8 + 4 * 66]
    rows = [i for i, v in struct.iter_unpack("<HH", data) if 2000 < i < 3000 and v]
    presses(session, "UE" + "D" * rows.index(which) + "E")
    session.tick(*[250] * 6)
    check(which in sources_of(session), f"{which} chosen")
    check(shown() == (12 if busy else 14), f"controller {shown()}")
    home = audio.frame
    presses(session, "DLE")
    if not busy:
        presses(session, "E")
    menu_frame = audio.frame
    start = len(log.packets)
    tag = BUSY_NOTICE if busy else SEARCH_NOTICE_AV
    session.key(KEYS["enter"], 100, 100)
    check(log.asked("AV", start) == [(1, tag)] and hmi.notice_open and pixels(), "shown")
    if not busy:
        check(session.phone.pending_inquiry, "searching")
    if mode in ("away", "edge", "fast", "busy-switch"):
        began = len(log.packets)
        switch(session, log, TEL_TAB)
        check(log.answered("AV", start)[0] == (tag, 6), "answered before the hide")
        kinds = [k for _, _, k, _ in log.packets[began:]]
        check(kinds.index(0xA06) < kinds.index(0x106), "in that order")
        check(not hmi.notice_open and hmi.frame == blank, "gone")
        phone = session.phone
        if mode != "fast":
            if not busy:
                check(phone.pending_inquiry, "the search goes on")
            if mode == "edge":
                session.tick(phone._inquiry_ends - phone.process.now)
            else:
                session.tick(500, *[250] * 14)
            check(not phone.pending_inquiry, "over")
        else:
            check(phone.pending_inquiry, "still searching")
        switch(session, log, AUDIO_TAB)
    session.tick(*(500,) if mode == "cancel" else [250] * 16)
    if mode in ("empty", "fast", "cancel", "busy"):
        check(hmi.process.u32(hmi.dialog + 172) == 1, "one notice")
        if busy:
            check(shown() == CAPACITY_CONTROLLER, f"capacity {shown()}")
            check(log.answered("AV", start) == [(tag, 1), (tag, 1)], "show and close")
        else:
            last = SEARCH_NOTICE_AV if mode == "cancel" else NOTHING_FOUND_AV
            check(log.asked("AV", start)[-1] == (1, last) and pixels(), f"{log.asked('AV', start)}")
        presses(session, "B" if busy else "E")
        session.tick(500)
        if mode == "cancel":
            check((SEARCH_NOTICE_AV, 8) in log.answered("AV", start), "Cancel")
        elif not busy:
            check(log.answered("AV", start)[-1] == (NOTHING_FOUND_AV, 7), "one dismissal")
            check(audio.frame == menu_frame, "the device menu")
    else:
        check(not hmi.notice_open and (1, NOTHING_FOUND_AV) not in log.asked("AV", start), "none")
        check(same_but_clock(home, audio.frame), "back on the source")
    session.tick(500, 500, 500)
    clean()
    check(not (session.phone and session.phone.pending_inquiry), "no inquiry left")
    check(hmi.route == AUDIO and shown() == (12 if busy else 14), "AVUnit in front")
    check(which in sources_of(session), "still chosen")
    presses(session, "BBBURE")
    session.tick(500)
    check(session.phone and session.front is session.phone, "and Telephone")


def card_playback(resources):
    """HIDDEN: a card plays on while AVUnit is hidden, on the session's one clock."""
    lengths = [seconds for _, seconds in removable.TRACKS]
    names = [name.removesuffix(".mp3") for name, _ in removable.TRACKS]

    def position(audio, kind):
        """Seconds of the card's tracks played before and in the one that plays."""
        track = audio.player.track
        check(track, "a track plays")
        stem = track.path.removeprefix(removable.ROOTS[kind] + "\\").removesuffix(".mp3")
        index = names.index(stem)
        return sum(lengths[:index]) + audio.player._position() / 1000

    for kind, sources in ((removable.SD, menu.SOURCES), (removable.USB, menu.ALL_SOURCES)):
        cards = removable.Removable()
        with windowed(resources, sources, options={hp.Audio.EXE: {"media": cards}}) as found:
            session, log = found
            audio = session.audio
            cards.toggle(kind)
            session.tick(500)
            presses(session, CARD_KEYS[kind].upper())
            session.tick(750)
            check(audio.source == CARD_SOURCE[kind] and audio.player.track, "the card plays")
            switch(session, log, SYSTEM_TAB)
            session.tick(250)
            before = position(audio, kind)
            clocks = [unit.process.now for unit in session.units]
            session.tick(1000, 1000, 1000)
            elapsed = {unit.process.now - at for unit, at in zip(session.units, clocks)}
            check(elapsed == {3000}, f"one clock {elapsed}")
            after = position(audio, kind)
            check(abs(after - before - 3) <= 1.1, f"played {after - before:.1f} of 3 s hidden")
            switch(session, log, AUDIO_TAB)
            check(audio.source == CARD_SOURCE[kind] and audio.player.track, "still playing")
            for unit in session.units:
                check_program(unit.process)
    return "passed", "SD and USB play on behind System on the session's clock"


def outside(resources):
    """X: PIM asks for an AV route."""
    with opened(resources, select=BOOK_TAB) as (session, log):
        hmi, _, book = session.units
        keys(session, "up", "up", "left", "enter")
        session.tick(500, 3000)
        asked = [r for r, in _routes(log.of("PIM", "HMI", 0xA0B))]
        check(asked == [AV_ROUTE], f"PIM asked for {asked}")
        check(not log.of("HMI", "PIM", 0x109), "HMI Manager waits for AVUnit")
        session.tick(10000)
        refused = [struct.unpack("<IIBBHBI", p)[1] for p in log.of("HMI", "PIM", 0x109)]
        check(refused == [AV_ROUTE] and hmi.route == BOOK, "refused: AVUnit is not there")
        before = book.frame
        keys(session, "down")
        check(book.frame != before, "PIM goes on taking keys")
        visit(session, SYSTEM_TAB)
        visit(session, BOOK_TAB)
        check(hmi.route == BOOK and book.frame[3::4].count(255) == 800 * 480, "shown again")
    return "passed", (
        "HMI Manager waits about 10 s of guest time, then answers 0x109; a later slot 52 shows "
        "PIM. Keep the host path"
    )


def typing_tab(resources):
    """K: a tab is asked for while the keyboard is up."""
    with opened(resources, select=BOOK_TAB) as (session, _):
        hmi, _, book = session.units
        keys(session, "enter")
        check(session.bridge.overlay, "typing")
        visit(session, SYSTEM_TAB)
        check(hmi.route == SYSTEM_ROOT and not session.bridge.overlay, "the keyboard goes")
        check(book.stack == [0, 14], "PIM keeps its editor")
        visit(session, BOOK_TAB)
        check(session.bridge.overlay and book.stack == [0, 14], "and gets the keyboard back")
        keys(session, "back")
        session.tick(500)
        check(not session.bridge.overlay and book.stack == [0], "closes")
    return "passed", "HMI Manager takes the keyboard down and brings it back; no host block needed"


def inside(box, rect):
    x, y, width, height = rect
    left, top, right, bottom = box
    return x - 8 <= left and right <= x + width + 8 and y - 8 <= top and bottom <= y + height + 8


def clicks(resources):
    """C: a click on a button is Left to the first one, Right to it, and Enter."""
    with opened(resources, select=BOOK_TAB) as (session, _):
        hmi = session.hmi
        found = {}
        cases = ((QUESTION, (9, 10)), (0xC42, (9, 10)), (NOTHING_FOUND, (7,)))
        for token, (tag, results) in enumerate(cases, 1):
            for index, result in enumerate(results):
                hmi.send(56, 1, 0, 0, tag, 0, 10 * token + index)
                session.tick(200)
                rects = found[tag] = list(session.notice_buttons)
                check(len(rects) == len(results), f"{tag:#x} has {len(rects)} buttons")
                keys(session, *["left"] * (len(rects) - 1))
                first = hmi.frame
                keys(session, *["right"] * index)
                if index:
                    box = changes(first, hmi.frame)[1]
                    check(
                        all(any(inside((x, y, x, y), r) for r in rects) for x, y in
                            ((box[0], box[1]), (box[2], box[3]))),
                        f"the selection moves within the buttons {box} {rects}",
                    )  # fmt: skip
                keys(session, "enter")
                replies = [NOTICE_REPLY.unpack(b) for b in host_replies(hmi)]
                check([r[5] for r in replies] == [result], f"button {index} of {tag:#x}: {replies}")
                check(not hmi.notice_open, "closed")
        check(found[QUESTION] == [(295, 297, 113, 60), (392, 297, 113, 60)], f"{found[QUESTION]}")
        check(found[NOTHING_FOUND] == [(349, 238, 102, 60)], f"{found[NOTHING_FOUND]}")
    return "passed", f"rows of HMI Manager's screen, 2- and 1-button notices: {found[QUESTION]}"


def steer(session, *names):
    """`keys`, checking that CarConditioner has finished each before the next is given."""
    for name in names:
        keys(session, name)
        unit = session.system
        for _ in range(20):
            if session.front is not unit or (unit.idle and not unit.transitioning):
                break
            session.tick(100)
        check(session.front is not unit or unit.idle and not unit.transitioning, f"after {name}")


def body(packet):
    """A profile as CarConditioner sends or HMI Manager broadcasts it, without the flag word
    between parameters and extension, which HMI Manager fills with its own."""
    return packet[4:260] + packet[264:]


def profile(resources):
    """S: CarConditioner's 0xa0f through HMI Manager."""
    with opened(resources, select=SYSTEM_TAB) as (session, log):
        unit = session.system
        asked = unit.sub_cpu_requests.requests
        start, calls = len(log.packets), len(asked)
        # Time, Format, then AM/PM, and 24 hours again. The check after each key is `steer`.
        check(unit.focus == 1 and not unit.twelve_hour, "24 hours, on Time")
        steer(session, "enter", "down", "enter", *["up"] * 5, *["down"] * 4, "enter")
        check(unit.twelve_hour, "12 hours")
        steer(session, "up", "enter", "back", "back")
        check(not unit.twelve_hour and unit.active == 0, "24 hours, back on the root")
        sent = log.of("CCN", "HMI", PROFILE, start)
        check(len(sent) == 2, f"{len(sent)} profiles from CarConditioner")
        check([p[36] for p in sent] == [0, 1], "12 then 24 hours")
        check([i for i, (a, b) in enumerate(zip(*map(body, sent))) if a != b] == [32], "one byte")
        for name, each in (("CCN", 2), ("PIM", 1)):
            told = log.of("HMI", name, 0x116, start)
            check(len(told) == 2 * each, f"{len(told)} broadcasts to {name}")
            for number, edit in enumerate(sent):
                for packet in told[each * number : each * (number + 1)]:
                    check(body(packet) == body(edit), f"{name} is told the same profile")
        formats = [d for c, d in list(asked)[calls:] if c == SUB_CPU_FORMAT]
        check(set(formats) == {b"\x01", b"\x02"} and formats == sorted(formats), f"calls {formats}")
        check(unit.settings.settings == bytes(sent[-1][4:]), "the passing profile, for export")

        steer(session, "left", "enter", "enter", "down", "down", "enter")  # Display, night
        session.tick(500, 1000)
        check(unit.state["design"] == 2 and unit.night, "night")
    return "partial", (
        "12/24 h: two 0xa0f, two 0x116 to CarConditioner and one to PIM for each, 0xb304, night; "
        "the equipment stays. Language changes are in LANG"
    )


def equipment_parity(resources):
    """EQ: fitted through HMI Manager, System draws what a CarConditioner of its own draws."""
    presses = ("up", "enter", "right", "right", "back", "up", "left")
    change = ("enter", "down", "enter", *["up"] * 5, *["down"] * 4, "enter", "up", "enter",
              "back", "back")  # fmt: skip
    again = ("up", "enter", "right")
    compared = []
    # Instrument first reached with Right: ordinary, then extended equipment.
    for sources, first in ((menu.SOURCES, CONSUMPTION_SCREEN), (menu.ALL_SOURCES, ENERGY_SCREEN)):
        for rebroadcast in (False, True):
            compared.append(parity(resources, sources, change if rebroadcast else (),
                                   again if rebroadcast else presses, first))  # fmt: skip
    return "passed", (
        f"{sum(compared)} frames equal: Up, Enter, Right and Back with ordinary and extended "
        "equipment, and after CarConditioner changed the clock format"
    )


def parity(resources, sources, change, presses, first):
    """The same keys to a CarConditioner of its own and to one that HMI Manager fitted: each
    frame has to be equal. `change` alters the clock format first. Returns the frames compared."""
    line = menu.line_status(sources)
    router = hmi.Router(resources, now=NOW, line_status=line)
    try:
        for app in (hmi.SYSTEM, hmi.ADDRESS_BOOK, hmi.SYSTEM):
            check(router.enter(app), "the standalone program opens")
            for _ in range(3):
                router.tick(100)
        with opened(resources, line_status=line) as (session, log):
            for route in (SYSTEM_TAB, BOOK_TAB, SYSTEM_TAB):
                visit(session, route)
            unit = session.system
            check(unit.frame == router.program.frame, f"root with {len(sources)} sources")
            start, shown = len(log.packets), []
            for name in (*change, *presses):
                steer(session, name)
                session.tick(100)
                router.key(KEYS[name])
                for _ in range(4):
                    router.tick(100)
                shown.append(unit.active)
                check(unit.frame == router.program.frame, f"{len(sources)} sources, after {name}")
            check(shown[len(change) + 2] == ccn.INSTRUMENTS[first], f"instruments {shown}")
            if change:
                told = log.of("HMI", "CCN", 0x116, start)
                kept = [(p[260 + 0x36], p[260 + 0x3B], p[260 + 0x41]) for p in told]
                expected = (3 if sources == menu.ALL_SOURCES else 4, 1, 1)
                check(told and set(kept) == {expected}, f"equipment in the broadcasts {kept}")
        return 1 + len(shown)
    finally:
        router.close()


def dial_check(resources, unit):
    """painter_checks' dial test on CarConditioner's latest frames: the disc's art and hands.
    Returns the check, to call with the time shown, and a function that ends it."""
    raw, width, _ = resources.art("ccn", paint.MAIN_ART)
    lib = unit.display.scan.lib
    original = lib.scan_copy
    unit.display = paint.Panel()

    def verify(hour, minute):
        stand_in = paint.Clocks.__new__(paint.Clocks)
        stand_in.unit = SimpleNamespace(
            process=unit.process,
            painter=unit.painter,
            frame=unit.frame,
            local_time=datetime(2026, 1, 1, hour, minute),
        )
        stand_in.panel, stand_in.art = unit.display, {paint.MAIN_ART: (width, paint.gif_555(raw))}
        stand_in.check_dial(paint.MAIN, paint.MAIN_ART)

    def done():
        lib.scan_copy = original

    return verify, done


def hands(unit):
    """The main clock's (minute, hour) hand positions."""
    p = unit.process
    base = p.u32(unit.painter.arg + 336)
    return p.u32(base + 4 * paint.MAIN[0]), p.u32(base + 4 * paint.MAIN[1])


def tell_time(session, hour, minute):
    """The sub CPU reports that time to CarConditioner."""
    session.system._report_time(datetime(2026, 1, 1, hour, minute, 1))
    session.tick(50, 50)


def clock_replied(packet):
    return struct.unpack_from("<I", packet)[0] == 4 and struct.unpack_from("<I", packet, 52)[0] == (
        SET_CLOCK[1]
    )


def clock(resources):
    """TIME: the time reaches System's dial through HMI Manager."""
    session = hp.Session(resources.image, resources, now=NOW)
    try:
        log = Log(session)
        unit = session.system

        def enabled():
            return unit.process.u32(unit.ui + 0xF34)

        kept, release = held_back(session, session.hmi, unit, clock_replied)
        session.equip()
        check(len(kept) == 1 and not enabled(), "Time waits for HMI Manager's reply")
        release()
        session.tick(50, 50)
        check(enabled() == 1, "and is enabled by it")
        visit(session, SYSTEM_TAB)
        verify, done = dial_check(resources, unit)
        try:
            tell_time(session, 14, 32)
            check(hands(unit) == (32, 12), f"hands {hands(unit)}")
            verify(14, 32)
            before, start = unit.frame, len(log.packets)
            tell_time(session, 15, 45)
            check(hands(unit) == (45, 18), f"hands {hands(unit)}")
            verify(15, 45)
            check(changes(before, unit.frame) == (4205, (295, 232, 485, 369)),
                  f"changed {changes(before, unit.frame)}")  # fmt: skip
            for name in ("CCN", "PIM"):
                times = log.of("HMI", name, 0x115, start)
                check(len(times) == 1 and struct.unpack_from("<BB", times[0], 4) == (15, 45), name)
        finally:
            done()
        requests = len(log.commands("CCN", "HMI", SET_CLOCK[1]))
        session.tick(*[250] * 88)  # 22 seconds, two reports
        check(len(log.commands("CCN", "HMI", SET_CLOCK[1])) == requests + 2, "reports every 10 s")
        check(enabled() == 1, "Time stays enabled")
        for each in session.units:
            check_program(each.process)
    finally:
        session.close()
    return "passed", "reply enables Time, 14:32 and 15:45 dials, 0x115 to both, two more reports"


def save_time(resources):
    """SAVE: a time entered by hand is the sub CPU's to take, through HMI Manager."""
    with opened(resources, select=SYSTEM_TAB) as (session, log):
        hmi_, unit = session.hmi, session.system
        reports = []
        real = unit._report_time

        def recording(time):
            reports.append((time, len(log.packets)))
            real(time)

        unit._report_time = recording
        tell_time(session, 15, 45)
        check(unit.focus == 1 and hands(unit) == (45, 18), "on Time at 15:45")

        def replies(start):
            return log.commands("HMI", "CCN", TIME_REPLY, start)

        def edit(arrow):
            """Open Set Time, turn one step and save. Returns the time CarConditioner sent."""
            steer(session, "enter", "enter")
            check(unit.active == 9, "Set Time")
            steer(session, arrow)
            start = len(log.packets)
            steer(session, "enter")
            (info, data), = log.commands("CCN", "HMI", SAVE_TIME[1], start)
            check(info == 0 and len(data) == 21, "the request")
            return datetime(*struct.unpack_from("<H5B", data, 14)), start

        def shows(time):
            return time.minute, time.hour % 12 * 5 + time.minute // 12

        for arrow in ("up", "down"):
            old, count = hands(unit), len(reports)
            entered, start = edit(arrow)
            check(entered.date() == NOW.date() and shows(entered) != old, f"entered {entered}")
            check(replies(start) == [(6, b"\x02")], f"accepted {replies(start)}")
            told = [
                i
                for i, (sender, _, kind, packet) in enumerate(log.packets)
                if i >= start and sender == "HMI" and kind in (13, 15)
                and COMMAND.unpack_from(packet)[5] == TIME_REPLY
            ]
            since = [r for r in reports[count:] if r[0] == entered]
            check(len(since) == 1 and since[0][1] > told[0], "one report, after the reply")
            check(hands(unit) == shows(entered), f"hands {hands(unit)}")
            check(not unit.pending & AWAITING_CLOCK and unit.active == 4, "no longer waiting")
            check(log.commands("CCN", "HMI", SET_CLOCK[1], start), "it asks to set the clock")
            times = log.of("HMI", "CCN", 0x115, start)
            told = struct.unpack_from("<BB", times[-1], 4) if times else None
            check(told == (entered.hour, entered.minute), f"HMI Manager tells {told}")
            steer(session, "back")
            check(unit.active == 0 and hands(unit) == shows(entered), "back on the root")

        hmi_.clock.result = hp.REFUSED
        old, count = hands(unit), len(reports)
        entered, start = edit("up")
        check(replies(start) == [(6, b"\x03")], f"refused {replies(start)}")
        check(all(r[0] != entered for r in reports[count:]), "nothing reported")
        check(not unit.pending & AWAITING_CLOCK and hands(unit) == old, "the old time")
        steer(session, "back")

        hmi_.clock.result = None
        old, count = hands(unit), len(reports)
        entered, start = edit("up")
        check(unit.pending & AWAITING_CLOCK and not replies(start), "waiting for an answer")
        session.tick(*[250] * 36)  # 9 s on top of the 0.3 s of the key
        check(unit.pending & AWAITING_CLOCK and not replies(start), "still waiting")
        session.tick(*[250] * 8)
        check(replies(start) == [(6, b"\x03")], f"given up {replies(start)}")
        check(not unit.pending & AWAITING_CLOCK and hands(unit) == old, "the old time")
        check(all(r[0] != entered for r in reports[count:]), "nothing reported")
        steer(session, "back")
    return "passed", "two saves accepted, one refused (status 3), one unanswered (status 3 by 11 s)"


def quits(resources):
    """CarConditioner, PIM and AVUnit quit on their own when asked, and nothing is left."""
    session = hp.Session(resources.image, resources, now=NOW, programs=WINDOW, lazy=WINDOW[1:])
    try:
        session.equip()
        for program in (hp.System, hp.Book):
            session.start(program)
        processes = [unit.process for unit in session.units]
        for p in processes:
            check_program(p)
        exits = session.shutdown()
        check(sorted(exits) == sorted(hp.QUITTERS), f"quit {sorted(exits)}")
        check(all(x.status == 0 for x in exits.values()), f"{exits}")
        check(not any(p.ptr for p in processes), "every process is released")
    finally:
        session.close()


def surface(resources):
    """SURFACE: what the window reads and asks of a session: route, frames, keyboard, notices,
    the clock, packet counts and the guests' own quits."""
    with windowed(resources) as (session, log):
        check((session.app, session.typing, session.dark) == (3, False, False), "FM")
        check([name for name, _ in session.frames] == ["avunit.exe", "hmimanager.exe"], "layers")
        check(session.notice_buttons == (), "no notice")
        began, at = session.now(), session.elapsed
        session.tick(*[1000] * 60)
        passed = (session.now() - began).total_seconds()
        check(session.elapsed - at == 60000 and abs(passed - 60) < 2, f"clock {passed}")
        switch(session, log, SYSTEM_TAB)  # System starts now, and keeps the time
        drift = (session.now() - began).total_seconds() - (session.elapsed - at) / 1000
        check(session.app == 9 and abs(drift) < 2, f"System's clock {drift}")
        switch(session, log, BOOK_TAB)
        keys(session, "enter")
        check(session.typing and session.overlay, "the keyboard")
        layers = ["pim.exe", "carconditioner.exe", "hmimanager.exe"]
        check([name for name, _ in session.frames] == layers, "three layers")
        keys(session, "back")
        session.tick(500)
        check(not session.typing, "closed")

        answers = []
        session.notice(QUESTION, answers.append)
        session.tick(300)
        buttons_ = [(295, 297, 113, 60), (392, 297, 113, 60)]
        check(session.notice_open and list(session.notice_buttons) == buttons_, "two buttons")
        keys(session, "right")
        keys(session, "enter")
        session.tick(300)
        check(answers == [10] and not session.notice_open and not session.notice_buttons, "No")
        answers.clear()
        session.notice(COUNTED, answers.append)
        session.tick(4000)
        check(answers == [EXPIRED_RESULT], f"timed {answers}")
        crossings = session.crossings
        for carried in (
            ("hmimanager.exe", 0x106, None),
            ("pim.exe", 0x102, None),
            ("pim.exe", 0xA17, None),
        ):
            check(crossings[carried], f"{carried} counted")
    quits(resources)
    return "passed", "frames, keyboard, host notices and buttons, clock, counts and quits"


# System's assignments: their row in the favourite list, ordinary and extended equipment.
DISPLAY_OFF_JOB, MAP_JOB, TA_JOB = 1, 5, 17
CONSUMPTION_JOB, ENERGY_JOB = 13, 12
FAVOURITE_ROWS = {DISPLAY_OFF_JOB: (0, 0), MAP_JOB: (2, 2), TA_JOB: (8, 9),
                  CONSUMPTION_JOB: (7, None), ENERGY_JOB: (None, 7)}  # fmt: skip
INSTRUMENT = {CONSUMPTION_JOB: (CONSUMPTION_SCREEN, 24), ENERGY_JOB: (ENERGY_SCREEN, 25)}
DARK = 0x4000B
FAVOURITE_ASSIGNMENT, FAVOURITE_COMMAND = 0x107, 0x27000000


def assign(session, log, job, extended):
    """Choose what the favourite key does, in System's own list."""
    switch(session, log, SYSTEM_TAB)
    unit = session.system
    check(unit.active == 0, f"System's root, not {unit.active}")
    start = len(log.packets)
    if unit.focus:
        steer(session, "left")
    steer(session, "enter", *["down"] * FAVOURITE, "enter")
    check(unit.active == 19, f"the list, not {unit.active}")
    steer(session, *["down"] * FAVOURITE_ROWS[job][extended], "enter")
    session.tick(100, 200)
    commands = log.commands("CCN", "HMI", FAVOURITE_ASSIGNMENT, start)
    sent = [struct.unpack("<II", d) for _, d in commands]
    check(sent == [(job, 0)] and unit.assignment == job, f"assigned {sent}")
    check(session.system.settings.favourite == struct.pack("<II", job, 0), "kept for an export")
    for _ in range(4):
        if unit.active == 0:
            break
        steer(session, "back")


def asks(log, start, target, job):
    """HMI Manager asks `target` for the favourite's `job`, and only for it."""
    requests = [COMMAND.unpack_from(p)[4:6] for p in log.of("HMI", target, 13, start)]
    check(requests == [(job, FAVOURITE_COMMAND)], f"asked {requests} of {target}")


def favourite_traffic(session):
    return traffic(session.audio)


def instrument_recall(session, log, job):
    """F from the Address Book opens the assigned instrument full screen."""
    switch(session, log, BOOK_TAB)
    start = len(log.packets)
    session.favourite(100, 500, 500)
    route, active = INSTRUMENT[job]
    unit = session.system
    check(session.hmi.route == route and unit.active == active, f"{session.hmi.route:#x}")
    check(unit.fullscreen and unit.area == 9 and unit.frame[3::4].count(255) == 800 * 480, "full")
    check(not session.hmi.notice_open and not session.dark, "no notice")
    asks(log, start, "CCN", job)
    steer(session, "back")
    session.tick(500)


def display_off(session, log):
    """Display off darkens the screen; Enter wakes it without reaching AVUnit."""
    switch(session, log, AUDIO_TAB, RADIO)
    hmi_, audio = session.hmi, session.audio
    old, seen, start = audio.frame, audio.keys_seen, len(log.packets)
    session.favourite(100, 100)
    check(session.dark and overlays(log, start) == [(1, DARK)], f"dark {overlays(log, start)}")
    check(not hmi_.notice_open and not session.bridge.overlay, "neither notice nor keyboard")
    check(hmi_.route == AUDIO and not session.system.sleeping, "FM stays beneath")
    plane = hmi_.frame
    check(plane == plane[:4] * (800 * 480) and plane[3] == 255 and max(plane[:3]) <= 8, "black")
    session.tick(1500, 1500)
    check(hmi_.frame == plane, "and stays black")
    session.key(KEYS["enter"], 100, 100, 100)
    check(overlays(log, start) == [(1, DARK), (0, DARK)] and not session.dark, "woken")
    check(not any(hmi_.frame[3::4]) and audio.keys_seen == seen, "AVUnit saw no key")
    on_screen(session, RADIO)
    check(same_but_clock(old, audio.frame), "the same FM")


def overlays(log, start):
    return [struct.unpack_from("<BI", p, 4) for p in log.of("HMI", "AV", 0x10A, start)]


def announcements(session, log, extended):
    """The key switches traffic announcements, in front and behind System."""
    switch(session, log, AUDIO_TAB, RADIO)
    presses(session, "DLLLLEDDDD")  # FM's options
    session.tick(500)
    audio = session.audio
    off = audio.frame
    check(not favourite_traffic(session), "off")
    for on in (1, 0):
        start = len(log.packets)
        session.favourite(100, 100)
        check(favourite_traffic(session) == on, f"announcements {on}")
        asks(log, start, "AV", TA_JOB)
        session.tick(500)
        if on:
            count, (left, top, right, bottom) = changes(off, audio.frame)
            row = 319 if extended else 437
            check((count, left, top, right, bottom) == (45, 27, row, 41, row + 11), "the checkmark")
        else:
            check(audio.frame == off, "restored")
    switch(session, log, SYSTEM_TAB)
    frozen = audio.frame
    for on in (1, 0):
        session.favourite(100, 100)
        check(favourite_traffic(session) == on and audio.frame == frozen, "behind System")
        check(session.front is session.system and not session.hmi.notice_open, "no screen change")


def favourite(resources):
    """F: HMI Manager's favourite key, assigned in System, with both equipments."""
    for extended, sources in enumerate((menu.SOURCES, menu.ALL_SOURCES)):
        with windowed(resources, sources) as (session, log):
            switch(session, log, SYSTEM_TAB)
            check(session.system.assignment == 2, "the factory assignment")
            job = ENERGY_JOB if extended else CONSUMPTION_JOB
            assign(session, log, job, extended)
            instrument_recall(session, log, job)
            switch(session, log, SYSTEM_TAB)
            start = len(log.packets)
            steer(session, "enter", "down", "enter", *["up"] * 5, *["down"] * 4, "enter")
            steer(session, "up", "enter", "back", "back")
            check(log.of("HMI", "CCN", 0x116, start), "a clock format rebroadcast")
            instrument_recall(session, log, job)
            assign(session, log, DISPLAY_OFF_JOB, extended)
            display_off(session, log)
            assign(session, log, TA_JOB, extended)
            announcements(session, log, extended)
            assign(session, log, MAP_JOB, extended)
            switch(session, log, AUDIO_TAB, RADIO)
            start = len(log.packets)
            session.favourite(100, 100)
            session.tick(*[250] * 28)  # no Navi: nothing answers, and nothing is made up
            packets = [k for _, _, k, _ in log.packets[start:] if k in (0x106, 0x109, 0x10A, 0xA0B)]
            check(not packets and not session.hmi.notice_open, f"Map {packets}")
            on_screen(session, RADIO)
            for unit in session.units:
                check_program(unit.process)
    return "partial", (
        "key 59: consumption and energy flow (kept over a rebroadcast), display off and Enter, "
        "traffic announcements in front and hidden; Map without Navi does nothing"
    )


LINE_COUNT = 81800  # the line's size after its count
# (cursor, active tab) that AppLineLib holds in the program in front after each of TURNS.
TURNS = ("up", "up", "right", "right", "enter", "up", "up", "left", "left", "enter")
TABS_SEEN = (
    (3000, 3000), (3000, 3000), (4000, 3000), (5000, 3000), (0, 5000),
    (0, 5000), (5000, 5000), (4000, 5000), (3000, 5000), (0, 3000),
)  # fmt: skip


def line(unit):
    """The application line as `unit` has it mapped."""
    p = unit.process
    mapping = p.objects[p.named[LINE_SHM]]
    return p.read(mapping.address, mapping.size)


def telephone_source(unit):
    """The record of the Tel source in the unit's line."""
    return struct.unpack_from("<HH", line(unit), 188)


def applinelib(unit, found):
    """Note AppLineLib's object as the unit's code next enters two of its exports. The guest is
    only read: the stopped instruction then runs as before."""
    p = unit.process
    lib, go = p.lib, p.lib.vm_go
    pending = {p.modules["applinelib.dll"].address(i): i for i in (11, 33)}
    for pc in pending:
        check(pc not in p.callbacks and not lib.vm_stop(p.ptr, pc, 1), "observation stop")

    def observe(vm, regs, end):
        # The scheduler supplies the same live registers and absolute instruction
        # limit when continuing after an observation stop.
        while True:
            status = go(vm, regs, end)
            pc = regs[16]
            if status or pc not in pending:
                return status
            found[pending.pop(pc)] = regs[4]
            check(not lib.vm_stop(vm, pc, 0), "observation stop")
            if not pending:
                lib.vm_go = go

    lib.vm_go = observe


def watched(program, creates, found):
    """`program`, noting how it opens the line and where AppLineLib keeps its state."""

    class Watched(program):
        def _application_line(self, status):
            super()._application_line(status)
            p = self.process

            def create(*args):
                handle = p._mapping(*args)
                if p.wide(args[5]) == LINE_SHM:
                    creates.append((args[4], p.error))
                return handle

            p.service("CreateFileMappingW", create)

        def _start(self):
            super()._start()
            applinelib(self, found.setdefault(self.EXE, {}))

    return Watched


def held_back(session, server, client, match):
    """Keep back what `server` answers `client` where `match` holds. Returns the packets kept
    and a function that delivers them."""
    kept = []
    targets = [route[3] for route in session.bridge._replies[server, client].values()]
    sends = [target.send for target in targets]
    for target, send in zip(targets, sends):

        def deliver(packet, send=send):
            if match(packet):
                kept.append((send, packet))
            else:
                send(packet)

        target.send = deliver

    def release():
        for target, send in zip(targets, sends):
            target.send = send
        for send, packet in kept:
            send(packet)

    return kept, release


def acknowledged(session):
    """Ask for the Address Book with PIM's shown reply held back, then deliver it. Returns what
    HMI Manager and the lines showed before and after."""
    hmi_, _, book = session.units

    def state():
        routes = hmi_.route, hmi_.process.u32(hmi_.ui + 0xC58)
        return routes, [telephone_source(unit) for unit in session.units]

    kept, release = held_back(
        session, book, hmi_, lambda p: struct.unpack_from("<IBI", p) == (hp.SHOWN, 1, BOOK)
    )
    session.select(BOOK_TAB)
    session.tick(100, 150)
    before, opaque = state(), book.frame[3::4].count(255)
    check(len(kept) == 1 and opaque == 800 * 480, "PIM painted and its shown reply waits")
    release()
    session.tick(100, 150)
    return before, state()


def application_line(resources):
    """E': the programs have HMI Manager's own line, which follows the routes it acknowledged.
    Their tab and cursor are their own."""
    system_, book_ = (SYSTEM_ROOT,) * 2, (BOOK,) * 2
    creates, found = [], {}
    programs = watched(hp.System, creates, found), watched(hp.Book, creates, found)
    with opened(resources, *programs, select=SYSTEM_TAB) as (session, _):
        hmi = session.hmi
        data = line(hmi)
        check(len(data) == LINE_COUNT + 4, f"line of {len(data)} bytes")
        check(struct.unpack_from("<I", data)[0] == LINE_COUNT, "its count")
        check(set(creates) == {(256, 183)}, f"the programs find it there {creates}")
        check(all(line(unit) == data for unit in session.units), "one line")
        before, after = acknowledged(session)
        check(before == (system_, [(3002, 1)] * 3), f"before the reply {before}")
        check(after == (book_, [(3002, 3)] * 3), f"after it {after}")
        seen = []
        for name in TURNS:
            session.key(KEYS[name], *((100, 100, 100) if name == "enter" else (50,)))
            objects = found[session.front.EXE]
            check(len(objects) == 2, "AppLineLib was entered")
            p = session.front.process
            states = {(p.u16(x + 0xBC0), p.u16(x + 0xBCE)) for x in objects.values()}
            check(len(states) == 1, f"one state {states}")
            seen += states
            check(all(line(unit) == line(hmi) for unit in session.units), "lines follow")
        check(tuple(seen) == TABS_SEEN, f"cursor and active tab {seen}")
        check([telephone_source(u) for u in session.units] == [(3002, 3)] * 3, "kept on return")
        check(hmi.route == BOOK, "Address Book")

    with opened(resources, hp.System, hp.Book, hp.Phone, lazy=(hp.Phone,)) as (session, _):
        visit(session, BOOK_TAB)
        phone = session.start(hp.Phone)
        check(line(phone) == line(session.hmi), "a late program opens the current line")
        check(telephone_source(phone) == (3002, 3), "with the selection")

    class Frozen(hp.Line):
        def publish(self):
            pass

    class Manager(hp.Manager):
        line_class = Frozen

    class Stale(hp.Session):
        manager = Manager

    with opened(resources, cls=Stale, select=SYSTEM_TAB) as (session, _):
        _, after = acknowledged(session)
        check(after[0] == book_, "a frozen line still routes")
        check(after[1] == [(3002, 3), (3002, 1), (3002, 1)], f"and misses the selection {after}")
    return "passed", (
        "81,804-byte line, 183 for both children, 3002 follows the delivered 0x102 and stays on "
        "return, tab and cursor over five-key turns, late Telephone, frozen control fails"
    )


def idle(resources):
    """I: HMI Manager, CarConditioner and PIM at rest."""
    with opened(resources, select=BOOK_TAB) as (session, log):
        session.tick(3000)
        book = session.book
        start, paints = len(log.packets), [u.submissions for u in session.units]
        before, load = book.frame, os.getloadavg()[0]
        samples = idle_ticks(session)
        painted = [u.submissions - n for u, n in zip(session.units, paints)]
        check(painted[:2] == [0, 0] and painted[2] <= 1, f"only PIM's header clock {painted}")
        if painted[2]:
            check(changes(before, book.frame)[1][3] < 56, "in the header")
        relayed = len(log.packets) - start
    wall, cpu = zip(*samples)
    slow = p95(cpu) > 0.004
    return "failed" if slow else "passed", (
        f"200 ticks of 250 ms, load {load:.1f}: wall median {1000 * sorted(wall)[100]:.1f} p95 "
        f"{1000 * p95(wall):.1f} max {1000 * max(wall):.1f} ms, CPU median "
        f"{1000 * sorted(cpu)[100]:.1f} p95 {1000 * p95(cpu):.1f} ms (budget 4), "
        f"{relayed} packets, {painted[2]} header clock paint by PIM"
    )


def fault(resources):
    """R: a fault while painting in PIM, CarConditioner or HMI Manager, then a new session."""
    kept = {"volume": Volume(), "book": bytearray(SECTOR), "system": bytearray(SECTOR)}
    saved_settings = None
    times = []

    options = {
        hp.Book.EXE: {"volume": kept["volume"], "sector": kept["book"]},
        hp.System.EXE: {"sector": kept["system"]},
    }

    def faulted():
        """A session on the kept storage, left open for its fault."""
        session = hp.Session(resources.image, resources, now=NOW, options=options)
        session.equip()
        visit(session, BOOK_TAB)
        for unit in session.units:
            check_program(unit.process)
        return session

    def boom(*_):
        raise GuestError("injected")

    for run, name in enumerate(("pim", "ccn", "hmi", "pim", "ccn")):
        session = faulted()
        try:
            if not run:
                keys(session, "enter")
                session.key(KEYS["enter"], 50)
                keys(session, "back", "enter")
                session.tick(3000, 300, 100)
                check(session.book.names == ["M"], "saved")
                visit(session, SYSTEM_TAB)
                keys(session, "left", "enter", "enter", "down", "down", "enter")  # night
                session.tick(500, 1000)
                check(session.system.night, "night")
                visit(session, BOOK_TAB)
                saved_settings = session.system.settings.settings, {}
            unit = {"pim": session.book, "ccn": session.system, "hmi": session.hmi}[name]
            unit.process.devices["DTD1:"] = boom
            start = perf_counter()
            try:
                if name == "pim":
                    keys(session, "down", "enter")
                elif name == "ccn":
                    visit(session, SYSTEM_TAB)
                else:
                    session.hmi.send(56, 1, 0, 0, QUESTION, 0, 7)
                    session.tick(200)
                check(False, f"the fault in {name} does not surface")
            except GuestError as error:
                check("injected" in str(error), str(error))
        finally:
            session.close()
        with opened(resources, select=BOOK_TAB, options=options) as (session, _):
            session.system.settings.resume(*saved_settings)
            session.system._settle(tick=True)
            times.append(perf_counter() - start)
            check(session.book.names == ["M"], "the book is kept")
            check(session.system.night, "and System's settings")
    times.sort()
    return "passed", (
        f"5 faults (PIM, CCN, HMI), book and settings kept; fault to usable tab "
        f"{times[0]:.2f}/{times[2]:.2f}/{times[-1]:.2f} s (min/median/max, budget 2.5). "
        f"HMI Manager only reads its backup"
    )


def shutdown(resources):
    """Z: close in every state; no guest code runs and every process is released."""
    made, running = [], []
    init, resume = Process.__init__, Process.resume

    def tracked(self, *args, **options):
        made.append(self)
        init(self, *args, **options)

    class Broken(hp.Book):
        def _start(self):
            raise GuestError("injected")

    stops = []

    def stop(session, what):
        for unit in session.units:
            check_program(unit.process)

        def forbidden(self, thread):
            running.append(what)
            return resume(self, thread)

        Process.resume = forbidden
        start = perf_counter()
        try:
            session.close()
        finally:
            stops.append(perf_counter() - start)
            Process.resume = resume

    Process.__init__ = tracked
    try:
        try:
            hp.Session(resources.image, resources, now=NOW, programs=(hp.System, Broken))
        except GuestError:
            pass
        check(len(made) >= 2 and not any(p.ptr for p in made), "a failed boot releases all")

        for programs, late in (
            ((hp.System, hp.Book, hp.Phone, hp.Web), ()),
            ((hp.System, hp.Book), (hp.System, hp.Book)),
        ):
            session = hp.Session(
                resources.image, resources, now=NOW, programs=programs, lazy=late
            )
            session.equip()
            if late:
                check(all(session.bridge.held.values()), "packets held")
            else:
                visit(session, BOOK_TAB)
                keys(session, "enter")
                stop(session, "typing")
                session = hp.Session(resources.image, resources, now=NOW, programs=programs)
                session.equip()
                visit(session, BOOK_TAB)
                keys(session, "enter")
                session.key(KEYS["enter"], 50)
                keys(session, "back")
                check(session.hmi.notice_open and session.bridge.overlay, "a notice and keyboard")
            stop(session, "held" if late else "notice")
        check(not any(p.ptr for p in made), "every process is released")
        check(not running, f"guest code ran while closing {running}")
    finally:
        Process.__init__ = init
    return "passed", (
        f"failed boot, keyboard, notice over keyboard, held packets: max close "
        f"{1000 * max(stops):.0f} ms (budget: current operation + 200)"
    )


def notice_frame(session, tag):
    """HMI Manager's plane with a notice of the host's on it, dismissed again."""
    answers = []
    session.notice(tag, answers.append)
    session.tick(150, 150)
    check(session.notice_open and any(session.hmi.frame[3::4]), f"{tag:#x} is drawn")
    frame = session.hmi.frame
    session.key(KEYS["enter"], 100)
    session.tick(250, 250)
    check(not session.notice_open and len(answers) == 1, f"{tag:#x} dismissed {answers}")
    return frame


def menus(session, log):
    """The menu of each tab, without the header's clock, and HMI Manager's own dialog."""
    shown = {"HMI": notice_frame(session, 0x865)}
    tabs_ = (("AV", AUDIO_TAB, AUDIO), ("TEL", TEL_TAB, TEL_DIAL),
             ("WEB", WEB_TAB, WEB_ROOT), ("CCN", SYSTEM_TAB, SYSTEM_ROOT))  # fmt: skip
    for name, tab, route in tabs_:
        if session.hmi.route != route:
            switch(session, log, tab)
        session.tick(500)
        shown[name] = session.front.frame[420 * 3200 :]
    return shown


def same_menus(found, expected, what):
    wrong = [name for name in expected if found[name] != expected[name]]
    check(not wrong, f"{what}: {wrong} differ")


def system_root(session, log):
    """System's root with its footer's Settings selected."""
    if session.hmi.route != SYSTEM_ROOT:
        switch(session, log, SYSTEM_TAB)
    unit = session.system
    for _ in range(5):
        if not unit.active:
            break
        steer(session, "back")
    if unit.focus:
        steer(session, "left")
    check(not unit.active and not unit.focus, "System's Settings")
    return unit


class Offscreen:
    """HMI Manager's display, noting for each list off the screen whether it left the frame."""

    def __init__(self, display):
        self._display, self.left = display, []

    def __call__(self, *args):
        frame, count = self._display.frame, self._display.transitions["offscreen"]
        self._display(*args)
        if self._display.transitions["offscreen"] != count:
            self.left.append(self._display.frame is frame)

    def __getattr__(self, name):
        return getattr(self._display, name)


def choose_language(session, log, language):
    """English or German in System's own list, through HMI Manager's wait for everyone."""
    unit = system_root(session, log)
    steer(session, "enter", *["down"] * LANGUAGE, "enter")
    check(unit.active == 2, f"Language, not {unit.active}")
    steer(session, *["down"] * LANGUAGES.index(language))
    start, display = len(log.packets), session.hmi.display
    session.hmi.display = watched_display = Offscreen(display)
    session.key(KEYS["enter"], 100)
    waited = False
    for _ in range(60):
        waited = waited or session.notice_open
        if waited and not session.notice_open and unit.idle and not unit.pending:
            break
        session.tick(100)
    check(waited and not session.notice_open, "HMI Manager's wait ends")
    check(not any(session.hmi.frame[3::4]) and unit.state["language"] == language, "no spinner")
    asked = log.asked("CCN", start), log.answered("CCN", start)
    check(asked == ([(1, LANGUAGE_NOTICE), (0, LANGUAGE_NOTICE)], [(LANGUAGE_NOTICE, 1)] * 2),
          f"notice 0xf11 {asked}")  # fmt: skip
    answers = log.commands("HMI", "CCN", PROFILE_REPLY, start)
    replies = [struct.unpack("<III", data) for _, data in answers]
    check(replies == [(0, language, language)], f"HMI Manager {replies}")
    session.hmi.display = display
    check(watched_display.left == [True] * 4, f"lists off the screen {watched_display.left}")
    steer(session, "back")


def address_book(session, log):
    """The Address Book's menu. The Tel tab stays with it from here on."""
    switch(session, log, BOOK_TAB)
    session.tick(500)
    return session.front.frame[420 * 3200 :]


def languages(resources):
    """LANG: System's Language list both ways, against launches in either language."""
    german = Resources(resources.image, "de")
    for sources in (menu.SOURCES, menu.ALL_SOURCES):
        with windowed(resources, sources) as (session, log):
            english = menus(session, log)
            choose_language(session, log, 4)
            to_german = menus(session, log)
            choose_language(session, log, 1)
            same_menus(menus(session, log), english, "switched back to English")
            # PIM has not run yet: waking now, it takes the language of the last change.
            choose_language(session, log, 4)
            check(session.book is None, "PIM asleep")
            woken = address_book(session, log)
        with windowed(german, sources) as (session, log):
            # HMI Manager's own dialog, with nothing but FM's programs running.
            check(list(session.children) == ["avunit.exe"], "AVUnit alone")
            at_launch = notice_frame(session, 0x865)
            launched = menus(session, log)
            check(at_launch == launched["HMI"], "German before the other programs ran")
            check(all(launched[name] != english[name] for name in english), "another language")
            same_menus(to_german, launched, "switched to German")
            choose_language(session, log, 1)
            same_menus(menus(session, log), english, "switched to English from a German launch")
            choose_language(session, log, 4)
            check(address_book(session, log) == woken, "PIM woken after a change is German")
        line = menu.line_status(sources, selected=())
        with opened(german, *WINDOW, line_status=line) as (session, log):
            same_menus(menus(session, log), launched, "a German launch with every program")
    return "passed", "both ways on ordinary and extended equipment, German with FM alone and all"


def brightness(session, log, arrow):
    """Two steps of System's brightness."""
    system_root(session, log)
    steer(session, "enter", "enter", "enter", arrow, arrow, "enter")
    system_root(session, log)


def display(session, log, row):
    """Choose a row of System's Display list: 1 day, 2 night."""
    unit = system_root(session, log)
    steer(session, "enter", "enter")
    steer(session, *["down" if unit.focus < row else "up"] * abs(row - unit.focus), "enter")
    system_root(session, log)


def transfer(session, log, device, export):
    """Export the system settings alone, or import them, and return the result's notice, which
    closes on its own or on Enter: its tag and HMI Manager's plane with it."""
    unit, results = session.system, []
    shown = unit.settings.on_transfer_result
    unit.settings.on_transfer_result = lambda tag: (results.append(tag), shown(tag))
    system_root(session, log)
    # Settings row 7, Export row 1 or Import row 0, the device, deselect all for an export,
    # System settings in row 7, confirm in row 0.
    steer(session, "enter", *["down"] * TRANSFER, "enter", *["down"] * export, "enter")
    steer(session, *["down"] * device, "enter")
    steer(session, *(("down", "enter") if export else ()), *["down"] * (6 if export else 7))
    steer(session, "enter", *["up"] * 7)
    session.key(KEYS["enter"], 100)
    unit.settings.on_transfer_result = shown
    for _ in range(30):
        if session.notice_open:
            break
        session.tick(100)
    session.tick(150, 150)
    check(len(results) == 1 and session.notice_open, f"transfer {results}")
    frame = session.hmi.frame
    session.tick(3000, 3000, 3000)
    if session.notice_open:  # only a successful transfer's result expires
        keys(session, "enter")
    session.tick(500)
    check(not session.notice_open, "the result closes")
    return results[0], frame


def settings_data(resources):
    """DATA: settings saved to a card and a stick come back through HMI Manager, in the other
    language too."""
    german = Resources(resources.image, "de")
    launched = {}
    for code, launch in ((1, resources), (4, german)):
        with windowed(launch) as (session, log):
            launched[code] = menus(session, log)
    for sources in (menu.SOURCES, menu.ALL_SOURCES):
        for language, other, device, launch in ((1, 4, SD, resources), (4, 1, USB, german)):
            with windowed(launch, sources) as (session, log):
                unit = system_root(session, log)
                if device == USB:  # nothing was saved to it in this unit
                    start = len(log.packets)
                    tag, _ = transfer(session, log, USB, False)
                    check(tag == NOTHING_IMPORTED and not log.of("HMI", "CCN", 0x116, start),
                          f"empty stick {tag:#x}")  # fmt: skip
                brightness(session, log, "down")
                display(session, log, 2)
                tag, _ = transfer(session, log, device, True)
                check(tag == EXPORTED, f"export {tag:#x}")
                choose_language(session, log, other)
                brightness(session, log, "up")
                display(session, log, 1)
                check((unit.state["brightness"], unit.night) == (10, False), "changed")
                start = len(log.packets)
                tag, result = transfer(session, log, device, False)
                state = unit.state["language"], unit.state["brightness"], unit.night
                check(tag == IMPORTED and state == (language, 8, True), f"{tag:#x} {state}")
                check(unit.settings._night, "the monitor is told of the night design")
                told = [(p[7], p[12]) for by, _, kind, p in log.packets[start:]
                        if (by, kind) == ("HMI", 0x116)]  # fmt: skip
                check(told and set(told) == {(language, 8)}, f"the programs are told {told}")
                check(notice_frame(session, IMPORTED) == result, "the result in its language")
                display(session, log, 1)  # as the launches draw
                same_menus(menus(session, log), launched[language], "imported")
                for unit_ in session.units:
                    check_program(unit_.process)
    return "passed", "SD and USB on both equipments, night and brightness, both languages"


GATES = {
    "E": application_line,
    "L": lazy,
    "G-Tel": telephone,
    "PAIR": paired,
    "G-Online": online,
    "G-Sys": system,
    "C": clicks,
    "I": idle,
    "R": fault,
    "Z": shutdown,
    "K": typing_tab,
    "X": outside,
    "AVN": av_notices,
    "TABS": tabs,
    "AVTEL": av_telephone,
    "AVBT": av_bluetooth,
    "HIDDEN": card_playback,
    "SURFACE": surface,
    "S": profile,
    "LANG": languages,
    "DATA": settings_data,
    "EQ": equipment_parity,
    "TIME": clock,
    "SAVE": save_time,
    "F": favourite,
}


def gates(resources, names):
    """Run the named gates, all of them if none is. False if one could not be judged."""
    if unknown := set(names) - set(GATES):
        raise SystemExit(f"unknown gates {sorted(unknown)}, of {list(GATES)}")
    sound = True
    for name in names or GATES:
        start = perf_counter()
        try:
            status, detail = GATES[name](resources)
        except (RuntimeError, GuestError) as error:
            status, detail, sound = "error", str(error), False
        print(f"gate {name}: {status} ({perf_counter() - start:.1f} s) {detail}", flush=True)
    return sound


if __name__ == "__main__":
    iso = sys.argv[1]
    loaded = Resources(ce.load(iso))
    if "--short" in sys.argv:  # the window's surface alone
        sys.exit(0 if gates(loaded, ["SURFACE"]) else 1)
    if "--gates" in sys.argv:
        sys.exit(0 if gates(loaded, sys.argv[sys.argv.index("--gates") + 1 :]) else 1)
    journey(loaded)
    if "--measure" in sys.argv:
        rest = sys.argv[sys.argv.index("--measure") + 1 :]
        measure(loaded, int(rest[0]) if rest else 20)
