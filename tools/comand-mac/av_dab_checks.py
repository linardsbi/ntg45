"""DAB on the original AVUnit.exe with the simulated receiver, offline, silent and without a window.

`python3 -B av_dab_checks.py ISO` drives separate identical units: one takes clicks and number
keys as the window gives them, the other the keys a person would press, counting from the footer
item the program itself focused. It covers a receiver with services and one without, two
ensembles, presets, the station list and its programmes across midnight, Info, Station fix,
faults of the receiver, returns to FM, a card left for DAB and ordinary equipment. It leaves
PNGs in a new temporary folder.
"""

import struct
import sys
import tempfile
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

import media
import menu
from av import DIGIT, AVUnit
from av_checks import START, png, quiet
from av_dab import EAST, WEST, Receiver
from av_hit import _bar, _control, _front, hit, rotary, send
from av_menu import AVMenu
from av_sources import DAB, RADIO, SD
from av_sources_checks import Sources, bands
from machine import GuestError
from notices import Presenter
from process_checks import check, check_program
from resources import Resources
from unit import KEYS

ALFA, BETA, CORA = 1, 0x4ABC, 0x6B1B
HOLD = 1500  # ms of a key held down to store a preset
FOOT = 2  # the screen manager's focus on the footer
ITEMS = range(5)  # Radio options, Presets, Info, Band, Sound
# Native points on the 800 x 480 screen.
FOOTER = ((91, 445), (260, 445), (437, 445), (578, 445), (720, 445))
STATION_LIST, TRACKS, STATION_FIX, TA = (222, 155), (222, 211), (222, 270), (222, 330)
REAR_ON, REAR_OFF = (300, 388), (300, 447)
NEXT, CURRENT = (745, 32), (129, 32)
ROW_ALFA, ROW_BETA, ROW_CORA = (240, 90), (235, 245), (240, 330)
AUTOSTORE, PRESET_1, PRESET_2, PRESET_4 = (240, 35), (240, 90), (240, 150), (240, 270)
BANDS_DAB, BANDS_FM = (583, 209), (578, 268)  # rows of the band lists on FM and on DAB
# Sub CPU requests.
TUNE, STORE_ALL, STORED, QUERY, ACTION = 0x9B09, 0x9B0B, 0x9B0C, 0x9C05, 0x9402
PROGRAMMES, GUIDE = 0x9C0E, 0x9C0F
INFO_OPEN, INFO_CLOSE = bytes.fromhex("018100dd10"), bytes.fromhex("018100de10")


def tune(service, mode=0, at=EAST):
    """A request for `service` that names the frequency of the ensemble `at`."""
    return TUNE, struct.pack(">BBII", 1, mode, at[3], service)


def fix(following):
    return QUERY, bytes((0x7F, 0x43, 0, 0x0C, 0x28, 2, 1, following))


