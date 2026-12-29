"""Telephone and PIM together behind `hmi.Router`, offline and without a window.

`check_pim_link(resources)` is the short run: Name and the phone list, deletion from both
programs, Receive by both paths with either program started first, restarts and CarConditioner
resets. All names are synthetic and stay in memory; nothing is paired or sent.
`check_pim_media(resources)` imports the synthetic vCard of `media.Removable` from the SD card
and the USB stick with each program, and takes them out.
`python3 -B pim_link_checks.py ISO` adds to the first PNGs of the checked screens in a new
temporary folder, the budgets' workloads and the heap after a press mix. `--media` after the ISO
does the same for the second, which takes some minutes.
"""

import sys
import tempfile
from contextlib import closing
from pathlib import Path
from time import perf_counter, process_time

import ce
import hmi
import media as removable
import pim_link
from av_checks import p95
from ccn import CarConditioner
from hmi_checks import START, Drive, check_programs
from hmi_keys import type_key
from media import ROOTS, SD, USB, VCARD, Removable
from media_checks import footprint
from menu import ALL_SOURCES, line_status
from pim import PHONE_CATEGORY, PHONE_DETAILS, PHONE_EDITOR, PHONE_MENU, PHONE_VIEW
from process import Process
from process_checks import check
from resources import Resources
from unit import KEYS
from volume import Volume

# PIM's notices: the question of its book's editor and of the phone form, saved, delete.
SAVE_ENTRY, SAVE_NUMBER, SAVED, DELETE_ONE = 0xC0E, 0xC05, 0xC07, 0xC62
DELETE_INTERNAL, DELETE_ALL, DELETING, DELETED = 0x965, 0x961, 0x947, 0x912  # Telephone's
DELETE_IMPORTED = 0x95E
# PIM's and Telephone's notices for a finished import and for one with nothing chosen.
IMPORTED, NOTHING_CHOSEN = {False: 0xC1E, True: 0x90F}, {False: 0xC6B, True: 0x976}
RECEIVING, OFF = 100, 0xFFFFFFFE  # PIM's receive state
TELEPHONE_DIALOG = 0x1E0C6C
# Telephone's dialogs: the dial's contacts menu, its Import and Delete menus and its Receive
# screen. PIM's views: the book's Import menu, and the menu of the phone list.
CONTACTS_MENU, IMPORT_MENU, DELETE_MENU, TELEPHONE_RECEIVE = 1, 2, 3, 21
BOOK_IMPORT_MENU = 16
# Telephone's dialogs (True) and PIM's views: the import menu, the medium's folders and the
# question whether to overwrite or add to what was imported before.
IMPORT = {True: (IMPORT_MENU, 4, 5), False: (BOOK_IMPORT_MENU, 18, 9)}
KEY_NAMES = {"U": "up", "D": "down", "L": "left", "R": "right", "E": "enter", "B": "back"}


