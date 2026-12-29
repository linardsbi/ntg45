"""The synthetic SD card and USB stick in the Mac window: C and U, playback and import.

`python3 -B media_window_checks.py ISO` after `run` has built the runtime. It gives the window's
`Controller` its keys and runs its loop for the time hidden programs get, without showing a
window, then measures what a person waits for. `capture_media(view, shot)` is its part of
`--capture`. The media and the contact on them are those of `media.py`.
"""

import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import perf_counter, process_time

import main as app
from av_hit import ALBUM_LIST, ALBUM_TRACKS, NAME_LIST
from av_media_checks import (
    ALBUM_ROWS,
    ARTISTS,
    COMPLETE,
    NAME_ROWS,
    QUESTION,
    SEARCH_FOOTER,
    TRACK_ROWS,
    Unit,
    front,
    rows,
)
from av_menu import AVMenu
from av_sources import RADIO, SD, USB
from av_window_checks import pick, settle
from ce import Image, read_iso
from display import Display
from hmi import ADDRESS_BOOK, TELEPHONE
from machine import GuestError
from menu import ALL_SOURCES, SOURCES, Menu
from resources import Resources

# The window's keys.
ENTER, BACK, UP, DOWN, LEFT, RIGHT = 1, 2, 16, 17, 18, 19
NAVI, AUDIO, TEL, SYSTEM = 31, 32, 33, 35
CARD, STICK = 11, 12  # C and U
IMPORTED = 0x90F, 0xC1E  # Telephone's and PIM's notice of a finished import
# From a program's import menu, the highlighted medium: its folders, check All folders, Continue.
IMPORT_ALL = (ENTER, DOWN, ENTER, UP, ENTER)
# The dial's contacts menu and its Import entry, on the first medium. With Bluetooth off and
# contacts stored, the second Down lands on Delete instead, so the tour clicks Import.
IMPORT_CONTACTS = (132, 388)
TEL_IMPORT = (DOWN, ENTER, DOWN, ENTER)
# The Tel tab's own list: its other entry, from either program.
TO_BOOK, TO_PHONE = (TEL, DOWN, ENTER), (TEL, UP, ENTER)
TRACK = "garden\\lily.mp3"  # the longest, 12 s


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND media window check failed: {what}")


def choose(sources, source):
    """Open the Audio list of the tab in front and pick `source`."""
    rows = [row for row in sources if row != 2004]  # digital radio is under Radio
    return (UP, ENTER, *pick(rows.index(source)))


class Window:
    """The window's controller over its programs, with no window on screen."""

    def __init__(self, resources, sources, *before):
        """`before` is pressed before the first frame, so before any program runs."""
        self.menu = Menu(resources.image, sources)
        self.view = Display(self.menu, "en" if resources.language == 1 else "de")
        self.dialogs = self.view.dialogs
        self.dialogs.fixed_time = datetime(2013, 6, 26, 8, 53)
        self.dialogs.strict = True
        self.ctrl = app.Controller(self.view)
        for key in before:
            self.ctrl.key(key)
        self.view.screen()

    def step(self, *keys):
        for key in keys:
            if isinstance(key, tuple):
                self.ctrl.key(4, *key)
            else:
                self.ctrl.key(key)
            self.view.screen()
            settle(self.dialogs)
            self.ctrl.settle()
            self.view.screen()

    def wait(self, milliseconds):
        self.dialogs.hmi.tick(milliseconds)
        self.ctrl.settle()
        self.view.screen()

    def loop(self, seconds, until=lambda: False):
        """The window's own loop, with its real clock, and the titles it sets. After steps
        its first pass gives the program the time they took, at most 1 s."""
        view, titles = self.view, []
        poll, status, end = view.poll, view.mac.mac_status, perf_counter() + seconds
        view.poll = lambda ms: (-1, 0, 0) if perf_counter() >= end or until() else poll(ms)
        view.mac.mac_status = lambda text: titles.append(text.decode())
        try:
            app.play(self.ctrl)
        finally:
            view.poll, view.mac.mac_status = poll, status
        return titles

    @property
    def av(self):
        return self.dialogs.av

    @property
    def playing(self):
        track = self.av.player.track
        return track and track.path

    @property
    def elapsed(self):
        """ms into the track, by the device."""
        return self.av.player._position()

    @property
    def book(self):
        return self.dialogs.hmi.router._programs[ADDRESS_BOOK]

    def counts(self):
        """Entries with a number, and all of PIM's own, as Telephone counted them."""
        phone = self.dialogs.hmi.router.phone
        u32 = phone.process.u32
        return u32(phone.manager + 0x1D4), u32(phone.manager + 0x1E0)

    def imported(self, keys):
        """Press `keys`, wait for the guest's success notice and let it close."""
        self.step(*keys)
        presenter = self.dialogs.hmi.router.presenter
        for _ in range(30):
            if presenter.active and presenter.controls.tag in IMPORTED:
                break
            self.wait(100)
        check(presenter.active and presenter.controls.tag in IMPORTED, "import notice")
        self.wait(3500)
        check(not presenter.active, "the notice closed")

    def close(self):
        self.view.close()
        self.menu.close()


