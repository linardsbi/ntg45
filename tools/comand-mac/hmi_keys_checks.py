"""`hmi_keys` on the original keyboards, offline and without a window.

`python3 -B hmi_keys_checks.py ISO` types synthetic names in every language, a number and an
address, clicks and turns, checks what the original fields hold, and measures warm keys, layout
changes and the guest heaps. It writes PNGs of the keyboard's layouts into a new temporary folder.
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter

import ce
import hmi
import hmi_hit
import hmi_keys
from av_checks import p95
from hmi_checks import Drive, Guest, check_programs
from process_checks import check
from resources import Resources

START = datetime(2013, 6, 26, 8, 53)
NAME = "Müller Éva Ирина Işıl"
RUSSIAN = hmi_keys.RUSSIAN
# Text of each language, typed one after another, and the lower row it ends on.
TEXTS = (
    ("german", "ÄÖÜäöüß", (4, 19)),
    ("french", "ÀÂÇÈÉÊËÎÏÔŒÙÛàâçèéêëîïôœùû", (9, 21)),
    ("spanish", "ñÑáíóúÁÍÓÚ", (10, 22)),
    ("italian", "ìòÌÒàÀùÙ", (16, 28)),
    ("portuguese", "ãõÃÕáàâçéêíóôúÁÀÂÇÉÊÍÓÔÚ", (11, 23)),
    ("swedish", "åÅäöçëüÄÖÇËÜ", (13, 25)),
    ("danish", "æøÆØåÅ", (12, 24)),
    ("turkish-capitals", "ğşışçöüĞŞİÇÖÜIABCXYZ", (14, 26)),
    ("turkish", "İIiıabcxyz", (14, 26)),
    ("russian-capitals", RUSSIAN.upper(), (15, 27)),
    ("russian", RUSSIAN + " -.,", (15, 27)),
    ("mixed", "Zoë Øst Ana-Яна Ağ ñ", (10, 22)),
)


class Keys(Drive):
    def type(self, text):
        for code in text:
            check(hmi_keys.type_key(self.router, code), f"type {code!r} of {text!r}")

    def nothing(self, act, what):
        """`act` claims no input: no key reaches a program and no screen changes."""
        router = self.router
        units = [router.program, router.load(hmi.SYSTEM)]
        before = [u.keys_seen for u in units], router.frames, router.panel
        check(not act(), f"{what} was claimed")
        check(([u.keys_seen for u in units], router.frames, router.panel) == before, what)

    def refused(self, *codes):
        for code in codes:
            self.nothing(lambda code=code: hmi_keys.type_key(self.router, code), repr(code))

    def field(self):
        """(number, text) of the field PIM's editor types into."""
        book = self.router.program
        p, editor = book.process, book.view(14)
        index = p.u32(editor + 0x434)
        return index, p.wide(p.u32(editor + 0x4F4 + 60 * index + 44) + 12, 65)

    def address(self, form=0):
        """What Online's address field holds."""
        browser = self.router.program
        p = browser.process
        dialog = p.u32(p.u32(p.u32(browser.ui + 0x60) + 0xB4) + 4 * form)
        return p.wide(p.u32(dialog + 0x54) + 12, 256)

    def rows(self):
        """The layouts of the upper and the lower row."""
        rows = hmi_keys._speller(self.router).rows
        return rows[hmi_keys.UPPER_Y][0], rows[hmi_keys.LOWER_Y][0]

    def lower_key(self, *meanings):
        """Push the key of the lower row that has one of `meanings`."""
        speller = hmi_keys._speller(self.router)
        lower = speller.rows[hmi_keys.LOWER_Y][0]
        key = next(k for k, what, on in speller.keys(lower) if what in meanings and on)
        check(speller.choose(lower, key), f"push {meanings!r}")
        return speller

    def case(self):
        self.lower_key(*hmi_keys.CASE)
        self.router.tick(500)

    def language(self, label):
        """Choose a language from the keyboard's own menu."""
        speller = self.lower_key(hmi_keys.LANGUAGE)
        check(speller.pick(hmi_keys.LANGUAGE_MENU, hmi_keys._label(label)), f"language {label}")

    def glyph(self, meaning):
        """The middle of the drawn key that means `meaning`."""
        speller = hmi_keys._speller(self.router)
        for top, (layout, painted) in speller.rows.items():
            for key, what, _ in speller.keys(layout):
                if what == meaning:
                    left, width, _ = min(
                        (item for item in painted if item[2] == key), key=lambda item: item[1]
                    )
                    return left + width // 2, top + 30
        raise AssertionError(f"{meaning!r} is not drawn")


