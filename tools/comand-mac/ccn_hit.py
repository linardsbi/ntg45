"""Which of the unit's keys a click on a System list stands for, and which root bar item is at x.

It reads the settled dialogs and the painter's drawn objects of the running CarConditioner.exe
(HU45 ECE 13/22) and writes nothing. All coordinates are native pixels.
"""

import struct

from unit import KEYS

SCREEN, GROUP, RECT = 0x4046A5D4, 0x404626E4, 0x40462E8C
LIST, ROW, ICON = 0x4046487C, 0x40464394, 0x40463D6C
UP, DOWN, ENTER, BACK = (KEYS[name] for name in ("up", "down", "enter", "back"))
INSTRUMENTS = (0, 24, 25)  # dialogs whose controls the host handles itself
BRIGHTNESS, CLOCK = 8, 9  # dialogs that are editors, not lists
DIALOGS, FLAGS = 28, 124 + 4 * 28
TAB_BAR, FOOTER = 8, 5  # list kinds of the two bars
SHADOW = 8  # a bar item overlaps its neighbours by this much on each side


def hit(unit, x, y):
    """The keys to press, in order, for a click at (x, y).

    None on an instrument screen, () where the pixel does nothing. A click on a parent pane
    starts with one Back for each pane in front of it.
    """
    if not (0 <= x < 800 and 0 <= y < 480):
        return ()
    if unit.active in INSTRUMENTS:
        return None
    p = unit.process
    panes = _panes(unit)
    if not panes:
        return ()
    for depth, (index, dialog, group) in enumerate(reversed(panes)):
        if index in (BRIGHTNESS, CLOCK):
            offset = 0xC8 if index == BRIGHTNESS else 0xE0
            left, width = struct.unpack("<2I", p.read(dialog + offset, 8))
            right = left + width
        else:
            # The inner edges of the two shadows around the background. The dialog's own
            # origin is wrong for mirrored panes (Format).
            parts = _children(p, group, 3)
            if [p.u32(part) for part in parts] != [GROUP, RECT, GROUP]:
                return ()
            left = _rect(p, p.u32(parts[0] + 24))[2]
            right = _rect(p, p.u32(parts[2] + 24))[0]
        if not left <= x < right:
            continue
        if index == BRIGHTNESS:
            keys = _brightness(p, dialog, group, y)
        else:
            widget = p.u32(group + 24)
            if p.u32(widget) != LIST or p.u32(dialog + 0x88) != 1:
                return ()
            if index == CLOCK:
                keys = _clock(p, widget, y)
            else:
                keys = _list(p, dialog, widget, x, y)
        return (BACK,) * depth + keys if keys else ()
    return (BACK,)


def bar_index(unit, x, *, top):
    """Which item of the root screen's tab bar (0..5) or footer (0..2) covers the column x.

    For dialogs 0, 24 and 25 outside full screen. None if no such item is drawn there.
    """
    p = unit.process
    screens = p.u32(unit.painter.arg + 272)
    screen = p.u32(screens + 4 * p.u32(unit.dialog(unit.active) + 120))
    for outer in _children(p, screen, 64):
        if p.u32(outer) != GROUP:
            continue
        for group in _children(p, outer, 64):
            items = p.u32(group + 20) if p.u32(group) == GROUP else 0
            if not items or p.u32(items) != LIST:
                continue
            first = p.u32(items + 20)
            if not first or p.u16(first + 72) >> 10 != (TAB_BAR if top else FOOTER):
                continue
            for row in _children(p, items, 6):
                left = struct.unpack("<h", p.read(row + 38, 2))[0]
                if left + SHADOW <= x < left + p.u16(row + 46) - SHADOW:
                    return p.u16(row + 72) & 1023
    return None


def _panes(unit):
    """(index, dialog, drawn group) of each visible pane, back to front, the active one last.

    Empty while the painter's screens and the shown dialogs do not match.
    """
    p = unit.process
    shown = p.read(unit.manager + FLAGS, DIALOGS)  # one byte per dialog, after the pointers
    dialogs = {}
    for index in range(DIALOGS):
        dialog = unit.dialog(index)
        if dialog and shown[index]:
            dialogs[p.u32(dialog + 0x78)] = index, dialog
    node = p.u32(unit.painter.arg + 0x108)
    panes = []
    while node:
        if p.u32(node) != SCREEN or len(panes) >= len(dialogs):
            return []
        entry = dialogs.get(p.u32(node + 0x30))
        if not entry:
            return []
        panes.append((*entry, p.u32(node + 0x14)))
        node = p.u32(node + 12)
    # The first screen is the one behind the panes.
    return panes[1:] if panes and panes[-1][0] == unit.active else []


