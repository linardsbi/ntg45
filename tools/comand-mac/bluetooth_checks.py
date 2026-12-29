"""AVUnit's Bluetooth Audio with the running Telephone, offline, silent and without a window.

`python3 -B bluetooth_checks.py ISO` starts both original programs, in both orders, and searches
for devices with the unit's own keys. The adapter is empty: nothing is scanned or paired.

The window journeys drive the real `Controller` and `Display` without showing a window, with the
window loop's clocks on a clock of their own. They need the native libraries `run` builds.
"""

import sys
from datetime import datetime
from time import perf_counter, process_time

import av_menu
import ce
import hmi_menu
import system_menu
from av import NOTHING_FOUND, SEARCH_NOTICE, AVUnit
from av_checks import p95, unread
from av_menu import AVMenu
from av_sources import BT_AUDIO, DAB, RADIO
from av_sources_checks import Sources
from av_window_checks import _Pressed, pick
from hmi import BROWSER, TELEPHONE
from machine import GuestError
from menu import ALL_SOURCES, SOURCES, Menu, line_status
from notices import UNAVAILABLE, Presenter
from notices_checks import BLUETOOTH_ROW
from process_checks import check, check_program
from resources import Resources
from settings_peer_checks import close, open_row
from system_menu import SystemMenu
from telephone import CANCEL, INQUIRY, INQUIRY_MS, Telephone
from unit import KEYS

START = datetime(2013, 6, 26, 8, 53)
# About 70 s after its start AVUnit once takes some 10 s longer over a running search.
LATE = 70000
# The Bluetooth Audio controller's vtable, where its main dialog is, and that dialog's state.
CONTROL, DIALOG, STATE = 0x4EE9C4, 4 * 84, 0x32A8
OFF, ON_WITHOUT_PLAYER = 2, 5


class Phone(Telephone):
    """Telephone, remembering what it asked of the adapter."""

    def __init__(self, *args, **kw):
        self.asked = []
        super().__init__(*args, **kw)

    def _adapter(self, function, data):
        self.asked.append(function)
        return super()._adapter(function, data)


def state(av):
    p = av.process
    control = next(a for a in p.live if p.u32(a) == CONTROL)
    return p.u32(p.u32(p.u32(control + DIALOG) + 52) + STATE)


def open_av(resources, sources=ALL_SOURCES):
    status = line_status(sources)
    status[3001], status[3002] = 1, 3  # the Telephone selection that AVUnit must keep
    return AVUnit(resources.image, resources, now=START, line_status=status)


def open_phone(resources, notices, sources=ALL_SOURCES):
    return Phone(
        resources.image,
        resources,
        now=START,
        line_status=line_status(sources),
        notices=notices,
    )


def usage(*programs):
    return [(p.process.heap_used, sum(p.process.live.values()), len(p.process.objects))
            for p in programs]  # fmt: skip


