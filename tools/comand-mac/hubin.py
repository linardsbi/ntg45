"""Walk the directory of an HU45 HB2 package. Checks layout only: member bytes are not read."""

import struct
from typing import NamedTuple

from disc import LIMIT

MAGIC = b"HUBIN_FORMAT_V02"
HEADER, GROUP, ROW = 96, 304, 96
NO_DATA = 6  # DEL-labelled groups include both empty tables and zero-length rows


class Entry(NamedTuple):
    name: str
    offset: int  # from the start of the package
    size: int


class Group(NamedTuple):
    type: int
    label: str
    folder: str
    start: int
    entries: list[Entry]


class Package(NamedTuple):
    directory: int  # bytes before the first body
    length: int
    groups: list[Group]


def check(ok, what):
    if not ok:
        raise ValueError("HB2 directory: " + what)


def _text(field):
    value = field.split(b"\0", 1)[0]
    check(all(32 <= byte < 127 for byte in value), "unreadable name")
    return value.decode("ascii")


def walk(blob, origin=0):
    """The groups and entries of the package that fills `blob` from `origin` on."""
    length = len(blob) - origin
    check(
        origin >= 0 and length >= HEADER and blob[origin : origin + 16] == MAGIC,
        "no HUBIN_FORMAT_V02 header",
    )
    count, total = struct.unpack_from("<II", blob, origin + 16)
    table = HEADER + GROUP * count
    check(0 < count and table <= min(length, LIMIT), "invalid group table length")
    heads = [
        struct.unpack_from("<II16sI4x256s", blob, origin + HEADER + GROUP * i) for i in range(count)
    ]
    directory = table + ROW * sum(head[1] for head in heads)
    check(directory <= min(length, LIMIT), "invalid row table length")
    at, end, groups = origin + table, directory, []
    for index, (kind, rows, label, size_sum, folder) in enumerate(heads):
        check(rows or kind == NO_DATA, "empty body group")
        group = Group(kind, _text(label), _text(folder), end, [])
        for _ in range(rows):
            owner, offset, size, name = struct.unpack_from("<I12xII72s", blob, at)
            check(owner == index, "row in the wrong group")
            check(offset == end, "gap or overlap between bodies")
            check((size == 0) == (kind == NO_DATA), "body length does not fit the group type")
            check(size <= length - end, "body outside the file")
            group.entries.append(Entry(_text(name), offset, size))
            end += size + -size % 4
            at += ROW
        check(sum(entry.size for entry in group.entries) == size_sum, "wrong group total")
        groups.append(group)
    check(sum(entry.size for group in groups for entry in group.entries) == total, "wrong total")
    check(end == length, "bodies do not end where the file does")
    return Package(directory, length, groups)
