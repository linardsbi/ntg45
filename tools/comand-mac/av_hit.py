"""Which of the unit's keys a click on the original AVUnit.exe (HU45 ECE 13/22) stands for.

`hit` covers the radio, Sound and the twelve media controllers with their lists, panes and
adjustments, the arrows of DAB's station list, and the Search lists, folder view and indexed
Artists, Albums and Tracks of an SD card or USB stick. It reads the settled dialogs and the
painter's drawn objects of the foreground program and writes nothing; no label, station name,
simulated state or frame pixel is used. It needs the frame the click was made on: discard a click
when the route has changed, and handle wake and HMI Manager notices before calling it. `send`
presses the keys, `tab_keys` is a tab accelerator and `rotary` a wheel notch. A wheel, the outer
area beside the dial, a click outside a pane and the scrollbar are pointer conventions for a unit
with a rotary control. All coordinates are native pixels.
"""

import struct

from amplifier import LIMIT
from av import SOUND_SCREEN
from av_sources import CARDS, REGISTER
from ccn_hit import (
    BACK,
    DOWN,
    ENTER,
    GROUP,
    ICON,
    LIST,
    RECT,
    ROW,
    SCREEN,
    SHADOW,
    UP,
    _children,
    _rect,
    _turns,
)
from hmi_hit import Dialog, _rows
from hmi_hit import _pane as _device_pane
from unit import KEYS

LEFT, RIGHT = KEYS["left"], KEYS["right"]
FM, AM, OPTIONS, AM_OPTIONS, PRESETS, AM_PRESETS = range(6)
ENTRY, AM_BANDS, FM_BANDS, STATIONS = 7, 8, 9, 10
RADIO_LISTS = (OPTIONS, AM_OPTIONS, PRESETS, AM_PRESETS, AM_BANDS, FM_BANDS, STATIONS)
TABS, BODY, FOOT = 0, 1, 2
PUSH, POP = (ENTER,), (BACK,)


def _across(n):
    return (RIGHT if n > 0 else LEFT,) * abs(n)


def _front(unit):
    """The screen chain in front of the tuner. Ignore a stale screen array entry."""
    p = unit.process
    node = p.u32(unit.painter.arg + 0x108)
    seen = {}
    while node:
        kind, visible, following, index = struct.unpack("<2I4xI32xI", p.read(node, 52))
        if len(seen) == 12 or kind != SCREEN or index in seen or not visible:
            return {}
        seen[index] = node
        node = following
    return seen


def _visible(p, root, kind, depth=2):
    """Walk only visible composite nodes, bounding depth and width on this build."""
    if not root or not p.u32(root + 4):
        return
    for node in _children(p, root, 32):
        vt, visible = struct.unpack("<2I", p.read(node, 8))
        if not visible:
            continue
        if vt == kind:
            yield node
        if depth and vt in (GROUP, LIST):
            yield from _visible(p, node, kind, depth - 1)


def _control(p, base, index):
    # The caller supplies the CCE subobject, which moves between dialog classes.
    count, controls = struct.unpack("<2I", p.read(base + 0x88, 8))
    return p.u32(controls + 4 * index) if controls and 0 <= index < count <= 16 else 0


def _row(p, row):
    x, y, w, h, tag = struct.unpack("<2h4x2h22xH", p.read(row + 38, 36))
    kind, slot = divmod(tag, 1024)
    return x + SHADOW, y, x + w - SHADOW, y + h, kind, slot


def _bar(p, screens, base, x, y=None, *, body=False):
    """Return a painted slot and both edges of its strip. Omit y to locate the body."""
    screen = screens.get(p.u32(base + 0x78))
    if not screen:
        return None
    for widget in _visible(p, screen, LIST, 3):
        for row in _visible(p, widget, ROW, 0):
            left, top, right, bottom, kind, slot = _row(p, row)
            if not left <= x < right or (y is not None and not (y < bottom and (body or top < y))):
                continue
            ctrl = _control(p, base, kind)
            if ctrl and slot < p.u32(ctrl + 0x38):
                return kind, slot, top, bottom
    return None


