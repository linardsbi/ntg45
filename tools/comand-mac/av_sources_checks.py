"""Every source of the original AVUnit program with simulated devices, offline, silent, no window.

`python3 -B av_sources_checks.py ISO` drives both equipment sets with the unit's own keys: each
source and its controls, the radio bands, a language change after all media and repeats. It
leaves PNGs of the checked screens in a new temporary folder and takes a few minutes.
"""

import struct
import sys
import tempfile
from datetime import datetime
from math import ceil
from pathlib import Path
from time import perf_counter

from av import AUDIO, AVUnit
from av_checks import MAIN, Drive, traffic, unread
from av_sources import (
    AUX,
    BT_AUDIO,
    DAB,
    DISC,
    DVD,
    INTERFACE,
    RADIO,
    REAR,
    REGISTER,
    SD,
    TV,
    USB,
    VIDEO,
    VIDEO_AUX,
)
from machine import GuestError
from menu import ALL_SOURCES, SOURCES, line_status
from process_checks import check, check_program
from resources import Resources
from tuner import FM, LW, MW, SW

START = datetime(2026, 6, 13, 8, 53)
MEDIA = (DISC, SD, REGISTER, USB, INTERFACE)
# Tabs of the application line, from the left.
AUDIO_TAB, VIDEO_TAB = 1, 3
# The screen manager's numbers for the screens a source puts in front.
SCREENS = {
    RADIO: 1,
    DISC: 2,
    SD: 10,
    REGISTER: 12,
    USB: 11,
    INTERFACE: 13,
    BT_AUDIO: 14,
    AUX: 15,
    VIDEO_AUX: 16,
    REAR: 17,
    TV: 6,
    DVD: 5,
    DAB: 9,
}
CAPACITY_CONTROLLER = 27
TA = 0x40
# Centres of the input volume menu's dots: x beside the inputs and Bluetooth, y of both rows.
VOLUME_DOTS, VOLUME_ROWS = (321, 543), (386, 445)


def pairs(unit):
    """The application line as published: {id: status}."""
    data = unit.process.read(unit.line, 2048)
    return {
        key: value
        for key, value in struct.iter_unpack("<HH", data[8:])
        if key
    }


class Sources(Drive):
    def __init__(self, unit, sources, folder):
        super().__init__(unit, folder)
        self.sources = sources
        # The Audio list leaves out digital radio, which the band list has.
        self.rows = [source for source in sources if source != DAB]
        self.media = [source for source in MEDIA if source in sources]
        self.name = "all" if DAB in sources else "std"
        self.times = []

    def press(self, *names):
        for name in names:
            start = perf_counter()
            super().press(name)
            self.times.append(perf_counter() - start)

    def shot(self, name):
        super().shot(f"{self.name}-{name}")

    def tab(self, position):
        """Put the focus on a tab and enter it. Back first closes menus and leaves the footer.
        A video screen has its Full screen row between the footer and the tabs."""
        self.back(1 if self.unit.source in VIDEO else 2)
        self.wake()
        self.press("up", "up", "left", "left", "left", "left", "left", *["right"] * position, "enter")
        self.wait()

    def wake(self):
        """A video screen hides its bars after a while, and Enter brings them back."""
        at = 46 * 3200 + 5 * 4
        if self.unit.source in VIDEO and not any(self.unit.frame[at : at + 3]):
            self.press("enter")
            self.wait()

    def state(self, source, what=""):
        """The device, the screen and the application line agree on `source`."""
        unit = self.unit
        label = what or str(source)
        check(unit.source == source, f"{label}: source {unit.source}")
        front = unit.process.u32(unit.manager + 0x2AC)
        check(front == SCREENS[source], f"{label}: screen {front}")
        line = pairs(unit)
        audio, video = unit.audio, unit.video
        check(line[audio] == 3 and line[video] == 3, f"{label}: application line {line}")
        chosen = sorted(key for key, value in line.items() if value == 3 and key in self.rows)
        check(chosen == [audio], f"{label}: one Audio selection, {chosen}")
        check(line.get(DAB, 0) == 0, f"{label}: digital radio is not in the Audio menu")
        check(line[3002] == 3, f"{label}: the Telephone selection is kept")
        on_air = source == RADIO and unit.tuner.band == FM
        check((unit.station is not None) == on_air, f"{label}: station {unit.station}")
        if source in VIDEO:
            check(video == source, f"{label}: Video selection {video}")
        else:
            check(audio == (RADIO if source == DAB else source), f"{label}: Audio {audio}")

    def audio(self, source):
        """Choose an Audio row with the menu. From Video, the tab first returns to the last
        audio source."""
        if self.unit.source in VIDEO:
            self.tab(AUDIO_TAB)
        row = RADIO if source == DAB else source
        if self.unit.audio != row:
            self.tab(AUDIO_TAB)  # the current tab opens its list
            self.press(*["up"] * 12, *["down"] * self.rows.index(row), "enter")
            self.wait(1500)
        self.state(source)
        self.shot(f"audio-{source}")

    def video(self, source):
        if self.unit.source not in VIDEO:
            self.tab(VIDEO_TAB)
        order = (TV, DVD, VIDEO_AUX)
        if self.unit.source != source:
            self.tab(VIDEO_TAB)
            self.press(*["up"] * 4, *["down"] * order.index(source), "enter")
            self.wait(1500)
        self.state(source)
        self.shot(f"video-{source}")

    def item(self, index):
        """Open a footer item from the screen or the footer itself."""
        self.wake()
        self.press("down", "left", "left", "left", "left", "left", *["right"] * index, "enter")
        self.wait()

    def back(self, count=1):
        for _ in range(count):
            self.press("back")
            self.wait()

    def stable(self):
        drawn = self.unit.submissions
        self.wait(1000)
        check(self.unit.submissions == drawn, f"{self.unit.source}: idle time draws")

    def pick(self, row):
        """Choose a row of an open menu, counted from the first one in focus."""
        self.press(*["down"] * row, "enter")
        self.wait()


