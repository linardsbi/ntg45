"""Audio and Video in the Mac window: its routing without a window, and its tour.

`check_window(resources)` drives the window's `Controller` and `Dialogs` with the programs and
no window. `capture_av(view, shot)` is the part of `--capture` that uses AVUnit's own menus,
with keys and, where `av_hit` reads the screen, clicks.
"""

from datetime import datetime

from av_menu import AVMenu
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
    VIDEO_AUX,
)
from machine import GuestError
from menu import ALL_SOURCES, MAIN, Menu
from settings_peer_checks import design
from system_menu import SystemMenu
from tuner import FM, LW, MW, SW
from unit import KEYS

ENTER, BACK, UP, DOWN = KEYS["enter"], KEYS["back"], KEYS["up"], KEYS["down"]
RIGHT = KEYS["right"]
TUNED = 957  # the frequency typed in by hand
NAMES = {
    DISC: "disc",
    SD: "memory-card",
    REGISTER: "music-register",
    AUX: "aux",
    USB: "usb",
    INTERFACE: "media-interface",
    BT_AUDIO: "bluetooth-audio",
    REAR: "rear",
}
VIDEO_ROWS = (TV, DVD, VIDEO_AUX)


def settle(dialogs):
    """Give the program in front the time the window loop would."""
    if unit := dialogs.system_input:
        for _ in range(80):
            if not unit.transitioning:
                break
            unit.tick(50)
        else:
            raise RuntimeError("System animation did not finish")
    if av := dialogs.av_input:
        # Let delayed writes, the dial and replies reach the screen.
        quiet, drawn = 0, av.frame
        for _ in range(60):
            av.tick(32, av.clock())
            quiet = quiet + 1 if av.frame is drawn else 0
            drawn = av.frame
            # Memory info waits for a one-second busy notice before replacing the list.
            if quiet >= 16 and not av._busy:
                break


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND window check failed: {what}")


def footer(index):
    """Open a footer item of an Audio or Video screen from anywhere on it."""
    return (DOWN, *(KEYS["left"],) * 5, *(RIGHT,) * index, ENTER)


def pick(row):
    """Choose a row of an open list, counted from its top."""
    return (*(UP,) * 12, *(DOWN,) * row, ENTER)


class _Headless:
    """What `Controller` needs of the display."""

    def __init__(self, resources, menu):
        from dialogs import Dialogs

        self.resources, self.menu = resources, menu
        self.dialogs = Dialogs(menu, resources)
        self.dialogs.fixed_time = datetime(2013, 6, 26, 8, 53)
        self.dialogs.strict = True
        self.top_focus = self.footer_focus = False
        self.footer_cursor = 0
        self._footer_rows = ()
        self.position = None
        self.panel_targets = ()
        self.body_targets = ()


class _Pressed:
    """System's keys as the window gives them, for the settings peer's helpers."""

    def __init__(self, step, dialogs):
        self.step, self.dialogs = step, dialogs

    def press(self, *names):
        for name in names:
            key = KEYS[name]
            self.step(2 if key == BACK else key)

    def __getattr__(self, name):
        return getattr(self.dialogs.system, name)


def check_window(resources):
    """With every source fitted. The capture tours cover both equipment sets."""
    from main import Controller

    menu = Menu(resources.image, ALL_SOURCES)
    view = _Headless(resources, menu)
    try:
        _routes(view, Controller(view))
    finally:
        view.dialogs.close()
        menu.close()
    print("Passed Audio and Video in the window: tabs, state, settings, reset and failure")


