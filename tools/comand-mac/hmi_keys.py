"""Mac typing, clicks and the wheel on the original keyboards of a `hmi.Router`.

Everything becomes turns of the controller to a key that is drawn and enabled, followed by a
push: on CarConditioner's keyboard (PIM's editor and Online's fields) and on the letter row PIM
shows to search more than eight surnames. Nothing writes guest memory or sends text.

A letter is typed with the language on the keyboard if that language has it, else the keyboard
is switched to the first language of `LANGUAGES` that does. A letter of none (ё, ẞ, ł) is refused.

In the window:

- while `active(router)`, give a typed character to `type_key` ("\\b" for Delete, "\\r" for OK),
  the wheel to `turn` and a click to `click`;
- Escape and the arrow keys stay `router.key`;
- False means the helper claims nothing. A character, a greyed out key or a place it cannot
  serve sends no input, except as `type_key` describes.
"""

import struct
from string import ascii_letters, ascii_lowercase, ascii_uppercase

import hmi
from ccn_hit import GROUP, LIST, ROW, _children
from pim import REDRAW
from unit import KEYS

SPELLER_VTABLE, SEARCH_VTABLE = 0xB9B0C, 0x119364
TEXT_ITEM = 0x404616E4
UPPER_Y, LOWER_Y, ROW_HEIGHT = 356, 415, 59
SEARCH_LOWER = "ÄÖÜßÆØÅ1234567890"
ERASE = 58  # the unit's own Delete key
# Offsets of the two menus in the speller's controller, by the value of its "menu open" word.
LANGUAGE_MENU, LAYOUT_MENU = 1, 4
MENUS = {LANGUAGE_MENU: 0xDC, LAYOUT_MENU: 0xE8}
RUSSIAN = "абвгдежзийклмнопрстуфхцчшщъыьэюя"  # as the unit offers it, without ё
CYRILLIC = RUSSIAN[:28]  # the rest is on the lower row
# Layout numbers of the upper row, and the characters of those that are drawn as pictures.
NUMBERS, SYMBOLS = 3, 48
ROWS = {
    0: ascii_uppercase + " ",
    17: ascii_lowercase + " ",
    29: ascii_lowercase.replace("i", "ı") + " ",  # Turkish, whose i is on the lower row
    2: CYRILLIC.upper(),
    18: CYRILLIC,
}
CAPITAL = (0, 2)
ABC = tuple(ROWS)
UPPER = (*ABC, NUMBERS, SYMBOLS)
# Each language's menu label, the letters of its lower row, small and capital, and of the upper.
# A letter the keyboard's language lacks is taken from the first one here that has it.
LANGUAGES = (
    (64, "", "", ascii_letters),  # English
    (74, "äöüß", "ÄÖÜß", ascii_letters),  # Deutsch
    (65, "àâçèéêëîïôœùû", "ÀÂÇÈÉÊËÎÏÔŒÙÛ", ascii_letters),  # Français
    (67, "áéíñóúü", "ÁÉÍÑÓÚÜ", ascii_letters),  # Español
    (66, "àèéìòù", "ÀÈÉÌÒÙ", ascii_letters),  # Italiano
    (68, "àèéëïö", "ÀÈÉËÏÖ", ascii_letters),  # Nederlands
    (69, "àáâãçéêíóôõúû", "ÀÁÂÃÇÉÊÍÓÔÕÚÛ", ascii_letters),  # Português
    (70, "åäöçëü", "ÅÄÖÇËÜ", ascii_letters),  # Svenska
    (71, "æøå", "ÆØÅ", ascii_letters),  # Dansk
    (73, "çğişöü", "ÇĞİŞÖÜ", ascii_letters + "ı"),  # Türkçe
    (72, "ьэюя", "ЬЭЮЯ", CYRILLIC + CYRILLIC.upper()),  # Русский
)
LETTERS = frozenset("".join("".join(language[1:]) for language in LANGUAGES))
# The symbol row is drawn from one glyph strip, so its characters are named here by key number.
SYMBOL_KEYS = ".,:;-+¡!¿?&'_@%#/\\(){}[|]="
MORE_SYMBOLS = "`^*~€$£¥<>"  # the row below them
PHONE_FIELD, PHONE_KEYS = 9, "0123456789+pwn"