@contextmanager
def window(resources, sources, *before):
    w = Window(resources, sources, *before)
    try:
        yield w
    finally:
        w.close()


def playback(resources, sources, kind):
    """Insert while on FM, play, look away at other applications, eject, resume and reset."""
    source, key = (SD, CARD) if kind == "card" else (USB, STICK)
    root = "sd\\" if kind == "card" else "uh\\"
    with window(resources, sources) as w:
        station, frame = w.dialogs.station, w.av.frame
        if USB not in sources:
            w.step(STICK)
            check(not w.dialogs.inserted, "no socket, no stick")
        w.step(key)
        check(w.dialogs.inserted == ("SD card" if key == CARD else "USB"), w.dialogs.inserted)
        check(w.dialogs.station == station and w.av.frame == frame, "FM stays as it was")
        w.step(*choose(sources, source))
        check(w.av.source == source and w.playing == root + "amber.mp3", f"plays {w.playing}")
        check(w.dialogs.station is None, "a card is silent")
        w.step(RIGHT, RIGHT, RIGHT)
        check(w.playing == root + TRACK, f"skipped to {w.playing}")

        for tab, base in ((TEL, 3000), (SYSTEM, 5000), (NAVI, 1000)):
            w.step(tab)
            check(w.menu.active == base and w.dialogs.av_input is None, f"tab {base}")
            w.loop(0.1)
            before, start = w.elapsed, perf_counter()
            titles = w.loop(1.3)
            passed, wall = w.elapsed - before, 1000 * (perf_counter() - start)
            check(900 < passed <= wall + 300, f"{passed:.0f} ms of track in {wall:.0f} at {base}")
            check(titles == [w.dialogs.inserted], f"title {titles}")
        # Leaving System gives no time twice.
        w.step(SYSTEM)
        w.loop(0.1)
        before, start = w.elapsed, perf_counter()
        w.loop(1.2)
        w.step(NAVI)
        w.loop(0.3)
        passed, wall = w.elapsed - before, 1000 * (perf_counter() - start)
        check(passed <= wall + 300, f"{passed:.0f} ms of track in {wall:.0f} after System")
        w.step(AUDIO)
        check(w.playing == root + TRACK and Unit.guest(w.av)[0] >= 4, "still there, later")

        playing = w.av.frame
        w.step(key)
        check(not w.playing and not w.dialogs.inserted, "ejected while playing")
        check(w.menu.active == 2000 and w.av.frame != playing, "AVUnit draws the empty slot")
        check(w.loop(0.1) == [], "nothing left in the title")
        w.step(*choose(sources, RADIO))
        check(w.av.source == RADIO and w.dialogs.station == station, "back on FM")
        w.step(key, *choose(sources, source))
        check(w.playing and w.playing.startswith(root), "reinserted, it plays again")
        w.step(TEL, key)  # taken out behind another application
        check(not w.playing and w.menu.selected[2000] == w.av.source, "the line follows")
        w.step(AUDIO)
        check(w.menu.active == 2000 and w.av.target is None, "no stray tab change")

        old, media = w.av, w.dialogs.media
        w.step(*choose(sources, RADIO), key, SYSTEM)
        w.dialogs.system.notices._reset = True
        w.step(SYSTEM)
        check(w.av is not old and not old.process.ptr, "a new AVUnit after the reset")
        check(w.dialogs.media is media and w.dialogs.inserted, "the medium stays in")
        w.step(AUDIO, *choose(sources, source))
        check(w.av.source == source and w.playing == root + "amber.mp3", "and plays")


