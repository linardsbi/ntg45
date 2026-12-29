"""Telephone.exe's unpaired journeys with System beside it, offline and without a window.

`check_telephone(resources)` is the short run. `python3 -B telephone_checks.py ISO` adds timings,
the heap and handle check, and PNGs of the checked screens in a new temporary folder.
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter

import ce
from av_checks import p95, png
from ccn import ROOT_SCREEN
from machine import GuestError
from menu import ALL_SOURCES, line_status
from notices_checks import BLUETOOTH_ROW
from process_checks import check, check_program
from resources import Resources
from settings_peer import NOTICE_HEADER
from settings_peer_checks import LANGUAGES, Checked, close, design, language, open_row
from telephone import INQUIRY_MS, NOTHING_FOUND, SEARCH_NOTICE, TELEPHONE, Telephone
from unit import KEYS

START = datetime(2013, 6, 26, 8, 53)
# Screens a selection in the application line asks HMI Manager for.
VIDEO_TAB, SYSTEM_TAB, ADDRESS_BOOK = 0x03000432, 0x09000100, 0x07000400
GERMAN, ENGLISH, NIGHT_ROW, AUTOMATIC_ROW = 4, 1, 2, 3


def open_unit(resources):
    return Telephone(resources.image, resources, now=START, line_status=line_status(ALL_SOURCES))


class Drive:
    def __init__(self, unit, folder=None):
        self.unit, self.folder = unit, folder

    def press(self, name):
        """One press and release. Returns the frame after it."""
        seen = self.unit.keys_seen
        self.unit.key(KEYS[name])
        check(self.unit.keys_seen == seen + 2, f"the program counts {name} down and up")
        return self.unit.frame

    def shot(self, name):
        if self.folder:
            png(self.unit.frame, self.folder / f"{name}.png")


def pixels(frame):
    check(frame and len(frame) == 800 * 480 * 4 and len(set(frame)) > 4, "Telephone pixels")


def footer(drive):
    """Dial screen, footer menu and device list, and Back to each."""
    unit = drive.unit
    root = unit.frame
    pixels(root)
    drive.shot("dial")
    submitted = unit.submissions
    unit.tick(1000)
    check(unit.submissions == submitted, "idle time draws nothing")
    focused = drive.press("down")
    drive.shot("footer")
    menu = drive.press("enter")
    drive.shot("menu")
    # Without a phone or contacts the program greys Import and Delete and keeps the cursor.
    check(drive.press("down") == menu, "Import and Delete contacts are not selectable")
    devices = drive.press("enter")
    drive.shot("devices")
    check(len({root, focused, menu, devices}) == 4, "distinct panels")
    check(drive.press("back") == menu, "Back restores the menu")
    check(drive.press("back") == focused, "Back restores the footer")
    check(drive.press("back") == root, "Back restores the dial")


def external_wait(drive):
    """External authorisation stays cancellable with no device, even after a long wait."""
    unit = drive.unit
    for cancel, ticks in (("enter", 1), ("back", 65)):
        dial = unit.frame
        footer, menu, devices, side, submenu = (
            drive.press(name) for name in ("down", "enter", "enter", "right", "enter")
        )
        wait = drive.press("enter")
        check(wait != submenu and side != devices, "the menu opens a separate wait screen")
        drive.shot("telephone-wait")
        unit.tick(250)
        check(unit.frame != wait and not unit.notices.active, "Telephone animates its own wait")
        for _ in range(ticks - 1):
            unit.tick(250)
        check(drive.press(cancel) == submenu, "cancel returns to the side menu")
        for expected in (side, menu, footer, dial):
            check(drive.press("back") == expected, "Back restores the previous screen")
        unit.tick(500)
        check(not unit.notices.active and unit.frame == dial, "no late notice")


def header(drive):
    """The Telephone menu of the application line, and the two screens it leads to."""
    unit = drive.unit
    root = unit.frame
    tab = drive.press("up")
    dropdown = drive.press("enter")
    drive.shot("tel-menu")
    address = drive.press("down")
    drive.shot("tel-menu-address")
    check(len({root, tab, dropdown, address}) == 4, "distinct selections")
    check(drive.press("back") == tab and drive.press("back") == root, "Back restores both")
    check(unit.target is None, "nothing was selected")
    drive.press("up")
    drive.press("right")
    drive.shot("video-tab")
    drive.press("enter")
    check(unit.target == VIDEO_TAB, "the Video tab asks for video")
    drive.press("right")
    drive.shot("system-tab")
    drive.press("enter")
    check(unit.target == SYSTEM_TAB, "the System tab asks for System")
    drive.press("left")
    drive.press("left")
    drive.press("enter")
    drive.press("down")
    drive.press("enter")
    unit.tick(500)
    drive.shot("address-selected")
    check(unit.target == ADDRESS_BOOK, "Address book asks for the PIM screen")
    check(drive.press("back") == tab and drive.press("back") == root, "back to the dial")


def switch_bluetooth(system):
    """Toggle it in System's Settings, and wait for System's own spinner."""
    open_row(system, BLUETOOTH_ROW)
    for _ in range(100):
        if not system.notices.active:
            break
        system.tick(50)
    check(not system.notices.active, "System finishes the switch")
    close(system)


def bluetooth(drive, system):
    unit = drive.unit
    root = unit.frame
    for on in (False, True):
        unit.show(ROOT_SCREEN)  # System in front
        switch_bluetooth(system)
        check(system.bluetooth == on, "System's Bluetooth state")
        unit.bluetooth(system.bluetooth)
        unit.show(TELEPHONE)
        if not on:
            disabled = unit.frame
            drive.shot("bluetooth-off")
            check(disabled != root, "Bluetooth off is shown")
            check(drive.press("down") == disabled, "the disabled footer takes no focus")
        else:
            check(unit.frame == root, "Bluetooth on restores the dial")


def settings(drive, system, resources):
    """System's language and night state reach the hidden program."""
    unit = drive.unit
    english = unit.frame
    frames = {}
    for number, row, name in (
        (GERMAN, NIGHT_ROW, "german-night"),
        (GERMAN, AUTOMATIC_ROW, "german-day"),
        (ENGLISH, AUTOMATIC_ROW, "english"),
    ):
        unit.show(ROOT_SCREEN)
        if system.state["language"] != number:
            language(system, LANGUAGES.index(number))
        if system.night != (row == NIGHT_ROW):
            design(system, row)
        unit.apply_settings(system.state["language"], system.night)
        unit.show(TELEPHONE)
        frames[name] = unit.frame
        drive.shot(name)
    check(len(set(frames.values())) == 3, "German, night and English differ")
    check(frames["english"] == english, "English day restores the first frame")
    fresh = open_unit(Resources(resources.image, "de"))
    try:
        check(fresh.frame == frames["german-day"], "German as after a boot in German")
    finally:
        fresh.close()