def _children(p, group, limit):
    children, child = [], p.u32(group + 20)
    while child and len(children) < limit:
        children.append(child)
        child = p.u32(child + 12)
    return children


def _rect(p, node):
    return struct.unpack("<4h", p.read(node + 0x24, 8))


def _turns(delta):
    return (DOWN if delta > 0 else UP,) * abs(delta)


def _brightness(p, dialog, group, y):
    """Turn to the clicked one of eleven ticks. Below the scale the click keeps the value."""
    ticks = next((a for a in _children(p, group, 16) if p.u32(a) == GROUP), None)
    if not ticks:
        return ()
    centers = []
    for tick in _children(p, ticks, 11):
        _, top, _, bottom = _rect(p, tick)
        centers.append((top + bottom) // 2)
    centers.sort()  # the ticks are not listed from top to bottom
    if len(centers) != 11:
        return ()
    half = (centers[1] - centers[0]) // 2
    if y < centers[0] - half:
        return ()
    if y >= centers[-1] + half:
        return (ENTER,)
    target = min(range(11), key=lambda i: abs(centers[i] - y))
    return _turns(target - (10 - p.u32(dialog + 0xB8)))


def _clock(p, widget, y):
    """The arrows above and below the time field turn, the field itself commits."""
    parts = _children(p, widget, 3)
    if len(parts) != 3:
        return ()
    short, long, arrows = parts
    field = short if p.u32(short + 4) else long  # only one of 24 h and AM/PM is visible
    arrows = _children(p, arrows, 2)
    if len(arrows) != 2:
        return ()
    upper, lower = arrows
    if p.u32(field) != ROW or p.u32(lower) != ICON:
        return ()
    top = p.u16(field + 0x28) + 1
    end = p.u16(field + 0x28) + p.u16(field + 0x30)
    if 2 * p.u16(upper + 0x16) - top <= y < top:
        return (UP,)
    if end <= y < 2 * p.u16(lower + 0x16) - end:
        return (DOWN,)
    return (ENTER,)


def _scroll(p, widget, x, y):
    """The turn for a click in the scrollbar column, None outside it."""
    bar = p.u32(p.u32(widget + 24) + 24)  # in the last overlay of a long list
    if not p.u32(p.u32(widget + 24) + 4) or p.u32(bar) != GROUP or not p.u32(bar + 4):
        return None
    parts = _children(p, bar, 6)
    if len(parts) != 6:
        return None
    left, top, right, bottom = _rect(p, parts[-1])  # the thumb
    if not left <= x < right:
        return None
    return (UP,) if y < top else (DOWN,) if y >= bottom else ()


def _list(p, dialog, widget, x, y):
    """Turn from the selected row to the clicked one and push."""
    control = p.u32(p.u32(dialog + 0x8C))
    if not p.u32(control + 0x1C):
        return ()
    view = p.u32(control + 0x6C)
    capacity, count, _, _, first = struct.unpack("<5I", p.read(view + 0x18, 20))
    if count > capacity:
        keys = _scroll(p, widget, x, y)
        if keys is not None:
            return keys
    cursor, rank = struct.unpack("<2I", p.read(dialog + 0xB0, 8))
    items, _, total = struct.unpack("<3I", p.read(control + 0x4C, 12))
    if not (0 <= rank < total <= count <= 256 and 0 < capacity <= 8):
        return ()
    enabled = struct.unpack(f"<{total}I", p.read(items, 4 * total))
    if enabled[rank] != cursor:
        return ()
    for row in _children(p, widget, capacity):
        if p.u32(row) != ROW:
            return ()
        top, height, slot = struct.unpack("<H6xH22xH", p.read(row + 0x28, 34))
        # A shared scanline belongs to the row above. The first row has its own top edge.
        if (top < y or top + 1 < height) and y < top + height:
            item = first + slot
            if item not in enabled:
                return ()
            return _turns(enabled.index(item) - rank) + (ENTER,)
    return ()