def _scroll(p, widget, x, y):
    # Like CCN but the scrollbar can precede a separator under the last overlay.
    overlay = p.u32(widget + 24)
    if not overlay or p.u32(overlay) != GROUP:
        return None
    for bar in _visible(p, overlay, GROUP, 0):
        parts = _children(p, bar, 8)
        if len(parts) != 8 or p.u32(parts[5]) != RECT or p.u32(parts[6]) != ICON:
            continue
        left, top, right, bottom = _rect(p, parts[5])
        if left <= x < right:
            return (UP,) if y < top else (DOWN,) if y >= bottom else ()
    return None


def _pane(p, screens, base, x, y):
    """None outside the pane, () over an inert part of it. Slot order need not match draw order."""
    screen = screens.get(p.u32(base + 0x78))
    if not screen:
        return ()
    group = p.u32(screen + 20)
    if not group or p.u32(group) != GROUP:
        return ()
    # The background can precede both shadows or lie between them.
    background = next(_visible(p, group, RECT, 0), 0)
    widget = next(_visible(p, group, LIST, 0), 0)
    if not background or not widget:
        return ()
    left, _, right, _ = _rect(p, background)
    # DVD and Music Register place the scrollbar beside the list, the changer inside.
    for owner in (widget, group):
        key = _scroll(p, owner, x, y)
        if key is not None:
            return key
    if not left <= x < right:
        return None
    for row in _visible(p, widget, ROW, 0):
        _, top, _, end, kind, slot = _row(p, row)
        if not (0 <= top and top + (slot != 0) <= y < end <= 480):
            continue
        ctrl = _control(p, base, kind)
        if not ctrl or not p.u32(ctrl + 0x1C):
            return ()
        view = p.u32(ctrl + 0x6C)
        capacity, count, _, _, first = struct.unpack("<5I", p.read(view + 0x18, 20))
        items, _, total = struct.unpack("<3I", p.read(ctrl + 0x4C, 12))
        if not (slot < capacity <= 11 and 0 < total <= count <= 256 and first < count):
            return ()
        enabled = struct.unpack(f"<{total}I", p.read(items, 4 * total))
        cursor = first + p.u32(p.u32(ctrl + 0x18) + 0x14)
        item = first + slot
        if item not in enabled or cursor not in enabled:
            return ()
        return _turns(enabled.index(item) - enabled.index(cursor)) + PUSH
    return ()


def _dial(unit, focus, x, y):
    """The rear chain contains the FM marks. Upper and lower lanes have different neighbours."""
    p = unit.process
    screen = p.u32(unit.painter.arg + 0x104)
    if not screen or p.u32(screen) != SCREEN or p.u32(screen + 48) != 44:
        return ()
    rects = [_rect(p, b) for b in _visible(p, screen, RECT, 0)]
    if not rects:
        return ()
    left, top, right, bottom = rects[0]
    if not (left <= x < right and top <= y < bottom):
        return ()
    focus_keys = _turns(BODY - focus)
    if p.u32(unit.fm + 0x3424):  # Info overlays the old dial
        return focus_keys + POP
    if p.u32(unit.fm + 0x3268):  # a turn is still in flight
        return ()
    icons = sorted(struct.unpack("<2h", p.read(a + 20, 4)) for a in _visible(p, screen, ICON, 5))
    # Two dividers split the three text lanes. The selected icon is the needle.
    dividers = sorted(t for l, t, r, b in rects if l == left and r == right and b - t == 1)
    if len(dividers) != 2 or len(icons) not in (1, 5):
        return ()
    middle = len(icons) // 2
    _, ny = icons[middle]
    if not dividers[0] < ny < dividers[1] or not all(top <= cy < bottom for _, cy in icons):
        return ()
    pitch = icons[1][0] - icons[0][0] if middle else (right - left) // 6
    if pitch <= 0:
        return ()
    # The UI is rotary. Assign each painted station a cell from its dot across its label.
    for i, (cx, cy) in enumerate(icons):
        lo, hi = next((a, b) for a, b in zip([top] + dividers, dividers + [bottom]) if a <= cy < b)
        if lo <= y < hi and cx - SHADOW <= x < cx + 2 * pitch:
            return focus_keys + (_across(i - middle) if i != middle else PUSH)
    mid = (left + right) // 2
    if abs(x - mid) >= pitch:
        return focus_keys + (LEFT if x < mid else RIGHT,)
    return focus_keys