def _routes(view, ctrl):
    dialogs, menu = view.dialogs, view.menu

    def step(*keys):
        for key in keys:
            ctrl.key(key)
            dialogs.activate()
            settle(dialogs)

    def on(base, source=None):
        check(menu.active == base, f"tab {menu.active}, not {base}")
        av = dialogs.av_input
        check(bool(av) == (base in (2000, 4000)), f"AVUnit in front at {base}")
        if av:
            check(av.base == base, f"AVUnit on {av.base}, not {base}")
        if source:
            check(dialogs.av.source == source, f"source {dialogs.av.source}, not {source}")
            check(menu.selected[base] == source or source == DAB, f"line {menu.selected}")

    dialogs.activate()
    on(2000, RADIO)
    av = dialogs.av
    check(dialogs.station == ("Atlanta", "GA-Atlanta-KEC80"), "boot station")
    step(19)
    station = dialogs.station
    check(station and station[0] != "Atlanta", "the dial turns")
    step(8)
    check(dialogs.station != station, "the wheel turns the dial")
    step(7)
    check(dialogs.station == station, "and back")
    for tab, base in ((33, 3000), (31, 1000), (36, 6000)):
        step(tab)
        on(base)
        check(dialogs.station == station, f"station kept on {base}")
    step(32)
    on(2000, RADIO)
    # The Video tab by its number, and back, keeping both selections.
    step(34)
    on(4000, DVD)
    check(dialogs.station is None, "video has no radio sound")
    step(33, 34)
    on(4000, DVD)
    step(34)  # on the tab in front this opens its list
    step(*pick(VIDEO_ROWS.index(TV)))
    on(4000, TV)
    step(32)
    check(dialogs.station == station, "the station returns")
    # A media source, then another application and back.
    rows = [source for source in menu.sources if source != DAB]
    step(32, *pick(rows.index(DISC)))
    on(2000, DISC)
    check(dialogs.station is None and menu.selected[2000] == DISC, "disc is silent")
    step(35)
    check(dialogs.foreground is dialogs.system and dialogs.station is None, "System")
    step(32)
    on(2000, DISC)
    step(32, *pick(rows.index(RADIO)))
    on(2000, RADIO)
    check(dialogs.station == station, "radio again")
    _settings(view, step, on, station)
    dialogs.favourite()  # nothing assigned: the unit's notice
    dialogs.system.notices.tick(20000)
    # A device reset replaces both programs and starts on the boot station.
    dialogs.system.notices._reset = True
    step(35)
    check(dialogs.av is not av and not av.process.ptr, "a new AVUnit after the reset")
    check(dialogs.station == ("Atlanta", "GA-Atlanta-KEC80"), "boot station after the reset")
    step(32)
    on(2000, RADIO)
    # A fault closes the program and leaves the other applications usable.
    dialogs.strict = False

    def fail():
        raise GuestError("simulated fault")

    dialogs.guard(AVMenu, fail)
    check(dialogs.av is None and dialogs.station is None, "failed AVUnit is closed")
    check(dialogs.failed[AVMenu] == "simulated fault", "the failure is reported")
    step(32, 1, 17, 33)
    on(3000)
    step(34)
    check(menu.active == 4000 and not dialogs.av and not menu.submenu, "no list for a stopped tab")
    step(35)
    check(dialogs.foreground is dialogs.system and SystemMenu not in dialogs.failed, "System")


def _settings(view, step, on, station):
    """System's night design reaches AVUnit while it is hidden. `av_checks` has the languages."""
    dialogs = view.dialogs
    av, plain = dialogs.av, dialogs.av.frame
    pressed = _Pressed(step, dialogs)

    def system():
        step(35)
        pressed.press("left", "left", "left")  # to Settings, where the helpers start

    system()
    design(pressed, 2)
    step(32)
    on(2000, RADIO)
    check(av.frame != plain and dialogs.night, "night")
    system()
    design(pressed, 3)
    step(32)
    check(av.frame == plain and dialogs.station == station, "day again")
    check(dialogs.av is av, "one AVUnit throughout")