def _label(number):
    return f"\x1b[tbl:{number}]"


# Keys and menu entries with a picture instead of a character, by the label they carry.
CASE, MENU, LANGUAGE, DELETE = (_label(19), _label(20)), _label(14), _label(15), _label(11)
SPACE_LABEL, OK_LABEL = _label(13), _label(12)  # OK has a label only on the Russian lower row
ENTRIES = {"ABC": _label(485), "123": _label(486), "Other": _label(487)}


def _enabled(p, row):
    items, count = p.u32(row + 0x4C), p.u32(row + 0x54)
    return struct.unpack(f"<{count}I", p.read(items, 4 * count))


class _Speller:
    """What CarConditioner's keyboard shows now. Reads only."""

    def __init__(self, router):
        self.router = router
        self.unit = router.load(hmi.SYSTEM)
        p = self.process = self.unit.process
        self.control = p.u32(self.unit.ui + 0x54)
        self.dialog = p.u32(self.control + 0xD8)
        self.menu = p.u32(self.control + 0xF8)

    @property
    def shown(self):
        return self.process.u32(self.dialog) == SPELLER_VTABLE

    @property
    def phone(self):
        return self.process.read(self.control + 0xD0, 1)[0] == PHONE_FIELD

    def cursor(self, dialog=None):
        """The layout, key and position among the enabled keys that the cursor is on."""
        p, d = self.process, dialog or self.dialog
        return p.u32(d + 0x104), p.u32(d + 0xB0), p.u32(d + 0xB4)

    def row(self, layout, dialog=None):
        p = self.process
        return p.u32(p.u32((dialog or self.dialog) + 0x8C) + 4 * layout)

    def enabled(self, layout, dialog=None):
        return _enabled(self.process, self.row(layout, dialog))

    def keys(self, layout, dialog=None):
        """(key, meaning, enabled) of a row. The meaning is a character or a picture's label."""
        p, row = self.process, self.row(layout, dialog)
        total, table = p.u32(row + 0x38), p.u32(row + 0x3C)
        for key in range(total):
            item = p.u32(table + 4 * key)
            kind, disabled = p.u32(item), p.read(item + 4, 1)[0]
            meaning = None
            last = key == total - 1
            if dialog is None and layout in UPPER and layout not in (2, 18) and last:  # OK
                meaning = "\r"
            elif kind == TEXT_ITEM:
                text = p.u32(item + 0x10)
                meaning = p.wide(text + 12, 16)
                meaning = {SPACE_LABEL: " ", OK_LABEL: "\r"}.get(meaning, meaning)
            elif layout in ABC:
                meaning = ROWS[layout][key] if key < len(ROWS[layout]) else None
            elif layout == SYMBOLS:
                meaning = SYMBOL_KEYS[key] if key < 26 else " "
            yield key, meaning, not disabled

    def painted(self):
        """{y of a row: (layout, [(left, width, key)])} as the painter has the two rows."""
        p = self.process
        rows = {}

        def walk(node, depth):
            kind, visible = p.u32(node), p.u32(node + 4)
            if not visible:
                return
            if kind == ROW:
                x, y = struct.unpack("<2h", p.read(node + 38, 4))
                if y in (UPPER_Y, LOWER_Y):
                    layout, key = divmod(p.u16(node + 72), 1024)
                    rows.setdefault(y, (layout, []))[1].append((x, p.u16(node + 46), key))
            elif kind in (GROUP, LIST) and depth < 6:
                for child in _children(p, node, 64):
                    walk(child, depth + 1)

        for offset in (0x104, 0x108, 0x10C):
            screen, seen = p.u32(self.unit.painter.arg + offset), 0
            while screen and seen < 8:
                for child in _children(p, screen, 8):
                    walk(child, 0)
                screen, seen = p.u32(screen + 12), seen + 1
        return rows

    # --- input ---

    def move(self, delta, back, forward):
        """Turn `delta` steps without waiting for the painter."""
        for _ in range(abs(delta)):
            self.unit._press(KEYS[forward if delta > 0 else back])

    def push(self):
        self.router.key(KEYS["enter"])

    def choose(self, layout, key):
        """Move the cursor to a key of a visible row and push it."""
        current = self.cursor()[0]
        if layout != current:
            upper = self.rows[UPPER_Y][0]
            self.unit._press(KEYS["up" if layout == upper else "down"])
        layout_now, _, position = self.cursor()
        enabled = self.enabled(layout)
        if layout_now != layout or key not in enabled:
            return False
        self.move(enabled.index(key) - position, "left", "right")
        if self.cursor()[1] != key:
            return False
        self.push()
        return True

    def pick(self, menu, label):
        """In the menu that a key of the lower row just opened, push the entry with `label`."""
        self.router.tick(500)
        now = _Speller(self.router)
        if now.menu != menu:
            return False
        dialog = now.process.u32(now.control + MENUS[menu])
        layout, _, position = now.cursor(dialog)
        for key, meaning, usable in now.keys(layout, dialog):
            if meaning == label and usable:
                enabled = now.enabled(layout, dialog)
                now.move(enabled.index(key) - position, "up", "down")
                now.push()
                self.router.tick(500)
                return True
        self.router.key(KEYS["back"])
        return False


