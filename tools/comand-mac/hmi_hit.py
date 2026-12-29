"""Which of the unit's keys a click or wheel notch on Telephone, PIM or Browser stands for.

`hit` reads the settled drawn rows of the program in front of `hmi.Router` and the guest dialog
that owns them, and writes nothing. No text, frame pixel or simulated state is used. It covers the
bars, lists and panes, PIM's cards, editor fields and search keyboard, the phone list that PIM
shows behind Telephone's Name, with its form and details, and Browser's carousel.
System, CarConditioner's keyboard and HMI notices are the window's. `()` means the click does
nothing here. All coordinates are native pixels.

Read again after any key: a pane that opens or closes changes what is under the pointer.
`send` presses the keys, `tab_keys` is a tab accelerator and `rotary` a wheel notch.
"""

import struct

import hmi
from ccn_hit import (
    BACK,
    DOWN,
    ENTER,
    GROUP,
    ICON,
    LIST,
    ROW,
    SCREEN,
    SHADOW,
    UP,
    _children,
    _turns,
)  # fmt: skip
from hmi_keys import UPPER  # CarConditioner's layouts of the upper row
from pim import EDITOR_VIEW, PHONE_DETAILS, PHONE_EDITOR
from unit import KEYS

LEFT, RIGHT = KEYS["left"], KEYS["right"]
VERTICAL = 0x406ED54C  # a control of this class is a list; the others are bars
TABS_Y, FOOTER_Y = 61, 415  # the root bars; a row between them is Telephone's dialer
HEADER = 62  # the height of a pane's Back and Options buttons, beside its current row
# PIM's editor: rows are fields, three of them headings, seen from `FIELD_SCROLL` on.
FIELDS = (0, 1, 2, 4, 5, 6, 7, 8, 10, 11, 12, 13, 15, 16, 17, 18)
FIELD_TOP, FIELD_PITCH, FIELD_EDGE = 3, 59, 778
FIELD_SCROLL, FIELD_INDEX = 0xED8, 0x434
# The phone list's form: three fields that stay put, two rows down, without a scrollbar.
PHONE_FIELDS, PHONE_TOP = (0, 1, 2), FIELD_TOP + 2 * FIELD_PITCH
PHONE_EDITORS = ([PHONE_EDITOR], [2])  # "Add telephone no." opens the same form as view 2
PRESETS_VIEW = 13  # speed dial's presets, under the entry's name in the top row
KEYBOARD_TOP = 357
CARD = (180, 357)  # PIM's card in front, its neighbours above and below
LETTERS, ARROW = 690, 740  # its letter index and the right arrow; the left one mirrors it
CAROUSEL = (185, 135, 618, 397)  # Browser's card in front


def _across(n):
    return (RIGHT if n > 0 else LEFT,) * abs(n)


def _signed(value):
    return value - (1 << 32) if value >> 31 else value


def _front(program):
    """The visible screens, the frontmost last."""
    p, screens = program.process, []
    node = p.u32(program.painter.arg + 0x108)
    while node and len(screens) < 8 and p.u32(node) == SCREEN and p.u32(node + 4):
        screens.append(node)
        node = p.u32(node + 12)
    return screens


def _drawn(p, screen):
    """(vtable, node) of everything drawn. Hidden groups draw nothing."""
    pending = _children(p, screen, 32)
    while pending:
        node = pending.pop()
        kind, visible = struct.unpack("<2I", p.read(node, 8))
        if visible:
            yield kind, node
            if kind in (GROUP, LIST):
                pending += _children(p, node, 64)


def _rows(p, screen):
    """(x, y, width, height, control, slot) of every drawn row."""
    rows = []
    for kind, node in _drawn(p, screen):
        if kind == ROW:
            x, y, w, h, tag = struct.unpack("<2h4x2h22xH", p.read(node + 38, 36))
            rows.append((x, y, w, h, *divmod(tag, 1024)))
    return rows