def contacts(resources):
    """One session: PIM imports from the card, Telephone from the stick, AVUnit plays the card,
    and all three see it taken out."""
    with window(resources, ALL_SOURCES, CARD) as w:
        hmi = w.dialogs.hmi
        w.step(*choose(ALL_SOURCES, SD))
        check(w.playing == "sd\\amber.mp3", "in before AVUnit started")
        check(not hmi.router._programs, "the card starts no other program")
        w.step(TEL)
        w.wait(500)
        check(ADDRESS_BOOK in hmi.router._programs, "PIM starts for the card")

        w.step(*TO_BOOK)
        w.wait(500)
        check(hmi.router.app == ADDRESS_BOOK and not w.book.names, "an empty address book")
        w.imported((LEFT, ENTER, ENTER, *IMPORT_ALL))  # from New; a first import asks nothing
        check(w.book.names == ["Synthetic"], f"imported {w.book.names}")

        w.step(STICK)  # with every program running
        check(w.dialogs.inserted == "SD card  ·  USB", w.dialogs.inserted)
        w.step(*TO_PHONE)
        w.wait(500)
        check(hmi.router.app == TELEPHONE and w.counts() == (1, 1), "Telephone has PIM's entry")
        w.step(*TEL_IMPORT, DOWN, *IMPORT_ALL)  # from the stick
        check(not hmi.router.presenter.active, "a repeat asks first")
        w.imported((DOWN, ENTER))  # Add
        check(w.book.names == ["Synthetic"] * 2 and w.counts() == (2, 2), f"{w.book.names}")

        w.step(AUDIO)
        w.step(*choose(ALL_SOURCES, SD))
        check(w.av.media is hmi.router.media is w.dialogs.media, "one pair of slots")
        check(w.playing and w.playing.startswith("sd\\"), "AVUnit plays the card")
        w.step(TEL)
        w.wait(500)
        w.step(*TEL_IMPORT, ENTER)  # the card's folders
        folders = hmi.frames[-1][1]
        w.step(CARD)
        w.wait(500)
        check(not w.playing, "AVUnit lost the card")
        check(hmi.frames[-1][1] != folders, "Telephone left its folders")
        check(w.counts() == (2, 2), "what was imported stays")
        w.step(BACK, BACK, BACK)
        w.step(SYSTEM, *(CARD, CARD) * 10)  # where nothing else relays between the programs
        check(not hmi.failed and w.counts() == (2, 2), f"{hmi.failed}")

        # A program that fails on a change stops alone.
        w.dialogs.strict = False

        def fail(*_):
            raise GuestError("simulated fault")

        w.av.device_event = fail
        w.step(CARD)
        check(w.dialogs.av is None and w.dialogs.failed[AVMenu] == "simulated fault", "stopped")
        check(not hmi.failed and w.dialogs.inserted == "SD card  ·  USB", "the others carry on")


def search(dialogs, shot, sources, source):
    """First search on this medium, from FM to playing the last track of an album."""
    panel, av = dialogs.hmi.router.presenter, dialogs.av
    key = STICK if source == USB else CARD
    shot("track-search", key, *choose(sources, source), SEARCH_FOOTER)
    shot("track-question", ARTISTS)
    check(panel.active and panel.controls.tag == QUESTION, "ask before reading the tags")
    shot("track-indexed", ENTER)
    check(panel.active and panel.controls.tag == COMPLETE, "finished indexing")
    shot("track-artists", ENTER, SEARCH_FOOTER, ARTISTS)
    check(not panel.active and front(av) == NAME_LIST, "show the indexed artists")
    shot("track-albums", NAME_ROWS[0])
    check(front(av) == ALBUM_LIST, "show the artist's albums")
    shot("track-titles", ALBUM_ROWS[0])
    check(front(av) == ALBUM_TRACKS and rows(av) == 4, "four tracks on the album")
    shot("track-play", TRACK_ROWS[3])
    check(av.player.track and av.player.track.path.endswith(TRACK), "play the chosen track")
    shot("track-fm", key, *choose(sources, RADIO))
    check(dialogs.station and not dialogs.inserted, "empty slots and FM again")