class Guest:
    """What the program holds for DAB on this disc, only read."""

    def __init__(self, u):
        self.u, p = u, u.process
        self.p = p
        self.c = p.u32(u.manager + 0x328)
        self.d = p.u32(self.c + 0x158)
        self.list = p.u32(self.d + 8)

    def count(self):
        return self.p.u32(self.list + 0xECC4)

    def rows(self, programmes=False, hours=None):
        """One station for each service, with its programmes and their hours now and next."""
        check(self.count() == 3, f"{self.count()} stations")
        for i, label in enumerate(("ALFA", "BETA", "CORA")):
            row = self.list + 200 * i
            check(self.p.wide(row + 0x1C) == label, f"row {i} is {self.p.wide(row + 0x1C)}")
            if programmes:
                now, then = self.p.wide(row + 0x9E2C), self.p.wide(row + 0x9E68)
                check((now, then) == ("NOW " + label, "NEXT " + label), f"texts {now}, {then}")
            if hours:
                shown = self.p.wide(row + 0x9E4E), self.p.wide(row + 0x9E8A)
                check(shown == hours, f"row {i} shows {shown}")

    def on(self, service, ensemble):
        """The program and the receiver agree on the service and where it is received."""
        ensemble_id, name, _, khz = ensemble
        held = self.p.u16(self.d + 0x8C), self.p.wide(self.d + 0x8E), self.p.u32(self.d + 0xA3C)
        check(held == (ensemble_id, name.decode(), khz), f"the program is on {held}")
        receiver = self.u.selection.digital
        check(
            (self.service, self.pending, receiver.service, receiver.ensemble)
            == (service, 0, service, ensemble),
            f"program {self.service:#x}, receiver {receiver.service:#x} {receiver.ensemble}",
        )

    def presets(self):
        return [self.p.u32(self.d + 0x5CC + 0x70 * i) for i in range(6)]

    @property
    def service(self):
        return self.p.u32(self.d + 0xA48)

    @property
    def pending(self):
        return self.p.u32(self.d + 0xB3C)

    @property
    def info(self):
        text = self.p.u32(self.d + 0xAEC)
        return self.p.read(text, 32).split(b"\0")[0] if text else None

    def footer(self):
        """(enabled items, the one the program has focused)."""
        dialog = self.p.u32(self.c + 0x9C)
        kind = _bar(self.p, _front(self.u), dialog + 16, FOOTER[0][0])[0]
        control = _control(self.p, dialog + 16, kind)
        count, items = struct.unpack("<2I", self.p.read(control + 0x38, 8))
        flags = [self.p.u32(items + 4 * i) for i in range(count)]
        enabled = [i for i, item in enumerate(flags) if not self.p.read(item + 4, 1)[0]]
        return enabled, self.p.u32(dialog + 0x3250)


@contextmanager
def boot(resources, sources=menu.ALL_SOURCES, **options):
    status = menu.line_status(sources)
    status[3001], status[3002] = 1, 3  # a Telephone selection, which `bands` expects kept
    u = AVUnit(resources.image, resources, now=START, line_status=status, **options)
    try:
        log = u.sub_cpu_requests  # keep more than its last requests
        log.requests = deque(log.requests, maxlen=4096)
        check_program(u.process)
        yield u
        check(not u._events and not u.selection.report_due, "nothing is owed")
        check_program(u.process)
    finally:
        u.close()