class Run(Drive):
    """Keys as letters (Up, Down, Left, Right, Enter, Back), with the screens they should reach."""

    def __init__(self, router, folder=None):
        super().__init__(router, folder)
        self.asked = []  # (code, info, arg) of what one program sent the other
        passing = router._link._pass

        def watched(message, *args):
            self.asked.append((message.code, message.info, message.arg))
            return passing(message, *args)

        router._link._pass = watched

    def play(self, keys, then=0):
        self.press(*(KEY_NAMES[key] for key in keys))
        if then:
            self.router.tick(then)

    def shot(self, name):
        if self.folder:
            super().shot(name)

    @property
    def book(self):
        return self.router._programs[hmi.ADDRESS_BOOK]

    @property
    def phone(self):
        return self.router._programs[hmi.TELEPHONE]

    def codes(self):
        """What was sent since the last call, by number."""
        codes, self.asked = [code for code, _, _ in self.asked], []
        return codes

    def notice(self, tag, default=None):
        presenter = self.router.presenter
        open_tag = presenter.controls.tag if presenter.active else None
        check(open_tag == tag, f"notice {tag:#x}, not {open_tag and hex(open_tag)}")
        if default is not None:
            check(presenter.controls.cursor == default, f"notice {tag:#x} opens on {default}")

    def add(self, name, number, keys="E"):
        """A new entry through CarConditioner's keyboard, in the book's editor or the phone
        list's form. `keys` open it, by default from the book's focused New."""
        phone = self.router.shown == hmi.PHONE_LIST
        self.play(keys)
        check(self.router.typing, "New opens a form and the keyboard")
        for letter in name:
            check(type_key(self.router, letter), f"typed {letter!r}")
        if number:
            self.play("UDDE" if phone else "UDDDE")
            check(type_key(self.router, "0"), "typed the number")
        self.play("B")
        self.notice(SAVE_NUMBER if phone else SAVE_ENTRY, 0)
        self.play("E", 100)
        self.notice(SAVED)
        self.router.tick(3000)
        check(not self.router.typing and name in self.book.names, f"{name} saved")

    # --- what Telephone knows ---

    def counts(self):
        """Entries with a number, and all of PIM's own, as Telephone counted them."""
        t = self.phone
        return t.process.u32(t.manager + 0x1D4), t.process.u32(t.manager + 0x1E0)

    def view(self):
        """The named address-book memory as Telephone sees it."""
        p = self.phone.process
        mapping = p.objects[p.named[pim_link.BOOK_MAP]]
        return p.read(mapping.address, mapping.size) if mapping.address else bytes(mapping.data)

    def fresh(self, *names):
        """Telephone has PIM's memory, byte for byte, and counts what PIM holds."""
        p = self.book.process
        source = p.objects[p.named[pim_link.BOOK_MAP]]
        view = self.view()
        check(view == p.read(source.address, source.size), "Telephone's copy of the book is stale")
        check(sorted(self.book.names) == sorted(names), f"book {self.book.names}")
        check(self.counts() == (len(self.book.records), len(names)), f"counts {self.counts()}")
        check(all(name.encode("utf-16le") in view for name in names), "names reach Telephone")

    # --- import ---

    def open_import(self, from_telephone):
        """The program's import menu, from its first screen: the enabled rows."""
        self.router.enter(hmi.TELEPHONE if from_telephone else hmi.ADDRESS_BOOK)
        self.router.tick(500)
        self.play("DEDE" if from_telephone else "LEE")
        return self.options(IMPORT[from_telephone][0])

    def folders(self, from_telephone):
        """From the import menu, the selected medium's folders."""
        self.play("E", 500)
        check(self.options(IMPORT[from_telephone][1]) == [0, 1], "Continue and All folders")

    def confirm(self, from_telephone):
        """Press Enter on what starts the import and wait for the guest's success notice,
        which gives its own count."""
        done = IMPORTED[from_telephone]
        presenter = self.router.presenter
        self.router.key(KEYS["enter"])
        for _ in range(20):
            if presenter.active and presenter.controls.tag == done:
                break
            self.router.tick(100)
        self.notice(done)
        message = presenter.message
        check("%s" not in message and message.split()[0] == "1", f"the count in {message!r}")

    def done(self):
        self.router.tick(3500)
        check(not self.router.presenter.active and self.book.stack == [0], "the import ends")

    # --- menus ---

    def options(self, index):
        """The enabled items of a menu: Telephone's dialog, or PIM's view of that number."""
        if self.router.app == hmi.TELEPHONE:
            p, menu = self.phone.process, self.dialog(index) - 0x338
        elif self.router.shown == hmi.PHONE_LIST:
            p, menu = self.book.process, self.book.phone_view(index) + 60
        else:
            p, menu = self.book.process, self.book.view(index) + 60
        row = p.u32(p.u32(menu + 0x8C))
        return [p.u32(p.u32(row + 0x4C) + 4 * i) for i in range(p.u32(row + 0x54))]

    def dialog(self, index):
        p = self.phone.process
        control = p.u32(self.phone.manager + 0x1B8)
        check(p.u32(control) == TELEPHONE_DIALOG, "Telephone control")
        return p.u32(p.u32(control + 0xC1C) + 4 * index)


# --- journeys ---


def name_and_delete(run):
    """Name starts PIM; its list adds, shows and deletes an entry that Telephone then knows."""
    router = run.router
    router.load(hmi.SYSTEM)
    router.enter(hmi.TELEPHONE)
    check(hmi.ADDRESS_BOOK not in router._programs, "PIM waits until it is asked")
    run.play("E")
    check(router.app == hmi.ADDRESS_BOOK and router.shown == hmi.PHONE_LIST, "Name shows PIM")
    check(run.book.phone_stack == [PHONE_VIEW] and run.book.stack == [0], "the phone list")
    check(router.crossings["request 24"] == 1, "one Name request")
    run.shot("names-empty")
    run.play("E")
    check(run.book.phone_stack == [PHONE_VIEW, PHONE_MENU], "the list's menu")
    check(run.options(PHONE_MENU) == [5], "only New in an empty list")
    run.shot("names-empty-menu")
    run.play("EE", 100)
    check(
        run.book.phone_stack == [PHONE_VIEW, PHONE_MENU, PHONE_CATEGORY, PHONE_EDITOR],
        "New leads through the category to the form",
    )
    run.add("Éva", True, keys="")
    run.fresh("Éva")
    check(run.book.phone_stack == [PHONE_VIEW] and len(run.book.records) == 1, "in the phone list")
    run.shot("names-saved")
    run.codes()
    run.play("B")
    check(router.app == hmi.TELEPHONE and router.shown == hmi.DIAL, "Back shows the dial")

    run.play("UEDE", 500)  # Telephone's own Address book item: PIM's ordinary book
    check(router.shown == hmi.BOOK and run.book.stack == [0], "the ordinary book")
    check(run.book.names == ["Éva"], "has the entry")
    run.shot("book-from-telephone")
    run.play("BUEE", 500)
    check(router.app == hmi.TELEPHONE, "and back to Telephone")
    run.play("E")
    check(router.shown == hmi.PHONE_LIST and run.book.phone_stack == [PHONE_VIEW], "Name again")
    run.play("RE")
    # Details, Delete, Add number, Speed dial and New; Save is for a received card.
    check(run.options(PHONE_MENU) == [0, 1, 3, 4, 5], "the entry's menu")
    run.shot("names-menu")
    run.play("E", 100)
    check(run.book.phone_stack == [PHONE_VIEW, PHONE_MENU, PHONE_DETAILS], "details")
    run.shot("names-details")
    files = {name: bytes(data) for name, data in router.volume.files.items()}
    run.play("BEDE", 100)
    run.notice(DELETE_ONE, 1)
    run.shot("names-delete")
    for answer in ("B", "E"):  # Back, then the default No; the menu stays on Delete
        run.play(answer, 100)
        check(not router.presenter.active and run.book.names == ["Éva"], "kept")
        check(len(run.book.records) == 1, "in both lists")
        check(run.book.phone_stack == [PHONE_VIEW, PHONE_MENU], "the menu stays")
        now = {name: bytes(data) for name, data in router.volume.files.items()}
        check(files == now, "nothing written")
        run.play("E", 100)
        run.notice(DELETE_ONE, 1)
    run.play("LE", 100)
    check(not run.book.names and not run.book.records, "Yes removes it from both lists")
    run.router.tick(3000)
    run.fresh()
    run.play("B" * len(run.book.phone_stack))
    check(router.app == hmi.TELEPHONE, "Back from the empty list")