class Run:
    def __init__(self, av, phone):
        self.av, self.phone, self.notices = av, phone, phone.notices
        self.drive = Sources(av, ALL_SOURCES, None)
        self.text = self.notices.resources.text
        self.keys, self.updates = [], []

    def press(self, name):
        start = perf_counter()
        self.av.key(KEYS[name])
        self.keys.append(perf_counter() - start)
        return self.av.frame

    def select(self, source):
        self.drive.audio(source)
        check(self.phone.frame is not None, "Telephone stays where it is")

    def menu(self):
        """Footer, options and the device menu. Returns the frames passed, the first one too."""
        frames = [self.av.frame]
        for name in ("down", "left", "enter", "enter"):
            frame = self.press(name)
            if name != "down":
                frames.append(frame)
        check(len(set(frames)) == 4, "distinct panels")
        return frames

    def shows(self, tag):
        return self.notices.active and self.notices.message == self.text("hmi", tag)

    def update(self, cancel=False):
        """Update in the device menu. Returns the guest and wall time to the empty result."""
        av, asked = self.av, len(self.phone.asked)
        sent = []  # keys that reach AVUnit rather than the notice
        av._press = lambda code, press=av._press: (sent.append(code), press(code))
        begin = perf_counter()
        self.press("enter")
        check(self.shows(1081) or self.notices.active, "the search notice")
        check(self.notices.controls.tag == SEARCH_NOTICE, "AVUnit's notice")
        for _ in range(4):
            av.tick(250)
            if self.phone.pending_inquiry:
                break
        check(self.phone.pending_inquiry, "Telephone searches")
        if cancel:
            for _ in range(3):
                av.tick(250)
            self.press("enter")
            av.tick(250)
            check(self.phone.asked[asked:] == [INQUIRY, CANCEL], f"cancelled {self.phone.asked}")
            elapsed = 1000
        else:
            self.press("back")
            check(self.notices.controls.tag == SEARCH_NOTICE, "only Cancel closes the search")
            elapsed = 250
            while self.notices.controls.tag != NOTHING_FOUND:
                check(elapsed < INQUIRY_MS + 250, "the empty result")
                av.tick(250)
                elapsed += 250
            check(elapsed >= INQUIRY_MS - 250, f"the adapter's own time, {elapsed} ms")
            check(self.notices.message == self.text("hmi", 330), "HMI's empty result text")
            self.press("back")
            check(self.notices.active, "only OK closes the result")
            self.press("enter")
            check(self.phone.asked[asked:] == [INQUIRY], f"one search {self.phone.asked}")
        self.updates.append(perf_counter() - begin)
        check(not self.notices.active, "the notice is closed")
        av.tick(500)
        check(not self.phone.pending_inquiry, "the search is over")
        check(sent == [KEYS["enter"]], f"only Update reached AVUnit, {sent}")
        del av._press
        check(not av.link.pending and not av._to_phone, "every request is answered")
        return elapsed

    def searches(self, rounds, cancel=False):
        av = self.av
        home = av.frame
        for number in range(rounds):
            main, footer, options, devices = self.menu()
            check(main == home, "the same screen before each round")
            elapsed = self.update(cancel)
            # After Cancel AVUnit leaves its Update row greyed until the menu is left.
            check((av.frame == devices) != cancel, "the device menu again")
            for expected in (options, footer, main):
                check(self.press("back") == expected, "Back restores the previous screen")
            print(f"  round {number + 1}: empty result after {elapsed} ms of guest time")


def check_programs(run):
    for unit in (run.av, run.phone, run.notices.controls):
        check_program(unit.process)


def av_first(resources):
    notices = Presenter(resources)
    av = phone = None
    try:
        begin = perf_counter()
        av = open_av(resources)
        boot_av = perf_counter() - begin
        drive = Sources(av, ALL_SOURCES, None)
        check_program(av.process)
        av.bluetooth(False)
        drive.audio(BT_AUDIO)
        check(av.wants_phone and state(av) == OFF, "Bluetooth off, Telephone not started")
        off = av.frame
        drive.audio(RADIO)
        check(not av.wants_phone, "FM needs no Telephone")
        av.bluetooth(True)
        drive.audio(BT_AUDIO)
        check(av.wants_phone and state(av) == ON_WITHOUT_PLAYER, "on, no player")
        check(av.frame != off, "power changes the screen")
        begin = perf_counter()
        phone = open_phone(resources, notices)
        boot_phone = perf_counter() - begin
        shown = phone.frame
        check(INQUIRY not in phone.asked, "no search at boot")
        begin = perf_counter()
        av.connect(phone)
        connected = perf_counter() - begin
        check(av.source == BT_AUDIO and not av.wants_phone, "connecting changes no selection")
        check(not av._to_phone and not phone.to_av and not av.link.pending, "all relayed")
        check(state(av) == ON_WITHOUT_PLAYER, "still no player")
        run = Run(av, phone)
        run.searches(1)
        before = usage(av, phone, notices.controls)
        run.keys.clear()
        run.searches(4)
        after = usage(av, phone, notices.controls)
        for old, new in zip(before, after):
            check(new[0] - old[0] <= 64 << 10 and new[2] <= old[2], f"grows {old} -> {new}")
        run.searches(1, cancel=True)
        run.searches(1)  # a search after a cancelled one
        run.select(RADIO)
        check(av.station is not None and phone.frame == shown, "FM again, Telephone unchanged")
        run.select(BT_AUDIO)
        while av.process.now < LATE - 2000:
            av.tick(250)
        run.searches(3)  # across AVUnit's one late search
        check(not unread(av), "no IPI reply is left unread")
        check_programs(run)
        print(
            f"AVUnit first: boot {boot_av:.2f} + {boot_phone:.2f} s, connect "
            f"{connected * 1000:.0f} ms, {len(run.keys)} keys p95 {p95(run.keys):.0f} ms, "
            f"Update to closed result max {max(run.updates) * 1000:.0f} ms"
        )
        print(f"  heap/live/handles {before} -> {after}")
        timings = []
        for _ in range(100):
            begin = perf_counter()
            av.tick(250)
            timings.append(perf_counter() - begin)
        print(f"  100 idle ticks of both, p95 {p95(timings):.2f} ms")
    finally:
        for unit in (av, phone, notices):
            if unit:
                unit.close()