def _speller(router):
    """The CarConditioner keyboard in front, or None."""
    if not router.typing or len(router.frames) != 2 or router.panel:
        return None
    speller = _Speller(router)
    if not speller.shown:
        return None
    # The rows are drawn a moment after the keyboard changes them, as after a space.
    for _ in range(10):
        speller.rows = speller.painted()
        if speller.cursor()[0] in (layout for layout, _ in speller.rows.values()):
            return speller
        router.tick(100)
    return None


def _search(router):
    """(PIM, its dialog) while PIM shows its own letter row, or None."""
    if router.typing or router.panel or router.app != hmi.ADDRESS_BOOK:
        return None
    book = router.program
    if book.stack:
        return None
    p = book.process
    local = p.u32(book.owner + 0x210)
    if p.u32(local + 0x164) != 1:
        return None
    dialog = p.u32(local + 0x78)
    return (book, dialog) if p.u32(dialog) == SEARCH_VTABLE else None


def active(router):
    """Whether a keyboard takes the input now."""
    return bool(_speller(router) or _search(router))


def _search_key(router, book, dialog, code):
    """Select a key on PIM's two search rows, which narrow after every letter."""
    # The search rows use a glyph strip. Their enabled keys, including accents,
    # come from PIM itself. An unvisited row has no rotary order yet.
    letter = code if code == "ß" else code.upper()
    if len(letter) != 1:
        return False
    if letter in ROWS[0]:
        lower, key = False, ROWS[0].index(letter)
    elif letter in SEARCH_LOWER:
        lower, key = True, 1 + SEARCH_LOWER.index(letter)
    elif code == "\b":
        lower, key = True, 20
    else:
        return False
    p = book.process
    row = p.u32(p.u32(dialog + 0xB0) + 4 * lower)
    if p.u32(row + 0x38) != (21 if lower else 28):
        return False
    item = p.u32(p.u32(row + 0x3C) + 4 * key)
    if not item or p.read(item + 4, 1)[0]:
        return False
    if not p.u32(row + 0x1C):
        router.key(KEYS["down" if lower else "up"])
    enabled = _enabled(p, row)
    position = p.u32(dialog + 0xD8)
    if not p.u32(row + 0x1C) or key not in enabled or position >= len(enabled):
        return False
    delta = enabled.index(key) - position
    for _ in range(abs(delta)):
        book._press(KEYS["right" if delta > 0 else "left"])
    if p.u32(dialog + 0xD4) != key:
        return False
    router.key(KEYS["enter"])
    # The next turn can arrive in the same window pass, before PIM accepts it.
    if _search(router):
        book.tick(REDRAW)
    return True