def two_entries(run):
    """In PIM's book: a name with a number and one without."""
    router = run.router
    router.enter(hmi.ADDRESS_BOOK)
    router.tick(500)
    run.add("Жук", False)
    run.add("Ivo", True)
    run.fresh("Жук", "Ivo")
    check(run.counts() == (1, 2), f"one of two has a number: {run.counts()}")


def telephone_deletion(run, category, tag, argument):
    """The dial's Delete contacts. Cancel and Back change nothing; Yes empties the book."""
    router = run.router
    router.enter(hmi.TELEPHONE)
    router.tick(500)
    run.codes()
    run.play("DE")
    check(run.options(CONTACTS_MENU) == [0, 1, 2], "Delete is enabled")
    run.play("DDE")
    check(run.options(DELETE_MENU) == [0, 3], "Internal and All")
    before = run.view()
    for back in (True, False):
        run.play("D" * category + "E")
        run.notice(tag, 1)
        run.shot(f"delete-{tag:#x}")
        run.play("B" if back else "E", 100)  # No
        check(not router.presenter.active and run.view() == before, "kept")
        check(302 not in run.codes(), "nothing was asked of PIM")
        check(run.counts() == (1, 2), "counts kept")
        run.play("U" * category)
    run.play("D" * category + "E")
    run.notice(tag, 1)
    run.play("LE")
    check([a[2] for a in run.asked if a[0] == 302] == [argument], f"asked {run.asked}")
    check(run.codes().count(53) == 2, "PIM reports the removal")
    run.notice(DELETING)
    run.shot("deleting")
    router.tick(1050)
    run.notice(DELETED)
    router.tick(3500)
    check(not router.presenter.active, "done")
    run.fresh()
    run.play("E")
    check(run.options(CONTACTS_MENU) == [0, 1], "Delete is disabled")
    run.play("BB")


def delete_both_ways(run):
    run.router.load(hmi.SYSTEM)
    run.router.load(hmi.TELEPHONE)
    for category, tag, argument in ((0, DELETE_INTERNAL, 1), (1, DELETE_ALL, 5)):
        two_entries(run)
        telephone_deletion(run, category, tag, argument)


def receive(run, from_telephone):
    """An empty Receive screen: ready, nothing received, and Back shuts it down."""
    router = run.router
    rows = run.open_import(from_telephone)
    check(rows == [1], f"only Receive: {rows}")
    run.codes()
    run.play("E", 450)
    ready = run.book.process.u32(run.book.handler + 0x2A0)
    check(ready == RECEIVING, f"Telephone reported ready, not {ready:#x}")
    if from_telephone:
        p = run.phone.process
        check(p.u32(run.dialog(TELEPHONE_RECEIVE) + 0x3264) == 1, "Telephone's receive screen")
        check(run.codes() == [300, 172, 184], "Telephone asks PIM to receive")
    else:
        check(run.book.stack == [0, 6, 16, 8], f"PIM's receive screen {run.book.stack}")
        check(run.codes() == [402, 400, 300, 172, 184], "PIM asks Telephone, which asks back")
    run.shot("receive-telephone" if from_telephone else "receive-pim")
    run.play("B", 600)
    expected = [181, 301, 173, 184]
    sent = run.codes()
    check(sent == (expected if from_telephone else [403, *expected]), f"Back sends {sent}")
    check(run.book.process.u32(run.book.handler + 0x2A0) == OFF, "the receiver shut down")
    check(run.book.ready_book and not run.book.names and not router.presenter.active, "no data")
    router.enter(hmi.TELEPHONE)
    run.play("BB")


def telephone_first(run):
    """PIM starts on the first Name, after which Receive works from both programs."""
    router = run.router
    router.load(hmi.SYSTEM)
    router.enter(hmi.TELEPHONE)
    check(hmi.ADDRESS_BOOK not in router._programs and not router.crossings, "PIM not started")
    router.tick(1000)
    check(hmi.ADDRESS_BOOK not in router._programs, "nor by time")
    run.play("EB")
    check(router.app == hmi.TELEPHONE, "Name and Back")
    receive(run, True)
    receive(run, False)


def pim_first(run):
    """PIM alone greys Receive; a Telephone started later gets the book and enables it."""
    router = run.router
    router.load(hmi.SYSTEM)
    router.enter(hmi.ADDRESS_BOOK)
    router.tick(500)
    run.add("Zoë", False)
    router.load(hmi.TELEPHONE)
    check(router.crossings["subscription"] == 1 and router.crossings["publication"], "subscribed")
    run.fresh("Zoë")
    router.enter(hmi.TELEPHONE)
    router.enter(hmi.ADDRESS_BOOK)
    run.fresh("Zoë")