class Traffic:
    """The program's notice requests and the replies it gets, both observed on the way."""

    def __init__(self, unit):
        self.requests, self.replies = [], []  # (show, tag, token), (tag, show, result, token)
        ask, answer = unit.notices.request, unit.peer.notice_reply

        def request(program, pid, observer, show, flags, tag, body):
            token = int.from_bytes(body[NOTICE_HEADER.size + 1 :][:2], "little")
            self.requests.append((show, tag, token))
            ask(program, pid, observer, show, flags, tag, body)

        def reply(flags, tag, pid, observer, result=1, show=1, token=0):
            self.replies.append((tag, show, result, token))
            answer(flags, tag, pid, observer, result, show, token)

        unit.notices.request, unit.peer.notice_reply = request, reply

    def take(self):
        taken = self.requests[:], self.replies[:]
        del self.requests[:], self.replies[:]
        return taken


def shows(unit, message, button):
    """The open notice draws the program's text with HMI Manager's one button."""
    text, panel = unit.notices.resources.text, unit.notices.panel
    check(panel and panel.title == text("hmi", message), f"notice text {message}")
    check([row.label for row in panel.rows] == [text("hmi", button)], f"button of {message}")
    check(panel.cursor == 0, f"the button of {message} has the cursor")


def notice_key(unit, name):
    """A key while a notice is open stays with HMI Manager."""
    seen = unit.keys_seen
    unit.key(KEYS[name])
    check(unit.keys_seen == seen, f"{name} stays with the notice")


