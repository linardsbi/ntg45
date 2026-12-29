"""The programs together behind `hmi.Router`, offline and without a window.

`check_hmi(resources)` is the short run: typing through the one CarConditioner keyboard, the
notices, a restart, the screens one program asks of another and the named errors. All names are
synthetic and stay in memory. `python3 -B hmi_checks.py ISO` adds timings, a press mix with the
heap check and PNGs of the checked screens in a new temporary folder.
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter

import ce
import hmi
from av_checks import p95, png
from ipi import Message
from keyboard import FIELD, REFRESH
from machine import GuestError
from process import Process
from process_checks import check, check_program
from resources import Resources
from settings_peer import NOTICE_HEADER
from telephone import INQUIRY_MS, NOTHING_FOUND
from unit import KEYS

START = datetime(2013, 6, 26, 8, 53)
KEYBOARD_ROWS = 123  # opaque rows at the bottom of the keyboard's frame
SAVE, SAVED, YES, EXPIRED = 0xC0E, 0xC07, 9, 5
# "Moon" on CarConditioner's speller from a freshly opened keyboard, then its Back.
MOON = ("enter", "right", "right", "enter", "enter", "left", "enter", "back")
HISTORY = r"hdd4\browser\free\urlinput_data\ifurlhistory.data"


class Drive:
    def __init__(self, router, folder=None):
        self.router, self.folder = router, folder

    def press(self, *names):
        for name in names:
            self.router.key(KEYS[name])
            self.router.tick(100)

    def shot(self, name):
        if self.folder:
            for layer, frame in enumerate(self.router.frames):
                png(frame, self.folder / f"{name}-{layer}.png")


def check_programs(router):
    """Every running program still runs the disc's own code."""
    units = list(router._programs.values())
    if router._hooked:
        units.append(router._hooked)
    if router.presenter.controls:
        units.append(router.presenter.controls)
    for unit in units:
        check_program(unit.process)


def watch_replies(program):
    """(tag, result, token) of every notice reply the program gets, and each token it sent."""
    asked, replies = {}, []
    request, reply = program.notices.request, program.peer.notice_reply

    def watched_request(unit, pid, observer, show, flags, tag, body):
        asked[tag] = int.from_bytes(body[NOTICE_HEADER.size + 1 :][:2], "little")
        request(unit, pid, observer, show, flags, tag, body)

    def watched_reply(flags, tag, pid, observer, result=1, show=1, token=0):
        replies.append((tag, result, token))
        reply(flags, tag, pid, observer, result, show, token)

    program.notices.request, program.peer.notice_reply = watched_request, watched_reply
    return asked, replies


def layers(router):
    """The keyboard's frame covers only its lowest rows."""
    check(router.typing and len(router.frames) == 2, "book and keyboard")
    alpha = router.frames[1][3 :: 800 * 4]  # first column
    check(set(alpha[: 480 - KEYBOARD_ROWS]) == {0}, "the keyboard is transparent above")
    check(set(alpha[480 - KEYBOARD_ROWS :]) == {255}, "and opaque below")


def typing(drive):
    """System, a saved name through the keyboard, and System unchanged."""
    router = drive.router
    router.enter(hmi.SYSTEM)
    system = router.frames[0]
    router.enter(hmi.ADDRESS_BOOK)
    book = router.program
    asked, replies = watch_replies(book)
    drive.press("enter")
    layers(router)
    check(book.stack == [0, 14], "New opens the editor")
    drive.shot("keyboard")
    drive.press(*MOON)
    drive.shot("save-question")
    check(router.typing and router.panel and len(router.panel.rows) == 2, "Save?")
    drive.press("enter")
    check(router.panel and not router.panel.rows and router.typing, "Data saved")
    router.tick(3000)
    check(not router.presenter.active and not router.typing, "the keyboard closes")
    check(book.stack == [0] and book.names == ["Moon"], f"saved {book.names}")
    check(
        replies == [(SAVE, YES, asked[SAVE]), (SAVED, EXPIRED, asked[SAVED])],
        f"each notice answered once with its token: {replies}",
    )
    drive.shot("saved")
    router.enter(hmi.SYSTEM)
    check(router.frames == (system,), "System is unchanged after the keyboard")


def cancelling(drive):
    """Back on the question goes on typing; No discards the entry."""
    router = drive.router
    router.enter(hmi.ADDRESS_BOOK)
    book = router.program
    drive.press("enter")
    check(router.typing, "a second entry")
    drive.press("enter", "back")
    check(router.presenter.active, "Save?")
    drive.press("back")
    check(router.typing and not router.presenter.active and book.stack == [0, 14], "cancelled")
    drive.press("enter", "back")
    drive.press("right", "enter")
    check(not router.typing and book.names == ["Moon"], "No discards it")


