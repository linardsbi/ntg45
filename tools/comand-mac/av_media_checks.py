"""Silent SD and USB playback in the original AVUnit.exe, offline and without a window.

`check_av_media(resources)` is the short run: the whole SD journey and the USB stick's own parts.
`python3 -B av_media_checks.py ISO` runs the whole journey for both, adds timings and the
500-input heap check and leaves PNGs in a new temporary folder. The media are the synthetic ones of
`media.py`. The guest's own player is read, never written.
"""

import os
import struct
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from time import perf_counter, process_time

import media
import menu
from amplifier import Amplifier
from av import AUDIO, AVUnit
from av_checks import START, SYSTEM_ROOT, png
from av_hit import (
    ALBUM_LIST,
    ALBUM_TRACKS,
    NAME_LIST,
    _control,
    _front,
    _search_dialog,
    hit,
    rotary,
    send,
    tab_keys,
)
from av_media import DATABASE
from av_sources import DISC, RADIO, REGISTER, SD, USB
from machine import GuestError
from media_checks import open_pim, report, timed
from notices import Presenter
from process_checks import check, check_program
from resources import Resources
from unit import KEYS

KEY = {name[0]: code for name, code in KEYS.items()}
# How each card is chosen from FM: Up, Enter opens the Audio list, then Down to its row.
CHOOSE = {media.SD: "uedde", media.USB: "uedddde"}
SOURCE = {media.SD: SD, media.USB: USB}
TRACKS = ("amber", "blue", "garden\\fern", "garden\\lily")
# The screen manager's numbers.
RADIO_SCREEN, DISC_SCREEN, SD_SCREEN, USB_SCREEN, SEARCH_SCREEN = 1, 2, 10, 11, 32
SCREEN = {media.SD: SD_SCREEN, media.USB: USB_SCREEN}
PLAYER = {SD: 0x250, USB: 0x264}  # each source's manager under the player manager
# Points of the native 800x480 frame.
SEARCH_FOOTER, FOLDER_ROW, TRACKLIST_ROW = (270, 450), (135, 144), (147, 96)
FIRST_FILE, SECOND_FILE, UP_MARGIN = (138, 92), (127, 145), (39, 90)
FOLDER_STRIP, LIST_DOWN, LIST_UP = (335, 323), (785, 470), (785, 71)
FOLDER_DOWN, HEADING = (723, 468), (125, 31)
# The Search list's rows, the lists of the index, their scroll arrows and the letters beside them.
ARTISTS, ALBUMS, ALL_TRACKS = ((300, 91 + 59 * row) for row in (4, 5, 6))
NAME_ROWS = tuple((300, 91 + 59 * row) for row in range(7))
TRACK_ROWS = tuple((300, 150 + 59 * row) for row in range(6))  # under their album's heading
ALBUM_ROWS = tuple((300, 180 + 118 * row) for row in range(3))
ROWS_UP, ROWS_DOWN, LETTER = (672, 70), (672, 470), (706, 150)
QUESTION, INCOMPLETE, COMPLETE, SCANNING = 0x6B1, 0x6B2, 0x6B3, 33


