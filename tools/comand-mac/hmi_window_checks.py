"""Telephone, Address Book and Online in the window: its routing offscreen, and their tour.

`check_hmi_window(resources)` drives the real `Controller` and `Display` without showing a
window. The programs' own journeys are in `hmi_checks`; this checks what the window adds.
`capture_hmi(view, shot)` is their part of `--capture`. All names are synthetic.
"""

from datetime import datetime

from av_window_checks import _Pressed, settle
from hmi import ADDRESS_BOOK, BROWSER, SCREENS, TELEPHONE
from hmi_menu import program_for
from machine import GuestError
from menu import Menu
from pim import PHONE_LIST
from process_checks import check_program
from settings_peer_checks import design
from system_menu import SystemMenu
from unit import KEYS

ENTER, BACK, UP, DOWN = KEYS["enter"], 2, KEYS["up"], KEYS["down"]  # the window's Esc is 2
LEFT, RIGHT = KEYS["left"], KEYS["right"]
# The application line's own list of a Tel tab: its other entry.
OTHER_ENTRY = (UP, ENTER, DOWN, ENTER)
# Points of the programs' own drawing: the dial's Name; in PIM's phone list the Options button,
# its menu's Delete and New entry, the category's Continue and the form's number.
NAME, OPTIONS, DELETE_ENTRY, NEW_ENTRY = (140, 330), (770, 30), (600, 100), (600, 330)
CONTINUE, NUMBER = (200, 30), (400, 270)


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND window check failed: {what}")


def typed(text):
    """Characters as the window reports them while `typing`."""
    return tuple(256 + ord(c) for c in text)


def check_hmi_window(resources):
    from display import Display
    from main import Controller

    for journey in (_routes, _names):
        menu = Menu(resources.image)
        view = Display(menu, "en" if resources.language == 1 else "de")
        try:
            view.dialogs.fixed_time = datetime(2013, 6, 26, 8, 53)
            view.dialogs.strict = True
            journey(view, Controller(view))
        finally:
            view.close()
            menu.close()
    print("Passed Telephone, Address Book and Online in the window: tabs, keyboard, notices, reset")


def _stepper(view, ctrl):
    """Window input, a key or an (x, y) click, then the time the loop would give the guests."""

    def step(*keys):
        for key in keys:
            ctrl.key(4, *key) if isinstance(key, tuple) else ctrl.key(key)
            view.screen()
            settle(view.dialogs)
            ctrl.settle()
            view.screen()

    return step