def _candidates(app, program, phone):
    """The dialog objects the program keeps, each with where its CCE base may be."""
    p = program.process
    if phone:  # PIM's second control, the book's views stay hidden behind it
        for view in reversed(program.phone_stack):
            yield program.phone_view(view) + 0x3C
        return
    if app == hmi.ADDRESS_BOOK:
        for view in reversed(program.stack):
            yield program.view(view) + 0x3C
        local = p.u32(program.owner + 0x210)
        if local and p.u32(local + 0x78):
            yield p.u32(local + 0x78) + 0x24  # the search keyboard
        return
    if app == hmi.TELEPHONE:
        vector, size, offsets = p.u32(p.u32(program.ui + 0xC50) + 0xC1C), 32, (0x20, -0x338, 0)
    else:
        # Provider list entries use the CCE base 0x3ac before the interface pointer.
        vector, size, offsets = p.u32(program.controller + 0xB4), 16, (-0x323C, -0x338, -0x3AC)
    for entry in struct.unpack(f"<{size}I", p.read(vector, 4 * size)):
        if entry:
            for offset in offsets:
                yield entry + offset


class Dialog:
    """One drawn screen: its rows and the controls that own them."""

    def __init__(self, p, rows, controls):
        self.p, self.rows, self.controls = p, rows, controls

    def state(self, index):
        """(is a list, has the focus, cursor item, item count, enabled items, visible capacity)."""
        p, control = self.p, self.controls[index]
        view = p.u32(control + 0x6C)
        capacity, _, _, _, first = struct.unpack("<5I", p.read(view + 0x18, 20))
        count, items = struct.unpack("<2I", p.read(control + 0x38, 8))
        if not 0 <= count <= 512:
            return None
        pointers = struct.unpack(f"<{count}I", p.read(items, 4 * count)) if items and count else ()
        enabled = [i for i, item in enumerate(pointers) if not item or not p.read(item + 4, 1)[0]]
        if not items:
            enabled = list(range(count))
        position = _signed(p.u32(p.u32(control + 0x18) + 0x14))
        cursor = _signed(first) + position if position >= 0 else -1
        focused = bool(p.u32(control + 0x1C))
        return p.u32(control) == VERTICAL, focused, cursor, count, enabled, capacity

    def item(self, row):
        """The item a drawn row shows."""
        control = self.controls[row[4]]
        first = self.p.u32(self.p.u32(control + 0x6C) + 0x28)
        return _signed(first) + row[5]


def _dialog(app, program, screen, phone=False):
    """The dialog that drew `screen`, None if the program's dialogs do not account for it."""
    p = program.process
    index, rows = p.u32(screen + 48), _rows(p, screen)
    best = None
    for base in _candidates(app, program, phone):
        if p.u32(base + 0x78) != index:
            continue
        number, pointer = struct.unpack("<2I", p.read(base + 0x88, 8))
        if not 0 < number <= 32:
            continue
        controls = struct.unpack(f"<{number}I", p.read(pointer, 4 * number))
        if not all(c and p.u32(c + 8) == base for c in controls):
            continue
        counts = [p.u32(c + 0x38) for c in controls]
        if all(r[4] < number for r in rows):
            # Two dialogs can share a screen number; the one with something to list drew it.
            score = sum(1 for r in rows if counts[r[4]])
            if not best or score > best[0]:
                best = score, Dialog(p, rows, controls)
    return best and best[1]


def _context(router):
    """(app, program, visible screens, whether PIM shows its phone list), None where clicks are
    not ours."""
    app = router.app
    if app not in (hmi.TELEPHONE, hmi.ADDRESS_BOOK, hmi.BROWSER) or router.presenter.active:
        return None
    program = router.program
    if program.sleeping:
        return None
    return app, program, _front(program), router.shown == hmi.PHONE_LIST


def _editing(app, program, phone):
    if app != hmi.ADDRESS_BOOK:
        return False
    return program.phone_stack[-1:] in PHONE_EDITORS if phone else program.stack[-1:] == [14]


def _keyboard_up(router):
    return router.typing and len(router.frames) == 2


def _root(app, program, screens, phone):
    """The screen with the application line, not a pane."""
    if app == hmi.ADDRESS_BOOK:
        return not phone and program.stack == [0]
    if app == hmi.BROWSER:
        return program.depth == 1 and len(screens) == 1
    return len(screens) == 1 and program.process.u32(screens[0] + 48) == 43


