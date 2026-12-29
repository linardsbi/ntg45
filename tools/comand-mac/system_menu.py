"""Translate Mac input and elapsed time for the System application."""

from datetime import datetime, timedelta
from time import monotonic

from ccn import BODY, FOOTER, INSTRUMENTS, ROOT_SCREEN, TABS, CarConditioner
from ccn_hit import bar_index, hit
from machine import GuestError
from menu import line_status
from prompts import HMI

# The rotary control visits the tab bar, the selected instrument and the command row.
AREAS = (TABS, BODY, FOOTER)


class SystemMenu(CarConditioner):
    # Called with the milliseconds passed, for hidden programs that still have work.
    background = None

    def __init__(self, resources, menu, fixed_time=None, clock=None, **unit):
        """`clock` is the time to start at if not the usual one. `unit` goes to the program."""
        self.menu, self.fixed_time = menu, fixed_time
        self._shared = unit.get("notices")  # the window's presenter, kept by a replacement
        self.prompts = None
        self._base = clock or fixed_time or datetime.now()
        self._at = self._last = self._input = monotonic()
        status = line_status(menu.sources, menu.selected.values())
        super().__init__(
            resources.image,
            resources,
            True,
            self._base,
            resources.language,
            line_status=status,
            **unit,
        )
        self._last = monotonic()

    def close(self):
        if self.prompts:
            self.prompts.close()
        super().close()

    def _set_clock(self, message):
        if not super()._set_clock(message):
            return False
        # The guest can jump virtual time during an animation. Count real elapsed
        # seconds separately so that turning the knob does not advance the clock.
        value = self.process.clock[0]
        if abs((value - self.now()).total_seconds()) >= 2:
            self._base, self._at = value, monotonic()
        return True

    def now(self):
        return (
            self._base
            if self.fixed_time
            else self._base + timedelta(seconds=monotonic() - self._at)
        )

    @property
    def brightness(self):
        return 0.4 + min(10, self.level) * 0.06

    @property
    def notice(self):
        return self.notices.message

    @property
    def restart(self):
        return self.notices.restart

    @property
    def panel(self):
        return self.notices.panel

    @property
    def refreshing(self):
        # A settings change can trigger a second paint after the first key frame.
        return self.transitioning or self.notices.active or monotonic() - self._input < 0.25

    def key(self, code):
        super().key(code)
        self._input = monotonic()

    def advance(self):
        """Advance the visible guest, reporting whether the Mac needs a repaint."""
        instant = monotonic()
        elapsed = int(1000 * (instant - self._last))
        if elapsed < 1:
            return False
        self._last += elapsed / 1000
        before = self.frame, self.notice
        now = self.now()
        # A long host sleep does not need a replay of every missed frame.
        self.tick(min(elapsed, 1000), now)
        if self.background:
            self.background(min(elapsed, 1000))
        if self.local_time.replace(second=0, microsecond=0) != now.replace(second=0, microsecond=0):
            self.update_time(now)
        due = self.settings.restored is not None and not self.notices.active
        return due or self.frame is not before[0] or self.notice != before[1]

    def restored(self):
        """Restart the unit after a system import, which its assignment needs.

        None until the import's result notice has closed and the program is at rest.
        Otherwise the unit to use from now on, with this one closed."""
        sector = self.settings.restored
        if sector is None or self.notices.active or not self.idle:
            return None
        self.resources.language = self.state["language"]
        unit = type(self)(
            self.resources,
            self.menu,
            self.fixed_time,
            clock=self.now(),
            sector=sector,
            notices=self._shared,
        )
        unit.background = self.background
        try:
            unit.settings.resume(self.settings.settings, self.settings.storage)
            unit._settle(tick=True)
        except BaseException:
            unit.close()
            raise
        self.close()
        return unit

    def home(self, route=ROOT_SCREEN):
        self._last = monotonic()
        self.set_sources(line_status(self.menu.sources, self.menu.selected.values()))
        self.resume(route)
        self.update_time(self.now())

    def _focus(self, area):
        difference = AREAS.index(area) - AREAS.index(self.area)
        for _ in range(abs(difference)):
            self.key(16 if difference < 0 else 17)
        if self.area != area:
            raise GuestError("System did not focus the requested controls")

    def _bar(self, area, index):
        self._focus(area)
        distance = index - self.focus
        for _ in range(abs(distance)):
            self.key(18 if distance < 0 else 19)
        if self.focus == index:
            self.key(1)

    def click(self, layout, x, y):
        keys = hit(self, x, y)
        if keys is not None:
            self.keys_to_row(keys)
            return
        if not self.fullscreen:
            top = layout.bar_y <= y < layout.bar_y + 60
            if top or y >= layout.bands[-1]:
                index = bar_index(self, x, top=top)
                if index is not None:
                    self._bar(TABS if top else FOOTER, index)
                return
            if y < layout.bar_y:
                return
        for _, cx, cy in layout.arrows:
            if (cy >= layout.bands[-1]) == self.fullscreen:
                width = 248 if self.fullscreen else 86
                if (x if cx < 400 else 799 - x) < width and abs(cy - y) <= 35:
                    self._focus(BODY)
                    self.key(18 if cx < 400 else 19)
                    return
        self._focus(BODY)
        self.key(1)

    def turn(self, delta):
        if self.active in INSTRUMENTS.values():
            self.key(18 if delta < 0 else 19)
        else:
            self.key(16 if delta < 0 else 17)

    def favourite(self):
        if not self.prompts:
            self.prompts = HMI(self.resources)
        return self.prompts.favourite(self.assignment)

    def show_fullscreen(self, route):
        self.home(route)
        if not self.fullscreen:
            self._focus(BODY)
            self.key(1)

    def switch_off(self):
        self.home()
        self._bar(FOOTER, 2)

    def unavailable(self):
        self.notices.show(0xF49)