def wait(u, ms=750):
    for _ in range(ms // 250):
        u.tick(250)


class Twins:
    """`a` takes clicks and `b` keys. They agree after every step."""

    def __init__(self, a, b, folder=None):
        self.a, self.b, self.folder = a, b, folder
        self.both(wait)
        self.compare("boot")

    def compare(self, what):
        a, b = self.a, self.b

        def state(u):
            guest = Guest(u)
            dab = u.selection.digital
            return (
                (u.source, u.audio, u.process.u32(u.manager + 0x2AC), u.selection.rear),
                (list(_front(u)), list(u.sub_cpu_requests.requests)),
                (dab.service, dab.ensemble, dab.following),
                (guest.presets(), guest.service, guest.pending),
            )

        x, y = state(a), state(b)
        check(x == y, f"state after {what}: {x} != {y}")
        if a.frame != b.frame and self.folder:
            png(a.frame, self.folder / "differs-click.png")
            png(b.frame, self.folder / "differs-keys.png")
        check(a.frame == b.frame, f"pixels after {what}")

    def both(self, act):
        act(self.a)
        act(self.b)

    def settle(self, what, ms):
        # Painted keys take more of the guest's time than turns sent in one go.
        delta = self.a.process.now - self.b.process.now
        if delta:
            (self.b if delta > 0 else self.a).tick(abs(delta))
        self.both(lambda u: wait(u, ms))
        self.compare(what)

    def sent(self, since):
        return list(self.a.sub_cpu_requests.requests)[since:]

    def click(self, point, *keys, hold=0, ms=750):
        since = len(self.a.sub_cpu_requests.requests)
        found = hit(self.a, *point)
        check(found, f"{point} does nothing with {list(_front(self.a))}")
        send(self.a, found, hold)
        for i, name in enumerate(keys):
            if hold and i + 1 == len(keys):
                self.b.hold(KEYS[name], hold)
            else:
                self.b.key(KEYS[name])
        self.settle(f"{point} against {keys}", ms)
        return self.sent(since)

    def footer(self, item, ms=1500):
        """Click a footer item. The twin goes down, reads where the program put the focus and
        turns from there."""
        since = len(self.a.sub_cpu_requests.requests)
        found = hit(self.a, *FOOTER[item])
        check(found, f"footer {item} does nothing")
        send(self.a, found)
        b = self.b
        if b.process.u32(b.manager + 0x2D0) != FOOT:
            b.key(KEYS["down"])
        enabled, focused = Guest(b).footer()
        turns = enabled.index(item) - enabled.index(focused)
        for _ in range(abs(turns)):
            b.key(KEYS["right" if turns > 0 else "left"])
        b.key(KEYS["enter"])
        self.settle(f"footer {item}", ms)
        return self.sent(since)

    def keys(self, *names, ms=750):
        since = len(self.a.sub_cpu_requests.requests)
        for name in names:
            self.both(lambda u, key=KEYS[name]: u.key(key))
        self.settle(f"keys {names}", ms)
        return self.sent(since)

    def digit(self, number, save=False, taken=True):
        """A number key as the window gives it, against the plain key."""
        since = len(self.a.sub_cpu_requests.requests)
        check(AVMenu.digit(self.a, number, save) == taken, f"digit {number}, save {save}")
        if taken:
            if save:
                self.b.hold(DIGIT + number, HOLD)
            else:
                self.b.key(DIGIT + number)
        self.settle(f"digit {number}", 750)
        return self.sent(since)

    def dab(self):
        """From FM's dial to DAB, on both."""
        since = len(self.a.sub_cpu_requests.requests)
        self.click(FOOTER[3], *self._band_keys(), ms=750)
        self.click(BANDS_DAB, "enter", ms=1500)
        check(self.a.source == DAB and self.a.station is None, "DAB, and no FM stream")
        return self.sent(since)

    def _band_keys(self):
        """FM's footer is remembered, so from its left end it is three turns to the bands."""
        down = () if self.b.process.u32(self.b.manager + 0x2D0) == FOOT else ("down",)
        return (*down, "left", "left", "left", "left", "right", "right", "right", "enter")

    def fm(self):
        """From DAB's dial to FM, on both."""
        self.footer(3)
        self.click(BANDS_FM, "down", "enter", ms=1500)
        check(self.a.source == RADIO and self.a.station, "FM again")

    def shot(self, name):
        if self.folder:
            png(self.a.frame, self.folder / f"{name}.png")


@contextmanager
def twins(resources, folder=None, receiver=Receiver):
    with (
        closing(Presenter(resources)) as panel,
        boot(resources, digital=receiver(), notices=panel) as a,
        boot(resources, digital=receiver()) as b,
    ):
        yield Twins(a, b, folder)


def populated(resources, folder):
    with boot(resources, digital=Receiver({})) as plain:
        wait(plain)
        empty_fm = plain.frame
    with twins(resources, folder) as t:
        a = t.a
        guest = Guest(a)
        check(a.frame == empty_fm, "FM unchanged")
        guest.rows()
        check(not any(command == TUNE for command, _ in t.sent(0)), "nothing tuned on FM")

        sent = t.dab()
        check(sent.count(tune(ALFA)) == 1, f"one tune {sent}")
        check(guest.service == ALFA and not guest.pending, "ALFA is received")
        t.shot("dial")

        # Each footer item as the first one clicked after arriving.
        for item, screen in ((0, 84), (1, 113), (2, 43), (3, 71), (4, None)):
            sent = t.footer(item)
            if screen:
                front = list(_front(a))
                check(front[-1] in (screen, 22), f"footer {item}: {front}")
            if item == 2:
                check((ACTION, INFO_OPEN) in sent and guest.info == b"ALFA INFORMATION", "Info")
                t.click((300, 330), "up", "back")
                check(guest.info is None, "Info closes")
            elif item == 4:
                check(a.sound_page is not None, "Sound opens on a received service")
                t.keys("back")
            else:
                t.keys("back")
            t.fm()
            t.dab()

        # The station list, its programmes and its arrows.
        t.footer(0)
        sent = t.click(STATION_LIST, "enter")
        check(next(reversed(_front(a))) == 130, "station list")
        check([c for c, _ in sent].count(PROGRAMMES) == 3, "programmes of all services")
        guest.rows(programmes=True, hours=("08:30-09:00", "09:00-09:30"))
        t.shot("stations")
        current = a.frame
        check(not hit(a, *CURRENT), "no arrow back from the current programmes")
        t.click(NEXT, "right")
        check(a.frame != current, "next programmes")
        t.shot("stations-next")
        check(not hit(a, *NEXT), "no arrow past the next programmes")
        t.click(CURRENT, "left")
        check(a.frame == current, "the current programmes return")
        sent = t.click(ROW_BETA, "down", "enter", ms=1500)
        check(tune(BETA, 1) in sent and guest.service == BETA, f"BETA from the list {sent}")
        check((GUIDE, bytes.fromhex("7f43010c41020102")) in sent, "the list closes")
        t.shot("beta")

        # Number keys on the dial: 1 to 6 stay the tabs' shortcuts unless held.
        check(not t.digit(1, taken=False), "a tab shortcut sends nothing")
        check(not t.digit(2, save=True), "a stored preset asks the receiver nothing")
        check(guest.presets()[1] == BETA, "held 2 stores BETA")
        t.footer(1)
        check(not t.click(PRESET_1, "enter", hold=HOLD), "a held click stores locally")
        check(guest.presets()[:2] == [BETA, BETA], f"stored by the pointer {guest.presets()}")
        t.shot("presets")
        if 113 not in _front(a):
            t.footer(1)
        t.click(AUTOSTORE, "up", "enter", ms=1500)
        check(guest.presets()[:4] == [ALFA, BETA, CORA, ALFA], f"Autostore {guest.presets()}")
        check(t.sent(-2)[-1] == (STORED, bytes(1)), "the stored list is acknowledged")
        if 113 in _front(a):
            t.keys("back")

        # Recall from the Presets screen, by digit and by pointer.
        t.footer(1)
        check(tune(BETA) in t.digit(2), "digit 2 recalls BETA on Presets")
        if 113 not in _front(a):
            t.footer(1)
        check(tune(ALFA) in t.click(PRESET_1, "enter"), "click recalls ALFA")
        if 113 in _front(a):
            t.keys("back")

        # Station fix holds across FM and gives way to a preset the person picks.
        t.footer(0)
        sent = t.click(STATION_FIX, "down", "down", "enter")
        check(fix(0) in sent and not a.selection.digital.following, "Station fix")
        t.shot("station-fix")
        fixed = a.frame
        t.keys("back")
        t.fm()
        sent = t.dab()
        check(tune(ALFA) in sent and not a.selection.digital.following, "fixed after FM")
        t.footer(0)
        t.keys("down", "down")
        check(a.frame == fixed, "the box stays ticked")
        t.keys("back")
        sent = t.digit(7)
        check(fix(1) not in sent, "an empty preset leaves Station fix")
        t.footer(1)
        sent = t.digit(2)
        check(tune(BETA) in sent and fix(1) in sent, f"a manual preset is never held back {sent}")
        check(guest.service == BETA and a.selection.digital.following, "BETA, not fixed")
        if 113 in _front(a):
            t.keys("back")

        # The other options.
        for point, moves in ((TRACKS, 1), (TA, 3)):
            t.footer(0)
            open_frame = a.frame
            t.click(point, *["down"] * moves, "enter", ms=1500)
            if not {84} & set(_front(a)):
                t.footer(0)
            check(a.frame != open_frame, f"option {moves} changes")
            t.click(point, "enter", ms=1500)  # the focus stays on the row
            if {84} & set(_front(a)):
                t.keys("back")
        t.footer(0)
        t.click(REAR_ON, "down", "down", "down", "down", "enter", ms=1500)
        check(a.selection.rear, "DAB to the rear")
        if 84 in _front(a):
            t.keys("back")
        t.fm()
        t.dab()
        check(a.selection.rear, "rear stays on")
        t.footer(0)
        t.click(REAR_OFF, "down", "down", "down", "down", "down", "enter", ms=1500)
        check(not a.selection.rear, "rear off")
        if 84 in _front(a):
            t.keys("back")

        # A turn of the dial tunes the neighbouring service once it has arrived, on either
        # ensemble. ALFA is in both and is taken from the one in use.
        check(rotary(a, 1) == KEYS["right"], "the wheel turns across")
        for name, service, old, new in (
            ("right", CORA, EAST, WEST),
            ("right", ALFA, WEST, WEST),
            ("left", CORA, WEST, WEST),
            ("left", BETA, WEST, EAST),
        ):
            sent = t.keys(name, ms=3000)
            check(tune(service, at=old) in sent, f"turned {name} {sent}")
            guest.on(service, new)

        # Repeated switches keep memory and handles, and idle time draws and asks nothing.
        def usage(u):
            p = u.process
            return p.heap_used, len(p.live), len(p.objects)

        for i in range(6):
            t.fm()
            sent = t.dab()
            check(sent.count(tune(BETA)) == 1, f"one tune for each return {sent}")
            if i == 1:
                before = usage(a)
        after = usage(a)
        check(after[0] - before[0] <= 16 << 10 and after[2] == before[2], f"{before} -> {after}")
        check(guest.presets()[:2] == [ALFA, BETA], "presets survive")
        since = len(a.sub_cpu_requests.requests)
        quiet(a)
        check(len(a.sub_cpu_requests.requests) == since, "idle asks nothing")
        # A frequency the service does not have is only taken from the receiver's own.
        for request in (tune(BETA, at=WEST), tune(ALFA, at=(0, b"", b"", 1)), tune(5)):
            check(refused(a, request), f"{request[1].hex()} is refused")
        guest.on(BETA, EAST)


def ensembles(resources, folder):
    """Services on two frequencies: the station list, Autostore, presets, Station fix and the
    guide across midnight."""
    with twins(resources, folder) as t:
        a = t.a
        guest = Guest(a)

        def presets():
            if 113 in _front(a):
                t.keys("back")

        def station(point, *keys):
            t.footer(0)
            t.click(STATION_LIST, "enter")
            return t.click(point, *keys, ms=1500)

        t.dab()
        sent = station(ROW_CORA, "down", "down", "enter")
        check(tune(CORA, 1) in sent, f"CORA from the list {sent}")
        guest.on(CORA, WEST)
        t.shot("cora")

        # Autostore shows the first preset without tuning it, and Info has its text.
        t.footer(1)
        sent = t.click(AUTOSTORE, "up", "enter", ms=1500)
        check([command for command, _ in sent] == [STORE_ALL, STORED], f"no tune {sent}")
        guest.on(ALFA, EAST)
        t.shot("autostore")
        presets()
        t.footer(2)
        check(guest.info == b"ALFA INFORMATION", f"Info after Autostore {guest.info}")
        t.click((300, 330), "up", "back")

        # Preset 4 is ALFA in the west. Station fix keeps it across FM, until another preset.
        t.footer(1)
        sent = t.click(PRESET_4, "down", "down", "down", "enter", ms=1500)
        check(tune(ALFA, at=WEST) in sent, f"preset 4 {sent}")
        guest.on(ALFA, WEST)
        presets()
        t.footer(0)
        check(fix(0) in t.click(STATION_FIX, "down", "down", "enter"), "Station fix")
        t.keys("back")
        t.fm()
        check(tune(ALFA, at=WEST) in t.dab(), "fixed on the west after FM")
        guest.on(ALFA, WEST)
        t.footer(1)
        sent = t.digit(1)
        check(fix(1) in sent and tune(ALFA) in sent, f"preset 1 releases Station fix {sent}")
        guest.on(ALFA, EAST)
        presets()

        # From the west, the list reaches a service in the east and ALFA stays where it is.
        t.footer(1)
        t.digit(4)
        presets()
        check(tune(BETA, 1, WEST) in station(ROW_BETA, "down", "enter"), "BETA from the west")
        guest.on(BETA, EAST)
        station(ROW_CORA, "down", "down", "enter")  # the list opens on its first row
        guest.on(CORA, WEST)
        sent = station(ROW_ALFA, "enter")
        check(tune(ALFA, 1, WEST) in sent, f"ALFA from CORA {sent}")
        guest.on(ALFA, WEST)

        # The guide follows the unit's clock and asks again when the list reopens.
        midnight = datetime(2027, 1, 1)
        t.footer(0)
        t.both(lambda u: u.tick(0, midnight - timedelta(seconds=5)))
        t.click(STATION_LIST, "enter")
        guest.rows(programmes=True, hours=("23:30-00:00", "00:00-00:30"))
        before, since = a.frame, len(a.sub_cpu_requests.requests)
        t.settle("midnight", 5000)
        check(a._local_time() > midnight, "the day has turned")
        check(a.frame == before and not t.sent(since), "an open list stays as it is")
        t.keys("back")
        check([c for c, _ in t.keys("enter")].count(PROGRAMMES) == 3, "asked again")
        guest.rows(programmes=True, hours=("00:00-00:30", "00:30-01:00"))
        t.shot("stations-midnight")
        t.keys("back", "back")


class Held(Receiver):
    """Keeps back the reports of a tune."""

    held = None

    def _tune(self, data):
        self.held = (self.held or []) + super()._tune(data)
        return []


def pending(resources, folder):
    """While a service is being sought only the band list is offered."""
    with twins(resources, folder, Held) as t:
        a = t.a
        t.dab()
        check(Guest(a).pending and Guest(a).footer()[0] == [3], f"only Band {Guest(a).footer()}")
        check(all(not hit(a, *FOOTER[i]) for i in (0, 1, 2, 4)), "the rest is disabled")
        t.footer(3)
        check(next(reversed(_front(a))) == 71, "the band list opens")
        t.keys("back")
        for u in (t.a, t.b):
            u._events.extend(u.selection.digital.held)
            u.selection.digital.held = []
            u._settle(tick=True)
        t.settle("released", 1500)
        check(not Guest(a).pending and Guest(a).footer()[0] == list(ITEMS), "all offered again")
        t.footer(0)
        check(84 in _front(a), "Radio options")


class OtherService(Receiver):
    """Answers Info with the text of a service that is not the tuned one."""

    def info(self):
        tuned, self.service = self.service, BETA if self.service == ALFA else ALFA
        events = super().info()
        self.service = tuned
        return events


class Refusing(Receiver):
    """Fails a choice from the station list."""

    def _tune(self, data):
        events = super()._tune(data)
        if data[1] == 1:
            events[-1] = (events[-1][0], bytes((1,)))
        return events


def faults(resources, folder):
    with twins(resources, folder, OtherService) as t:
        t.dab()
        placeholder = t.footer(2, ms=1500)
        check((0x9C0D, bytes(1)) in placeholder, "the text is acknowledged")
        check(Guest(t.a).info is None, "the other service's text is ignored")
        t.shot("info-other-service")
        t.keys("enter")
    with twins(resources, folder, Refusing) as t:
        t.dab()
        t.footer(0)
        t.click(STATION_LIST, "enter")
        sent = t.click(ROW_BETA, "down", "enter", ms=1500)
        check(sent.index(tune(BETA, 1)) < sent.index(tune(ALFA)), f"back to ALFA {sent}")
        check(130 in _front(t.a) and Guest(t.a).service == ALFA, "the list stays open")
        t.keys("back", "back")


def empty(resources, folder):
    """A receiver with nothing to receive: the program's own handling of it."""
    with twins(resources, folder, lambda: Receiver({})) as t:
        a = t.a
        guest = Guest(a)
        check(not guest.count(), "no services")
        sent = t.dab()
        check(not any(c == TUNE for c, _ in sent) and not guest.count(), "no tune")
        check(not a.process.u32(guest.d + 0x5CC), "no preset")
        for u in (t.a, t.b):
            u.hold(DIGIT + 1, HOLD)
            u.key(DIGIT + 1)
        t.settle("number keys", 750)
        check(not any(c == TUNE for c, _ in t.sent(0)) and not any(guest.presets()), "still none")
        check(Guest(a).footer()[0] == [0, 1, 2, 3], f"no Sound {Guest(a).footer()}")
        check(not hit(a, *FOOTER[4]), "Sound is disabled")
        t.footer(0)
        check(84 in _front(a) and not hit(a, *STATION_LIST), "no station list")
        t.shot("empty-options")
        t.keys("back")
        t.footer(1)
        check(113 in _front(a), "Presets")
        t.keys("back")
        sent = t.footer(2)
        check((ACTION, INFO_OPEN) in sent, "Info is asked for")
        t.keys("enter")
        t.fm()
        t.dab()
    with boot(resources, digital=Receiver({})) as u:
        # The band list, DAB visited twice and Station fix.
        bands(Sources(u, menu.ALL_SOURCES, folder))


def card(resources):
    """A playing card is left for DAB, and the player plays it again afterwards."""
    cards = media.Removable()
    with boot(resources, media=cards) as u:
        cards.set(media.SD, True)
        wait(u, 1000)

        def choose(source):
            rows = [s for s in u.sources if s != DAB]
            since = len(u.sub_cpu_requests.requests)
            send(u, hit(u, 200, 90))
            for name in ("up",) * 12 + ("down",) * rows.index(source) + ("enter",):
                u.key(KEYS[name])
            wait(u, 3000)
            return list(u.sub_cpu_requests.requests)[since:]

        send(u, hit(u, *FOOTER[3]))
        wait(u)
        send(u, hit(u, *BANDS_DAB))
        wait(u, 1500)
        check(u.source == DAB, "DAB")
        for _ in range(2):
            choose(SD)
            check(u.source == SD and u.player.playing, "the card plays")
            sent = choose(RADIO)  # the menu's Radio row returns to DAB
            check(u.source == DAB and not u.player.playing, "the player stops for DAB")
            check(sent.count(tune(ALFA)) == 1, f"one tune {sent}")


def refused(u, request):
    number, data = request
    try:
        u.sub_cpu_requests.answer(0, struct.pack("<II", number, len(data)) + data)
    except GuestError:
        return True
    return False


def ordinary(resources):
    """Without the equipment there is no receiver to talk to and nothing is announced."""
    with boot(resources, menu.SOURCES) as u:
        commands = u.selection.commands
        check(all((c, n) not in commands for c, n in u.selection.digital.commands), "no DAB")
        for request in (tune(ALFA), (STORE_ALL, bytes((1, 10)))):
            check(refused(u, request), f"{request[0]:#x} is refused")


def check_av_dab(resources, folder=None):
    populated(resources, folder)
    ensembles(resources, folder)
    pending(resources, folder)
    faults(resources, folder)
    empty(resources, folder)
    card(resources)
    ordinary(resources)
    print("Passed DAB on original AVUnit")


if __name__ == "__main__":
    import ce

    loaded = Resources(ce.Image(ce.read_iso(sys.argv[1]), sys.argv[1]))
    shots = Path(tempfile.mkdtemp(prefix="comand-av-dab-"))
    print(f"Frames in {shots}")
    begin = perf_counter()
    check_av_dab(loaded, shots)
    print(f"passed in {perf_counter() - begin:.1f} s")