def phone_first(resources):
    notices = Presenter(resources)
    av = phone = None
    try:
        phone = open_phone(resources, notices)
        av = open_av(resources)
        run = Run(av, phone)
        run.select(BT_AUDIO)
        av.connect(phone)
        run.searches(2)
        phone.bluetooth(False)
        phone.bluetooth(True)
        av.tick(500)
        run.searches(1)
        run.select(RADIO)
        check_programs(run)
        print("Telephone first: passed")
    finally:
        for unit in (av, phone, notices):
            if unit:
                unit.close()


def not_fitted(resources):
    notices = Presenter(resources)
    av = phone = None
    try:
        av = open_av(resources, SOURCES)
        phone = open_phone(resources, notices, SOURCES)
        check(not av.wants_phone and not phone.to_av, "no Bluetooth Audio equipment")
        try:
            av.connect(phone)
        except ValueError:
            pass
        else:
            check(False, "connected without the equipment")
    finally:
        for unit in (av, phone, notices):
            if unit:
                unit.close()


class Window:
    """The real `Controller` and `Display`, never shown, with `main`'s loop for their clocks."""

    STEP = 100  # ms of one turn of the loop

    def __init__(self, resources):
        from display import Display
        from main import Controller

        self.seconds = 1000.0
        self.clocks = av_menu, hmi_menu, system_menu
        self.real = [module.monotonic for module in self.clocks]
        for module in self.clocks:
            module.monotonic = lambda: self.seconds
        self.menu = Menu(resources.image, ALL_SOURCES)
        self.view = Display(self.menu, "en")
        self.dialogs = self.view.dialogs
        self.dialogs.fixed_time, self.dialogs.strict = START, True
        self.ctrl = Controller(self.view)
        self.keys, self.turns, self.repaints = [], [], 0
        self.view.screen()

    def close(self):
        self.view.close()
        self.menu.close()
        for module, real in zip(self.clocks, self.real):
            module.monotonic = real

    def turn(self):
        """What `main`'s loop does between two events."""
        dialogs, ctrl = self.dialogs, self.ctrl
        self.seconds += self.STEP / 1000
        start = perf_counter()
        unit = dialogs.system_input
        changed = unit and dialogs.guard(SystemMenu, unit.advance)
        if not dialogs.system_input and dialogs.hmi.advance():
            ctrl._hmi(lambda _: None)
            changed = True
        if av := dialogs.av_input:
            changed = dialogs.guard(AVMenu, av.advance) or changed
            if (av := dialogs.av_input) and av.target is not None:
                ctrl._av(lambda _: None)
        self.turns.append(perf_counter() - start)
        if changed:
            self.repaints += 1
            self.view.screen()

    def wait(self, milliseconds):
        for _ in range(milliseconds // self.STEP):
            self.turn()

    def step(self, *keys):
        for key in keys:
            start = perf_counter()
            self.ctrl.key(key)
            self.view.screen()
            self.keys.append(perf_counter() - start)
            self.wait(500)

    @property
    def av(self):
        return self.dialogs.av

    @property
    def phone(self):
        return self.dialogs.hmi.router.phone

    @property
    def presenter(self):
        return self.dialogs.hmi.router.presenter

    def tag(self):
        return self.presenter.controls.tag if self.presenter.active else None

    def audio(self):
        """AVUnit's Audio tab in front, without opening its list."""
        if not (self.dialogs.av_input and self.av.base == 2000):
            self.step(32)

    def choose_source(self, source):
        rows = [s for s in self.menu.sources if s != DAB]
        self.audio()
        self.step(32, *pick(rows.index(source)))  # on the tab in front this opens its list
        check(self.av.source == source, f"source {self.av.source}")

    def linked(self):
        av = self.av
        check(av.link and av.link.phone is self.phone, "AVUnit has the window's Telephone")
        check(not av.link.pending and not av._to_phone and not self.phone.to_av, "all relayed")

    def leave_menus(self):
        self.audio()
        self.step(2, 2, 2)

    def search(self):
        """Update in AVUnit's device menu, from its Bluetooth Audio screen."""
        self.audio()
        check(self.av.source == BT_AUDIO, "Bluetooth Audio in front")
        self.step(17, 18, 1, 1)
        self.ctrl.key(1)
        self.view.screen()
        started = self.seconds
        check(self.tag() == SEARCH_NOTICE and self.dialogs.panel, "the search notice")
        return started

    def found_nothing(self, started):
        """The empty result, after the adapter's own time whatever tab is in front."""
        repaints = self.repaints
        while self.tag() == SEARCH_NOTICE:
            check(self.seconds - started < 2 * INQUIRY_MS / 1000, "the search stalls")
            self.turn()
        elapsed = round(1000 * (self.seconds - started))
        check(self.tag() == NOTHING_FOUND, f"the empty result, {self.tag()}")
        check(self.repaints > repaints, "the new notice is drawn")
        check(INQUIRY_MS - 600 <= elapsed <= INQUIRY_MS + 600, f"after {elapsed} ms")
        self.step(1)
        check(not self.presenter.active, "OK closes it")
        self.wait(500)
        check(not self.phone.pending_inquiry, "the search is over")
        self.linked()
        return elapsed

    def check_programs(self):
        for unit in (self.av, self.phone, self.presenter.controls, self.dialogs.system):
            if unit:
                check_program(unit.process)


def toast(window, tab):
    """Time a timed notice of HMI Manager's stays, as the loop gives it."""
    window.step(tab)
    window.presenter.show(UNAVAILABLE)
    started = window.seconds
    while window.presenter.active:
        check(window.seconds - started < 30, "the notice stays")
        window.turn()
    return round(1000 * (window.seconds - started))


def bluetooth_switch(window, on):
    """System's own Settings row."""
    window.step(35)
    pressed = _Pressed(window.step, window.dialogs)
    pressed.press("left", "left", "left")
    open_row(pressed, BLUETOOTH_ROW)
    window.wait(3000)
    close(pressed)
    check(window.dialogs.system.bluetooth == on, "System's Bluetooth switch")


def window_av_first(resources):
    window = Window(resources)
    try:
        dialogs, step = window.dialogs, window.step
        step(31, 36, 35, 32)
        check(window.phone is None and not window.av.link, "no Telephone for FM or other tabs")
        station = dialogs.station
        unlinked = [toast(window, tab) for tab in (32, 31)]
        window.audio()
        begin = perf_counter()
        window.choose_source(BT_AUDIO)
        print(f"  Bluetooth Audio chosen, with Telephone's boot, {perf_counter() - begin:.2f} s")
        window.linked()
        check(dialogs.hmi.router.app is None, "Telephone is not shown")
        check(state(window.av) == ON_WITHOUT_PLAYER, "no player")
        phone = window.phone
        linked = [toast(window, tab) for tab in (32, 31, 35)]
        check(max(unlinked + linked) - min(unlinked + linked) <= 200, f"clocks {unlinked} {linked}")

        # Stay, leave, or leave and come back while it runs: 31 Navi, 33 Tel, 35 System.
        for keys in ((32,), (31,), (31, 32), (33,), (33, 32), (34,), (35,), (36,)):
            window.leave_menus()
            started = window.search()
            step(*keys)
            check(window.presenter.active and dialogs.panel, f"the notice stays over {keys}")
            elapsed = window.found_nothing(started)
            print(f"  search, then tab keys {keys}: empty result after {elapsed} ms")
        check(window.phone is phone, "one Telephone throughout")

        # From another tab to Video: AVUnit changes its own tab once the notice has closed.
        window.leave_menus()
        started = window.search()
        step(31, 34)
        check(window.av.base == 2000 and AVMenu not in dialogs.failed, "Video waits")
        window.found_nothing(started)
        check(window.av.base == 4000 and dialogs.menu.active == 4000, "then Video")

        window.leave_menus()
        window.search()
        step(31, 32, 1)  # Cancel on the screen AVUnit has drawn again
        check(not window.presenter.active and not window.phone.pending_inquiry, "cancelled")
        window.leave_menus()
        window.search()
        window.wait(4000)
        check(window.tag() == NOTHING_FOUND, "the empty result")
        step(31, 32)
        check(not window.presenter.active, "AVUnit closes its result when its screen returns")

        window.leave_menus()
        window.search()
        step(35, 5)  # the favourite key leaves the notice alone
        check(window.tag() == SEARCH_NOTICE and SystemMenu not in dialogs.failed, "still searching")
        step(1)  # Cancel, from System
        check(not window.presenter.active and not window.phone.pending_inquiry, "cancelled")
        window.wait(4000)
        check(not window.presenter.active, "no result follows")
        window.leave_menus()
        window.found_nothing(window.search())  # a new search after a cancelled one

        window.leave_menus()
        window.choose_source(RADIO)
        check(dialogs.station == station, "FM again")
        step(19)
        window.wait(3000)
        check(dialogs.station != station, "and its dial turns")
        window.check_programs()
    finally:
        window.close()


def window_telephone_first(resources):
    window = Window(resources)
    try:
        step = window.step
        step(33)
        phone = window.phone
        check(phone and window.dialogs.hmi.router.app == TELEPHONE, "the Tel tab")
        ready = phone.frame
        window.choose_source(BT_AUDIO)
        window.linked()
        check(window.phone is phone, "the Telephone behind the Tel tab")
        window.found_nothing(window.search())

        window.leave_menus()
        bluetooth_switch(window, False)
        step(33)
        check(phone.frame != ready, "Telephone shows Bluetooth off")
        step(32)
        check(state(window.av) == OFF, "AVUnit shows Bluetooth off")
        bluetooth_switch(window, True)
        step(32)  # AVUnit first this time
        check(state(window.av) == ON_WITHOUT_PLAYER, "and on again")
        step(33)
        check(phone.frame == ready, "Telephone too")
        window.leave_menus()
        window.found_nothing(window.search())
        window.check_programs()
    finally:
        window.close()


def window_faults(resources):
    window = Window(resources)
    try:
        dialogs, step = window.dialogs, window.step

        def fail():
            raise GuestError("simulated fault")

        bluetooth_switch(window, False)
        window.choose_source(BT_AUDIO)
        window.linked()
        check(state(window.av) == OFF, "linked with Bluetooth off")
        bluetooth_switch(window, True)
        step(32)

        # Another program's fault rebuilds the router, Telephone with it.
        window.leave_menus()
        window.search()
        old = window.phone
        dialogs.strict = False
        dialogs.hmi.run(fail, BROWSER)
        dialogs.strict = True
        check(not window.av.link and not window.presenter.active, "AVUnit lets go of it")
        check(not old.process.ptr and AVMenu not in dialogs.failed, "and runs on")
        window.view.screen()
        window.linked()
        check(window.phone is not old, "a new Telephone for Bluetooth Audio")
        window.leave_menus()
        window.found_nothing(window.search())
        window.leave_menus()
        window.choose_source(RADIO)
        check(dialogs.station, "FM plays")

        # AVUnit's fault leaves Telephone to finish on its own.
        window.choose_source(BT_AUDIO)
        window.leave_menus()
        window.search()
        dialogs.strict = False
        dialogs.guard(AVMenu, fail)
        dialogs.strict = True
        check(dialogs.av is None and not window.presenter.active, "its notice goes with it")
        step(31)
        window.wait(4000)
        step(33)
        check(dialogs.hmi.router.app == TELEPHONE and not window.phone.pending_inquiry, "Tel tab")
        window.check_programs()

        # A reset replaces every program.
        step(35)
        dialogs.system.notices._reset = True
        step(35)
        window.choose_source(BT_AUDIO)
        window.linked()
        window.leave_menus()
        window.found_nothing(window.search())

        # Without its Telephone, Bluetooth Audio has no player and FM still works.
        window.leave_menus()
        dialogs.strict = False
        dialogs.hmi.run(fail, TELEPHONE)
        step(32)
        check(not window.av.link and window.phone is None, "Telephone is not restarted")
        window.leave_menus()
        window.choose_source(RADIO)
        check(dialogs.station and AVMenu not in dialogs.failed, "FM plays")
        check_program(window.av.process)
    finally:
        window.close()


def window_timings(resources):
    window = Window(resources)
    try:
        window.choose_source(BT_AUDIO)
        window.turns.clear()
        window.wait(10000)
        idle = p95(window.turns)
        window.keys.clear()
        searching = []
        for _ in range(3):
            window.leave_menus()
            started = window.search()
            window.step(31)
            window.turns.clear()
            window.found_nothing(started)
            searching += window.turns
        print(
            f"  window: {len(window.keys)} keys with redraw p95 {p95(window.keys):.0f} ms, linked "
            f"idle turn p95 {idle:.1f} ms, turns with a hidden search p95 {p95(searching):.1f} ms"
        )
    finally:
        window.close()


def check_window(resources):
    for journey in (window_av_first, window_telephone_first, window_faults, window_timings):
        journey(resources)
        print(f"{journey.__name__.replace('_', ' ')}: passed")


def check_bluetooth(resources):
    cpu = process_time()
    begin = perf_counter()
    av_first(resources)
    phone_first(resources)
    not_fitted(resources)
    check_window(resources)
    print(
        f"Passed original AVUnit and Telephone journeys, alone and in the window, in {perf_counter() - begin:.1f} s, "
        f"{process_time() - cpu:.1f} s of processor time"
    )


if __name__ == "__main__":
    iso = sys.argv[1]
    check_bluetooth(Resources(ce.Image(ce.read_iso(iso), iso)))