def receive_pim_first(run):
    router = run.router
    router.load(hmi.SYSTEM)
    router.enter(hmi.ADDRESS_BOOK)
    router.load(hmi.TELEPHONE)
    receive(run, False)
    receive(run, True)


def restarts(resources, folder):
    """A new router on the same storage: Telephone has PIM's book without a visit to PIM."""
    with closing(hmi.Router(resources, now=START)) as router:
        run = Run(router, folder)
        pim_first(run)
        saved = router.volume, router.sectors
    with closing(hmi.Router(resources, now=START, volume=saved[0], sectors=saved[1])) as router:
        run = Run(router, folder)
        router.load(hmi.SYSTEM)
        router.enter(hmi.TELEPHONE)
        check(hmi.ADDRESS_BOOK in router._programs, "a saved book starts PIM with Telephone")
        run.fresh("Zoë")
        router.tick(500)
        run.shot("restored")
        run.play("DE")
        check(run.options(CONTACTS_MENU) == [0, 1, 2], "Delete is enabled at once")
        run.play("DDEE")
        run.notice(DELETE_INTERNAL, 1)
        run.play("LE")
        router.tick(5000)
        run.fresh()
        check_programs(router)
        saved = router.volume, router.sectors
    with closing(hmi.Router(resources, now=START, volume=saved[0], sectors=saved[1])) as router:
        run = Run(router, folder)
        router.enter(hmi.TELEPHONE)
        run.fresh()
        check_programs(router)


def unsubscribe(run):
    """PIM stops publishing to an observer that left, and starts again when it returns."""
    router = run.router
    router.load(hmi.SYSTEM)
    link, kept = router._link, []
    subscribe = link._subscribe

    def watched(book, message):
        kept.append(message)
        subscribe(book, message)

    link._subscribe = watched
    router.load(hmi.TELEPHONE)
    router.enter(hmi.ADDRESS_BOOK)
    (message,) = kept
    subscribe(run.book, message._replace(payload=message.payload[:-1] + b"\0"))
    before = router.crossings["publication"]
    run.add("Ann", False)
    check(router.crossings["publication"] == before and run.counts() == (0, 0), "left")
    subscribe(run.book, message)
    router.tick(100)
    check(router.crossings["publication"] > before, "publishes again")
    run.fresh("Ann")


def teardown(resources):
    """Closing a router drops what was waiting, and the router works again from scratch."""
    router = hmi.Router(resources, now=START)
    with closing(router):
        router.enter(hmi.TELEPHONE)
        check(len(router.phone.pim.queue) == 1, "the subscription waits for PIM")
        router.close()
        check(not router.shown and not router._link._queues, "closed")
        run = Run(router)
        router.enter(hmi.TELEPHONE)
        run.play("E")
        check(router.shown == hmi.PHONE_LIST and router.crossings["subscription"] == 1, "once")
        run.fresh()
        check_programs(router)


class Conditioner:
    """The window's side of `system`: it can replace the CarConditioner, as after its reset."""

    def __init__(self, resources):
        self.resources, self.unit = resources, None

    def __call__(self, notices):
        if not self.unit:
            self.unit = CarConditioner(
                self.resources.image, self.resources, True, START, self.resources.language,
                line_status=line_status(), notices=notices,
            )  # fmt: skip
        return self.unit

    def reset(self):
        if self.unit:
            self.unit.close()
            self.unit = None


def conditioner_reset(resources, folder):
    """A new CarConditioner under running programs, then a reset that discards everything."""
    system = Conditioner(resources)
    try:
        with closing(hmi.Router(resources, system=system, now=START)) as router:
            run = Run(router, folder)
            router.load(hmi.SYSTEM)
            router.enter(hmi.TELEPHONE)
            run.play("EE")
            run.add("Éva", True, keys="EE")
            system.reset()
            router.enter(hmi.ADDRESS_BOOK)
            run.add("Жук", False)  # typed on the new CarConditioner
            run.fresh("Éva", "Жук")
            telephone_deletion(run, 1, DELETE_ALL, 5)
        system.reset()
        # A factory reset closes the programs and discards what they saved.
        with closing(hmi.Router(resources, system=system, now=START, volume=Volume())) as router:
            run = Run(router, folder)
            router.load(hmi.SYSTEM)
            router.enter(hmi.TELEPHONE)
            run.play("E")
            check(router.shown == hmi.PHONE_LIST and not run.book.names, "both start empty")
            run.fresh()
            run.play("B")
            check(router.app == hmi.TELEPHONE, "and go on working")
    finally:
        system.reset()


def check_pim_link(resources, folder=None):
    for journeys in (
        (name_and_delete,),
        (delete_both_ways,),
        (telephone_first,),
        (receive_pim_first,),
        (unsubscribe,),
    ):
        with closing(hmi.Router(resources, now=START)) as router:
            run = Run(router, folder)
            for journey in journeys:
                journey(run)
                check_programs(router)
    restarts(resources, folder)
    conditioner_reset(resources, folder)
    teardown(resources)
    print("Passed Telephone and PIM together")


# --- removable media ---


def media_router(resources, media, kind, **saved):
    """A router with the card slots, and a USB socket only for a journey with the stick."""
    status = line_status(ALL_SOURCES) if kind == USB else None
    return hmi.Router(resources, now=START, line_status=status, media=media, **saved)