def hit(router, x, y):
    """The keys to press, in order, for a click at (x, y); () where it does nothing."""
    context = _context(router) if 0 <= x < 800 and 0 <= y < 480 else None
    if not context:
        return ()
    app, program, screens, phone = context
    if _editing(app, program, phone):
        return _editor(router, program, x, y, phone)
    if router.typing and app == hmi.BROWSER:
        return ()  # its speller has no rows to click
    if not screens:
        return ()
    if app == hmi.TELEPHONE and program.process.u32(screens[-1] + 48) == 49:
        # The disconnected wait has only a Back button in the left half of the footer.
        return (BACK,) if y >= FOOTER_Y and x < 400 else ()
    if app == hmi.ADDRESS_BOOK and not program.stack:
        return _search(app, program, screens, x, y)
    if phone and program.phone_stack[-1:] == [PHONE_DETAILS]:
        return (ENTER,)  # a popup that a push closes, while Back also closes its menu
    if _root(app, program, screens, phone):
        return _main(app, program, screens[-1], x, y)
    # Panes, the front one first. A click beside a pane leaves it and acts on the one behind.
    panes = screens[1:] if app == hmi.BROWSER and len(screens) > 1 else screens
    titled = phone and program.phone_stack[-1:] == [PRESETS_VIEW]
    for depth, screen in enumerate(reversed(panes)):
        dialog = _dialog(app, program, screen, phone)
        if not dialog:
            return ()
        keys = _pane(dialog, x, y, titled and not depth)
        if keys is not None:
            return (BACK,) * depth + keys if keys else ()
    return (BACK,)