def languages(drive):
    """Every letter of every language, read back from the field and erased again."""
    start = drive.field()[1]
    for name, text, lower in TEXTS:
        drive.type(text)
        check(drive.field() == (0, start + text), f"{name} {drive.field()}")
        check(drive.rows()[1] in lower, f"{name} on rows {drive.rows()}")
        drive.shot(name)
        for _ in text:  # Delete of that language's rows
            drive.type("\b")
        check(drive.field() == (0, start), f"erased {name} {drive.field()}")
    drive.language(68)  # Nederlands, which typing never needs, keeps what it has
    drive.type("öÖéë")
    check(drive.rows()[1] in (8, 20) and drive.field() == (0, start + "öÖéë"), "Nederlands")
    for _ in range(4):
        drive.type("\b")
    drive.refused("ё", "Ё", "ẞ", "ł", "č", "e\u0301")


def leave(drive):
    """A click on the form leaves the keyboard from every alphabet's upper row."""
    router = drive.router
    for label, upper in ((72, 2), (72, 18), (73, 29), (73, 0)):
        drive.language(label)
        if drive.rows()[0] != upper:
            drive.case()
        if hmi_keys._speller(router).cursor()[0] != upper:
            drive.press("up")
        check(hmi_keys._speller(router).cursor()[0] == upper, f"cursor on layout {upper}")
        for row in (1, 0):
            y = hmi_hit.FIELD_TOP + row * hmi_hit.FIELD_PITCH + 30
            hmi_hit.send(router, hmi_hit.hit(router, 400, y))
            router.tick(500)
            check(drive.field()[0] == row, f"click from layout {upper}: {drive.field()}")


def contact(drive):
    """A name, a number with +, a click, the wheel and OK."""
    router = drive.router
    router.enter(hmi.ADDRESS_BOOK)
    book = router.program
    check(not hmi_keys.active(router), "the book is no keyboard")
    drive.refused("a")
    drive.press("enter")
    check(hmi_keys.active(router), "the editor's keyboard")
    at = drive.glyph("\r")
    drive.nothing(lambda: hmi_keys.click(router, *at), "a click on a greyed out OK")
    drive.refused("\b", "\r", "ab", "\U0001f600", "ё")
    drive.type("Müllerr")
    drive.shot("german")
    drive.type("\b")
    drive.type(" Moon-Ray")
    check(drive.field() == (0, "Müller Moon-Ray"), f"name {drive.field()}")
    for _ in range(9):
        drive.type("\b")
    languages(drive)

    at = drive.glyph("x")
    drive.nothing(lambda: hmi_keys.click(router, at[0], 200), "a click above the keyboard")
    check(hmi_keys.click(router, *at), "click x")
    check(drive.field() == (0, "Müllerx"), f"clicked {drive.field()}")
    drive.type("\b")
    check(hmi_keys.click(router, *drive.glyph("-")), "click the lower row")
    check(drive.field() == (0, "Müller-"), f"clicked {drive.field()}")
    drive.type("\b")

    before = hmi_keys._Speller(router).cursor()[2]
    check(hmi_keys.turn(router, 3) and hmi_keys._Speller(router).cursor()[2] == before + 3, "turn")
    check(hmi_keys.turn(router, -2) and hmi_keys._Speller(router).cursor()[2] == before + 1, "back")
    check(not hmi_keys.turn(router, 0), "no notch")

    drive.type(NAME.removeprefix("Müller"))
    check(drive.field() == (0, NAME), f"mixed name {drive.field()}")
    drive.shot("mixed-name")
    leave(drive)
    drive.type("a\b")  # the cursor on the upper row, from where Up reaches the form
    drive.press("up", "down", "down", "down", "enter")
    check(drive.field()[0] == 4, f"telephone field {drive.field()}")
    drive.refused("x", " ", ":", "ü", "é", "Я", "ş")
    drive.type("+1234567890pwn")
    drive.shot("numbers")
    check(drive.field() == (4, "+1234567890pwn"), f"number {drive.field()}")
    drive.type("\r")
    check(router.presenter.active or not router.typing, "OK")
    check(not hmi_keys.active(router), "no typing under the notice")
    drive.nothing(lambda: hmi_keys.type_key(router, "a"), "typing under a notice")
    router.tick(3000)
    check(not router.typing and book.names == [NAME], f"saved {book.names}")