def check_copy(run):
    """Telephone's copies of what PIM shares about the media are PIM's."""
    pim, phone = run.book.process, run.phone.process
    for name in pim_link.MEDIA_MAPS:
        if name in pim.named:
            source = pim.objects[pim.named[name]]
            view = phone.objects[phone.named[name]]
            copy = phone.read(view.address, view.size) if view.address else bytes(view.data)
            check(pim.read(source.address, source.size) == copy, f"Telephone's {name} is stale")


def check_sources(media, kind):
    root = ROOTS[kind]
    check(media.volumes[kind].files[root + "\\sample.vcf"] == VCARD, "the vCard is unchanged")


def import_journey(resources, folder, kind, from_telephone):
    """Import a card or stick with one program, with nothing checked, then again, then take it
    out on the folder screen. A restart without it keeps what was imported."""
    media = Removable()
    receive = [2] if kind == USB else [1]  # the rows: card, stick if there is a socket, Receive
    rows = [1, 2] if kind == USB else [0, 1]
    menu, _, choice = IMPORT[from_telephone]
    label = f"{'usb' if kind == USB else 'sd'}-{'telephone' if from_telephone else 'pim'}"
    with closing(media_router(resources, media, kind)) as router:
        run = Run(router, folder)
        router.load(hmi.SYSTEM)
        router.enter(hmi.TELEPHONE)
        router.tick(500)
        check(hmi.ADDRESS_BOOK not in router._programs, "PIM waits for a medium")
        media.set(kind, True)
        router.tick(500)
        check(hmi.ADDRESS_BOOK in router._programs, "PIM starts for the medium")
        check(run.open_import(from_telephone) == rows, "the medium and Receive")

        run.folders(from_telephone)
        run.codes()
        run.play("E")
        run.notice(NOTHING_CHOSEN[from_telephone])
        run.play("E", 100)
        check(not router.presenter.active and not run.book.names, "nothing chosen, nothing in")
        check(not run.codes() and not run.book.records, "and nothing asked")

        run.open_import(from_telephone)  # the program has closed its import menus
        run.folders(from_telephone)
        run.codes()
        run.play("DEU", 100)  # All folders, back on Continue
        run.confirm(from_telephone)
        run.shot(f"{label}-imported")
        sent = [300, 172, 174, 173] if from_telephone else [172, 173]
        codes = run.codes()
        check(codes == sent, f"the transfer is {codes}")
        run.done()
        run.fresh("Synthetic")
        check(len(run.book.records) == 1, "one entry with the number")
        check_copy(run)
        check_sources(media, kind)

        for keys, names in (("E", 1), ("DE", 2)):  # Overwrite, then Add
            run.open_import(from_telephone)
            run.folders(from_telephone)
            run.play("DEUE")
            check(not router.presenter.active and run.options(choice) == [0, 1], "asked first")
            run.shot(f"{label}-choice")
            run.play(keys[:-1])
            run.confirm(from_telephone)
            run.done()
            run.fresh(*["Synthetic"] * names)
        check_sources(media, kind)

        run.open_import(from_telephone)
        run.folders(from_telephone)
        run.codes()
        media.set(kind, False)
        router.tick(500)
        check(not router.presenter.active and run.options(menu) == receive, "back to the menu")
        if not from_telephone:
            check(run.book.stack == [0, 6, 16], f"the folders are gone: {run.book.stack}")
        check(not run.codes(), "nothing was transferred")
        run.shot(f"{label}-removed")
        run.play("BBB")
        check_copy(run)
        run.fresh("Synthetic", "Synthetic")
        check_programs(router)
        return {"volume": router.volume, "sectors": router.sectors}


def restart_without_media(resources, folder, kind, saved, delete):
    """The same database behind empty slots. `delete` removes the imported category."""
    names = ["Synthetic"] * 2
    with closing(media_router(resources, Removable(), kind, **saved)) as router:
        run = Run(router, folder)
        router.load(hmi.SYSTEM)
        router.enter(hmi.TELEPHONE)
        run.fresh(*names)
        check(run.open_import(True) == ([2] if kind == USB else [1]), "only Receive")
        run.play("BB")
        if delete:
            delete_imported(run)
            names = []
        check_programs(router)
    with closing(media_router(resources, Removable(), kind, **saved)) as router:
        run = Run(router, folder)
        router.load(hmi.SYSTEM)
        router.enter(hmi.TELEPHONE)
        run.fresh(*names)
        check_programs(router)


def delete_imported(run):
    """The dial's Delete contacts, for the imported entries: No keeps them, Yes removes."""
    router = run.router
    router.enter(hmi.TELEPHONE)
    router.tick(500)
    run.play("DEDDE")
    check(run.options(DELETE_MENU) == [1, 3], "Imported and All")
    run.codes()
    run.play("E")
    run.notice(DELETE_IMPORTED, 1)
    run.play("E", 100)  # No
    check(302 not in run.codes() and run.counts() == (2, 2), "kept")
    run.play("E")
    run.notice(DELETE_IMPORTED, 1)
    run.play("LE")
    check([a[2] for a in run.asked if a[0] == 302] == [3], f"asked {run.asked}")
    run.notice(DELETING)
    router.tick(1050)
    run.notice(DELETED)
    router.tick(3500)
    run.fresh()