def _names(view, ctrl):
    """Telephone's Name keeps the Tel tab. The ordinary Address Book takes the line."""
    dialogs, menu = view.dialogs, view.menu
    step = _stepper(view, ctrl)

    def shows(app, line, screen=None):
        router = dialogs.hmi.router
        screen = screen or SCREENS[app]
        check(menu.active == 3000 and menu.selected[3000] == line, f"line {menu.selected}")
        check(dialogs.foreground is dialogs.hmi, "the programs are in front")
        check((router.app, router.shown) == (app, screen), f"{router.app} {router.shown:#x}")
        view.screen()  # drawing the window again must not change the program
        check((router.app, router.shown) == (app, screen), "kept")

    def dial():
        shows(TELEPHONE, 3001)

    def name():
        step(NAME)
        shows(ADDRESS_BOOK, 3001, PHONE_LIST)

    def wait(milliseconds):
        dialogs.hmi.tick(milliseconds)
        ctrl.settle()
        view.screen()

    def button(row):
        x, y, w, h, *_ = next(t for t in view.panel_targets if t[6] == row)
        step((x + w // 2, y + h // 2))

    view.screen()
    step(33)
    dial()
    name()
    step(32)  # another tab, and back
    check(menu.active == 2000, "Audio")
    step(33)
    dial()
    name()
    step(33)  # the tab in front leaves the list
    dial()
    name()
    step(BACK)
    dial()

    name()
    step(OPTIONS, NEW_ENTRY, CONTINUE)
    check(dialogs.typing == 2 and len(dialogs.hmi.frames) == 2, "the form with its keyboard")
    step(*typed("Ivo"), NUMBER, *typed("0"), 32)
    check(menu.active == 3000 and dialogs.hmi.active, "no other tab over the keyboard")
    step(ENTER)  # the denial has no buttons
    step(BACK)
    check(len(dialogs.hmi.panel.rows) == 2, "Save?")
    button(0)
    wait(3000)
    book = dialogs.hmi.router.load(ADDRESS_BOOK)
    check(not dialogs.typing and book.names == ["Ivo"], f"saved {book.names}")
    shows(ADDRESS_BOOK, 3001, PHONE_LIST)

    step(OPTIONS, DELETE_ENTRY)
    check(dialogs.hmi.active, "Delete?")
    button(0)
    wait(3000)
    check(not book.names and not dialogs.hmi.active, "deleted")
    step(BACK, BACK)
    dial()

    step(33, DOWN, ENTER)  # the Tel tab's own list, its other entry
    wait(500)
    shows(ADDRESS_BOOK, 3002)
    step(32, 33)
    shows(ADDRESS_BOOK, 3002)
    step(33, UP, ENTER)
    wait(500)
    dial()
    name()
    check_program(book.process)


def _routes(view, ctrl):
    dialogs, menu = view.dialogs, view.menu
    step = _stepper(view, ctrl)

    def wait(milliseconds):
        dialogs.hmi.tick(milliseconds)
        ctrl.settle()
        view.screen()

    def on(base, app=None):
        check(menu.active == base, f"tab {menu.active}, not {base}")
        if app:
            router = dialogs.hmi.router
            check(dialogs.foreground is dialogs.hmi and router.app == app, f"{router.app} in front")
            check(program_for(menu, base) == app, f"line {menu.selected}")
            check(router.program.EXE in view.textures, "the program's frame is drawn")

    view.screen()
    step(33)
    on(3000, TELEPHONE)
    check(not dialogs.hmi.router._programs.keys() - {TELEPHONE}, "only boots what is shown")
    step(*OTHER_ENTRY)
    wait(500)
    on(3000, ADDRESS_BOOK)
    book = dialogs.hmi.router.program
    step(ENTER)  # New
    check(dialogs.typing == 2 and len(dialogs.hmi.frames) == 2, "the keyboard over the book")
    step(32)  # another tab while the keyboard is open
    check(menu.active == 3000 and dialogs.hmi.active and dialogs.panel, "denied by a notice")
    step(ENTER)
    check(not dialogs.hmi.active and dialogs.typing == 2, "and dismissed")
    step(*typed("Moom"), 9, *typed("n"), BACK)  # Mac typing, Delete, and Esc
    check(dialogs.hmi.active and len(dialogs.panel.rows) == 2, "Save?")
    step(ENTER)
    wait(3000)
    check(not dialogs.typing and book.names == ["Moon"], f"saved {book.names}")

    wait(500)
    step(UP, UP, ENTER, ENTER)  # from New to the Tel tab's list, its first entry
    wait(500)
    on(3000, TELEPHONE)
    step(DOWN, ENTER, ENTER, ENTER)  # search for a device
    check(dialogs.hmi.active, "searching")
    step(32)
    check(menu.active == 2000 and dialogs.av_input and dialogs.panel, "the notice stays over Audio")
    step(ENTER)
    wait(500)
    check(not dialogs.hmi.active and menu.active == 2000, "answered from another tab")
    step(33)
    on(3000, TELEPHONE)
    check(not dialogs.hmi.active, "no notice left")

    step(36)
    on(6000, BROWSER)
    step(DOWN, RIGHT, ENTER)  # www
    wait(500)
    check(dialogs.typing == 2 and len(dialogs.hmi.frames) == 2, "the address field")
    step(BACK)

    step(35)
    pressed = _Pressed(step, dialogs)
    pressed.press("left", "left", "left")  # to Settings, where the helper starts
    system = dialogs.foreground
    day = dialogs.hmi.router.load(TELEPHONE).frame
    design(pressed, 2)
    step(33)
    on(3000, TELEPHONE)
    check(dialogs.night and dialogs.hmi.router.program.frame != day, "System's night design")
    step(36, UP, UP, LEFT, ENTER)  # Online's application line asks for System
    check(menu.active == 5000 and dialogs.foreground is system, "the System tab")
    step(33, 36)
    on(6000, BROWSER)
    for unit in dialogs.hmi.router._programs.values():
        check_program(unit.process)
    check_program(system.process)

    # A device reset replaces the programs and empties the book.
    system.notices._reset = True
    step(35)
    check(dialogs.system is not system and not book.process.ptr, "new programs after the reset")
    check(not dialogs.hmi.router.volume.files, "an empty book")
    step(33)
    on(3000, TELEPHONE)

    # A fault stops its program and leaves the others usable.
    dialogs.strict = False

    def fail(*_):
        raise GuestError("simulated fault")

    dialogs.hmi.router.program.key = fail
    step(DOWN)
    check(dialogs.hmi.failed == {TELEPHONE: "simulated fault"}, "reported")
    check(not dialogs.hmi.frames and dialogs.failed.get(SystemMenu) is None, "stopped alone")
    step(36)
    on(6000, BROWSER)
    step(33)
    check(menu.active == 3000 and not dialogs.hmi.frames, "the stopped tab says so")


def capture_hmi(view, shot):
    """The programs' own screens through the window, from the Telephone tab."""
    dialogs = view.dialogs

    def book():
        return dialogs.hmi.router.program

    def wait(milliseconds):
        """A program asks for another's screen, or ends a notice, after a timer of its own."""
        dialogs.hmi.tick(milliseconds)
        dialogs.sync()
        view.screen()

    shot("telephone-menu", DOWN)
    shot("telephone-search", ENTER, ENTER, ENTER)
    shot("telephone-cancelled", ENTER)
    shot("telephone-return", BACK, BACK)
    shot("tel-tab-list", UP, UP, ENTER)
    shot("address-book", DOWN, ENTER)
    wait(500)
    shot("address-book-card")
    check(dialogs.hmi.router.app == ADDRESS_BOOK, "Address Book")
    shot("contact-keyboard", ENTER)
    shot("contact-typed", *(256 + ord(c) for c in "Moon"))
    shot("contact-save", BACK)
    shot("contact-saved", ENTER)
    wait(3000)
    shot("contact-card", UP)
    check(book().names == ["Moon"], "saved contact")
    shot("contact-telephone-item", UP, ENTER, ENTER)
    wait(500)
    shot("telephone-from-book")
    shot("online", 36)
    shot("online-www", DOWN, RIGHT, ENTER)
    wait(500)
    shot("online-address", *(256 + ord(c) for c in "example.invalid"))
    shot("online-no-provider", (770, 385))  # the drawn OK key
    shot("online-return", ENTER)
    # Telephone's Name: PIM's phone list under the Tel tab, with one synthetic entry.
    shot("telephone-name-form", 33, NAME, OPTIONS, NEW_ENTRY, CONTINUE)
    shot("telephone-name-typed", *(256 + ord(c) for c in "Nora"), NUMBER, 256 + ord("0"), BACK, ENTER)
    wait(3000)
    shot("telephone-names", OPTIONS)
    check(dialogs.hmi.router.shown == PHONE_LIST, "Name's list")
