"""Clicks, the wheel and tab keys on the original Telephone, PIM and Browser, offline.

`python3 -B hmi_hit_checks.py ISO [--pictures]`. One router takes the keys `hmi_hit` returns, a
second the controller keys written here, and every step must end in the same pixels and state.
The click coordinates are independent samples of native 800x480 frames. All names are synthetic
and stay in the guests' memory; `--pictures` saves some frames in a new temporary folder.
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import perf_counter

import ce
import hmi
import hmi_hit
from av_checks import p95, png
from hmi_checks import check_programs
from hmi_keys import type_key
from pim import PHONE_CATEGORY, PHONE_DETAILS, PHONE_EDITOR, PHONE_MENU, PHONE_VIEW
from process_checks import check
from resources import Resources
from unit import KEYS

START = datetime(2013, 6, 26, 8, 53)
CODES = {name[0]: code for name, code in KEYS.items()}  # u d l r e b
NAMES = ("Z", "X", "M", "V", "F", "R", "D", "A", "B", "Za", "Zb")


def codes(keys):
    return tuple(CODES[k] for k in keys)


class Twins:
    """`clicked` takes what `hit` says, `keyed` what the test says."""

    def __init__(self, resources, folder):
        self.clicked, self.keyed = (hmi.Router(resources, now=START) for _ in range(2))
        self.folder = folder
        self.hits = []

    def close(self):
        self.clicked.close()
        self.keyed.close()

    def both(self, act):
        act(self.clicked)
        act(self.keyed)

    def enter(self, app):
        self.both(lambda r: r.enter(app))
        self.tick(500)

    def tick(self, ms):
        self.both(lambda r: r.tick(ms))

    def keys(self, keys):
        """Controller keys for both, to set a journey up."""
        self.both(lambda r: hmi_hit.send(r, codes(keys)))
        self.tick(500)

    def text(self, value):
        for char in value:
            for router in (self.clicked, self.keyed):
                check(type_key(router, char), f"typed {char!r}")
        if value.endswith("\r"):
            self.tick(3000)

    def same(self, what):
        one, two = self.clicked, self.keyed
        check(one.app == two.app, f"{what}: program {one.app} and {two.app}")
        check(one.frames == two.frames and one.panel == two.panel, f"{what}: pixels differ")
        check(state(one) == state(two), f"{what}: {state(one)} and {state(two)}")

    def read(self, ask):
        """A question to `hmi_hit`, which may not run the guest."""
        units = list(self.clicked._programs.values())
        before = [u.process.steps for u in units]
        begin = perf_counter()
        answer = ask(self.clicked)
        self.hits.append(perf_counter() - begin)
        check([u.process.steps for u in units] == before, "reading ran the guest")
        return answer

    def act(self, what, planned, keys):
        check(planned == codes(keys), f"{what} gives {planned}, not {keys!r}")
        hmi_hit.send(self.clicked, planned)  # no time between keys, as in the window
        # Space out multi-key paths. For a single key keep both animations in phase.
        for code in codes(keys):
            self.keyed.key(code)
            if len(planned) > 1:
                self.keyed.tick(100)
        self.tick(500)
        self.same(what)

    def click(self, x, y, keys, what):
        self.act(f"{what} at {x},{y}", self.read(lambda r: hmi_hit.hit(r, x, y)), keys)

    def tab(self, index, keys, what):
        self.act(what, self.read(lambda r: hmi_hit.tab_keys(r, index)), keys)

    def wheel(self, delta, key, what):
        got = self.read(lambda r: hmi_hit.rotary(r, delta))
        check(got == CODES.get(key), f"{what}: wheel gives {got}, not {key!r}")
        if key:
            self.act(what, (got,), key)

    def shot(self, name):
        if self.folder:
            for layer, frame in enumerate(self.clicked.frames):
                png(frame, self.folder / f"{name}-{layer}.png")


def state(router):
    program = router.program
    if router.shown == hmi.PHONE_LIST:
        return program.phone_stack, program.names, len(program.records), router.typing
    if router.app == hmi.ADDRESS_BOOK:
        return program.stack, program.names, router.typing
    if router.app == hmi.BROWSER:
        return program.focus, program.depth, program.selection, router.typing
    return ()


def telephone(t):
    t.enter(hmi.TELEPHONE)
    t.shot("telephone")
    t.click(140, 330, "e", "Name on the dialer")
    t.enter(hmi.TELEPHONE)
    t.click(450, 30, "", "above the application line")
    t.click(750, 445, "", "the disabled Call lists")
    t.click(330, 330, "", "a disabled digit")
    t.click(70, 445, "de", "the Telephone menu")
    t.shot("telephone-menu")
    t.click(100, 390, "de", "Import contacts")
    t.shot("import-menu")
    t.keys("bu")
    t.wheel(1, "d", "the menu turns vertically")
    t.click(100, 330, "ue", "Bluetooth telephones")
    t.shot("devices")
    t.click(400, 30, "e", "Update")
    check(t.clicked.presenter.active, "Update asks for the search notice")
    t.click(400, 30, "", "under a notice")
    t.keys("e")
    t.tick(1500)
    t.keys("e" if t.clicked.presenter.active else "")
    t.click(770, 30, "re", "the options button")
    t.click(570, 30, "e", "External authorisation")
    t.click(400, 250, "", "the waiting animation")
    t.click(600, 440, "", "the blank beside Back")
    t.click(100, 440, "b", "Back from the waiting screen")
    t.click(100, 200, "", "the blank of the pane behind")
    t.click(200, 30, "ble", "Update in the pane behind")
    check(t.clicked.presenter.active, "Update asks for the search notice again")
    t.keys("e")
    t.tick(1500)
    t.keys("e" if t.clicked.presenter.active else "")
    t.click(30, 30, "b", "the Back button")
    t.click(600, 200, "b", "beside the menu")
    t.tab(2, "uue", "the Tel tab from the footer, past the dialer")
    t.click(700, 200, "b", "beside the tab's menu")
    t.wheel(1, "r", "the tabs turn horizontally")
    t.wheel(-1, "l", "and back")
    t.keys("rd")
    t.click(400, 200, "", "the status text")
    t.tab(2, "ule", "up lands on the remembered Video, and Tel is one left")


def names(t):
    """Telephone's Name: PIM's phone list, its menus, form and details."""
    t.enter(hmi.TELEPHONE)
    book = lambda: t.clicked.program
    stack = lambda: book().phone_stack

    def name():
        t.click(140, 330, "e", "Name")
        check(t.clicked.shown == hmi.PHONE_LIST, "Name shows PIM's phone list")

    name()
    t.shot("names-empty")
    t.click(400, 230, "", "no entry in an empty list")
    t.click(600, 30, "", "the header between its buttons")
    t.wheel(1, "d", "the list turns vertically")
    t.click(30, 30, "b", "the list's Back")
    check(t.clicked.app == hmi.TELEPHONE, "back on the dial")
    name()
    t.click(770, 30, "e", "Options, where the empty list has its focus")
    check(stack() == [PHONE_VIEW, PHONE_MENU], f"menu {stack()}")
    t.click(600, 30, "", "the disabled Details")
    t.click(600, 100, "", "the disabled Delete")
    t.click(600, 330, "e", "New entry")
    t.click(200, 150, "dde", "the Home category")
    t.click(200, 30, "uue", "Continue")
    check(stack()[-2:] == [PHONE_CATEGORY, PHONE_EDITOR], f"form {stack()}")
    field = lambda: book().process.u32(book().phone_view(PHONE_EDITOR) + hmi_hit.FIELD_INDEX)
    t.shot("names-form")
    t.click(400, 30, "", "above the form")
    t.click(400, 330, "", "below the form")
    t.click(400, 150, "", "the field being typed")
    t.wheel(1, "", "the keyboard keeps the wheel")
    t.text("Ivo")
    t.click(400, 210, "ude", "First name, from the keyboard")
    check(field() == 1, f"field {field()}")
    t.click(400, 270, "ude", "the number")
    check(field() == 2 and t.clicked.typing, f"field {field()}")
    t.keys("u")
    t.wheel(-1, "u", "the form turns through fields")
    t.wheel(1, "d", "and back")
    t.click(785, 210, "", "the form has no scrollbar")
    t.click(400, 270, "e", "the number again, with the keyboard away")
    t.click(400, 150, "uuue", "Surname, up from the number keyboard")
    check(field() == 0, f"field {field()}")
    t.click(400, 270, "udde", "the number, two fields down")
    t.text("0")
    t.keys("b")
    check(t.clicked.presenter.active, "Save?")
    t.click(400, 150, "", "under the question")
    t.keys("e")
    t.tick(3000)
    check(not t.clicked.typing and book().names == ["Ivo"], f"saved {book().names}")
    t.same("one name saved")
    t.shot("names-list")
    # Read only: Enter on an entry has PIM ask Telephone to dial, which `pim_link` rejects.
    check(t.read(lambda r: hmi_hit.hit(r, 400, 30)) == codes("e"), "the entry")
    t.click(770, 30, "re", "the entry's options")
    check(stack() == [PHONE_VIEW, PHONE_MENU], f"menu {stack()}")
    t.click(600, 100, "de", "Delete")
    check(t.clicked.presenter.active, "Delete?")
    t.keys("b")
    t.click(600, 30, "ue", "Details")
    check(stack()[-1] == PHONE_DETAILS, f"details {stack()}")
    t.shot("names-details")
    t.click(400, 250, "e", "the details popup")
    check(stack() == [PHONE_VIEW, PHONE_MENU], f"menu {stack()}")
    t.click(30, 30, "bb", "through the menu and the list to the dial")
    check(t.clicked.app == hmi.TELEPHONE, "back on the dial")
    name()
    t.tab(2, "b", "the Tel tab leaves the list")
    check(t.clicked.app == hmi.TELEPHONE, "the dial")
    name()
    t.tab(5, "b", "any tab key leaves it first")
    name()
    t.click(770, 30, "re", "Options from the list")
    t.click(600, 100, "de", "Delete again")
    t.keys("le")
    t.tick(3000)
    check(not book().names and not book().records, "deleted")
    t.click(30, 30, "b", "Back from the emptied list")


def numbers(t):
    """A second number, its speed dial preset, both scrollbars and the moving header buttons."""
    t.enter(hmi.TELEPHONE)
    book = lambda: t.clicked.program
    stack = lambda: book().phone_stack
    field = lambda: book().process.u32(book().phone_view(stack()[-1]) + hmi_hit.FIELD_INDEX)
    # Two panes are as wide as their words: the presets, their scrollbar, the category's.
    english = t.clicked.resources.language == 1
    presets, bar, category = (600, 785, 430) if english else (140, 266, 481)

    def pane():
        """(cursor, items, enabled items) of the list in front."""
        front = hmi_hit._front(book())[-1]
        state = hmi_hit._dialog(hmi.ADDRESS_BOOK, book(), front, True).state(0)
        return state[2:5]

    t.click(140, 330, "e", "Name")
    t.click(770, 30, "e", "Options")
    t.click(600, 330, "e", "New entry")
    t.click(200, 150, "dde", "the Home category")
    t.click(200, 30, "uue", "Continue")
    t.text("Nora")
    t.click(400, 270, "udde", "the number, two fields down")
    t.text("5\r")
    check(book().names == ["Nora"] and stack() == [PHONE_VIEW], f"saved {book().names}")

    t.click(770, 30, "re", "Options")
    t.click(600, 270, "ddde", "Speed dial")
    t.click(200, 270, "e", "Assign speed dial preset")
    t.click(presets, 30, "", "the name above the presets")
    t.click(bar, 72, "u", "the top arrow, level with the cursor")
    t.click(bar, 465, "d", "the bottom arrow")
    t.click(bar + 8, 300, "d", "the far edge of the scrollbar")
    t.click(presets, 210, "e", "preset 2")
    t.shot("speed-assigned")
    t.click(5, 300, "b", "beside the presets")
    check(pane()[2] == [0, 1, 2], f"the preset can be deleted: {pane()}")
    t.click(200, 330, "de", "Delete speed dial preset")
    t.click(presets, 150, "e", "preset 2 again")
    check(pane()[2] == [0], f"no preset left: {pane()}")
    t.click(5, 300, "b", "beside the speed dial")
    t.click(5, 300, "b", "beside the options")

    t.click(770, 30, "e", "Options, which kept the focus")
    t.click(600, 210, "dde", "Add telephone no.")
    t.shot("number-category")
    t.click(category, 30, "u", "the category scrollbar, not Continue")
    t.click(200, 390, "dddddde", "Mobile")
    t.click(category, 9, "u", "the category's top arrow")
    for _ in range(3):
        t.click(category, 470, "d", "its bottom arrow")
    check(pane()[0] == 8, f"scrolled to the last row: {pane()}")
    t.click(200, 450, "e", "Preferred, hidden until scrolled")
    t.shot("number-preferred")
    t.keys("uuuuuuuu")
    t.click(200, 30, "e", "Continue")
    check(stack()[-1] == 2 and t.clicked.typing, f"number form {stack()}")
    t.shot("number-form")
    t.click(400, 150, "uuue", "Surname on the number form")
    check(field() == 0, f"field {field()}")
    t.click(400, 270, "udde", "back to the number")
    check(field() == 2, f"field {field()}")
    t.text("12\r")
    check(stack() == [PHONE_VIEW] and not t.clicked.typing, f"added {stack()}")

    # No Enter on a number: that asks Telephone to dial.
    t.click(400, 30, "e", "the entry, to show its numbers")
    check(pane()[1] == 3, f"two numbers: {pane()}")
    t.wheel(1, "d", "the second number")
    t.shot("number-added")
    t.click(770, 150, "re", "Options beside the current row")
    check(stack() == [PHONE_VIEW, PHONE_MENU], f"menu {stack()}")
    t.click(5, 300, "b", "beside the options")
    t.click(30, 150, "b", "Back beside the current row")
    check(t.clicked.app == hmi.TELEPHONE, "back on the dial")


def browser(t):
    t.enter(hmi.BROWSER)
    t.shot("carousel")
    t.click(700, 250, "r", "the card on the right")
    t.click(100, 250, "l", "the card on the left")
    t.click(100, 250, "", "nothing left of the first card")
    t.click(400, 250, "e", "COMAND Online")
    check(t.clicked.presenter.active, "no provider")
    t.keys("e")
    t.click(400, 445, "", "the disabled Edit")
    t.click(90, 445, "de", "Settings")
    t.shot("settings")
    t.click(300, 385, "e", "Provider")
    t.click(500, 90, "", "the disabled provider search")
    t.click(770, 30, "", "provider list has no options")
    t.click(30, 30, "b", "Back from the provider list")
    t.click(200, 445, "de", "Disconnect automatically")
    t.click(700, 390, "de", "15 minutes, one down")
    t.click(770, 200, "b", "beside the settings")
    t.click(280, 445, "re", "www, from the footer's Settings")
    check(t.clicked.typing, "the address field")
    t.click(400, 100, "", "Browser's field is its keyboard's")
    t.wheel(1, "", "and so is the wheel")
    t.keys("b")
    t.click(400, 250, "ue", "the card, up from the footer")
    t.keys("e")
    t.tab(4, "ule", "System, one left of COMAND Online")
    check(t.clicked.app == hmi.SYSTEM, "System")
    t.click(400, 250, "", "System is the window's")


def add(t, name):
    """A contact typed on the speller, which starts on M and keeps its column, then saved."""
    keys, column = "e", "m"
    for char in name.lower():
        step = ord(char) - ord(column)
        keys, column = keys + ("r" if step > 0 else "l") * abs(step) + "e", char
    t.keys(keys)
    t.keys("b")
    t.keys("e")
    t.tick(3000)
    check(name in t.clicked.program.names, f"{name} saved")


def pim(t):
    t.enter(hmi.ADDRESS_BOOK)
    book = lambda: t.clicked.program
    t.click(400, 230, "", "no card in an empty book")
    t.click(100, 445, "le", "Address book, the Import menu without a card")
    t.keys("br")
    t.click(560, 445, "e", "New")
    editor = lambda: book().process.u32(book().view(14) + hmi_hit.FIELD_INDEX)
    t.shot("editor")
    t.click(400, 30, "", "the field being typed")
    t.click(400, 150, "udde", "Company, up from the keyboard")
    check(editor() == 2, f"field {editor()}")
    t.click(400, 200, "", "the Telephone heading")
    t.click(400, 330, "udde", "home mobile")
    check(editor() == 5, f"field {editor()}")
    t.wheel(1, "", "the keyboard keeps the wheel")
    t.keys("d")
    t.click(400, 270, "uuue", "home telephone, from the keyboard's lower row")
    check(editor() == 4, f"field {editor()}")
    t.click(400, 330, "ude", "home mobile again")
    t.keys("u")
    t.wheel(1, "d", "the form turns through fields")
    t.click(785, 100, "u", "the scrollbar above the field")
    t.click(400, 30, "uuue", "First name, the top row once scrolled")
    check(editor() == 1, f"field {editor()}")
    t.tab(2, "b", "Back out of the editor")
    check(not t.clicked.typing and book().stack == [0], "the empty entry closes")
    for name in NAMES:
        add(t, name)
    t.same("eleven contacts")
    cards(t)
    search(t)


def cards(t):
    book = lambda: t.clicked.program
    selected = lambda: book().process.u32(book().view(0) + 0x3294)
    t.shot("cards")
    t.click(770, 333, "ur", "the right arrow")
    first = selected()
    t.click(30, 333, "l", "the left arrow")
    check(selected() == (first - 1) % len(NAMES), "one card back")
    t.click(400, 150, "l", "the card above")
    t.click(400, 390, "r", "the card below")
    t.click(710, 260, "", "the letter index")
    t.wheel(1, "r", "the cards turn horizontally")
    t.click(400, 230, "e", "the card in front")
    t.shot("detail")
    check(book().stack == [0, 4], f"detail {book().stack}")
    t.wheel(1, "d", "the detail turns vertically")
    t.wheel(-1, "u", "and back")
    t.click(770, 30, "re", "its options")
    t.shot("options")
    t.click(700, 200, "", "the disabled Save entry")
    t.click(700, 90, "de", "Details")
    t.keys("e")
    check(book().stack == [0, 4, 10], f"Details leaves the options: {book().stack}")
    t.click(30, 300, "b", "beside both panes")
    t.click(30, 30, "b", "Back")
    check(book().stack == [0], f"book {book().stack}")


def search(t):
    book = lambda: t.clicked.program
    t.click(350, 445, "de", "Search, where Down from a card lands")
    check(book().stack == [], f"search keyboard {book().stack}")
    t.shot("search")
    t.wheel(1, "r", "the letters turn horizontally")
    t.wheel(-1, "l", "and back")
    t.click(18, 385, "lllle", "A, four enabled letters left of M")
    check(book().stack == [5], f"the single match opens {book().stack}")
    t.click(30, 445, "b", "beside the list")
    t.shot("typed")
    t.click(770, 445, "de", "C, straight down from ok")
    t.click(30, 445, "de", "Back, down from the letters")
    check(book().stack == [0], f"book {book().stack}")
    t.click(350, 445, "e", "Search again, where the footer was left")
    t.click(712, 385, "rrrre", "Z")
    t.shot("matches")
    t.click(400, 200, "", "below the three matches")
    t.click(400, 150, "udde", "the third match")
    view = book().view(5)
    match = book().names[book().process.u32(view + 0xEC)]
    check(book().stack == [5, 4] and match == "Zb", f"{match} {book().stack}")
    t.click(30, 30, "b", "Back to the list")
    t.click(400, 90, "uuuuuue", "the second row of the scrolled list")
    match = book().names[book().process.u32(view + 0xEC)]
    check(book().stack == [5, 4] and match == "M", f"{match} {book().stack}")
    t.click(30, 30, "b", "Back")
    t.tab(0, "b", "a pane first")
    t.tab(0, "b", "the search keyboard too")
    check(book().stack == [0], f"book {book().stack}")
    t.keys("uuld")  # to the tabs, one left, back down
    t.tab(4, "urrre", "up lands on the remembered Audio, three left of System")
    check(t.clicked.app == hmi.SYSTEM, "System from the book")


def check_hit(resources, journeys, folder=None):
    t = Twins(resources, folder)
    try:
        t.enter(hmi.ADDRESS_BOOK)
        for router in (t.clicked, t.keyed):
            for app in (hmi.SYSTEM, hmi.TELEPHONE, hmi.BROWSER):
                router.load(app)
        check_programs(t.clicked)
        for journey in journeys:
            journey(t)
        check_programs(t.clicked)
        check_programs(t.keyed)
        print(f"Passed {len(t.hits)} clicks, wheel notches and tab keys against the controller")
        print(f"reading p95 {p95(t.hits):.1f} ms, worst {1000 * max(t.hits):.1f} ms")
    finally:
        t.close()


def main():
    iso = Path(sys.argv[1])
    image = ce.Image(ce.read_iso(iso), iso)
    folder = None
    if "--pictures" in sys.argv:
        folder = Path(tempfile.mkdtemp(prefix="hmi-hit-"))
    start = perf_counter()
    check_hit(Resources(image), (telephone, browser, names, pim), folder)
    for language in ("en", "de"):  # each on an empty book
        check_hit(Resources(image, language), (numbers,), folder)
    print(f"{perf_counter() - start:.1f} s" + (f", pictures in {folder}" if folder else ""))


if __name__ == "__main__":
    main()