def both_media(resources, folder, first):
    """A card and a stick in before anything runs, and either program started first: PIM scans
    both, and each program imports."""
    media = Removable()
    media.set(SD, True)
    media.set(USB, True)
    with closing(media_router(resources, media, USB)) as router:
        run = Run(router, folder)
        router.load(hmi.SYSTEM)
        router.enter(first)
        check(hmi.ADDRESS_BOOK in router._programs, "PIM starts for media already in")
        router.tick(500)
        for from_telephone, keys in ((False, ""), (True, "D")):  # the card, then the stick
            rows = run.open_import(from_telephone)
            # PIM greys Receive until it has heard from a Telephone.
            expected = [0, 1, 2] if router.phone else [0, 1]
            check(rows == expected, f"card, stick and Receive: {rows}")
            run.play(keys)
            run.folders(from_telephone)
            run.play("DEUE" if from_telephone else "DEU")  # the second import asks first
            run.confirm(from_telephone)
            run.done()
            check(run.book.names == ["Synthetic"], f"imported {run.book.names}")
            if router.phone:
                run.fresh("Synthetic")
                check_copy(run)
        for kind in SD, USB:
            check_sources(media, kind)
        check_programs(router)


def check_pim_media(resources, folder=None):
    for kind in SD, USB:
        for from_telephone in (False, True):
            saved = import_journey(resources, folder, kind, from_telephone)
            delete = kind == SD and not from_telephone
            restart_without_media(resources, folder, kind, saved, delete)
    for first in hmi.TELEPHONE, hmi.ADDRESS_BOOK:
        both_media(resources, folder, first)
    print("Passed import from SD and USB with Telephone and PIM")


# --- budgets ---


class Samples:
    """Wall and process CPU time of each measured step."""

    def __init__(self):
        self.wall, self.cpu = [], []

    def time(self, act, *args):
        wall, cpu = perf_counter(), process_time()
        result = act(*args)
        self.wall.append(perf_counter() - wall)
        self.cpu.append(process_time() - cpu)
        return result

    def report(self, name, budget, value=p95):
        kind = "max" if value is max else "p95"
        wall, cpu = (value(times) for times in (self.wall, self.cpu))
        if value is max:
            wall, cpu = 1000 * wall, 1000 * cpu
        print(
            f"{name:34} n={len(self.wall):3} {kind} wall {wall:7.1f} ms, cpu {cpu:7.1f} ms,"
            f" budget {budget} ms{'' if wall <= budget else ' MISSED'}"
        )


def alternate(samples, router):
    """120 presses of Down and Up, which end where they began."""
    for _ in range(3):
        for i in range(40):
            samples.time(router.key, KEYS["down" if i % 2 == 0 else "up"])


def heaps(run):
    """What each guest has taken: heap bytes, handles and the end of its mappings."""
    programs = (run.phone, run.book, run.router.presenter.controls)
    return [(x.process.heap_used, len(x.process.objects), x.process.mapping_top) for x in programs]


def check_growth(before, run):
    for name, a, b in zip(("Telephone", "PIM", "notices"), before, heaps(run)):
        growth, handles, mapped = (after - start for start, after in zip(a, b))
        print(f"{name}: heap {growth:+} B, handles {handles:+}, mappings {mapped:+} B")
        check(growth <= 64 << 10 and handles <= 0 and not mapped, f"{name} grows")


def measure(resources):
    dial, menu, listed, menu_listed, idle = (Samples() for _ in range(5))
    cold, names, opens, confirms, copies = (Samples() for _ in range(5))

    share = pim_link.Link._share
    pim_link.Link._share = lambda *args: copies.time(share, *args)
    try:
        for _ in range(5):
            with closing(hmi.Router(resources, now=START)) as router:
                router.load(hmi.SYSTEM)
                router.enter(hmi.TELEPHONE)
                cold.time(router.key, KEYS["enter"])
                check(router.shown == hmi.PHONE_LIST, "Name")
        with closing(hmi.Router(resources, now=START)) as router:
            run = Run(router)
            router.load(hmi.SYSTEM)
            router.enter(hmi.TELEPHONE)
            run.play("EB")
            for _ in range(20):
                names.time(router.key, KEYS["enter"])
                check(router.shown == hmi.PHONE_LIST, "Name")
                names.time(router.key, KEYS["back"])
                check(router.shown == hmi.DIAL, "Back")
            alternate(dial, router)
            run.play("DE")  # the dial's contacts menu
            alternate(menu, router)
            run.play("BB")
            router.enter(hmi.ADDRESS_BOOK)
            router.tick(500)
            run.add("Éva", True)
            run.add("Ivo", True)
            router.enter(hmi.TELEPHONE)
            router.tick(500)
            run.play("E")
            check(router.shown == hmi.PHONE_LIST and len(run.book.records) == 2, "two to move over")
            alternate(listed, router)
            for _ in range(200):
                idle.time(router.tick, 250)
            run.play("RE")  # its menu
            alternate(menu_listed, router)
            run.play("BB")
            saved = {name: bytes(data) for name, data in router.volume.files.items()}
            folders, sectors = set(router.volume.folders), dict(router.sectors)
            check_programs(router)

        for i in range(20):  # each on a copy of what the guest saved
            volume = Volume()
            volume.files = {name: bytearray(data) for name, data in saved.items()}
            volume.folders = set(folders)
            copy = {app: bytearray(data) for app, data in sectors.items()}
            with closing(hmi.Router(resources, now=START, volume=volume, sectors=copy)) as router:
                run = Run(router)
                router.load(hmi.SYSTEM)
                router.enter(hmi.TELEPHONE)
                run.play("DEDDE" + "D" * (i % 2) + "E")
                run.play("L")
                confirms.time(router.key, KEYS["enter"])
                router.tick(5000)
                run.fresh()

        for first in (hmi.TELEPHONE, hmi.ADDRESS_BOOK):
            with closing(hmi.Router(resources, now=START)) as router:
                run = Run(router)
                router.load(hmi.SYSTEM)
                router.enter(first)
                router.load(hmi.ADDRESS_BOOK)
                router.load(hmi.TELEPHONE)
                for i in range(10):
                    from_telephone = bool(i % 2)
                    router.enter(hmi.TELEPHONE if from_telephone else hmi.ADDRESS_BOOK)
                    router.tick(500)
                    run.play("DEDE" if from_telephone else "LEE")
                    opens.time(router.key, KEYS["enter"])
                    router.tick(450)
                    run.play("B", 600)
                    router.enter(hmi.TELEPHONE)
                    run.play("BB")
                check_programs(router)
    finally:
        pim_link.Link._share = share

    dial.report("key on Telephone's dial", 50)
    menu.report("key in Telephone's menu", 50)
    listed.report("key in PIM's phone list", 50)
    menu_listed.report("key in the phone list's menu", 50)
    idle.report("idle tick of 250 ms", 4)
    idle.report("CPU of an idle tick", 16, max)
    cold.report("first Name, PIM not running", 2500, max)
    names.report("Name or Back, PIM running", 300)
    opens.report("open Receive", 500)
    confirms.report("confirm a deletion", 400)
    copies.report("copy the book's memory", 5)