def until(unit, done, limit, what):
    """Let guest time pass in steps. Returns the milliseconds it took."""
    elapsed = 0
    while not done():
        check(elapsed < limit, what)
        unit.tick(50)
        elapsed += 50
    return elapsed


def showing(unit, tag):
    return unit.notices.active and unit.notices.message == unit.notices.resources.text("hmi", tag)


def start_search(drive, traffic):
    """Footer, menu, device list, Update. Returns the screens passed and the notice's token."""
    unit = drive.unit
    screens = [unit.frame]
    for name in ("down", "enter", "enter"):
        screens.append(drive.press(name))
    check(len(set(screens)) == 4, "distinct panels")
    check(not unit.notices.active and unit.pending_inquiry is None, "nothing asked before Update")
    drive.press("enter")
    requests, replies = traffic.take()
    token = requests[0][2] if requests else 0
    check(requests == [(1, SEARCH_NOTICE, token)] and token and not replies, f"asked {requests}")
    check(len(unit.pending_inquiry or b"") == 20, "the inquiry runs")
    shows(unit, 1081, 48)  # searching, Cancel
    drive.shot("searching-background")
    return screens, token


def back_out(drive, screens):
    root, footer_focus, menu, devices = screens
    check(drive.unit.frame == devices, "the device list again")
    for screen in (menu, footer_focus, root):
        check(drive.press("back") == screen, "Back restores the previous screen")


def empty_search(drive, traffic):
    """The inquiry ends without a device; the program says so and returns to its list."""
    unit = drive.unit
    screens, token = start_search(drive, traffic)
    for name in ("back", "down", "left"):
        notice_key(unit, name)
    check(showing(unit, 1081) and not traffic.replies, "only Cancel closes the search")
    unit.tick(INQUIRY_MS - 500)
    check(showing(unit, 1081) and unit.pending_inquiry, "still searching")
    elapsed = until(unit, lambda: showing(unit, 1076), 4000, "the empty result")
    check(unit.pending_inquiry is None, "the inquiry is over")
    requests, replies = traffic.take()
    result = requests[-1][2] if requests else 0
    check(
        requests == [(0, SEARCH_NOTICE, 0), (1, NOTHING_FOUND, result)],
        f"the program closes the search and reports it: {requests}",
    )
    check(
        replies == [(SEARCH_NOTICE, 1, 1, token), (SEARCH_NOTICE, 0, 1, 0)],
        f"original hide replies: {replies}",
    )
    shows(unit, 1076, 47)  # none found, OK
    notice_key(unit, "back")
    check(showing(unit, 1076), "only OK closes the result")
    notice_key(unit, "enter")
    check(traffic.take() == ([], [(NOTHING_FOUND, 1, 7, result)]), "OK is reported")
    check(not unit.notices.active, "the result is closed")
    back_out(drive, screens)
    return token, result, INQUIRY_MS - 500 + elapsed


def cancelled_search(drive, traffic):
    unit = drive.unit
    screens, token = start_search(drive, traffic)
    unit.tick(1000)
    notice_key(unit, "enter")
    _, replies = traffic.take()
    check(replies == [(SEARCH_NOTICE, 1, 8, token)], f"Cancel is reported: {replies}")
    check(not unit.notices.active and unit.pending_inquiry is None, "the inquiry is cancelled")
    unit.tick(INQUIRY_MS + 2000)
    check(traffic.take() == ([], []) and not unit.notices.active, "no result follows")
    back_out(drive, screens)
    return token