def _layout_for(code, upper):
    """The menu entry that shows `code`, when the visible rows do not."""
    if code in "0123456789" or (code == "+" and upper != SYMBOLS):
        return "123"
    if code in LETTERS or code in " -.,":
        return "ABC"
    if code in SYMBOL_KEYS or code in MORE_SYMBOLS:
        return "Other"
    return None


def _language(speller, lower):
    """The entry of `LANGUAGES` whose letters the lower row shows, or None."""
    shown = "".join(m for _, m, _ in speller.keys(lower) if m and len(m) == 1 and m.isalpha())
    return next((language for language in LANGUAGES if shown in language[1:3]), None)


def type_key(router, code):
    """Type one character, "\\b" or "\\r" with the keyboard. True if it was entered.

    A character outside the visible rows may need another layout, language or case, chosen with
    the keyboard's own keys. If the field then greys it out, nothing is typed but the keyboard
    stays in that layout."""
    if len(code) != 1:
        return False
    search = _search(router)
    if search:
        return _search_key(router, *search, code)
    speller = _speller(router)
    if not speller or speller.menu:
        return False
    if code not in "\b\r" and speller.phone and code not in PHONE_KEYS:
        return False
    number = speller.phone and code in "pwn"  # also letters, which a number field greys out
    for _ in range(5):  # at most: layout, language, case, then the key
        rows = speller.rows
        if UPPER_Y not in rows or LOWER_Y not in rows:
            return False
        upper, lower = rows[UPPER_Y][0], rows[LOWER_Y][0]
        wanted = DELETE if code == "\b" else code
        if not number or upper == NUMBERS:
            for layout in (upper, lower):
                for key, meaning, usable in speller.keys(layout):
                    if meaning != wanted:
                        continue
                    if not usable:
                        return False
                    if code == "\b":
                        router.key(ERASE)
                        return True
                    return speller.choose(layout, key)
        if code in "\b\r":
            return False
        entry = "123" if number else _layout_for(code, upper)
        shown = {"ABC": upper in ABC, "123": upper == NUMBERS, "Other": upper == SYMBOLS}
        if entry is None:
            return False
        if not shown[entry]:
            control, menu, choice = (MENU,), LAYOUT_MENU, ENTRIES[entry]
        elif upper in ABC and code in LETTERS:
            language = _language(speller, lower)
            if not language or code not in "".join(language[1:]):
                wanted = next(entry for entry in LANGUAGES if code in "".join(entry[1:]))
                control, menu, choice = (LANGUAGE,), LANGUAGE_MENU, _label(wanted[0])
            elif code.isupper() != (upper in CAPITAL):
                control, menu, choice = CASE, None, None
            else:
                return False
        else:
            return False
        keys = [k for k, meaning, usable in speller.keys(lower) if meaning in control and usable]
        if not keys or not speller.choose(lower, keys[0]):
            return False
        if menu:
            if not speller.pick(menu, choice):
                return False
        else:
            router.tick(500)  # both rows are drawn again
        speller = _speller(router)
        if not speller:
            return False
    return False


def click(router, x, y):
    """Push the key drawn at (x, y), in the frame's pixels. Menus and lists are not claimed."""
    speller = _speller(router)
    if not speller or speller.menu:
        return False
    for top, (layout, painted) in speller.rows.items():
        if not top <= y < top + ROW_HEIGHT:
            continue
        under = [(abs(x - left - width / 2), key) for left, width, key in painted
                 if left <= x < left + width]  # fmt: skip
        if not under:
            return False
        key = min(under)[1]  # neighbours overlap by their shadows
        usable = any(k == key and on for k, _, on in speller.keys(layout))
        return usable and speller.choose(layout, key)
    return False


def turn(router, delta):
    """Turn the wheel `delta` notches, along the row or up and down an open menu."""
    search = _search(router)
    speller = None if search else _speller(router)
    if not delta or not (search or speller):
        return False
    back, forward = ("up", "down") if speller and speller.menu else ("left", "right")
    code = KEYS[forward if delta > 0 else back]
    for _ in range(abs(delta) - 1):
        (search[0] if search else speller.unit)._press(code)
    router.key(code)
    return True