def form(drive):
    """Up leaves the keyboard for the form, Down chooses a field and Enter types again."""
    router = drive.router
    book = router.program
    drive.press("enter", "enter", "up")
    check(router.typing and len(router.frames) == 1, "the form has the keys")
    drive.press("down", "enter")
    layers(router)
    editor = book.view(14)
    check(book.process.u32(editor + 0x434) == 1, "the second field")
    drive.press("enter", "back")
    drive.press("right", "enter")
    check(not router.typing, "closed")


def keyboard_ok(drive):
    """The speller's OK saves directly, without the question caused by Back."""
    router = drive.router
    book = router.program
    drive.press("down", "right", "enter")  # from the saved card to New
    drive.press("enter", *["right"] * 15, "enter")  # M, OK
    check(router.typing and router.panel and not router.panel.rows, "wait for the saved notice")
    router.tick(3000)
    check(
        not router.typing and book.stack == [0] and book.names == ["M", "Moon"], "OK ends editing"
    )


def round_trip(drive):
    """PIM's Telephone item and back to the same card."""
    router = drive.router
    book = router.program
    router.tick(500)
    body = router.frames[0]
    drive.press("up", "enter", "enter")
    router.tick(500)
    check(router.app == hmi.TELEPHONE, "PIM asks for Telephone")
    telephone = router.program
    drive.shot("telephone")
    drive.press("up", "enter", "down", "enter")
    router.tick(500)
    check(router.app == hmi.ADDRESS_BOOK and router.program is book, "Telephone asks for PIM")
    check(router.frames == (body,), "the same card")
    check(telephone is router.load(hmi.TELEPHONE), "one Telephone")