def search(drive):
    """Two empty searches and a cancelled one, each back to the same dial screen."""
    unit = drive.unit
    traffic = Traffic(unit)
    root = unit.frame
    tokens = []
    for _ in range(2):
        *pair, elapsed = empty_search(drive, traffic)
        check(elapsed < 6000, f"the empty result took {elapsed} ms of guest time")
        tokens += pair
        check(unit.frame == root, "the dial as before")
    tokens.append(cancelled_search(drive, traffic))
    check(len(set(tokens)) == len(tokens), f"each notice has its own token: {tokens}")
    check(unit.frame == root and drive.press("down") != root, "the display still responds")
    check(drive.press("back") == root, "and returns")
    check(not unit._replies and unit.pending_inquiry is None, "nothing is left over")


def errors(unit):
    for mailbox in unit.process.mailboxes:
        try:
            mailbox.answer(99, b"")
        except GuestError:
            pass
        else:
            check(False, f"{mailbox.name} refuses an unknown call")


def check_telephone(resources, folder=None):
    unit = system = None
    try:
        unit = open_unit(resources)
        system = Checked(resources.image, resources)
        drive = Drive(unit, folder)
        check_program(unit.process)
        check_program(system.process)
        footer(drive)
        external_wait(drive)
        header(drive)
        bluetooth(drive, system)
        settings(drive, system, resources)
        errors(unit)
        search(drive)
        check_program(unit.process)
        check_program(unit.notices.controls.process)
        check_program(system.process)
        print(
            f"Passed original Telephone journeys, {len(unit.process.modules)} modules and "
            f"{unit.submissions} rendered frames"
        )
    finally:
        for program in (unit, system):
            if program:
                program.close()


# One round through the footer menu, device list and Telephone menu, ending where it began.
ROUND = ("down", "enter", "enter", "back", "back", "back", "up", "enter", "down", "up",
         "back", "back")  # fmt: skip


def budget(what, milliseconds, limit):
    """Wall-clock budgets are reported: they depend on the machine and its load."""
    if milliseconds > limit:
        print(f"MISSED {what} budget of {limit} ms")


def measure(resources):
    unit = open_unit(resources)
    try:
        drive = Drive(unit)
        root = unit.frame

        def round_trip(samples):
            for name in ROUND:
                begin = perf_counter()
                drive.press(name)
                samples.append(perf_counter() - begin)
            check(unit.frame == root, "a round ends on the dial")

        for _ in range(3):
            round_trip([])
        process = unit.process
        used, handles, threads = process.heap_used, len(process.objects), len(process.threads)
        samples = []
        while len(samples) < 600:
            round_trip(samples)
        growth = process.heap_used - used
        opened = len(process.objects) - handles
        print(f"{len(samples)} presses p95 {p95(samples):.1f} ms, max {max(samples) * 1000:.1f} ms")
        print(
            f"heap growth {growth} B, handles {handles} +{opened}, "
            f"threads {threads} +{len(process.threads) - threads}"
        )
        check(growth <= 64 << 10 and opened <= 0, "heap or handles grow")
        budget("press p95", p95(samples), 50)
        idle = []
        for _ in range(200):
            begin = perf_counter()
            unit.tick(250)
            idle.append(perf_counter() - begin)
        print(f"200 idle ticks p95 {p95(idle):.2f} ms")
        budget("idle p95", p95(idle), 4)
        traffic, searches = Traffic(unit), []
        for _ in range(5):
            begin = perf_counter()
            empty_search(drive, traffic)
            searches.append(perf_counter() - begin)
        check_program(unit.notices.controls.process)
        print(f"5 empty searches with Back out, max {max(searches) * 1000:.0f} ms")
        check_program(process)
    finally:
        unit.close()


if __name__ == "__main__":
    iso = sys.argv[1]
    image = ce.Image(ce.read_iso(iso), iso)
    begin = perf_counter()
    loaded = Resources(image)
    open_unit(loaded).close()
    boot = perf_counter() - begin
    print(f"boot after the image, with resources {boot:.2f} s")
    budget("boot", boot * 1000, 1000)
    shots = Path(tempfile.mkdtemp(prefix="comand-telephone-"))
    started = perf_counter()
    check_telephone(loaded, shots)
    print(f"checks {perf_counter() - started:.2f} s")
    measure(loaded)
    print(shots)