def search(drive):
    """With nine surnames PIM shows its own letter row."""
    router = drive.router
    book = router.program
    # OK after another alphabet's letter, which is on the upper or the lower row.
    after = {"Z": "ş", "X": "Я", "V": "ı", "F": "б"}
    names = (*"ZXVFR", "Ma", "A", "B")
    for letter in names:
        drive.press("enter")
        drive.type(letter)
        if letter in after:
            drive.type(after[letter] + "\b")
        drive.type("\r")
        router.tick(3000)
        check(not router.typing and book.stack == [0], f"saved {letter}")
    check(sorted(book.names) == sorted([NAME, *names]), f"names {book.names}")
    drive.press("left", "enter")
    router.tick(500)
    check(hmi_keys.active(router) and not router.typing, "PIM's search")
    drive.refused("q", "1", "\r", "\b")
    check(hmi_keys.turn(router, 1) and hmi_keys.turn(router, -1), "turn the search")
    drive.shot("search")
    drive.type("m\bm")
    drive.refused("z")
    drive.shot("search-m")
    drive.type("ü")
    router.tick(500)
    check(book.stack == [5] and not hmi_keys.active(router), f"found {book.stack}")
    selected = book.process.u32(book.view(5) + 0xEC)
    check(book.names[selected] == NAME, f"search selected {book.names[selected]}")
    drive.press("back", "back")


def online(drive):
    """An address with colon, slash, digits and periods, and a menu."""
    router = drive.router
    router.enter(hmi.BROWSER)
    drive.press("down", "right", "enter")
    router.tick(500)
    check(hmi_keys.active(router), "Online's keyboard")
    start = drive.address()
    drive.type("Ex.a1:2/b-c.de")
    check(drive.address() == start + "Ex.a1:2/b-c.de", f"address {drive.address()}")
    drive.shot("symbols-to-letters")
    drive.type("@~")
    drive.shot("symbols")
    for _ in range(len(drive.address())):
        drive.type("\b")
    drive.type("http://a.b/1")
    check(drive.address() == "http://a.b/1", f"typed address {drive.address()}")
    drive.type(hmi_keys.SYMBOL_KEYS + hmi_keys.MORE_SYMBOLS)
    typed = "http://a.b/1" + hmi_keys.SYMBOL_KEYS + hmi_keys.MORE_SYMBOLS
    drive.type("a" * 17)  # exercise the font driver beyond three 16-character blocks
    typed += "a" * 17
    check(drive.address() == typed, f"symbols {drive.address()!r}")

    drive.lower_key(hmi_keys.MENU)
    router.tick(500)
    check(hmi_keys.active(router), "a menu takes the wheel")
    drive.refused("a")
    drive.nothing(lambda: hmi_keys.click(router, 700, 380), "a click on the menu")
    check(hmi_keys.turn(router, 1) and hmi_keys.turn(router, -1), "turn in the menu")
    drive.press("back")
    router.tick(500)
    check(hmi_keys.active(router), "closed")
    drive.press("back")
    check(not router.typing and not hmi_keys.active(router), "Back closes the keyboard")