def notice_while_hidden(drive):
    """Telephone's search notice stays, takes the keys in another program and is answered once."""
    router = drive.router
    router.enter(hmi.TELEPHONE)
    telephone = router.program
    asked, replies = watch_replies(telephone)
    drive.press("down", "enter", "enter", "enter")
    check(router.presenter.active and telephone.pending_inquiry, "searching")
    router.enter(hmi.BROWSER)
    browser = router.program
    seen = browser.keys_seen
    check(router.panel, "the notice stays")
    drive.press("enter")  # Cancel
    router.tick(500)
    check(not router.presenter.active and browser.keys_seen == seen, "the notice took the key")
    check(len(replies) == 1 and replies[0][2] == asked[replies[0][0]], f"one reply {replies}")

    # Try again and let the adapter finish, even if the hidden program hides its spinner.
    router.enter(hmi.TELEPHONE)
    drive.press("down", "enter", "enter", "enter")
    check(telephone.pending_inquiry, "a second inquiry")
    router.enter(hmi.BROWSER)
    seen = browser.keys_seen
    for _ in range(INQUIRY_MS // 250 + 2):
        router.tick(250)
    check(not telephone.pending_inquiry, "the hidden search finishes")
    check(router.presenter.active and router.presenter.controls.tag == NOTHING_FOUND, "no devices")
    drive.press("enter")
    check(not router.panel and browser.keys_seen == seen, "dismissed over the browser")


def online(drive):
    """Online's address field: a letter, OK without a provider, and Back."""
    router = drive.router
    router.enter(hmi.BROWSER)
    drive.press("down", "right", "enter")
    router.tick(500)
    layers(router)
    drive.shot("www")
    drive.press("enter", *["right"] * 15, "enter")  # a letter, then OK
    check(router.presenter.active and not router.typing, "no provider")
    drive.shot("www-ok")
    check(len(router.volume.files.get(HISTORY, b"")) == 51200, "the guest keeps its history")
    drive.press("enter")
    drive.press("enter")
    router.tick(500)
    check(router.typing, "the field again")
    drive.press("back")
    check(not router.typing and not router.presenter.active, "Back closes it")


def screens(drive):
    """Online asks for System; System asks for navigation, which is the window's."""
    router = drive.router
    router.enter(hmi.SYSTEM)
    system = router.frames[0]
    router.enter(hmi.BROWSER)
    drive.press("up", "up", "left", "enter")
    check(router.app == hmi.SYSTEM and router.frames == (system,), "the System tab")
    drive.press("up", "up", *["left"] * 6, "enter")
    check(router.target == 0x02000250 and router.app == hmi.SYSTEM, "navigation is the window's")
    drive.press("back")


def fails(act, message):
    try:
        act()
    except GuestError as error:
        check(message in str(error), f"{error} does not name {message}")
    else:
        check(False, f"no error: {message}")


def errors(resources, volume, sectors):
    router = hmi.Router(resources, now=START, volume=volume, sectors=sectors)
    try:
        router.enter(hmi.ADDRESS_BOOK)
        book = router.program
        book.peer.target = 0x07000123
        fails(lambda: router.tick(0), "no relay for screen 0x07000123")
        Drive(router).press("down", "right", "enter")
        check(router.typing, "typing")
        pid, observer = FIELD.unpack(book.keyboard_request.payload[: FIELD.size])
        book.on_ask("refresh", Message(13, REFRESH, 0, b"", pid + 1, observer, 0, 0))
        fails(lambda: router.tick(0), "unexpected keyboard refresh")
    finally:
        router.close()


def check_hmi(resources, folder=None):
    router = hmi.Router(resources, now=START)
    try:
        drive = Drive(router, folder)
        typing(drive)
        cancelling(drive)
        form(drive)
        check_programs(router)
        volume, sectors = router.volume, router.sectors
    finally:
        router.close()

    router = hmi.Router(resources, now=START, volume=volume, sectors=sectors)
    try:
        drive = Drive(router, folder)
        router.enter(hmi.ADDRESS_BOOK)
        check(router.program.names == ["Moon"], f"restored {router.program.names}")
        round_trip(drive)
        keyboard_ok(drive)
        notice_while_hidden(drive)
        online(drive)
        screens(drive)
        check_programs(router)
    finally:
        router.close()
    errors(resources, volume, sectors)
    print("Passed the programs behind one HMI router")


class Guest:
    """Time spent running guest instructions, to tell it from the router's own."""

    def __init__(self):
        self.seconds, self.depth = 0.0, 0
        for name in ("run", "call"):
            setattr(Process, name, self._timed(getattr(Process, name)))

    def _timed(self, function):
        def timed(*args, **kwargs):
            start = perf_counter()
            self.depth += 1
            try:
                return function(*args, **kwargs)
            finally:
                self.depth -= 1
                if not self.depth:
                    self.seconds += perf_counter() - start

        return timed


def timed(samples, act, *args):
    start = perf_counter()
    act(*args)
    samples.append(perf_counter() - start)


def report(name, samples, budget):
    value = p95(samples)
    print(f"{name:24} n={len(samples):3} p95 {value:7.1f} ms, budget {budget} ms"
          f"{'' if value <= budget else ' MISSED'}")  # fmt: skip


def measure(resources):
    guest = Guest()
    router = hmi.Router(resources, now=START)
    try:
        boots = {}
        for app in (hmi.SYSTEM, hmi.TELEPHONE, hmi.ADDRESS_BOOK, hmi.BROWSER):
            start = perf_counter()
            router.load(app)
            boots[app] = round(1000 * (perf_counter() - start))
        print(f"boot ms {boots}")
        mix = {
            hmi.SYSTEM: ("right", "left"),
            hmi.TELEPHONE: ("down", "up"),
            hmi.ADDRESS_BOOK: ("back", "up"),
            hmi.BROWSER: ("right", "left"),
        }
        keys, idle, switches = [], [], []

        def round_of(record):
            for app, names in mix.items():
                timed(switches, router.enter, app)
                for i in range(20 if record else 4):
                    timed(keys, router.key, KEYS[names[i % 2]])
                    router.tick(250)
                timed(idle, router.tick, 250)

        round_of(False)
        heaps = {app: router.load(app).process.heap_used for app in mix}
        keys, idle, switches = [], [], []
        for _ in range(7):
            round_of(True)
        growth = {app: router.load(app).process.heap_used - heaps[app] for app in mix}
        print(f"{len(keys)} presses, heap growth bytes {growth}")
        check(max(growth.values()) <= 64 << 10, "heap growth over 64 KiB")
        report("warm key", keys, 50)
        report("idle 250 ms", idle, 4)
        report("switch", switches, 100)

        opens, closes, relay_total, relay_guest = [], [], [], []
        router.enter(hmi.ADDRESS_BOOK)
        Drive(router).press("down", "right")
        for _ in range(10):
            guest.seconds, start = 0.0, perf_counter()
            timed(opens, router.key, KEYS["enter"])
            timed(closes, router.key, KEYS["back"])
            relay_total.append(perf_counter() - start)
            relay_guest.append(guest.seconds)
            check(not router.typing, "an empty entry closes")
        report("keyboard opens", opens, 100)
        report("keyboard closes", closes, 100)
        relays = router.crossings["keyboard"] + router.crossings["keyboard closed"]
        relays += router.crossings["event"] + router.crossings["close"]
        host = 1000 * (sum(relay_total) - sum(relay_guest)) / relays
        print(f"host work outside guest code {host:.2f} ms per relay ({relays} relays)")
        check_programs(router)
    finally:
        router.close()


def main():
    import resource

    iso = Path(sys.argv[1])
    resources = Resources(ce.Image(ce.read_iso(iso), iso))
    folder = Path(tempfile.mkdtemp(prefix="hmi-checks-"))
    start = perf_counter()
    check_hmi(resources, folder)
    print(f"HMI checks {perf_counter() - start:.1f} s, pictures in {folder}")
    measure(resources)
    print(f"peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 20} MiB")


if __name__ == "__main__":
    main()
