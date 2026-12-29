"""Reset questions, the Bluetooth spinner and transfer results in the running CarConditioner, and
the text a program puts in a notice, offline and without a window.

`python3 -B notices_checks.py ISO` also prints timings.
"""

import struct
import sys
from datetime import datetime
from math import ceil
from time import perf_counter

import ce
from ccn import CarConditioner
from machine import GuestError
from menu import ALL_SOURCES, line_status
from notices import SPINNER, UNAVAILABLE, Controls, request
from process_checks import check_program
from resources import Resources
from settings_peer_checks import TRANSFER, close, open_row
from unit import KEYS

FIXED = datetime(2013, 6, 26, 8, 53)
YES_NO, ONE_BUTTON = (49, 50), (47,)
BLUETOOTH_BYTE = 1259  # in the program's screen manager; read only
BLUETOOTH_ROW, RESET_ROW = 6, 8  # of the Settings list
# Display requests with the number of their HMI text.
IMPORT_RESULTS = ((0xC1E, 79), (0x90F, 1057))  # PIM's and the Telephone's: one placeholder
SPEED_DIAL = (0xC75, 164)  # two placeholders
NO_PLACEHOLDER = (UNAVAILABLE, 1033)


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND notices check failed: {what}")


class Measured(CarConditioner):
    """Observe replies and key timings while running the normal guest host."""

    def __init__(self, image, resources):
        self.results = []
        self.key_times = {False: [], True: []}  # by whether a notice took the key
        super().__init__(image, resources, True, FIXED, line_status=line_status(ALL_SOURCES))
        deliver = self.settings.on_transfer_result

        def record(tag):
            self.results.append(tag)
            deliver(tag)

        self.settings.on_transfer_result = record
        self.replies, answer = [], self.peer.notice_reply  # what the program is told

        def reply(flags, tag, pid, observer, result=1, show=1, token=0):
            self.replies.append((tag, show, result))
            answer(flags, tag, pid, observer, result, show, token)

        self.peer.notice_reply = reply

    def press(self, *names):
        for name in names:
            to_notice, begin = self.notices.active, perf_counter()
            self.key(KEYS[name])
            self.key_times[to_notice].append(perf_counter() - begin)

    def until_closed(self, limit=8000):
        """Let time pass until no notice is open. Returns the milliseconds."""
        elapsed = 0
        while self.notices.active:
            check(elapsed < limit, "the notice closes by itself")
            self.tick(50)
            elapsed += 50
        return elapsed


def shows(unit, message, buttons=(), cursor=-1):
    """The open notice draws the guest's text, buttons and default."""
    text = unit.resources.text
    panel = unit.notices.panel
    check(panel and panel.title == unit.notices.message == text("hmi", message), f"text {message}")
    labels = tuple(row.label for row in panel.rows)
    check(labels == tuple(text("hmi", i) for i in buttons), f"buttons of {message}: {labels}")
    check(panel.cursor == cursor, f"default of {message} is {panel.cursor}")


def settled(unit, focus):
    for _ in range(20):
        if unit.idle and not unit.pending:
            break
        unit.tick(50)
    check(not unit.notices.active and not unit.pending and unit.idle, "the program is at rest")
    check(unit.focus == focus, f"the cursor is on {unit.focus}, not {focus}")


def answered(unit, *expected):
    """The replies forwarded to the program since the last call."""
    check(unit.replies == list(expected), f"replies {unit.replies}, not {expected}")
    unit.replies.clear()


def bluetooth(unit, off):
    """One switch: the program asks, shows the spinner and changes its own setting."""
    read = unit.process.read
    check(read(unit.manager + BLUETOOTH_BYTE, 1)[0] == 1 - off, "Bluetooth before")
    unit.press("enter")
    check(unit.notices.active and unit.pending == 4, "the switch is waiting")
    shows(unit, 1004)
    for name in ("left", "enter", "back"):
        unit.press(name)
        check(unit.notices.active, "the spinner takes no key")
    elapsed = unit.until_closed()
    settled(unit, BLUETOOTH_ROW)
    answered(unit, (SPINNER, 1, 1), (SPINNER, 0, 1))
    check(read(unit.manager + BLUETOOTH_BYTE, 1)[0] == off, "Bluetooth after")
    telephone = unit.peer._attached[0].messages[-1]
    check((telephone.code, telephone.info) == (200, 201 - off), "the Telephone request")
    check(500 <= elapsed <= 2000, f"the spinner closed after {elapsed} ms")
    return elapsed


def ask_reset(unit):
    unit.press("enter")
    shows(unit, 1000, YES_NO, 1)


def confirm(unit, message):
    """Move from the default, No, to Yes and take it."""
    unit.press("left")
    check(unit.notices.panel.cursor == 0, "left selects Yes")
    unit.press("enter")
    check(unit.notices.message == unit.resources.text("hmi", message), f"then {message}")