def endurance(resources):
    """500 presses over Name, the phone list, deletion questions and Receive."""
    with closing(hmi.Router(resources, now=START)) as router:
        run = Run(router)
        router.load(hmi.SYSTEM)
        router.enter(hmi.TELEPHONE)
        run.play("EE")
        run.add("Éva", True, keys="EE")
        run.play("B")
        presses = 0

        def round_trip():
            nonlocal presses
            for keys, then in (
                ("E", 100),  # Name
                ("REDE", 100),  # Details, or the menu's next item
                ("B" * 2, 100),
                ("DEDDEEE", 100),  # Delete contacts, Internal, No
                ("BBB", 500),
                ("DEDE", 100),  # Receive
                ("E", 450),
                ("B", 600),
                ("BBB", 500),
            ):
                run.play(keys, then)
                presses += len(keys)
                for _ in range(3):
                    if router.app == hmi.TELEPHONE or not keys.startswith("BB"):
                        break
                    run.play("B")
                    presses += 1

        for _ in range(3):
            round_trip()
        before, presses = heaps(run), 0
        while presses < 500:
            round_trip()
        check_growth(before, run)
        print(f"{presses} presses, {router.crossings['publication']} publications")
        check_programs(router)


class Timers:
    """Time the link's messages apart from the guests' runs and from the copies of memory."""

    def __init__(self):
        self.relays, self.books, self.windows = Samples(), Samples(), Samples()
        self.guest = self.guest_cpu = self.copied = 0.0
        self._depth, self._saved = 0, []

    def __enter__(self):
        for name in ("run", "call"):
            self._wrap(Process, name, self._guest)
        for name in ("map", "release"):
            self._wrap(removable.PhysicalBank, name, self._copy(self.windows))
        self._wrap(pim_link.Link, "_share", self._copy(self.books))
        self._wrap(pim_link.Link, "step", self._relay)
        return self

    def __exit__(self, *_):
        for owner, name, method in reversed(self._saved):
            setattr(owner, name, method)

    def _wrap(self, owner, name, wrapper):
        method = getattr(owner, name)
        self._saved.append((owner, name, method))
        setattr(owner, name, lambda *args, **options: wrapper(method, args, options))

    def _guest(self, method, args, options):
        if self._depth:
            return method(*args, **options)
        self._depth, start, used = 1, perf_counter(), process_time()
        try:
            return method(*args, **options)
        finally:
            self._depth = 0
            self.guest += perf_counter() - start
            self.guest_cpu += process_time() - used

    def _copy(self, samples):
        def copy(method, args, options):
            before = perf_counter()
            result = samples.time(method, *args)
            self.copied += perf_counter() - before
            return result

        return copy

    def _relay(self, method, args, options):
        wall, cpu, copied = perf_counter(), process_time(), self.copied
        guest, guest_cpu = self.guest, self.guest_cpu
        moved = method(*args)
        if moved:  # the copies, timed apart, are taken out of the wall time only
            host = perf_counter() - wall - (self.guest - guest) - (self.copied - copied)
            self.relays.wall.append(max(host, 0))
            self.relays.cpu.append(max(process_time() - cpu - (self.guest_cpu - guest_cpu), 0))
        return moved