def _editor(p, screen, dialog, page, x, y):
    group = p.u32(screen + 20)
    pane = _rect(p, p.u32(group + 20))
    if not (pane[0] <= x < pane[2] and pane[1] <= y < pane[3]):
        return POP
    if page in (1, 2, "picture"):
        # The three picture adjustments use the same tick geometry as the two tone pages.
        limit = 5 if page == "picture" else LIMIT
        ticks = p.u32(p.u32(group + 24) + 20)
        boxes = [_rect(p, b) for b in _visible(p, ticks, RECT, 0)]
        centers = sorted((t + b) // 2 for _, t, _, b in boxes)
        if len(centers) != limit * 2 + 1:
            return ()
        half = (centers[1] - centers[0]) // 2
        if y < centers[0] - half:
            return ()
        if y >= centers[-1] + half:
            return PUSH
        level = limit - min(range(len(centers)), key=lambda i: abs(centers[i] - y))
        if page == "picture":
            return _picture(p, screen, dialog, centers, level)
        (current,) = struct.unpack("<i", p.read(dialog + 0x104, 4))
        return _turns(current - level) if abs(current) <= LIMIT else ()
    for part in _visible(p, group, GROUP, 1):
        bars = list(_visible(p, part, RECT, 0))
        if len(bars) != 2:
            continue
        (a, top, b, bottom), (left, c, right, d) = (_rect(p, z) for z in bars)
        dx, dy = (right - left - (b - a)) // (2 * LIMIT), (bottom - top - (d - c)) // (2 * LIMIT)
        if min(dx, dy) <= 0:
            continue
        if not (left <= x < right and top <= y < bottom):
            return PUSH if y >= bottom else ()
        balance, fader = struct.unpack("<2i", p.read(dialog + 0x104, 8))
        if max(abs(balance), abs(fader)) > LIMIT:
            return ()
        bx = max(-LIMIT, min(LIMIT, round((x - (left + right) / 2) / dx)))
        fy = max(-LIMIT, min(LIMIT, round(((top + bottom) / 2 - y) / dy)))
        return _across(bx - balance) + _turns(fader - fy)
    return ()


def _picture(p, screen, dialog, centers, level):
    # The picture editor previews one step relative to its last accepted value. Accept
    # and reopen between steps. Its preview field is stale on entering a different axis.
    axis = p.u32(dialog + 0x114)
    needle = next(_visible(p, screen, ICON, 5), 0)
    marker = p.u16(needle + 22) if needle else None
    if axis > 2 or marker not in centers:
        return ()
    current = len(centers) // 2 - centers.index(marker)
    (accepted,) = struct.unpack("<i", p.read(dialog + 0x108 + axis * 4, 4))
    if current == level or abs(current - accepted) > 1:
        return ()
    step = (UP,) if current < level else (DOWN,)
    reopen = PUSH + PUSH
    first = step if current == accepted else reopen + step
    return first + (reopen + step) * (abs(current - level) - 1)


# Manager pointer path, screen -> dialog offset on that owner (the first is main),
# CCE adjustment and remembered horizontal slot on the main dialog.
_MEDIA = {
    2: ((0x2D4, 0xEC), {9: 0x30, 77: 0x30}, 12, 0x32FC),  # CD
    5: ((0x2E8, 0x180), {145: 0xEC, 90: 0xEC}, 12, 0x32D0),  # DVD
    6: ((0x2EC,), {145: 0x140}, 16, None),  # TV
    9: ((0x328,), {43: 0x9C, 71: 0x9C, 84: 0x9C, 113: 0x9C, 130: 0x9C}, 16, 0x3250),  # DAB
    10: ((0x2D8, 0xD8), {9: 0x24, 104: 0x2C}, 12, 0x32B0),  # SD
    11: ((0x2DC, 0xD8), {9: 0x24, 104: 0x2C}, 12, 0x32B0),  # USB
    12: ((0x2F4,), {9: 0x160, 107: 0x164}, 12, 0x3268),  # Music Register
    13: ((0x2FC,), {9: 0xD4, 136: 0xD8}, 24, 0x32A0),  # Media Interface
    14: ((0x2F8,), {9: 0xF8, 74: 0x104, 33: 0x110, 18: 0x110, 29: 0x11C}, 12, None),  # Bluetooth
    15: ((0x300,), {1: 0xD4, 23: 0xD8, 138: 0xDC}, 12, 0x3270),  # AUX
    16: ((0x310,), {145: 0xD4, 68: 0xD8, 138: 0xDC, 57: 0xE0}, 12, 0x3270),  # Video AUX
    17: ((0x304,), {1: 0xD4, 23: 0xD8}, 12, 0x3270),  # rear AUX
}


# Screen 80 belongs to each controller separately. UserInterface+0xA0 holds the
# last one allocated, which may be hidden after revisiting an earlier source.
_CHANGER = {
    2: (0x44,), 5: (0x170,), 10: (0x7C,), 11: (0x7C,), 12: (0x19C,),
    13: (0xEC, 4, 0x10), 14: (0xF8, 0x38),
}


def _media_state(unit, source, screens):
    """Return a CCE dialog and focus. A pane has no bar focus."""
    if not screens:
        return 0, None
    p = unit.process
    last = next(reversed(screens))
    path, dialogs, adjust, _ = _MEDIA[source]
    main = next(iter(dialogs))
    current = main if last in (22, 25, 144) else last
    if current == 80 and source in _CHANGER:
        tail, adjust = (*_CHANGER[source], 0x708), 12
    elif current in dialogs and current in screens:
        tail = (dialogs[current], 0x34) if source == 14 else (dialogs[current],)
    else:
        return 0, None
    obj = unit.manager
    for offset in (*path, *tail):
        obj = p.u32(obj + offset)
        if not obj:
            return 0, None
    base = obj + adjust
    if p.u32(base + 0x78) != current or (current == 80 and not p.u32(obj + 0xA8)):
        return 0, None
    if current != main:
        return base, None
    focus = p.u32(unit.manager + 0x2D0)
    if source == 5:  # DVD's transport and footer share one manager area
        focus = p.u32(obj + 0x328C)
    if source in (6, 15, 17) and focus == FOOT:  # one Up to the application line
        focus = BODY
    return base, focus


# DAB's screens: the dial, its presets and its station list.
_DAB_DIAL, _DAB_PRESETS, _DAB_STATIONS = 43, 113, 130


def digital_page(unit):
    """"dial" or "presets" for the DAB screen in front that takes number keys, else None."""
    base, _ = _media_state(unit, 9, _front(unit))
    page = unit.process.u32(base + 0x78) if base else None
    return {_DAB_DIAL: "dial", _DAB_PRESETS: "presets"}.get(page)


def _guide(p, screen, x, y):
    """The arrow in the station list's heading that turns to the next or current programmes,
    else None. The program hides the arrow that leads nowhere."""
    for part in _visible(p, p.u32(screen + 20), GROUP, 0):
        bar = next(_visible(p, part, RECT, 0), 0)
        if not bar:
            continue
        left, top, right, bottom = _rect(p, bar)
        if top or bottom >= 100 or not top <= y < bottom:
            continue
        for arrow in _visible(p, part, ICON, 0):
            centre = struct.unpack("<h", p.read(arrow + 20, 2))[0]
            if abs(x - centre) <= bottom // 2:
                return (LEFT,) if centre < (left + right) // 2 else (RIGHT,)
    return None


def _capacity(unit, x, y):
    p = unit.process
    screen = p.u32(unit.painter.arg + 0x10C)
    capacity = p.u32(p.u32(unit.manager + 0x340) + 0xCC)
    if not screen or not capacity or p.u32(screen) != SCREEN or p.u32(screen + 48) != 5:
        return ()
    if p.u32(capacity + 0x84) != 5:
        return ()
    rects = [_rect(p, r) for r in _visible(p, screen, RECT, 0)]
    if not rects:
        return ()
    l, t, r, b = max(rects, key=lambda a: (a[2] - a[0]) * (a[3] - a[1]))
    return PUSH if l <= x < r and t <= y < b else POP


def _media_click(unit, screens, source, tabs, base, focus, x, y):
    p = unit.process
    footer = _bar(p, screens, base, x)
    if not tabs or not footer:
        return ()
    kind, slot, top, end = footer
    if tabs[3] <= y < top and source not in (15, 17):
        move = _turns(BODY - focus)
        if source == 9 and p.read(p.u32(unit.manager + 0x328) + 0x469, 1)[0]:
            return move + POP  # DAB Info
        return PUSH if source == 16 and focus == BODY else move
    if not top < y < end:
        return ()
    ctrl = _control(p, base, kind)
    count, items = struct.unpack('<II', p.read(ctrl + 0x38, 8))
    if not items or not 1 <= count <= 6:
        return ()
    # The enabled-index vector is only built when the footer first receives focus.
    rows = struct.unpack(f'<{count}I', p.read(items, 4 * count))
    enabled = [i for i, item in enumerate(rows) if item and not p.read(item + 4, 1)[0]]
    if slot not in enabled:
        return ()
    _, _, adjust, saved = _MEDIA[source]
    dialog = base - adjust
    origin = p.u32(dialog + saved) if saved is not None else p.u32(p.u32(ctrl + 0x18) + 0x14)
    if source == 9 and focus != FOOT:
        # The program picks DAB's item only as the focus arrives, by what it receives.
        # Turn to the left end, which holds, and count from there.
        move = _turns(FOOT - focus) + _across(1 - count)
        return move + _across(enabled.index(slot)) + PUSH
    if origin not in enabled:
        origin = enabled[-1] if source in (2, 10, 11, 12) else enabled[0]
    target = BODY if source in (15, 17) else FOOT
    return _turns(target - focus) + _across(enabled.index(slot) - enabled.index(origin)) + PUSH


# A card's Search: the screen manager's number for it, its screens, and the offsets from
# UserInterface+0x338+0x11C of the dialogs that show each.
SEARCH_SOURCE, SEARCH_LIST, FOLDER_LIST, MEDIA_LIST = 32, 20, 111, 101
# Artists and Tracks share a screen with Genres, Years and Composers. Albums lead to their tracks.
NAME_LIST, ALBUM_LIST, ALBUM_TRACKS = 83, 67, 66
# The Music Register's Search opens too once a card has been scanned.
SEARCHING = (*CARDS, REGISTER)
_SEARCH = {
    SEARCH_LIST: (0xCC,),
    FOLDER_LIST: (0xD4,),
    MEDIA_LIST: (0x108,),
    NAME_LIST: (0xE4, 0xEC, 0xF4, 0xF8, 0xFC),
    ALBUM_LIST: (0xE8,),
    ALBUM_TRACKS: (0xF0,),
}
_SEARCH_CHAINS = tuple(
    (SEARCH_LIST, *rest)
    for rest in (
        (),
        (FOLDER_LIST,),
        (MEDIA_LIST,),
        (MEDIA_LIST, FOLDER_LIST),
        (NAME_LIST,),
        (NAME_LIST, ALBUM_LIST),
        (NAME_LIST, ALBUM_LIST, ALBUM_TRACKS),
        (ALBUM_LIST,),
        (ALBUM_LIST, ALBUM_TRACKS),
    )
)


def _search_dialog(unit, last):
    """The CCE base of the foreground dialog that shows Search's screen `last`, else 0."""
    p = unit.process
    dialogs = p.u32(p.u32(unit.manager + 0x338) + 0x11C)
    for offset in _SEARCH[last]:
        owner = p.u32(dialogs + offset)
        if owner and p.u32(owner + 12 + 0x78) == last and p.u32(owner + 0xA8) == 1:
            return owner + 12
    return 0


def _search(unit, screens, x, y):
    """A card's Search list, its Media list, the folder view and tracklist, and the lists of
    the index."""
    p = unit.process
    if tuple(screens) not in _SEARCH_CHAINS:
        return ()
    last = next(reversed(screens))
    base = _search_dialog(unit, last)
    if not base:
        return ()
    group = p.u32(screens[last] + 20)
    if not group or p.u32(group) != GROUP:
        return ()
    widget = next(_visible(p, group, LIST, 0), 0)
    if not widget:
        return ()
    rows = [_row(p, row) for row in _visible(p, widget, ROW, 0)]
    if not rows or y < min(row[1] for row in rows) + 2:
        return ()  # the heading and its separator
    if x < min(row[0] for row in rows):
        return POP  # the left margin goes up a folder
    if last == SEARCH_LIST:
        # This full-width list puts the scroll parts directly under its last group.
        bar = p.u32(widget + 24)
        parts = _children(p, bar, 12) if bar and p.u32(bar) == GROUP else ()
        if len(parts) == 11 and p.u32(parts[5]) == RECT and p.u32(parts[6]) == ICON:
            left, top, right, bottom = _rect(p, parts[5])
            if left <= x < right:
                return (UP,) if y < top else (DOWN,) if y >= bottom else ()
    if last in (SEARCH_LIST, MEDIA_LIST):
        return _pane(p, screens, base, x, y) or ()
    scroll = _scroll(p, widget, x, y)
    if scroll is not None:
        return scroll
    # The folder view and the lists of the index fill their visible rows on demand. They have a
    # real count and first visible index, but no vector of enabled items.
    for left, top, right, bottom, kind, slot in rows:
        if kind or not (left <= x < right and top + (slot != 0) <= y < bottom):
            continue
        control = _control(p, base, kind)
        if not control:
            return ()
        focus = ()
        if not p.u32(control + 0x1C):  # the letters beside an indexed list have the focus
            letters = _control(p, base, 1)
            if not letters or not p.u32(letters + 0x1C):
                return ()
            focus = (LEFT,)
        view, cursor = p.u32(control + 0x6C), p.u32(control + 0x18)
        if not view or not cursor:
            return ()
        capacity, count, _, _, first = struct.unpack("<5I", p.read(view + 0x18, 20))
        selected = p.u32(cursor + 0x14)
        if (count != p.u32(control + 0x38) or max(slot, selected) >= capacity
                or first + max(slot, selected) >= count):
            return ()
        return focus + _turns(slot - selected) + PUSH
    return ()


def _strip(unit, screens, x, y):
    """The highlighted folder strip of a playing card reaches the right edge. None outside it."""
    p = unit.process
    for rect in _visible(p, screens[9], RECT, 1):
        left, top, right, bottom = _rect(p, rect)
        if 0 < left <= x < right == 800 and top <= y < bottom:
            focus = p.u32(unit.manager + 0x2D0)
            return _turns(BODY - focus) + PUSH if focus <= FOOT else ()
    return None


def _state(unit, screens=None):
    p = unit.process
    app = p.u32(unit.manager + 0x344)
    obj = p.u32(app + 0xE8)
    sub = p.u32(obj + 0xB94)
    source = p.u32(unit.manager + 0x2AC)
    if source in _MEDIA:
        main, focus = _media_state(unit, source, screens if screens is not None else _front(unit))
        return app, sub, main, focus, None
    if source == SOUND_SCREEN:
        main = p.u32(unit.sound + 0xC0)
        return app, sub, main, p.u32(main + 0x3254), p.u32(unit.sound + 0x100)
    main = p.u32(unit.radio + 0x9C)
    area = None
    if main and unit.mode in (FM, AM):
        area = p.u32(main + (0x329C if unit.mode == FM else 0x3268))
    return app, sub, main, area, None


def hit(unit, x, y):
    """The keys to press, in order, for a click at (x, y); () where it does nothing."""
    if not (0 <= x < 800 and 0 <= y < 480) or unit.sleeping:
        return ()
    p, screens = unit.process, _front(unit)
    source = p.u32(unit.manager + 0x2AC)
    if source == 27:
        return _capacity(unit, x, y)
    if source == SEARCH_SOURCE and unit.source in SEARCHING:
        return _search(unit, screens, x, y)
    if unit.source in CARDS and source in (10, 11) and tuple(screens) == (25, 9, 144):
        keys = _strip(unit, screens, x, y)
        if keys is not None:
            return keys
    if not screens or (source not in _MEDIA and source not in (1, SOUND_SCREEN)):
        return ()
    if source == 14 and tuple(screens) == (147,):  # waiting for a player, Back in the footer
        for row in _visible(p, screens[147], ROW, 4):
            left, top, right, bottom, kind, slot = _row(p, row)
            if (kind, slot) == (0, 0) and left <= x < right and top <= y < bottom:
                return PUSH
        return ()
    if source == 16 and tuple(screens) == (34,):
        return PUSH
    app, sub, main, focus, page = _state(unit, screens)
    if 1 <= sub <= 3:
        keys = _pane(p, screens, p.u32(app + 0xD4 + 4 * sub) + 12, x, y)
        return POP if keys is None else keys
    if page:
        if page > 3:
            return ()
        dialog = p.u32(unit.sound + 0xC0 + 4 * page)
        screen = screens.get(p.u32(dialog + 0x84))
        return _editor(p, screen, dialog, page, x, y) if screen else ()
    if not main:
        return ()
    if source in _MEDIA and focus is None:
        if source == 16 and 57 in screens:
            return _editor(p, screens[57], main - 12, "picture", x, y)
        if source == 14 and tuple(screens) == (18,):
            # The Bluetooth device list uses the same three-part header as Telephone.
            controls = [_control(p, main, i) for i in (0, 1)]
            if not all(controls):
                return ()
            keys = _device_pane(Dialog(p, _rows(p, screens[18]), controls), x, y)
        else:
            last = next(reversed(screens))
            if source == 9 and last == _DAB_STATIONS:
                keys = _guide(p, screens[last], x, y)
                if keys:
                    return keys
            keys = _pane(p, screens, main, x, y)
        return POP if keys is None else keys
    if source == 1 and unit.mode in RADIO_LISTS:
        keys = _pane(p, screens, main + 16, x, y)
        if keys is None and unit.mode == STATIONS:
            parent = _pane(p, screens, p.u32(unit.radio + 0x1DC) + 16, x, y)
            if parent is not None:
                return POP + parent if parent else ()
        return POP if keys is None else keys
    if source == 1 and unit.mode == ENTRY:
        screen = screens.get(p.u32(main + 0x88))
        if not screen:
            return ()
        left, top, right, bottom = _rect(p, p.u32(screen + 20))
        return PUSH if left <= x < right and top <= y < bottom else POP
    if focus not in (TABS, BODY, FOOT):
        return ()
    line = p.u32(app + 0xD0) + 12
    top = _bar(p, screens, line, x)
    if top and top[2] < y < top[3]:
        return _tab_from(p, app, focus, top[1])
    if source in _MEDIA:
        return _media_click(unit, screens, source, top, main, focus, x, y)
    if page == 0:
        screen = screens.get(p.u32(main + 0x84))
        if not screen or y < _rect(p, p.u32(screen + 20))[1]:
            return ()
        picked = _bar(p, screens, main + 12, x, y, body=True)
        if not picked:
            return ()
        kind, slot = picked[:2]
        if kind == 0:
            return _turns(FOOT - focus) + PUSH
        origin = p.u32(main + 0x3250)
        if kind == p.u32(main + 0x324C) and origin < 3:
            return _turns(BODY - focus) + _across(slot - origin) + PUSH
        return ()
    footer = _bar(p, screens, main + 16, x, y)
    if footer:
        origin = p.u32(main + (0x3258 if unit.mode == FM else 0x324C))
        if origin < p.u32(_control(p, main + 16, footer[0]) + 0x38):
            return _turns(FOOT - focus) + _across(footer[1] - origin) + PUSH
        return ()
    return _dial(unit, focus, x, y) if unit.mode == FM else ()


def tab_keys(unit, index):
    """The six advertised tabs. On an open panel, send Back and resolve again."""
    p = unit.process
    source = p.u32(unit.manager + 0x2AC)
    if not 0 <= index < 6 or unit.sleeping:
        return ()
    if source == 27:
        return POP if _capacity(unit, 0, 0) else ()
    if source == SEARCH_SOURCE and unit.source in SEARCHING:
        return POP
    if source not in _MEDIA and source not in (1, SOUND_SCREEN):
        return ()
    screens = _front(unit) if source in _MEDIA else None
    if source == 16 and tuple(screens) == (34,):
        return PUSH
    app, sub, main, focus, page = _state(unit, screens)
    if source in _MEDIA and not main and not 1 <= sub <= 3:
        return ()
    if 1 <= sub <= 3 or page or focus is None:
        return POP
    if focus not in (TABS, BODY, FOOT):
        return ()
    return _tab_from(p, app, focus, index)


def _tab_from(p, app, focus, index):
    # When unfocused, the drawn bar highlights the active application. The next Up
    # restores the last selected tab instead. It can still be System after a round trip.
    current = p.u16(p.u32(app + 0xE8) + 0xBC0) if focus == TABS else p.u16(app + 0xF2)
    origin = (current or p.u16(app + 0xF0)) // 1000 - 1
    if 0 <= origin < 6:
        return _turns(TABS - focus) + _across(index - origin) + PUSH
    return ()


def rotary(unit, delta):
    """One wheel notch. Physical arrows remain independent, including Up/Down for fader."""
    _, sub, _, focus, page = _state(unit)
    source = unit.process.u32(unit.manager + 0x2AC)
    vertical = (1 <= sub <= 3 or page in (1, 2) or source == SEARCH_SOURCE
                or (source == 1 and unit.mode not in (FM, AM))
                or (source in _MEDIA and focus is None))
    return (UP if delta < 0 else DOWN) if vertical else (LEFT if delta < 0 else RIGHT)


def send(unit, keys, hold_ms=0):
    """Press and release each key, holding a final Enter for `hold_ms`.

    A turn that another key follows does not paint; Enter and Back always settle."""
    for i, key in enumerate(keys):
        if i + 1 < len(keys) and key in (UP, DOWN, LEFT, RIGHT):
            unit._press(key)
        elif hold_ms and i + 1 == len(keys) and key == ENTER:
            unit.hold(key, hold_ms)
        else:
            unit.key(key)
