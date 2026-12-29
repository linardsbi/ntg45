"""Translate Mac input and elapsed time for the Audio and Video application."""

from time import monotonic

from av import AUDIO, DIGIT, AVUnit
from av_hit import (
    AM,
    AM_PRESETS,
    ENTRY,
    FM,
    PRESETS,
    digital_page,
    hit,
    rotary,
    send,
    tab_keys,
)
from av_sources import DAB, RADIO, VIDEO
from ccn import ROOT_SCREEN
from machine import GuestError
from menu import MAIN, line_status
from unit import KEYS

ENTER, BACK = KEYS["enter"], KEYS["back"]
AV_TABS = (2000, 4000)
LONG_PRESS = 1500  # ms of a number key that stores a preset
RADIO_SCREEN, DAB_SCREEN = 1, 9  # the screen manager's numbers for the radios
# The empty status strip the program leaves at the top, where the monitor draws its clock.
STRIP = 58


def strip_free(frame, width):
    """Whether no menu of the program covers the left `width` pixels of the status strip."""
    row = bytes(frame[:4]) * width
    return all(frame[y * 3200 : y * 3200 + len(row)] == row for y in range(STRIP))


class AVMenu(AVUnit):
    panel = None  # the program draws its own menus

    def __init__(self, resources, menu, clock, media, notices):
        """`clock()` is the wall time the whole unit reads, `media` its card and stick."""
        self.menu, self.clock = menu, clock
        status = line_status(menu.sources, menu.selected.values())
        super().__init__(
            resources.image, resources, True, clock(), status, media=media, notices=notices
        )
        self._last = self._input = monotonic()
        self._moving = False

    def home(self):
        """Leaving for another application keeps the program's menus as they are."""

    @property
    def base(self):
        """The application line id of the tab in front."""
        return 4000 if self.source in VIDEO else 2000

    @property
    def bars_hidden(self):
        """A video picture hides the application line and footer after a while."""
        at = 90 * 3200 + 5 * 4  # in the application line
        return self.frame[at : at + 3] == self.frame[:3]

    @property
    def busy(self):
        """Just operated or still drawing: poll often."""
        return self._moving or monotonic() - self._input < 0.5

    def key(self, code):
        super().key(code)
        self._input = monotonic()

    def hold(self, code, milliseconds):
        super().hold(code, milliseconds)
        self._input = monotonic()

    def advance(self):
        """Advance the visible program, reporting whether it drew a new frame."""
        instant = monotonic()
        elapsed = int(1000 * (instant - self._last))
        if elapsed < 1:
            return False
        self._last += elapsed / 1000
        before, notice = self.frame, self.notices.panel
        # A long host sleep does not need a replay of every missed frame.
        self.tick(min(elapsed, 1000), self.clock())
        self._moving = self.frame is not before
        return self._moving or self.notices.panel != notice

    def leave(self):
        """Hand the display to another program, after the delayed writes have gone out."""
        self._finish_tones()
        self._settle(tick=True)
        self.show(ROOT_SCREEN)  # any screen of another program takes this one off
        self.peer.target = None

    def enter(self, language, night):
        """Take the display back with the unit's current selections and settings."""
        self.set_sources(line_status(self.menu.sources, self.menu.selected.values()))
        self.apply_settings(language, night)
        self.show(AUDIO)
        self.tick(500, self.clock())
        self._last = monotonic()

    def tab(self, base):
        """Reach the Audio or Video tab with the keys. On the tab in front this opens its list."""
        if self.notices.active:
            return  # the notice takes the keys; the window asks again once it has closed
        index = MAIN.index(base)
        # A shortcut may need to leave a nested editor or bring a video's bars
        # back. Resolve each step from the active guest controls after it paints.
        for _ in range(5):
            # A menu over a media source, such as the phone list, offers only Back.
            keys = tab_keys(self, index) or (BACK,)
            waking = keys == (ENTER,) and self.base == 4000 and self.bars_hidden
            send(self, keys)
            self.tick(500, self.clock())
            if keys != (BACK,) and not waking and self.base == base:
                return
        raise GuestError(f"AVUnit did not reach tab {base}")

    def click(self, x, y):
        send(self, hit(self, x, y))

    def turn(self, delta):
        self.key(rotary(self, delta))

    def digit(self, number, save):
        """Give a number key to the radio where it takes one. False leaves it to the tabs."""
        if self.notices.active:
            return False
        screen = self.process.u32(self.manager + 0x2AC)
        if self.source == DAB and screen == DAB_SCREEN:
            page = digital_page(self)
            if not page:
                return False
            presets = page == "presets"
        elif self.source == RADIO and screen == RADIO_SCREEN:
            page = self.mode
            if page == ENTRY:
                if not save:
                    self.key(DIGIT + number)
                return True
            if page not in (AM, FM, AM_PRESETS, PRESETS):
                return False
            presets = page in (AM_PRESETS, PRESETS)
        else:
            return False
        if save:
            self.hold(DIGIT + number, LONG_PRESS)
        elif presets or not 1 <= number <= 6:
            self.key(DIGIT + number)
        else:
            return False
        return True

    def destination(self):
        """The application the program asked HMI Manager for, as a tab id, else None.

        HMI Manager translates the route. Audio and Video stay in this program."""
        target = self.target
        if target is None:
            return None
        self.peer.target = None
        base = next((base for base in MAIN if self.menu.app(22, base) == target), None)
        if base is None:
            raise GuestError(f"unknown AVUnit destination {target:#x}")
        if base not in AV_TABS:
            return base
        self.show(AUDIO)
        if self.base != base:
            self.tab(base)
        return None