def measure_media(resources):
    def toggle(media, kind, router):
        media.toggle(kind)
        router.tick(0)

    idle, toggles = Samples(), Samples()
    presses = {False: Samples(), True: Samples()}  # in PIM's screens and in Telephone's
    confirms = {}
    with Timers() as timers:
        for kind in SD, USB:
            for from_telephone in (False, True):
                program = "Telephone" if from_telephone else "PIM"
                label = f"{'USB' if kind == USB else 'SD'}, {program}"
                samples = confirms[label] = Samples()
                media = Removable()
                with closing(media_router(resources, media, kind)) as router:
                    run = Run(router)
                    router.load(hmi.SYSTEM)
                    router.enter(hmi.TELEPHONE)
                    media.set(kind, True)
                    router.tick(500)
                    for i in range(10):  # the first imports, the rest overwrite
                        run.open_import(from_telephone)
                        run.folders(from_telephone)
                        run.play("DEUE" if i else "DEU")
                        samples.time(run.confirm, from_telephone)
                        run.done()
                    run.fresh("Synthetic")

                    run.open_import(from_telephone)
                    alternate(presses[from_telephone], router)  # the import menu
                    run.folders(from_telephone)
                    alternate(presses[from_telephone], router)  # the folders
                    run.play("DEUE")
                    alternate(presses[from_telephone], router)  # overwrite or add
                    check(not router.presenter.active, "nothing started")
                    run.play("BBBB")

                    router.enter(hmi.TELEPHONE)
                    copied = len(timers.books.wall), len(timers.windows.wall)
                    for _ in range(200):
                        idle.time(router.tick, 250)
                    now = len(timers.books.wall), len(timers.windows.wall)
                    check(copied == now, "idle copies")

                    for i in range(20):
                        toggles.time(toggle, media, kind, router)
                        router.tick(500)
                    check_programs(router)

    presses[False].report("key in PIM's import screens", 50)
    presses[True].report("key in Telephone's import screens", 50)
    idle.report("idle tick of 250 ms, medium in", 4)
    idle.report("CPU of an idle tick", 16, max)
    toggles.report("medium in or out, to Telephone", 150)
    for label, samples in confirms.items():
        samples.report(f"confirm to count, {label}", 700)
    timers.relays.report("host time of a relayed message", 1)
    timers.books.report("copy of a shared mapping", 5)
    timers.windows.report("copy of a 2.5 MiB window", 5)


def endurance_media(resources):
    """500 presses over both media: import with each program, take out, put back, delete."""
    media = Removable()
    media.set(SD, True)
    media.set(USB, True)
    with closing(media_router(resources, media, USB)) as router:
        run = Run(router)
        router.load(hmi.SYSTEM)
        router.enter(hmi.TELEPHONE)
        presses, key = [0], router.key

        def counted(code):
            presses[0] += 1
            key(code)

        router.key = counted

        def round_trip():
            run.open_import(False)
            run.folders(False)
            run.play("DEU")  # nothing was imported
            run.confirm(False)
            run.done()
            run.open_import(True)
            run.play("D")  # the stick
            run.folders(True)
            run.play("DEUE")
            run.confirm(True)  # overwrite
            run.done()
            for kind in SD, USB:
                media.set(kind, False)
                media.set(kind, True)
                router.tick(500)
            router.enter(hmi.TELEPHONE)
            router.tick(500)
            run.play("DEDDEELE")  # the imported category
            router.tick(5000)
            run.fresh()
            run.play("BBB")

        for _ in range(3):
            round_trip()
        before, used, presses[0], rounds = heaps(run), footprint(), 0, 0
        while presses[0] < 500:
            round_trip()
            rounds += 1
        check_growth(before, run)
        added = footprint() - used
        print(f"{presses[0]} presses, {2 * rounds} imports, footprint {added:+.1f} MiB")
        check_programs(router)


def media_memory(resources):
    """What a card, a stick and an import of each add to running programs."""
    media = Removable()
    with closing(media_router(resources, media, USB)) as router:
        run = Run(router)
        router.load(hmi.SYSTEM)
        router.load(hmi.TELEPHONE)
        router.load(hmi.ADDRESS_BOOK)
        router.enter(hmi.TELEPHONE)
        run.play("EE")  # Name, its menu
        run.play("EE", 100)  # New, through the category
        run.add("Ivo", True, keys="")  # a first database write costs more than the media do
        run.play("B")
        before = footprint()
        media.set(SD, True)
        media.set(USB, True)
        for keys, continued in (("", "DEU"), ("D", "DEUE")):  # the second asks first
            run.open_import(True)
            run.play(keys)
            run.folders(True)
            run.play(continued)
            run.confirm(True)
            run.done()
        added = footprint() - before
        print(f"footprint added by both media and two imports {added:.1f} MiB, budget 20 MiB")
        check_programs(router)


def main():
    import resource

    iso = Path(sys.argv[1])
    resources = Resources(ce.Image(ce.read_iso(iso), iso))
    folder = Path(tempfile.mkdtemp(prefix="pim-link-checks-"))
    media = "--media" in sys.argv[2:]
    start, used = perf_counter(), process_time()
    (check_pim_media if media else check_pim_link)(resources, folder)
    wall, cpu = perf_counter() - start, process_time() - used
    print(f"checks {wall:.1f} s wall, {cpu:.1f} s CPU, pictures in {folder}")
    if media:
        media_memory(resources)
        measure_media(resources)
        endurance_media(resources)
    else:
        measure(resources)
        endurance(resources)
    print(f"peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 20} MiB")


if __name__ == "__main__":
    main()