def bluetooth(view, shot):
    """The device list and Volume are separate rows when Telephone is connected."""
    from av import NOTHING_FOUND, SEARCH_NOTICE
    from av_hit import _front, hit
    from telephone import INQUIRY_MS

    av = view.dialogs.av
    check(av.link and av.link.phone is view.dialogs.hmi.router.phone, "Telephone connected")
    notices = av.link.notices
    shot("bluetooth-options", *footer(0))
    check(hit(av, 177, 320) == (ENTER,), "device list enabled")
    shot("bluetooth-devices", (177, 320))
    check(tuple(_front(av)) == (18,) and not hit(av, 365, 210), "empty device list")
    shot("bluetooth-device-options", (770, 30))
    check(tuple(_front(av)) == (18, 29), "external authorisation offered")
    shot("bluetooth-wait", (650, 30))
    check(tuple(_front(av)) == (147,) and not hit(av, 615, 440), "wait with Back")
    shot("bluetooth-cancel", (79, 444))
    check(tuple(_front(av)) == (18, 29), "Back returns to device options")
    shot("bluetooth-search", (220, 227), (160, 30))
    check(notices.active and notices.controls.tag == SEARCH_NOTICE, "updating")
    av.tick(INQUIRY_MS, av.clock())
    check(notices.active and notices.controls.tag == NOTHING_FOUND, "no devices found")
    view.screen()
    shot("bluetooth-empty")
    shot("bluetooth-volume", 1, (28, 27), (190, 390))
    check(33 in _front(av) and not av.selection.boost, "Bluetooth volume starts at Standard")
    shot("bluetooth-boost", (677, 445), *footer(0), (190, 390))
    check(33 in _front(av) and av.selection.boost, "Bluetooth Boost retained")
    shot("bluetooth-closed", 2, 2)