def radio_rear(drive):
    """Rear output and TA from the radio options."""
    unit = drive.unit
    drive.item(0)
    drive.pick(5)
    check(unit.selection.rear, "the radio goes to the rear")
    first = int(DAB in drive.sources)
    for item, row, band in ((3, first + 1, MW), (2, first, FM)):
        drive.item(item)
        drive.pick(row)
        drive.wait(1500)
        check(unit.tuner.band == band and unit.selection.rear, "rear radio follows the band")
    drive.audio(DISC)
    drive.audio(RADIO)
    check(unit.selection.rear, "the radio still feeds the rear after leaving and returning")
    drive.item(0)
    drive.shot("rear-radio")
    drive.pick(6)
    check(not unit.selection.rear, "rear off")
    drive.item(0)
    drive.pick(4)
    check(unit.tuner.flags == TA, "TA on")
    drive.item(0)
    drive.pick(4)
    check(unit.tuner.flags == 0, "TA off")


def media(drive):
    """Each empty drive: its screen, options, TA and rear output, changer and Sound."""
    unit = drive.unit
    for source in drive.media:
        drive.audio(source)
        drive.stable()
        screen = unit.frame
        drive.item(0)
        check(unit.frame != screen, f"{source}: options open")
        drive.shot(f"options-{source}")
        if source == REGISTER:
            drive.pick(0)  # the only enabled row above TA is Memory info
            drive.wait(1500)
            check(unit.process.u32(unit.manager + 0x2AC) == CAPACITY_CONTROLLER, "Memory info")
            drive.shot("memory-info")
            drive.back(2)
            drive.state(REGISTER, "after Memory info")
        else:
            drive.pick(0)  # TA, the only enabled row above the rear ones
            check(unit.tuner.flags == TA, f"{source}: TA on")
            drive.item(0)
            drive.pick(0)
            check(unit.tuner.flags == 0, f"{source}: TA off")
            if REAR in drive.sources:
                drive.item(0)
                drive.pick(1)
                check(unit.selection.rear, f"{source}: rear on")
                drive.item(0)
                drive.shot(f"rear-{source}")
                drive.pick(2)
                check(not unit.selection.rear, f"{source}: rear off")
        drive.audio(RADIO)


def volume_menu(drive, boost):
    """Open the input volume of the source in front, whose dot marks Boost or Standard."""
    unit = drive.unit
    if unit.source == BT_AUDIO:
        drive.item(0)
        drive.pick(0)  # Volume, the only enabled row above TA
    else:
        drive.item(1)
    x, ys = VOLUME_DOTS[unit.source == BT_AUDIO], VOLUME_ROWS
    dots = tuple(max(unit.frame[(800 * y + x) * 4 :][:3]) < 48 for y in ys)
    check(dots == (not boost, boost), f"{unit.source}: volume mark {dots}, Boost {boost}")
    return unit.frame