def reset_journeys(unit):
    root = unit.frame
    for cancel, result in ((("back",), 6), (("enter",), 10)):  # Back, and the default No
        ask_reset(unit)
        unit.press(*cancel)
        settled(unit, RESET_ROW)
        check(not unit.notices.restart and unit.frame == root, "cancelled at the first question")
        answered(unit, (0xF21, 1, result))
        ask_reset(unit)
        confirm(unit, 1001)
        shows(unit, 1001, YES_NO, 1)
        unit.press(*cancel)
        settled(unit, RESET_ROW)
        check(not unit.notices.restart and unit.frame == root, "cancelled at the second question")
        answered(unit, (0xF21, 1, 9), (0xF22, 1, result))
    ask_reset(unit)
    confirm(unit, 1001)
    confirm(unit, 1002)
    shows(unit, 1002)
    check(not unit.notices.restart, "no restart before the last message closes")
    elapsed = unit.until_closed()
    check(2500 <= elapsed <= 3500, f"the message expired after {elapsed} ms")
    check(unit.notices.restart, "the program asked to be restarted")
    settled(unit, RESET_ROW)
    check(unit.frame == root, "System is as before: nothing is reset here")
    answered(unit, (0xF21, 1, 9), (0xF22, 1, 9), (0xF23, 1, 5))
    ask_reset(unit)
    confirm(unit, 1001)
    confirm(unit, 1002)
    unit.press("enter")  # the guest also lets a key dismiss the message
    check(not unit.notices.active and unit.notices.restart, "dismissed by a key")
    settled(unit, RESET_ROW)
    answered(unit, (0xF21, 1, 9), (0xF22, 1, 9), (0xF23, 1, 6))


def transfer(unit, export, medium, settings_only=True):
    """Start a transfer from the Settings screen and leave its result open."""
    open_row(unit, TRANSFER)
    unit.press(*["down"] * export, "enter", *["down"] * medium, "enter")
    if settings_only:
        # Everything is selected for an export: clear it first, then take the settings.
        if export:
            unit.press("down", "enter", *["down"] * 5, "enter")
        else:
            unit.press(*["down"] * 6, "enter")
        unit.press(*["up"] * 6)
    seen = len(unit.results)
    unit.press("enter")
    for _ in range(40):
        if len(unit.results) > seen:
            break
        unit.tick(100)
    check(len(unit.results) == seen + 1 and unit.notices.active, "one transfer result is shown")
    return unit.results[-1]


def transfer_journeys(unit):
    sd, usb = 0, 1
    # Exports and imports of one device: result, text, whether it has a button.
    for export, medium, only, tag, message in (
        (1, sd, True, 0xF48, 1032),
        (1, sd, False, 0xF4B, 1035),
        (0, usb, True, 0xF44, 1028),
        (0, sd, True, 0xF45, 1029),
    ):
        found = transfer(unit, export, medium, only)
        check(found == tag, f"result {found:#x}, not {tag:#x}")
        if tag in (0xF4B, 0xF44):
            shows(unit, message, ONE_BUTTON, 0)
            unit.press("back")
            check(unit.notices.active, "Back does not close this notice")
            unit.press("enter")
            check(not unit.notices.active, "its button closes it")
        else:
            shows(unit, message)
            elapsed = unit.until_closed()
            check(2500 <= elapsed <= 3500, f"result {tag:#x} expired after {elapsed} ms")
        close(unit)


def unavailable(unit):
    unit.notices.show(UNAVAILABLE)
    shows(unit, 1033)
    elapsed = unit.until_closed()
    check(2500 <= elapsed <= 3500, f"unavailable expired after {elapsed} ms")
    unit.notices.show(UNAVAILABLE)
    unit.press("enter")
    check(not unit.notices.active, "a key dismisses it")