def capture_av(view, shot):
    """AVUnit's sources, radio controls, Sound, every band and Video, with real input."""
    dialogs, menu = view.dialogs, view.menu
    av = dialogs.av
    rows = [source for source in menu.sources if source != DAB]
    extended = DAB in menu.sources

    def open_list(name, key, base):
        if not (dialogs.av_input and av.base == base):
            shot(f"{name}-tab", key)
        shot(f"{name}-list", key)

    def select(name, source):
        open_list(name, 32, 2000)
        shot(name, *pick(rows.index(source)))
        check(av.source == source, f"{name}: source {av.source}")
        check(menu.selected[2000] == source and dialogs.station is None or source == RADIO, name)

    def video(name, source):
        open_list(name, 34, 4000)
        shot(name, *pick(VIDEO_ROWS.index(source)))
        check(av.source == source, f"{name}: source {av.source}")
        check(menu.selected[4000] == source and dialogs.station is None, name)

    def tuned(what):
        check(dialogs.station and av.tuner.band == FM, what)
        return av.shown_frequency

    def wake(name):
        """A video picture hides its bars after a while, and Enter brings them back."""
        if av.bars_hidden:
            shot(name, 1)

    shot("fm-home", 32)
    shot("source-closed", 2, 17)  # back to the dial
    # The dial and its five stations, each a different picture with RDS names.
    frames, seen = {}, []
    for i in range(5):
        shot(f"fm-station-{i + 1}", 19)
        seen.append(tuned("seek"))
        frames[seen[-1]] = av.frame
    check(len(frames) == 5 and len(set(frames.values())) == 5, f"five stations {seen}")
    frequency = seen[-1]
    shot("fm-wheel", 8)
    check(tuned("wheel") != frequency, "the wheel turns the dial")
    shot("fm-wheel-back", 7)
    check(tuned("wheel back") == frequency, "the wheel turns back")
    shot("fm-stored", 40)  # Option+0 stores the station as preset ten
    check(av.tuner.slots[9] == frequency, "Option+0 stores a station")
    shot("fm-other", 19)
    shot("fm-recalled", 30)  # 0 has no tab, so the radio takes it
    check(tuned("recall") == frequency, "0 recalls the last memory")
    shot("radio-info", (431, 443))
    shot("radio-info-closed", 1)
    shot("radio-options", (62, 443))
    check(av.dialog == "UI_RadioSubFMEcDialog", "radio options")
    shot("station-list", 1)
    check(av.dialog == "UI_RadioStationListEcDialog", "station list")
    shot("station-picked", 17, 1)
    shot("frequency-entry", *footer(0), 17, 1)
    check(av.dialog == "UI_RadioEnterFreqDialog", "frequency entry")
    shot("frequency-typed", 39, 35)
    shot("frequency-tuned", 37, 1)
    check(tuned("keypad") == TUNED, f"direct entry, {av.shown_frequency}")
    shot("fm-presets", (264, 447))
    check(av.dialog == "UI_RadioMemoryListDialog", "preset list")
    shot("fm-preset-tuned", 33)  # a number picks a preset while the list shows
    check(tuned("preset") == av.tuner.slots[2], "number recalls in the list")
    shot("radio-bands", (573, 441))
    check(av.dialog == "UI_RadioSubMenuCenterEcDialog", "band list")
    shot("radio-no-signal", *pick(int(extended) + 1))
    check(av.tuner.band == MW and dialogs.station is None, "medium wave")
    shot("mw-entry", (100, 440), (110, 265 if extended else 384))
    check(av.dialog == "UI_RadioEnterFreqDialog", "MW frequency entry")
    shot("mw-stored", 39, 39, 39, 47)  # 999 kHz to slot 7
    wave = av.tuner.waves[MW]
    check((wave.slot, wave.channel) == (7, 52), "MW preset stored with Option+7")
    shot("mw-next", 19)
    check(wave.channel == 53, "MW seek")
    shot("mw-recall", 37)
    check((wave.slot, wave.channel) == (7, 52), "MW preset recalled by key")
    shot("mw-presets", 19, (310, 444))
    shot("mw-picked", (310, 447))
    check((wave.slot, wave.channel) == (7, 52), "MW preset recalled by click")
    for row, band, name in ((2, SW, "short-wave"), (3, LW, "long-wave")):
        shot(name, (510, 446), *pick(int(extended) + row))
        check(av.tuner.band == band and dialogs.station is None, name)
    shot("fm-return", (510, 446), *pick(int(extended)))
    check(tuned("back on FM"), "FM again")
    if extended:
        shot("digital-bands", (573, 441))
        shot("digital-radio", *pick(0))
        check(av.source == DAB and menu.selected[2000] == RADIO, "DAB under Radio")
        check(dialogs.station is None, "DAB is silent")
        shot("dab-info", *footer(2))
        shot("dab-info-closed", 1)
        from av_dab import EAST, WEST
        from av_dab_checks import (
            ALFA,
            BETA,
            CORA,
            CURRENT,
            NEXT,
            ROW_BETA,
            STATION_LIST,
            Guest,
        )

        digital = Guest(av)
        shot("dab-stations", (91, 445), STATION_LIST)
        digital.rows(programmes=True)
        current = av.frame
        shot("dab-next", NEXT)
        check(av.frame != current, "DAB next programmes")
        shot("dab-current", CURRENT)
        check(av.frame == current, "DAB current programmes")
        shot("dab-beta", ROW_BETA)
        digital.on(BETA, EAST)
        shot("dab-store", 47)
        shot("dab-cora", 19)
        digital.on(CORA, WEST)
        shot("dab-alfa", 19)
        digital.on(ALFA, WEST)
        shot("dab-recall", 37)
        digital.on(BETA, EAST)
        check(dialogs.station is None, "DAB preset seven")
        shot("dab-bands", *footer(3))
        shot("fm-from-dab", *pick(1))
        check(tuned("from DAB"), "FM again")

    # Sound, with both axes of balance and fader.
    levels = av.levels
    shot("sound", (720, 444))
    check(av.sound_page and av.sound_page.name == "main", "Sound")
    shot("sound-bass", (214, 228), (214, 340))
    check(av.sound_page.name == "bass" and av.levels[1] < 0, f"bass down {av.levels}")
    shot("sound-bass-closed", (214, 376))
    shot("sound-treble", (70, 228), (70, 60))
    check(av.sound_page.name == "treble" and av.levels[0] > 0, f"treble up {av.levels}")
    shot("sound-treble-closed", (70, 376))
    shot("sound-balance", (546, 255), (542 + 6 * 4, 258 - 6 * 5))
    check(av.levels[2:] == (4, 5), f"balance and fader {av.levels}")
    shot("sound-fm", 2, 2)
    check(av.sound_page is None and av.levels != levels, "back on the radio")

    # Another application keeps the station, the settings and AVUnit's screen.
    station = dialogs.station
    shot("radio-behind-telephone", 33)
    check(dialogs.station == station, "station kept behind Telephone")
    shot("radio-returns", 32)
    check(av.dialog == "UI_RadioFMMainEcDialog", "the radio screen again")
    check(dialogs.station == station, "the same station")

    for source in rows:
        if source == RADIO:
            continue
        name = NAMES[source]
        select(name, source)
        if source == DISC:
            shot("media-list", *footer(0))
            shot("media-closed", 2)
        elif source == INTERFACE:
            shot("media-options", *footer(0))
            shot("media-options-closed", 2)
        elif source == REGISTER:
            shot("register-options", *footer(0))
            shot("register-capacity", 1)
            check(av.process.u32(av.manager + 0x2AC) == 27, "Memory info opened")
            shot("register-closed", 2, 2)
        elif source == AUX:
            shot("aux-volume", *footer(1))
            shot("aux-boost", *pick(1))
            check(av.selection.boost, "input volume")
            shot("aux-volume-closed", 2)
        elif source == BT_AUDIO:
            bluetooth(view, shot)
        check(dialogs.station is None, f"{name} is silent")
    shot("audio-scroll", 32, *(UP,) * 12, *(DOWN,) * (len(rows) - 1))
    shot("audio-scroll-closed", 2)
    select("fm-again", RADIO)
    check(dialogs.station, "FM plays again")

    video("tv", TV)
    video("video-dvd", DVD)
    video("video-aux", VIDEO_AUX)

    def visible_signal():
        check(
            view.drawn[av.EXE] is av.shown and av.shown is not av.frame,
            "the monitor picture reaches the window",
        )

    visible_signal()
    wake("video-bars")
    shot("aux-picture", *footer(0))
    for setting, name in ((18, "brightness"), (25, "contrast"), (29, "colour")):
        before = av.frame
        av.monitor.calls.clear()
        move = () if setting == 18 else (DOWN,)
        shot(f"aux-{name}", *move, ENTER, UP)
        check(setting in av.monitor.calls and av.frame != before, f"{name} reaches the monitor")
        visible_signal()
        shot(f"aux-{name}-closed", ENTER)
    shot("aux-aspect", DOWN, DOWN, ENTER, 2)
    shot("aux-four-thirds", UP, ENTER)
    visible_signal()
    # The guest leaves a 610-pixel opening. The pillars must retain the guest pixels.
    row = 240 * 800 * 4
    line = av.shown[row : row + 3200]
    raw = av.frame[row : row + 3200]
    check(line[:380] == raw[:380] and line[-380:] == raw[-380:], "4:3 keeps its pillars")
    check(line[380:384] != raw[380:384] and line[-384:-380] != raw[-384:-380], "4:3 width")
    wake("aux-controls")
    shot("aux-wide", *footer(0), *pick(3), 2)
    if REAR in menu.sources:
        wake("rear-bars")
        shot("rear-video", *footer(0), *pick(6))
        check(av.selection.rear, "video to the rear")
        wake("rear-off-bars")
        shot("rear-video-off", *footer(0), *pick(7))
        check(not av.selection.rear, "rear off")
    shot("video-behind-navigation", 31)
    shot("video-returns", 34)
    check(av.source == VIDEO_AUX and menu.active == 4000, "Video is kept")
    shot("fm-from-video", 32)
    check(dialogs.station and menu.active == 2000 and av.source == RADIO, "back to the radio")
    check(MAIN[1] == 2000 and dialogs.av is av, "one AVUnit throughout")