def _pane(dialog, x, y, titled=False):
    """The keys for a list pane, None if (x, y) is beside it. A `titled` one has a heading over
    its top row, which the guest counts as enabled but its cursor cannot reach."""
    lists = [r for r in dialog.rows if (s := dialog.state(r[4])) and s[0]]
    if not lists:
        return None
    index = lists[0][4]
    _, focused, cursor, count, enabled, capacity = dialog.state(index)
    current = next((r for r in lists if dialog.item(r) == cursor), None)
    # A list with a few more rows than the screen holds scrolls its whole pane instead.
    scrolls = count > capacity or any(
        dialog.item(r) < count and not 0 <= r[1] <= 480 - r[3] for r in lists
    )
    left = min(r[0] for r in lists) + SHADOW
    right = max(r[0] + r[2] for r in lists) - SHADOW
    scrollbar = right - 2 * SHADOW
    if scrolls:
        right += SHADOW // 2  # its far edge
    bars = [i for i in range(len(dialog.controls)) if i != index]
    bars = [i for i in bars if (s := dialog.state(i)) and not s[0] and s[3] == 3]
    header = dialog.state(bars[0]) if bars else None
    if not left <= x < right:
        top = current[1] - 2 if current else 0
        if not header or not top <= y < top + HEADER:
            return None
        if x < left:
            return (BACK,)
        origin = 1 if focused or header[2] < 0 else header[2]
        return _across(2 - origin) + (ENTER,) if 2 in header[4] else ()
    to_list = ()
    if not focused:
        if not header or header[2] < 0 or not header[1]:
            return ()
        to_list = _across(1 - header[2])  # the middle of the header is the list
    if cursor not in enabled:
        return ()
    if scrolls and x >= scrollbar:
        return to_list + ((UP,) if not current or y < current[1] + current[3] // 2 else (DOWN,))
    under = [r for r in lists if r[1] <= y < r[1] + r[3] and r[1] < 480]
    if not under:
        return ()
    row = min(under, key=lambda r: r[1])  # a shared line is the upper row's
    item = dialog.item(row)
    if item not in enabled or titled and not row[5]:
        return ()
    return to_list + _turns(enabled.index(item) - enabled.index(cursor)) + (ENTER,)


def _bars(dialog):
    """{control index: y} of the root screen's drawn bars."""
    return {r[4]: r[1] for r in dialog.rows if r[1] < 480 and dialog.state(r[4])[3]}


def _middle(app, program, bars):
    """Whether something between the tabs and the footer takes the focus."""
    if app == hmi.TELEPHONE:
        return any(TABS_Y < y < FOOTER_Y for y in bars.values())
    return app == hmi.BROWSER or bool(program.names)


def _level(y):
    return 0 if y <= TABS_Y else 2 if y >= FOOTER_Y else 1


def _focus(dialog, bars):
    """The level that has the focus. Cards are not a bar, so no focused bar means the middle."""
    return next((_level(y) for i, y in bars.items() if dialog.state(i)[1]), 1)


def _vertical(app, program, dialog, bars, target):
    levels = [0, 1, 2] if _middle(app, program, bars) else [0, 2]
    focus = _focus(dialog, bars)
    if focus not in levels:
        return None
    return _turns(levels.index(target) - levels.index(focus))


def _landing(app, program, dialog, index, level):
    """The item of a bar that the focus is on, or will be on once it gets there."""
    p = program.process
    _, focused, cursor, _, enabled, _ = dialog.state(index)
    if focused:
        return cursor
    if level == 0:  # the tab last visited, not the lit one of the program in front
        if app == hmi.TELEPHONE:
            saved = p.u16(p.u32(program.ui + 0xC50) + 0xCA8)
        elif app == hmi.ADDRESS_BOOK:
            saved = p.u16(program.view(0) + 0x32A8)
        else:
            saved = p.u16(program.controller + 0x104)
        if 1000 <= saved <= 6000:
            return saved // 1000 - 1
    elif app == hmi.ADDRESS_BOOK:
        # The footer comes back to its own last item, never to Address book at its start.
        enabled = [i for i in enabled if i]
        cursor = p.u32(program.view(0) + 0xEC)
    return cursor if cursor in enabled else (enabled[0] if enabled else -1)


def _press_item(app, program, dialog, bars, index, item):
    level = _level(bars[index])
    enabled = dialog.state(index)[4]
    move = _vertical(app, program, dialog, bars, level)
    origin = _landing(app, program, dialog, index, level)
    if move is None or item not in enabled or origin not in enabled:
        return ()
    return move + _across(enabled.index(item) - enabled.index(origin)) + (ENTER,)


def _main(app, program, screen, x, y):
    dialog = _dialog(app, program, screen)
    if not dialog:
        return ()
    bars = _bars(dialog)
    for row in dialog.rows:
        left, top, width, height, index, _ = row
        if left + SHADOW <= x < left + width - SHADOW and top < y < top + height and index in bars:
            return _press_item(app, program, dialog, bars, index, dialog.item(row))
    if app == hmi.TELEPHONE or not _middle(app, program, bars):
        return ()
    if app == hmi.ADDRESS_BOOK:
        key = _card(x, y)
    else:
        key = _carousel(program, x, y)
    move = _vertical(app, program, dialog, bars, 1)
    return () if key is None or move is None else move + (key,)


def _card(x, y):
    top, bottom = CARD
    if top <= y < bottom:
        if x >= LETTERS:  # the letter index is not clickable, the arrow beyond it is
            return RIGHT if x >= ARROW else None
        return LEFT if x < 800 - ARROW else ENTER
    if x >= LETTERS:
        return None
    if top - FIELD_PITCH <= y < top:
        return LEFT  # the card before
    return RIGHT if bottom <= y < bottom + FIELD_PITCH else None


def _carousel(program, x, y):
    left, top, right, bottom = CAROUSEL
    if not top <= y < bottom:
        return None
    if left <= x < right:
        return ENTER
    p = program.process
    selection, total = program.selection, p.u32(program.cards + 56)
    if x >= right and selection + 1 < total:
        return RIGHT
    return LEFT if x < left and selection else None


def _centre(row):
    return row[0] + row[2] / 2


def _search(app, program, screens, x, y):
    """PIM's own keyboard below the matching names."""
    dialog = _dialog(app, program, screens[-1])
    if not dialog:
        return ()
    shown = [r for r in dialog.rows if r[1] < 480]
    if not shown:
        return ()
    top = min(r[1] for r in shown)
    if y < top:  # the matches above: up into the list, which starts at its first
        row = max(0, y - FIELD_TOP) // FIELD_PITCH
        # Each match drawn has its symbol; the list's own count is stale until it opens.
        p = program.process
        symbols = [p.read(n + 20, 4) for kind, n in _drawn(p, screens[0]) if kind == ICON]
        if row >= len({y for _, y in map(struct.Struct("<2h").unpack, symbols) if y < top}):
            return ()
        return (UP,) + (DOWN,) * row + (ENTER,)
    hits = [r for r in shown if r[0] + SHADOW // 2 <= x < r[0] + r[2] - SHADOW // 2]
    hits = [r for r in hits if r[1] < y < r[1] + r[3]]
    if not hits:
        return ()
    # Narrow keys overlap their neighbours; the nearest centre is the one drawn there.
    hit_row = min(hits, key=lambda r: abs(_centre(r) - x))
    index, item = hit_row[4], dialog.item(hit_row)
    enabled = dialog.state(index)[4]
    if item not in enabled:
        return ()
    focused = next((r for r in shown if dialog.state(r[4])[1]), None)
    if not focused:
        return ()
    if focused[4] == index:
        origin, move = dialog.state(index)[2], ()
    else:  # changing row lands on the enabled key nearest across
        cursor = dialog.state(focused[4])[2]
        here = [_centre(r) for r in shown if r[4] == focused[4] and dialog.item(r) == cursor]
        keys = [r for r in shown if r[4] == index and dialog.item(r) in enabled]
        if not here or not keys:
            return ()
        origin = dialog.item(min(keys, key=lambda r: abs(_centre(r) - here[0])))
        move = (DOWN,) if hit_row[1] > focused[1] else (UP,)
    if origin not in enabled:
        return ()
    return move + _across(enabled.index(item) - enabled.index(origin)) + (ENTER,)


def _speller(router):
    """(process, controller) of CarConditioner's keyboard, while it is up."""
    if not _keyboard_up(router):
        return None
    cc = router.load(hmi.SYSTEM)
    return cc.process, cc.process.u32(cc.ui + 0x54)


def _leave_keyboard(router):
    """The Ups that take the focus from CarConditioner's keyboard to PIM's form."""
    speller = _speller(router)
    if not speller:
        return ()
    p, control = speller
    layout = p.u32(p.u32(control + 0xD8) + 0x104)
    # From any other row the form is one Up further.
    return (UP,) * (1 if layout in UPPER else 2)


def _editor(router, program, x, y, phone):
    p = program.process
    keyboard = _speller(router)
    # An open layout or language menu of the keyboard takes the keys.
    if keyboard and (y >= KEYBOARD_TOP or keyboard[0].u32(keyboard[1] + 0xF8)):
        return ()
    if phone:
        if y < PHONE_TOP or x >= FIELD_EDGE:
            return ()
        editor = program.phone_view(program.phone_stack[-1])
        fields, scroll, top = PHONE_FIELDS, 0, PHONE_TOP
    else:
        editor = program.view(EDITOR_VIEW)
        fields, scroll, top = FIELDS, p.u32(editor + FIELD_SCROLL), FIELD_TOP
    current = p.u32(editor + FIELD_INDEX)
    if current not in fields:
        return ()
    if x >= FIELD_EDGE:  # the scrollbar
        row = current - scroll
        above = y < FIELD_TOP + row * FIELD_PITCH + FIELD_PITCH // 2
        return _leave_keyboard(router) + ((UP,) if above else (DOWN,))
    target = scroll + max(0, y - top) // FIELD_PITCH
    if target not in fields or (keyboard and target == current):
        return ()
    delta = fields.index(target) - fields.index(current)
    return _leave_keyboard(router) + _turns(delta) + (ENTER,)


def tab_keys(router, index):
    """The six advertised tabs. In a pane or an editor, Back first and call again."""
    context = _context(router)
    if not context or not 0 <= index < 6:
        return ()
    app, program, screens, phone = context
    if not screens or not _root(app, program, screens, phone):
        return (BACK,)
    dialog = _dialog(app, program, screens[-1])
    if not dialog:
        return ()
    bars = _bars(dialog)
    tabs = next((i for i, y in bars.items() if y <= TABS_Y), None)
    return () if tabs is None else _press_item(app, program, dialog, bars, tabs, index)


def rotary(router, delta):
    """One wheel notch: along the bars, cards and search keys, down lists and fields."""
    context = _context(router)
    if not context or not delta:
        return None
    app, program, screens, phone = context
    if _editing(app, program, phone):
        if _keyboard_up(router):
            return None
        return UP if delta < 0 else DOWN
    if router.typing and app == hmi.BROWSER or not screens:
        return None
    if _root(app, program, screens, phone) or (app == hmi.ADDRESS_BOOK and not program.stack):
        return LEFT if delta < 0 else RIGHT
    return UP if delta < 0 else DOWN


def send(router, keys):
    """Press the keys through the router. A notice that opens takes no more of them."""
    asked = router.presenter.active
    for key in keys:
        if router.presenter.active and not asked:
            return
        router.key(key)