def choose_volume(drive, boost):
    """Choose a row of the open menu, whose focus is on Standard however it is marked."""
    unit = drive.unit
    since = drive.count()
    drive.pick(int(boost))
    request = bytes((unit.selection.pair[0], 0, 0, 0x27, boost, 0, 0))
    check((0x9402, request) in drive.sent(since), f"{unit.source}: volume request")
    check(unit.selection.boost == boost, f"{unit.source}: volume Boost {boost}")
    drive.back(2 if unit.source == BT_AUDIO else 1)


def volume(drive):
    """A source starts at Standard. Boost moves only the mark, and Standard restores the menu."""
    unit = drive.unit
    standard = volume_menu(drive, False)
    drive.shot(f"volume-standard-{unit.source}")
    choose_volume(drive, True)
    boosted = volume_menu(drive, True)
    drive.shot(f"volume-boost-{unit.source}")
    x = VOLUME_DOTS[unit.source == BT_AUDIO]
    changed = [divmod(at // 4, 800) for at in range(0, len(boosted), 4)
               if boosted[at : at + 4] != standard[at : at + 4]]  # fmt: skip
    check(
        changed and all(abs(i - x) <= 8 and min(abs(y - row) for row in VOLUME_ROWS) <= 8
                        for y, i in changed),
        f"{unit.source}: Boost changes more than the dots",
    )  # fmt: skip
    choose_volume(drive, False)
    check(volume_menu(drive, False) == standard, f"{unit.source}: Standard restores the menu")
    choose_volume(drive, True)
    return boosted


def inputs(drive):
    """Front and rear inputs: volume and the amplifier's Sound page."""
    drive.audio(AUX)
    boosted = volume(drive)
    sound(drive, 2)
    check(volume_menu(drive, True) == boosted, "AUX keeps Boost through Sound")
    drive.back()
    drive.wait(10000)  # the program repaints the same picture once, after several openings
    drive.audio(RADIO)
    if REAR in drive.sources:
        drive.audio(REAR)
        drive.stable()
        sound(drive, 1)
        drive.audio(RADIO)


def sound(drive, item):
    """Sound opens on the source in use and its balance reaches the amplifier."""
    unit = drive.unit
    drive.item(item)
    check(unit.sound_page is not None, f"{unit.source}: Sound opens")
    drive.shot(f"sound-{unit.source}")
    levels = unit.levels
    drive.press("right", "enter", "right", "back", "back")
    drive.wait()
    check(unit.levels != levels, f"{unit.source}: balance changes")
    check(unit.sound_page is None, "Sound closed")
    unit.amplifier.levels = levels  # the next source starts from the same settings


def bluetooth(drive):
    drive.audio(BT_AUDIO)
    drive.stable()
    drive.item(0)
    drive.shot("bluetooth-menu")
    drive.back()
    volume(drive)  # its own setting, not the AUX input's
    volume_menu(drive, True)
    choose_volume(drive, False)  # left at Standard, unlike the inputs
    drive.state(BT_AUDIO, "Bluetooth menu closed")
    drive.audio(RADIO)


def video(drive):
    unit = drive.unit
    drive.video(TV)
    drive.stable()
    drive.video(DVD)
    drive.stable()
    drive.video(VIDEO_AUX)
    screen = unit.frame
    drive.item(0)
    check(unit.frame != screen, "picture controls open")
    closed = unit.frame
    unit.monitor.calls.clear()
    drive.press("enter")  # Brightness, the first row, opens its slider
    drive.wait()
    drive.press("up")
    check(18 in unit.monitor.calls, "brightness reaches the monitor")
    check(unit.frame != closed, "the slider shows")
    drive.press("enter")
    drive.wait()
    drive.shot("brightness")
    drive.back()
    volume(drive)
    if REAR in drive.sources:
        drive.item(0)
        drive.pick(6)
        check(unit.selection.rear, "video to the rear")
        drive.item(0)
        drive.shot("rear-video")
        drive.pick(7)
        check(not unit.selection.rear, "rear video off")
    drive.audio(RADIO)


def retained_volume(drive):
    """Each source keeps its own input volume after all the others were in use."""
    for source in (AUX, BT_AUDIO, VIDEO_AUX):
        if source == VIDEO_AUX:
            drive.video(source)
        elif source in drive.sources:
            drive.audio(source)
        else:
            continue
        volume_menu(drive, source != BT_AUDIO)
        drive.back(2 if source == BT_AUDIO else 1)
    drive.audio(RADIO)


def station_fix(drive):
    """The DAB options' checkbox reaches the receiver and survives a return to digital radio."""
    unit = drive.unit

    def options():
        drive.item(3)
        drive.press("enter")
        drive.wait(1500)
        drive.state(DAB, "station fix")
        drive.item(0)
        # Display artist and track, then Station fix. With reception, Station list is above them.
        drive.press(*["down"] * (2 if unit.selection.digital.services else 1))
        drive.wait()
        return unit.frame

    def leave():
        drive.back()
        drive.item(3)
        drive.press("down", "enter")
        drive.wait(1500)
        drive.state(RADIO, "back on FM")

    def toggle(following):
        since = drive.count()
        drive.press("enter")
        drive.wait()
        request = bytes((0x7F, 0x43, 0, 0x0C, 0x28, 2, 1, following))
        check((0x9C05, request) in drive.sent(since), "Station fix is sent")
        return unit.frame

    clear = options()
    ticked = toggle(0)
    check(ticked != clear, "Station fix ticks")
    drive.shot("station-fix")
    leave()
    check(options() == ticked, "Station fix stays ticked")
    check(toggle(1) == clear, "Station fix clears")
    leave()


def bands(drive):
    """The band list: each empty band, digital radio if fitted, and FM with its stations."""
    unit = drive.unit
    first = int(DAB in drive.sources)
    for row, band, name in ((1, MW, "mw"), (2, SW, "sw"), (3, LW, "lw"), (0, FM, "fm")):
        # Medium, short and long wave have no Info, which moves the band item left.
        drive.item(3 if unit.tuner.band == FM else 2)
        drive.pick(first + row)  # the list opens on its top row
        drive.wait(1500)
        check(unit.tuner.band == band, f"{name}: band {unit.tuner.band:#x}")
        drive.state(RADIO, name)
        check(unit.dialog == (MAIN if band == FM else "UI_RadioAMMainEcDialog"), name)
        drive.shot(name)
    if first:
        frames = []
        for attempt in range(2):
            drive.item(3)
            drive.press("enter")
            drive.wait(1500)
            drive.state(DAB, f"DAB {attempt}")
            drive.shot("dab")
            frames.append(unit.frame)
            since = drive.count()
            drive.item(2)  # Info
            check((0x9402, bytes.fromhex("018100dd10")) in drive.sent(since), "DAB Info is asked for")
            check(unit.frame != frames[-1], "DAB Info shows")
            drive.shot("dab-info")
            drive.press("enter")
            drive.wait()
            drive.item(3)
            drive.press("down", "enter")
            drive.wait(1500)
            drive.state(RADIO, "back on FM")
        check(frames[0] == frames[1], "DAB repeats")
        station_fix(drive)


def settings(drive, resources):
    """All media, then System's German and night while AVUnit is hidden."""
    unit = drive.unit
    for source in drive.media:
        drive.audio(source)
    english = unit.frame
    for language, night, name in ((4, True, "german-night"), (4, False, "german"), (1, False, "en")):
        unit.show(0x09000B00)
        unit.tick(750)
        unit.apply_settings(language, night)
        unit.show(AUDIO)
        drive.wait(1500)
        drive.state(INTERFACE, name)
        drive.shot(f"mi-{name}")
        check((unit.frame == english) == (name == "en"), f"{name}: painted")
    drive.audio(RADIO)
    check(unit.tuner.frequency == 1055, "the station is kept")


def refusals(unit):
    """What is not fitted or not known stops the run and leaves the selection."""
    def command(number, data):
        return struct.pack("<II", number, len(data)) + data

    pair = bytes(unit.selection.pair)
    cases = [
        (command(0x9402, pair + bytes((0, 0x12, 0x70, 0, 0))), "an unknown source"),
        (command(0x9402, pair + bytes((0, 0x12, 0x60, 0, 0))), "the input without the interface"),
        (command(0x9402, bytes((3, 2, 0, 0x12, 0x32, 0, 0))), "a request from another source"),
        (command(0x9402, pair + bytes((0, 0x12, 0x32, 1, 0))), "a rear selector with the rear output off"),
        (command(0x9A01, bytes((5, 0x10, 0, 1))), "an unknown card reader"),
    ]
    if DAB not in unit.sources:
        cases += [
            (command(0x9402, pair + bytes((0, 0x12, 0x95, 0, 0))), "digital radio without it"),
            (command(0x910B, bytes(5)), "rear output without rear equipment"),
        ]
    before = unit.source, unit.audio, unit.video
    for arguments, what in cases:
        try:
            unit.sub_cpu_requests.answer(0, arguments)
        except GuestError:
            pass
        else:
            check(False, what + " fails")
    check((unit.source, unit.audio, unit.video) == before, "refusals change nothing")
    try:
        unit.set_sources(line_status(ALL_SOURCES if DAB not in unit.sources else SOURCES))
    except ValueError:
        pass
    else:
        check(False, "the fitted equipment cannot change")


def announcements(drive):
    """The favourite key with each source in front, on its screen and over its options."""
    unit = drive.unit

    def toggle(label):
        source, was, tuner = unit.source, traffic(unit), unit.tuner.band
        front = unit.process.u32(unit.manager + 0x2AC)
        before = unit.frame, unit.dialog, pairs(unit)
        for value in (1 - was, was):
            since = drive.count()
            unit.announcements()
            unit.tick(500)
            sent = [data for command, data in drive.sent(since) if command == 0x9402]
            check(sent == [bytes((1, tuner, 0, 0xD1, value, 0))], f"{label}: {sent}")
            check(traffic(unit) == value, f"{label}: announcements {value}")
            check(unit.source == source and unit.target is None, f"{label}: source kept")
            check(unit.process.u32(unit.manager + 0x2AC) == front, f"{label}: screen kept")
            check((unit.dialog, pairs(unit)) == before[1:], f"{label}: dialog and line kept")
        check(unit.frame == before[0], f"{label}: two presses restore the screen")

    for source in [*drive.media, *(s for s in (BT_AUDIO, REAR, AUX) if s in drive.sources)]:
        drive.audio(source)
        toggle(str(source))
    drive.item(0)  # the open options of the last of them
    toggle("options")
    drive.back()
    for source in (TV, DVD, VIDEO_AUX):
        drive.video(source)
        toggle(str(source))
    drive.audio(RADIO)
    if DAB in drive.sources:
        drive.item(3)
        drive.press("enter")
        drive.wait(1500)
        drive.state(DAB)
        toggle("DAB")
        drive.item(3)
        drive.press("down", "enter")
        drive.wait(1500)
    drive.state(RADIO, "after announcements")


def lap(drive):
    for source in (DISC, SD, INTERFACE, RADIO):
        drive.audio(source)
    drive.video(TV)
    drive.video(DVD)
    drive.audio(RADIO)


def run(resources, sources, folder):
    status = line_status(sources)
    status[3001], status[3002] = 1, 3  # a Telephone selection that AVUnit must keep
    begin = perf_counter()
    unit = AVUnit(resources.image, resources, now=START, line_status=status)
    try:
        boot = perf_counter() - begin
        drive = Sources(unit, sources, folder)
        check_program(unit.process)
        drive.state(RADIO, "boot")
        home = unit.frame
        if REAR in sources:
            radio_rear(drive)
        media(drive)
        inputs(drive)
        if BT_AUDIO in sources:
            bluetooth(drive)
        video(drive)
        retained_volume(drive)
        bands(drive)
        check(unit.tuner.frequency == 1055 and unit.tuner.slots[2] == 1055, "FM and presets kept")
        settings(drive, resources)
        drive.tab(VIDEO_TAB)
        drive.audio(RADIO)
        announcements(drive)
        lap(drive)
        p = unit.process
        before = p.heap_used, sum(p.live.values()), len(p.objects)
        drive.times.clear()
        for _ in range(2):
            lap(drive)
        after = p.heap_used, sum(p.live.values()), len(p.objects)
        check(after[0] - before[0] <= 64 << 10, f"heap grows {after[0] - before[0]}")
        check(unit.frame == home or unit.source == RADIO, "back on the radio")
        refusals(unit)
        check(not unread(unit), "no IPI reply is left unread")
        check_program(p)
        ordered = sorted(drive.times)
        print(
            f"{drive.name}: boot {boot:.2f} s, {drive.inputs} keys, "
            f"warm key p95 {ordered[ceil(0.95 * len(ordered)) - 1] * 1000:.1f} ms, "
            f"heap {p.heap_used}, warm heap/live/handles {before} -> {after}"
        )
    finally:
        unit.close()


if __name__ == "__main__":
    import ce

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    shots = Path(tempfile.mkdtemp(prefix="comand-sources-"))
    print(f"Frames in {shots}")
    for equipment in (SOURCES, ALL_SOURCES):
        start = perf_counter()
        run(loaded, equipment, shots)
        print(f"  passed in {perf_counter() - start:.1f} s")