class Unit(AVUnit):
    """An AVUnit with `cards`, which notes what its DSP is asked."""

    def __init__(self, resources, cards, sources=menu.ALL_SOURCES, notices=None, amplifier=None):
        self.dsp = Counter()
        status = menu.line_status(sources, (RADIO, 3002, 4002))
        super().__init__(
            resources.image, resources, now=START, line_status=status,
            media=cards, notices=notices, amplifier=amplifier,
        )
        self.shots = None

    def tick(self, elapsed_ms, now=None):
        super().tick(elapsed_ms, now)
        if self.notices:  # the window gives the shared notices their time
            self.notices.tick(elapsed_ms)

    def _peers(self):
        super()._peers()
        if self.player:
            mailbox = next(m for m in self.process.mailboxes if m.name == "NDspHandler")
            answer = mailbox.answer
            mailbox.answer = lambda function, data: (
                self.dsp.update((function,)),
                answer(function, data),
            )[1]

    def press(self, keys, delay=350):
        for key in keys:
            self.key(KEY[key])
        self.tick(delay)

    def run(self, milliseconds):
        for _ in range(milliseconds // 250):
            self.tick(250)

    def click(self, point, delay=350):
        keys = hit(self, *point)
        check(keys, f"nothing to click at {point}")
        send(self, keys)
        self.tick(delay)

    def shot(self, name):
        if self.shots:
            png(self.frame, self.shots / f"{name}.png")

    @property
    def screen(self):
        return self.process.u32(self.manager + 0x2AC)

    @property
    def playing(self):
        """(transport port, path) of the file the DSP plays."""
        track = self.player.track
        return track and (track.port, track.path)

    def guest(self):
        """(elapsed seconds, folders, files) as the program's own MP3 player holds them."""
        p = self.process
        manager = p.u32(self.agent + 0x3C)
        player = p.u32(p.u32(manager + PLAYER[self.source]) + 0x44)
        return p.u32(player + 0x34), p.u32(player + 0x60), p.u32(player + 0x64)

    def until(self, what, condition, limit=15000):
        for _ in range(limit // 250):
            if condition():
                return
            self.tick(250)
        check(False, what)


def name(kind, track):
    return media.ROOTS[kind] + "\\" + track + ".mp3"


def plays(unit, kind, track, port=None):
    current = unit.playing
    check(current and current[1] == name(kind, track), f"{track} is not playing: {current}")
    if port:
        check(current[0] == port, f"port {current[0]}, not {port}")


def select(unit, kind):
    unit.press(CHOOSE[kind], 750)
    check(unit.source == SOURCE[kind] and unit.screen == SCREEN[kind], f"card {kind} is shown")


def radio(unit):
    unit.press("uee", 750)
    check(unit.source == RADIO and unit.screen == RADIO_SCREEN, "back on FM")


def playback(unit, cards, kind, wrap=True):
    """Insert while on FM, choose, watch the clock, skip, end, leave and resume. `wrap` waits
    for all four tracks to end by themselves."""
    empty = unit.frame
    cards.set(kind, True)
    check(unit.source == RADIO and unit.frame == empty and not unit.dsp, "insertion on FM")
    select(unit, kind)
    plays(unit, kind, "amber", 11)
    check(unit.guest() == (0, 2, 4), f"scan of the folders: {unit.guest()}")

    # Sample the centre of each quarter. The clock alone ticks even without a duration.
    def progress():
        row = memoryview(unit.frame).cast("I")[245 * 800 : 246 * 800]
        return [row[x] & 255 > 160 for x in (330, 456, 582, 708)]

    for second in range(4):
        if second:
            unit.run(1000)
        check(unit.guest()[0] == second, f"the clock follows guest time: {unit.guest()}")
        check(progress() == [i < second for i in range(4)], f"progress at {second} s")
    unit.shot(f"{kind}-playing")

    unit.press("r")
    plays(unit, kind, "blue")
    check(unit.guest()[0] == 0 and not any(progress()), "a skip resets time and progress")
    unit.press("l")
    plays(unit, kind, "amber")
    for track in (*TRACKS[1:], TRACKS[0]) if wrap else TRACKS[1:2]:  # each ends by itself
        unit.until(f"{track} follows", lambda t=track: unit.playing[1] == name(kind, t))
    if not wrap:
        unit.press("l", 750)
        plays(unit, kind, "amber")
    unit.shot(f"{kind}-ended")

    unit.press("rrr")
    plays(unit, kind, TRACKS[3])  # the longest, so it does not end while being resumed
    unit.run(2000)
    elapsed = unit.guest()[0]
    radio(unit)
    check(unit.playing is None and unit.frame == empty, "FM stops the transport")
    # SD sends it on leaving, USB already with its first position report.
    check((0x9303, bytes(3)) in unit.sub_cpu_requests.requests, "0x9303 was acknowledged")
    unit.run(3000)
    select(unit, kind)
    plays(unit, kind, TRACKS[3], 13)
    resumed = unit.guest()[0]
    check(resumed in (elapsed, elapsed + 1), f"resumed at {resumed}, stopped at {elapsed}")
    unit.run(1000)
    check(unit.guest()[0] - resumed in (1, 2), "and goes on from there")


def seeking(unit, kind):
    """Hold Right and Left: fast forward and rewind, which stay inside the track."""
    unit.press("rrrr")  # round the folder, to this track's start
    plays(unit, kind, TRACKS[3])
    before = unit.dsp.copy()
    unit.hold(KEY["r"], 2000)
    unit.tick(250)
    check(unit.guest()[0] >= 5, f"fast forward: {unit.guest()}")
    unit.hold(KEY["l"], 2500)
    check(unit.guest()[0] <= 1, f"rewind to the start: {unit.guest()}")
    plays(unit, kind, "garden\\lily")
    seeks = unit.dsp - before
    check(seeks[15] == 2 and seeks[16] == 2, f"seek requests with a port: {seeks}")
    unit.hold(KEY["r"], 6000)
    plays(unit, kind, "amber")  # the end of the folder was reached, and the key released


def browse(unit, kind):
    """The folder view by keys: open a folder, go back and pick a file in it."""
    unit.press("de", 750)  # the Search footer item
    check(unit.screen == SEARCH_SCREEN and tuple(_front(unit)) == (20,), "Search")
    unit.press("de", 750)
    check(tuple(_front(unit)) == (20, 111), "folder view")
    root = unit.frame
    unit.shot(f"{kind}-folder")
    unit.press("e", 750)
    inside = unit.frame
    check(inside != root, "the folder opens")
    unit.press("b", 750)
    check(unit.frame != inside, "back to the parent")
    unit.press("e", 750)
    unit.press("de", 750)
    plays(unit, kind, "garden\\lily")
    check(unit.screen == SCREEN[kind], "a file closes the view")


def removal(unit, cards, kind):
    """Take the medium out while it plays, while browsing and while elsewhere."""
    cards.set(kind, False)
    check(unit.playing is None and not unit.player.playing, "removal stops the transport")
    check(unit.guest()[1:] == (0, 0), f"folders and files cleared: {unit.guest()}")
    unit.run(1000)
    gone = unit.frame
    unit.shot(f"{kind}-removed")
    unit.run(3000)
    check(unit.playing is None and unit.frame == gone, "nothing goes on without it")
    cards.set(kind, True)
    unit.run(1000)
    plays(unit, kind, "amber")
    check(unit.guest()[1:] == (2, 4) and unit.frame != gone, "reinsertion scans and plays")

    unit.press("de", 750)
    unit.press("de", 750)
    cards.set(kind, False)
    check(unit.playing is None, "removal in the folder view")
    unit.press("b", 750)
    cards.set(kind, True)
    unit.run(1000)
    check(unit.source == SOURCE[kind], "still the card's source")
    while unit.screen != SCREEN[kind]:
        unit.press("b", 750)
    unit.until("plays after reinsertion", lambda: unit.playing)

    radio(unit)
    cards.set(kind, False)
    check(unit.source == RADIO and unit.playing is None, "removal on FM")
    select(unit, kind)
    check(unit.playing is None, "nothing to play in an empty slot")
    cards.set(kind, True)
    unit.run(1000)
    plays(unit, kind, "amber")


def reinsertions(unit, cards, kind):
    """Each scan keeps its index in the database, so putting a card back costs no memory."""

    def cycle():
        cards.set(kind, False)
        cards.set(kind, True)
        unit.run(750)

    cycle()
    cycle()
    live = sum(unit.process.live.values())
    for _ in range(3):
        cycle()
    grown = sum(unit.process.live.values()) - live
    check(grown <= 1024, f"three reinsertions keep {grown} bytes")


def register(unit, cards):
    """After a card was scanned the program opens Search on the empty Music Register too."""
    select(unit, media.SD)
    unit.press("ue" + "u" * 10 + "ddde", 1500)
    check(unit.source == REGISTER and unit.playing is None, "Music Register")
    before = unit.frame
    unit.press("dllllre", 1000)  # its Search footer item
    check(unit.screen == SEARCH_SCREEN, "Search on the Register")
    listed = unit.frame
    unit.click(LIST_DOWN)
    check(unit.frame != listed, "its list moves by click")
    send(unit, tab_keys(unit, 1))
    unit.tick(750)
    check(unit.screen != SEARCH_SCREEN and unit.frame != before, "and closes")


def language(unit, kind):
    """System's German while another application is in front and the card plays."""
    unit.run(1000)
    english, track = unit.frame, unit.playing
    unit.show(SYSTEM_ROOT)
    hidden = unit.guest()[0]
    unit.relay(1000)
    check(unit.guest()[0] == hidden + 1 and unit.playing == track, "plays while hidden")
    unit.apply_settings(4, False)
    unit.show(AUDIO)
    unit.run(1000)
    check(unit.screen == SCREEN[kind] and unit.frame != english, "German")
    unit.shot(f"{kind}-german")
    unit.show(SYSTEM_ROOT)
    unit.apply_settings(1, False)
    unit.show(AUDIO)
    unit.run(750)
    check(unit.playing, "still playing in English")


def other_source(unit, kind):
    """Another source in the list stops the transport, and the card resumes afterwards."""
    unit.run(1000)
    track, elapsed = unit.playing[1], unit.guest()[0]
    unit.press("ue" + "u" * 10 + "de", 1500)  # the Disc row
    check(unit.source == DISC and unit.screen == DISC_SCREEN and unit.playing is None, "Disc")
    unit.run(3000)
    select(unit, kind)
    check(unit.playing[1] == track and unit.guest()[0] in (elapsed, elapsed + 1), "resumed")


def pointer(unit, cards):
    """Clicks, the wheel and a tab accelerator on the Search list, folder view and strip."""
    for letter in "abcdefghijklm":
        cards.volumes[media.SD].files[f"sd\\garden\\tone{letter}.mp3"] = bytes(9 * media.BYTE_RATE)
    cards.set(media.SD, True)
    select(unit, media.SD)
    before = unit.process.steps, unit.frame
    for i in range(500):
        hit(unit, (i * 197) % 800, (i * 179) % 480)
    check(before == (unit.process.steps, unit.frame), "a click only reads")
    unit.click(SEARCH_FOOTER)
    check(unit.screen == SEARCH_SCREEN, "Search by its footer item")
    search = unit.frame
    check(not hit(unit, *HEADING), "the heading does nothing")
    unit.click(LIST_DOWN)
    check(unit.frame != search, "the arrow moves the list")
    unit.click(LIST_UP)
    check(unit.frame == search, "and back")
    send(unit, (rotary(unit, 1),))
    unit.tick(350)
    check(unit.frame != search, "the wheel moves the list")
    send(unit, (rotary(unit, -1),))
    unit.tick(350)
    check(unit.frame == search, "and back again")

    unit.click(FOLDER_ROW, 750)
    check(tuple(_front(unit)) == (20, 111), "folder view")
    root = unit.frame
    unit.click(FIRST_FILE, 750)  # garden
    inside = unit.frame
    check(inside != root, "a folder opens by click")
    for _ in range(8):  # until the first visible row has moved twice
        unit.click(FOLDER_DOWN)
    unit.shot("scrolled")
    unit.click(SECOND_FILE, 750)  # the fourth of the folder, two rows having scrolled away
    check(unit.playing[1] == "sd\\garden\\toneb.mp3", f"a scrolled row: {unit.playing}")
    unit.click(FOLDER_STRIP, 750)
    check(unit.screen == SEARCH_SCREEN, "the folder strip opens the view")
    unit.click(UP_MARGIN, 750)
    unit.click(UP_MARGIN, 750)
    check(unit.screen == SEARCH_SCREEN and next(iter(_front(unit))) == 20, "the margin goes up")
    check(len(_front(unit)) == 2, f"a list is still open: {tuple(_front(unit))}")
    for _ in range(3):  # a tab accelerator closes one list at a time
        if unit.screen != SEARCH_SCREEN:
            break
        send(unit, tab_keys(unit, 1))
        unit.tick(750)
    check(unit.screen == SD_SCREEN, "a tab accelerator leaves Search first")
    unit.click(SEARCH_FOOTER, 750)
    unit.click(TRACKLIST_ROW, 750)  # Current tracklist
    check(tuple(_front(unit)) == (20, 111), "tracklist")
    track = unit.playing
    send(unit, (rotary(unit, 1), KEY["e"]))
    unit.tick(750)
    check(unit.playing != track, "the wheel and Enter choose in the tracklist")
    cards.set(media.SD, False)
    unit.tick(750)
    check(KEY["e"] not in hit(unit, *FOLDER_STRIP), "no strip to open without a card")


def by_folder(track):
    """Tags that give every folder its own artist and album."""
    *folder, name = track.path.split("\\")[1:]
    album = folder[0] if folder else "Tones"
    return name.removesuffix(".mp3"), f"{album} band" if folder else "Test Beacon", album


def library(kind):
    """The four tracks, thirteen more in `garden` and eight folders of one file each, so that
    all lists scroll."""
    cards = media.Removable()
    volume, root = cards.volumes[kind], media.ROOTS[kind]
    for letter in "abcdefghijklm":
        volume.files[f"{root}\\garden\\tone{letter}.mp3"] = bytes(9 * media.BYTE_RATE)
    for number in range(1, 9):
        volume.folders.add(f"{root}\\d{number}")
        volume.files[f"{root}\\d{number}\\zz{number}.mp3"] = bytes(9 * media.BYTE_RATE)
    return cards


def front(unit):
    return tuple(_front(unit))[-1]


def rows(unit):
    """The number of rows of the list in front."""
    base = _search_dialog(unit, front(unit))
    return unit.process.u32(_control(unit.process, base, 0) + 0x38)


def open_list(unit, row, screen):
    """From the card's screen open one of Search's lists."""
    unit.click(SEARCH_FOOTER, 750)
    unit.click(row, 750)
    unit.until(f"list {screen}", lambda: front(unit) == screen, 3000)


def follow(unit, keys, screen):
    """Drill into a list, which the program fills after a busy notice."""
    send(unit, keys)
    unit.until(f"list {screen}", lambda: front(unit) == screen, 3000)
    unit.tick(750)


def ask(unit, panel, tag):
    """Choose Artists, which asks about the index first."""
    unit.click(SEARCH_FOOTER, 750)
    unit.click(ARTISTS, 750)
    check(panel.active and panel.controls.tag == tag, f"question {tag:#x}: {panel.message}")
    check(panel.controls.labels == ("Yes", "No") and panel.controls.cursor == 0, "Yes and No")


def scan(unit, panel, reports=None):
    """Answer Yes and run the scan until it has ended, or until `reports` files were asked."""
    before = len(unit.queried)
    panel.key(KEY["e"])
    unit.tick(16)
    check(unit.screen == SCANNING and unit.playing is None, "the scan pauses the player")
    if reports:
        unit.until("reports", lambda: len(unit.queried) - before >= reports, 5000)
    else:
        unit.until("complete", lambda: panel.active and panel.controls.tag == COMPLETE)


def done(unit, panel, kind):
    unit.until(
        "the card again", lambda: not panel.active and unit.screen == SCREEN[kind], 10000
    )


class Indexed(Unit):
    """A `Unit` that notes the files its DSP is asked about and the reports it sends."""

    queried = reported = ()

    def _peers(self):
        self.queried, self.reported = [], []
        super()._peers()
        query, tags = self.player._query, self.player._tags

        def asked(data):
            port, *_, size = struct.unpack_from("<7I", data)
            self.queried.append((port, data[28 : 28 + size - 2].decode("utf-16le")))
            return query(data)

        def answered(track, path):
            self.reported.append((track.port, path))
            tags(track, path)

        self.player._query, self.player._tags = asked, answered


def indexing(resources, panel, kind, folder):
    """The question, the scan with everything that interrupts it, and the lists."""
    cards = library(kind)
    files = sorted(name for name in cards.volumes[kind].files if name.endswith(".mp3"))
    with closing(Indexed(resources, cards, notices=panel)) as unit:
        unit.shots = folder
        unit.player.labels = by_folder
        check_program(unit.process)
        cards.set(kind, True)
        select(unit, kind)
        if kind == media.SD:  # a resumed decoder plays on another port
            unit.press("rrr")
            unit.run(1000)
            radio(unit)
            select(unit, kind)

        if kind == media.SD:  # the program takes its question back with the card
            ask(unit, panel, QUESTION)
            cards.set(media.SD, False)
            unit.run(1000)
            check(not panel.active and not unit.queried, "the question leaves with the card")
            cards.set(media.SD, True)
            unit.run(1000)

        if kind == media.USB:  # No leaves the medium unindexed
            ask(unit, panel, QUESTION)
            panel.key(KEY["r"])
            check(panel.controls.cursor == 1, "No is chosen")
            panel.key(KEY["e"])
            unit.run(1000)
            check(not panel.active and not unit.queried and unit.playing, "No asks for nothing")
            unit.until("back on the card", lambda: unit.screen == SEARCH_SCREEN, 3000)
            send(unit, tab_keys(unit, 1))
            done(unit, panel, kind)

        ask(unit, panel, QUESTION)
        (port, track), elapsed = unit.playing, unit.guest()[0]
        scan(unit, panel, reports=3)
        unit.shot(f"{kind}-scanning")
        check(not hit(unit, 200, 440) and not hit(unit, 400, 250), "no guessed Cancel")
        unit.press("e", 0)  # Cancel has the focus
        check(unit.reported[-1][1].lower() == track, "no tag report after the resume")
        unit.tick(750)
        check(unit.screen == SCREEN[kind] and not panel.active, "cancelled")
        check(unit.playing == (port, track) and unit.guest()[0] in (elapsed, elapsed + 1),
              f"resumed where it paused: {unit.playing}")
        asked = len(unit.queried)
        unit.run(2000)
        check(len(unit.queried) == asked < len(files) and not panel.active, "no more queries")

        ask(unit, panel, INCOMPLETE)
        scan(unit, panel, reports=2)
        cards.set(kind, False)
        asked = len(unit.queried)
        unit.run(3000)
        check(not unit.playing and not panel.active, "removal ends the scan without success")
        check(len(unit.queried) == asked and unit.guest()[1:] == (0, 0), "nothing is stale")
        cards.set(kind, True)
        unit.run(1000)
        check(unit.playing and unit.screen == SCREEN[kind], "playback after reinsertion")

        ask(unit, panel, INCOMPLETE)
        scan(unit, panel, reports=2)
        if kind == media.SD:  # behind System, where `relay` gives it time
            unit.show(SYSTEM_ROOT)
            for _ in range(60):
                unit.relay(250)
                panel.tick(250)
            unit.show(AUDIO)
            unit.run(750)
        else:  # behind FM, where the program finishes without its message
            unit.press("uee", 750)
            unit.run(8000)
            check(not panel.active and unit.source == RADIO, "FM keeps the front")
            select(unit, kind)
        done(unit, panel, kind)
        check(sorted({path.lower() for _, path in unit.queried}) == files, "every file was asked")
        # Each answer has the port and path of its request, in the order asked. A report of
        # playback is between them, and a scan that was left has none.
        answers = iter(unit.reported)
        check(all(query in answers for query in unit.queried[-20:]), "reports follow the queries")
        check(unit.playing, "playing after the scan")
        database = unit.process.mounts.volumes[DATABASE].files.values()
        for title in (name.rsplit("\\", 1)[1][:-4] for name in files):
            check(any(title.encode("utf-16le") in data or title.encode() in data
                      for data in database), f"{title} is indexed")
        unit.shot(f"{kind}-indexed")
        lists(unit, panel, cards, kind)
        check_program(unit.process)
    check_program(panel.controls.process)


def lists(unit, panel, cards, kind):
    """Artists, albums, their tracks and all tracks, by clicks and by wheel."""

    def wheel(turns):
        for _ in range(abs(turns)):
            send(unit, (rotary(unit, 1 if turns > 0 else -1),))
        unit.tick(350)

    def chosen(path):
        unit.run(750)
        plays(unit, kind, path)

    def back():  # the arrow of a list under its album's heading is lower
        unit.click((UP_MARGIN[0], 150), 1500)

    open_list(unit, ARTISTS, NAME_LIST)
    check(not panel.active and rows(unit) == 10, "no new question, ten artists")
    unit.shot(f"{kind}-artists")
    top = unit.frame
    unit.click(ROWS_DOWN)
    check(unit.frame != top, "the arrow moves the artists")
    unit.click(ROWS_UP)
    check(unit.frame == top, "and back")
    check(not hit(unit, *LETTER) and not hit(unit, *HEADING), "letters and heading are inert")
    wheel(8)  # `garden band`, which scrolls the list
    follow(unit, (KEY["e"],), ALBUM_LIST)
    check(rows(unit) == 1, "its album")
    follow(unit, hit(unit, *ALBUM_ROWS[0]), ALBUM_TRACKS)
    check(rows(unit) == 15, f"the tracks of garden: {rows(unit)}")
    unit.shot(f"{kind}-album-tracks")
    send(unit, hit(unit, *TRACK_ROWS[2]))
    chosen("garden\\tonea")

    open_list(unit, ALL_TRACKS, NAME_LIST)
    check(rows(unit) == 25, f"one row for each file: {rows(unit)}")
    unit.shot(f"{kind}-tracks")
    send(unit, hit(unit, *NAME_ROWS[2]))
    chosen("garden\\fern")
    open_list(unit, ALL_TRACKS, NAME_LIST)
    wheel(2)
    send(unit, (KEY["e"],))
    chosen("garden\\fern")  # the wheel and the click agree

    open_list(unit, ALL_TRACKS, NAME_LIST)
    unit.press("r")  # the letters take the focus; a click still picks the row
    send(unit, hit(unit, *NAME_ROWS[1]))
    chosen("blue")

    open_list(unit, ALBUMS, ALBUM_LIST)
    check(rows(unit) == 10, "ten albums")
    wheel(8)  # `garden`
    follow(unit, (KEY["e"],), ALBUM_TRACKS)
    check(rows(unit) == 15, "the same tracks as by artist")
    wheel(3)
    by_wheel = unit.frame
    back()
    check(front(unit) == ALBUM_LIST, "the margin goes up")
    follow(unit, (KEY["e"],), ALBUM_TRACKS)
    send(unit, hit(unit, *TRACK_ROWS[3]))
    check(by_wheel != unit.frame, "the click drew the chosen row")
    chosen("garden\\toneb")
    radio(unit)
    select(unit, kind)
    check(unit.playing[1] == name(kind, "garden\\toneb"), "resume after FM")

    asked = len(unit.queried)
    cards.set(kind, False)
    cards.set(kind, True)
    unit.run(1000)
    open_list(unit, ARTISTS, NAME_LIST)
    check(not panel.active and len(unit.queried) == asked, "the index of this card is kept")
    check(rows(unit) == 10, "without duplicates")
    send(unit, tab_keys(unit, 1))
    unit.tick(750)


def unfitted(resources):
    """A unit without the USB socket takes no notice of a stick, and keeps playing SD."""
    cards = media.Removable()
    cards.set(media.USB, True)
    with closing(Unit(resources, cards, menu.SOURCES)) as unit:
        select(unit, media.SD)
        check(unit.playing is None, "the SD slot is empty")
        cards.set(media.SD, True)
        unit.run(1000)
        plays(unit, media.SD, "amber")
        cards.set(media.USB, False)
        cards.set(media.USB, True)
        plays(unit, media.SD, "amber")
        unit.press("uee", 750)
        unit.press("uedddde", 750)  # the fourth row below FM is not USB here
        check(unit.source != USB and unit.playing is None, "no USB row")
        check_program(unit.process)


def refusals(unit):
    """What is not known stops the run with a name."""

    def command(number, data):
        return struct.pack("<II", number, len(data)) + data

    for ask, what in (
        (lambda: unit.sub_cpu_requests.answer(0, command(0x9303, b"\0\0\1")), "0x9303"),
        (lambda: unit.sub_cpu_requests.answer(0, command(0x9A01, b"\5\x10\0\1")), "a reader"),
        (lambda: unit.player._answer(5, b""), "a DSP function"),
        (lambda: unit.player._answer(0, bytes(16)), "an empty track"),
        (lambda: unit.player._answer(18, b""), "a wrong size"),
    ):
        try:
            ask()
        except GuestError:
            pass
        else:
            check(False, what + " is served")


def journey(resources, kind, full, folder):
    """One boot with one medium. Return the guest heap handed out."""
    cards = media.Removable()
    with closing(Unit(resources, cards)) as unit:
        unit.shots = folder
        check_program(unit.process)
        playback(unit, cards, kind, full)
        if full:
            seeking(unit, kind)
        browse(unit, kind)
        removal(unit, cards, kind)
        reinsertions(unit, cards, kind)
        if full:
            language(unit, kind)
            other_source(unit, kind)
        if kind == media.SD:
            radio(unit)
            register(unit, cards)
        if kind == media.USB:
            refusals(unit)
        check_program(unit.process)
        return unit.process.heap_used


def logic7(resources):
    """The USB Sound page controls the SUB amplifier while DEC1 keeps playing."""
    cards = media.Removable()
    amp = Amplifier(logic7=0)
    with closing(Unit(resources, cards, amplifier=amp)) as unit:
        cards.set(media.USB, True)
        select(unit, media.USB)
        unit.click((680, 450))
        unit.press("rre")
        for keys, value in (("ue", 1), ("ede", 0)):
            unit.press(keys)
            check(unit.sound_page == ("main", 3) and amp.logic7 == value, "Logic 7 selection")
            check(amp.report()[1][8] == value << 5, "Logic 7 status")
        writes = [b for a, b in unit.sub_cpu_requests.requests if a == 0x9402 and b[3] == 0x26]
        check(writes == [bytes((6, 3, 0, 0x26, v, 0, 0)) for v in (1, 0)], "USB surround")
        check(unit.dsp == {0: 1}, "the only DSP request was Play")
        plays(unit, media.USB, "amber", 11)
        check_program(unit.process)


def check_av_media(resources, folder=None, full=False):
    logic7(resources)
    heaps = [
        journey(resources, kind, full or kind == media.SD, folder) for kind in (media.SD, media.USB)
    ]
    cards = media.Removable()
    with closing(Unit(resources, cards)) as unit:
        unit.shots = folder
        pointer(unit, cards)
        check_program(unit.process)
    unfitted(resources)
    with closing(Presenter(resources)) as panel:
        for kind in (media.SD, media.USB):
            indexing(resources, panel, kind, folder)
    print(f"Passed silent SD and USB playback and Search, heaps {max(heaps) / (1 << 20):.1f} MiB")


def measure(resources):
    with closing(Unit(resources, None)) as unit:
        idle(unit, "no media, FM")
    cards = media.Removable()
    with closing(Unit(resources, cards)) as unit:
        before = unit.process.heap_used
        idle(unit, "slots empty, FM")
        starts, skips = [], []
        start_waits, skip_waits = [], []  # guest ms, which the window spends in real time
        for i in range(10):
            cards.set(media.SD, False)
            cards.set(media.SD, True)
            began, guest = perf_counter(), unit.process.now
            unit.press(CHOOSE[media.SD], 0)
            unit.until("0:01", lambda: unit.player.track and unit.guest()[0] >= 1, 5000)
            starts.append(perf_counter() - began)
            start_waits.append((unit.process.now - guest) / 1000)
            radio(unit)
        report("SD to 0:01, host work p95", starts, 1500)
        report("SD to 0:01, guest time p95", start_waits, 1500)
        select(unit, media.SD)
        for i in range(30):
            frame, track = unit.frame, unit.playing
            began, guest = perf_counter(), unit.process.now
            unit.key(KEY["r"])
            while unit.playing == track or unit.frame == frame:
                unit.tick(16)
            skips.append(perf_counter() - began)
            skip_waits.append((unit.process.now - guest) / 1000)
        report("skip to new title, host work p95", skips, 200)
        report("skip to new title, guest time p95", skip_waits, 200)
        unit.press("de", 750)  # Search
        presses = []
        for i in range(40):
            frame = unit.frame
            began = perf_counter()
            unit.key(KEY["d" if i % 2 == 0 else "u"])
            presses.append(perf_counter() - began)
            check(unit.frame != frame, "the list moved")
        report("Up/Down in Search p95", presses, 50)
        unit.press("b", 750)
        idle(unit, "a card playing")
        cards.set(media.USB, True)
        unit.run(1000)
        added = (unit.process.heap_used - before) / (1 << 20)
        print(f"guest heap added by the media  {added:7.2f} MiB, goal <=20 MiB")
        pim = open_pim(resources, cards)
        try:
            changes = []
            for i in range(20):
                changes.append(timed(cards.toggle, (media.SD, media.USB)[i // 2 % 2]))
            report("in or out, AVUnit and PIM p95", changes, 150)
            check_program(unit.process)
            check_program(pim.process)
        finally:
            pim.notices.close()
            pim.close()
        for kind in (media.SD, media.USB):
            cards.set(kind, True)
        unit.run(1000)
        endurance(unit, cards)


def idle(unit, label):
    """200 ticks of 250 guest ms. A playing card reports each second, which paints."""
    wall, cpu = [], []
    for _ in range(200):
        began, used = perf_counter(), process_time()
        unit.tick(250)
        wall.append(perf_counter() - began)
        cpu.append(process_time() - used)
    report(f"tick p95, {label}", wall, 4)
    report(f"tick CPU max, {label}", cpu, 16, max(cpu) * 1000)


def endurance(unit, cards):
    """500 inputs: skips, the folder view, FM, seeks and the card going in and out."""

    def round_(count):
        presses = []
        while len(presses) < count:
            select(unit, media.SD)
            unit.press("rrl", 500)
            unit.press("de", 500)
            unit.press("de", 500)
            unit.press("ebede", 500)
            unit.hold(KEY["r"], 1500)
            cards.set(media.SD, False)
            cards.set(media.SD, True)
            unit.run(500)
            while unit.screen != SD_SCREEN:
                unit.press("b", 500)
            radio(unit)
            presses += range(20)
        return len(presses)

    round_(40)
    used, handles = unit.process.heap_used, len(unit.process.objects)
    count = round_(500)
    grown = unit.process.heap_used - used
    print(
        f"heap after {count} inputs          {grown / 1024:+7.1f} KiB, goal <=64 KiB"
        f", handles {handles} -> {len(unit.process.objects)}"
    )
    check_program(unit.process)


if __name__ == "__main__":
    import ce

    iso = Path(sys.argv[1])
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    pictures = Path(tempfile.mkdtemp(prefix="comand-av-media-"))
    began = perf_counter()
    check_av_media(loaded, pictures, full=True)
    print(f"journeys {perf_counter() - began:.1f} s, pictures in {pictures}")
    measure(loaded)
    print(f"all {perf_counter() - began:.1f} s, load average {os.getloadavg()[0]:.1f}")