def measure(drive):
    """500 warm presses on a visible row, and the guests' heaps before and after."""
    router, guest = drive.router, Guest()
    router.enter(hmi.ADDRESS_BOOK)
    drive.press("back", "up")
    router.enter(hmi.BROWSER)
    drive.press("down", "right", "enter")
    router.tick(500)
    drive.language(64)  # English, whatever the tests before left on the keyboard
    drive.type("a")
    units = (router.program, router.load(hmi.SYSTEM))
    samples, host = [], []

    def rounds(count, record):
        for i in range(count):
            code = "e\bt\bb\bg\b"[i % 8]
            guest.seconds, start = 0.0, perf_counter()
            drive.type(code)
            total = perf_counter() - start
            if record:
                samples.append(total)
                host.append(total - guest.seconds)
            router.tick(100)

    rounds(40, False)
    heaps = [u.process.heap_used for u in units]
    rounds(500, True)
    growth = [u.process.heap_used - h for u, h in zip(units, heaps)]
    print(f"{len(samples)} warm keys p95 {p95(samples):.1f} ms, outside guest code "
          f"{p95(host):.1f} ms, heap growth bytes {growth}")  # fmt: skip
    check(max(growth) <= 64 << 10, "heap growth over 64 KiB")
    idle = []
    for _ in range(200):
        start = perf_counter()
        router.tick(250)
        idle.append(perf_counter() - start)
    print(f"200 idle ticks of 250 ms p95 {p95(idle):.2f} ms")
    drive.press("back")

    switches = []
    drive.press("enter")
    router.tick(500)
    for code in "1a:a" * 4:
        start = perf_counter()
        drive.type(code)
        switches.append(perf_counter() - start)
    print(f"{len(switches)} keys with a layout change p95 {p95(switches):.1f} ms")

    switches, host = [], []
    for i, code in enumerate("aяşé" * 9):  # the first four warm every alphabet
        if i == 4:
            heaps = [u.process.heap_used for u in units]
        guest.seconds, start = 0.0, perf_counter()
        drive.type(code)
        total = perf_counter() - start
        if i >= 4:
            switches.append(total)
            host.append(total - guest.seconds)
        drive.type("\b")
    growth = [u.process.heap_used - h for u, h in zip(units, heaps)]
    print(f"{len(switches)} keys with a language change p95 {p95(switches):.1f} ms, outside guest "
          f"code {p95(host):.1f} ms, heap growth bytes {growth}")  # fmt: skip
    check(max(growth) <= 64 << 10, "heap growth over 64 KiB")
    drive.press("back")


def check_keys(resources, folder=None):
    router = hmi.Router(resources, now=START)
    try:
        drive = Keys(router, folder)
        for app in (hmi.SYSTEM, hmi.ADDRESS_BOOK, hmi.BROWSER):
            router.load(app)
        contact(drive)
        check_programs(router)
        search(drive)
        online(drive)
        check_programs(router)
        print("Passed typing, clicks and the wheel on the original keyboards")
        if folder:
            measure(drive)
            check_programs(router)
    finally:
        router.close()


def main():
    iso = Path(sys.argv[1])
    resources = Resources(ce.Image(ce.read_iso(iso), iso))
    folder = Path(tempfile.mkdtemp(prefix="hmi-keys-"))
    start = perf_counter()
    check_keys(resources, folder)
    print(f"{perf_counter() - start:.1f} s, pictures in {folder}")


if __name__ == "__main__":
    main()