def check_media_window(resources):
    with window(resources, SOURCES) as w:
        # A first visit to Audio has no Telephone to supply the notice presenter.
        search(w.dialogs, lambda _, *keys: w.step(*keys), SOURCES, SD)
    playback(resources, SOURCES, "card")
    playback(resources, ALL_SOURCES, "stick")
    contacts(resources)
    print("Passed the SD card and USB stick in the window: C and U, playback, import, reset")


# --- budgets ---


def report(name, budget, samples):
    wall, cpu = (sorted(values) for values in zip(*samples))
    at, half = int(len(wall) * 0.95), len(wall) // 2
    print(
        f"{name}: p50 {wall[half]:.0f} ms, p95 {wall[at]:.0f} ms wall, {cpu[at]:.0f} ms CPU, max {wall[-1]:.0f} ms "
        f"({len(wall)} samples, budget {budget})"
    )


def timed(samples, act):
    wall, cpu = perf_counter(), process_time()
    act()
    samples.append((1000 * (perf_counter() - wall), 1000 * (process_time() - cpu)))


def measure(resources):
    selects, skips, guest, toggles, idle = [], [], [], [], []
    with window(resources, ALL_SOURCES) as w:
        w.step(TEL)
        w.step(CARD)
        w.wait(500)
        w.step(AUDIO)

        def press(key):
            w.ctrl.key(key)
            w.view.screen()

        def second():
            return w.playing and w.av.source == SD and Unit.guest(w.av)[0] >= 1

        for _ in range(10):
            # A reinserted card starts afresh instead of where it was left.
            w.step(CARD, CARD, *choose(ALL_SOURCES, SD)[:-1])

            w.loop(0.1)  # or the loop's first pass would give the time the steps took

            def start():
                press(ENTER)
                check(not second(), "from the track's start")
                w.loop(5, second)

            timed(selects, start)
            check(second(), "started")
            w.step(*choose(ALL_SOURCES, RADIO))
        w.step(*choose(ALL_SOURCES, SD))
        for _ in range(30):
            frame, track, now = w.av.frame, w.playing, w.av.process.now

            def skip(track=track, frame=frame):
                press(RIGHT)
                for _ in range(5000 // 16):
                    if w.playing != track and w.av.frame != frame:
                        return
                    w.av.tick(16)
                    w.view.screen()
                check(False, "no new track and frame after five seconds")

            timed(skips, skip)
            guest.append(w.av.process.now - now)
            settle(w.dialogs)
        for _ in range(20):
            timed(toggles, lambda: press(CARD))
        w.step(*choose(ALL_SOURCES, RADIO), *choose(ALL_SOURCES, SD), TEL)
        for _ in range(200):
            timed(idle, lambda: w.dialogs.hmi.tick(250))
    report("Select SD to elapsed 0:01", "1.5 s", selects)
    report("Skip to the new title", "200 ms", skips)
    print(f"  of which the guest's own time is at most {max(guest):.0f} ms")
    report("Insert or remove, three programs", "150 ms", toggles)
    report("Idle tick of 250 ms, card playing, Tel in front", "4 ms", idle)


# --- the capture tour ---


def capture_media(view, shot):
    """The card, and the stick where fitted, played and offered for import. Ends out, on FM."""
    dialogs, menu = view.dialogs, view.menu
    stick = USB in menu.sources
    cards = (CARD, STICK) if stick else (CARD,)

    def play(source):
        shot(f"{'usb' if source == USB else 'sd'}-playing", *choose(menu.sources, source))
        check(dialogs.av.source == source and dialogs.av.player.track, "the medium plays")

    shot("cards-in", AUDIO, *cards)
    check(dialogs.av_input and dialogs.av.source == RADIO and dialogs.inserted, "in, on FM")
    play(SD)
    if stick:
        play(USB)
    shot("cards-telephone", TEL, DOWN, ENTER)
    shot("cards-import", IMPORT_CONTACTS)
    shot("cards-ejected-there", *cards)
    check(not dialogs.inserted, "both out")
    shot("cards-import-closed", BACK, BACK, AUDIO)
    shot("fm-after-cards", *choose(menu.sources, RADIO))
    check(dialogs.station, "FM again")
    search(dialogs, shot, menu.sources, USB if stick else SD)


if __name__ == "__main__":
    iso = Path(sys.argv[1]).resolve()
    loaded = Resources(Image(read_iso(iso), iso))
    check_media_window(loaded)
    measure(loaded)