def sized(tag, text):
    """A program's request with a text, as the import results carry their count."""
    data = (text + "\0").encode("utf-16le")
    return request(tag)[:-6] + struct.pack("<I", len(data) // 2) + data


def presented(controls, tag, text):
    """Show one timed message and let it expire. Returns what it said."""
    controls.show(sized(tag, text))
    message = controls.message
    check(not controls.labels and controls.cursor == -1, f"{tag:#x} has no button or default")
    elapsed, replies = 0, None
    while not replies:
        check(elapsed < 8000, f"{tag:#x} expires")
        replies = controls.tick(50)
        elapsed += 50
    check(2500 <= elapsed <= 3500, f"{tag:#x} expired after {elapsed} ms")
    check([r.result for r in replies] == [5], f"{tag:#x} replied {replies}")
    return message


def refused(controls, send, packet, what):
    """A packet of the wrong length raises before the guest has any of it."""
    live, tag = dict(controls.process.live), controls.tag
    try:
        send(packet)
    except GuestError as error:
        check(str(error) == f"notice of {len(packet) - 4} bytes", f"{what}: {error}")
    else:
        check(False, f"{what} was taken")
    check(controls.process.live == live and controls.tag == tag, f"{what} reached the guest")


def texts(image, language):
    """A notice's text fills its one placeholder and nothing else."""
    resources = Resources(image, language)
    text = resources.text
    controls = Controls(resources)
    try:
        for tag, number in IMPORT_RESULTS:
            template = text("hmi", number)
            check(template.count("%s") == 1, f"{language} text {number}")
            for count in ("1", "27", "2000"):
                message = presented(controls, tag, count)
                check(message == template.replace("%s", count), f"{language} {tag:#x}: {message!r}")
            check(sized(tag, "") == request(tag), "a notice without text")
            check(presented(controls, tag, "") == template, f"{language} {tag:#x} without a text")
        for (tag, number), placeholders in ((SPEED_DIAL, 2), (NO_PLACEHOLDER, 0)):
            template = text("hmi", number)
            check(template.count("%s") == placeholders, f"{language} text {number}")
            check(presented(controls, tag, "7") == template, f"{language} {tag:#x} is unchanged")

        good = sized(IMPORT_RESULTS[0][0], "1")
        wrong = (
            ("no unit count", good[:19]),
            ("a cut text", good[:-2]),
            ("a unit too many", good + bytes(2)),
            ("half a unit", good + bytes(1)),
            ("a count beyond the text", good[:19] + struct.pack("<I", 9) + good[23:]),
        )
        for what, packet in wrong:
            refused(controls, controls.show, packet, what)
        controls.show(good)
        close_request = good[:10] + bytes(1) + good[11:]  # `show` is off
        refused(controls, controls.hide, close_request[:-2], "a cut close request")
        controls.hide(close_request)
        check_program(controls.process)
    finally:
        controls.close()


def p95(samples):
    return sorted(samples)[ceil(0.95 * len(samples)) - 1] * 1000


def timed(action, count):
    samples = []
    for _ in range(count):
        begin = perf_counter()
        action()
        samples.append(perf_counter() - begin)
    return samples


def usage(unit):
    return [(p.heap_used, len(p.live)) for p in (unit.process, unit.notices.controls.process)]


def main(path):
    image = ce.Image(ce.read_iso(path), path)
    resources = Resources(image)
    started = perf_counter()
    unit = Measured(image, resources)
    try:
        boot = perf_counter() - started
        check(unit.notices.controls is None, "the dialog opens on first use")
        unit.press("enter", *["down"] * BLUETOOTH_ROW)
        settled(unit, BLUETOOTH_ROW)
        begin = perf_counter()
        unit.press("enter")
        first_open = perf_counter() - begin
        unit.until_closed()
        settled(unit, BLUETOOTH_ROW)
        answered(unit, (SPINNER, 1, 1), (SPINNER, 0, 1))
        bluetooth(unit, 0)
        before = unit.frame
        delays, warm = [], None
        for i in range(10):
            delays.append(bluetooth(unit, 1))
            delays.append(bluetooth(unit, 0))
            check(unit.frame == before, "two switches restore the screen")
            if i == 1:
                warm = usage(unit)
        growth = [(a[0] - b[0], a[1] - b[1]) for a, b in zip(usage(unit), warm)]

        unit.press(*["down"] * (RESET_ROW - BLUETOOTH_ROW))
        settled(unit, RESET_ROW)
        reset_journeys(unit)
        close(unit)
        transfer_journeys(unit)
        unavailable(unit)
        answered(unit)  # HMI Manager's own notices answer nobody

        check_program(unit.process)
        check_program(unit.notices.controls.process)
        for language in ("en", "de"):
            texts(image, language)

        menu, keys = unit.key_times[False], unit.key_times[True]
        idle = timed(lambda: unit.tick(250), 100)
        unit.notices.show(UNAVAILABLE)
        waiting = timed(lambda: unit.tick(50), 40)
        unit.until_closed()
        print(
            f"notices checks passed: boot {boot:.2f} s, first notice {first_open:.2f} s, "
            f"{len(keys)} notice keys p95 {p95(keys):.0f} ms max {max(keys) * 1000:.0f} ms, "
            f"{len(menu)} other keys p95 {p95(menu):.0f} ms, "
            f"idle 250 ms tick p95 {p95(idle):.2f} ms, "
            f"50 ms tick with a notice p95 {p95(waiting):.2f} ms, "
            f"spinner {min(delays)}-{max(delays)} ms virtual, "
            f"heap and block growth over 8 spinner pairs {growth}"
        )
    finally:
        unit.close()


if __name__ == "__main__":
    main(sys.argv[1])
