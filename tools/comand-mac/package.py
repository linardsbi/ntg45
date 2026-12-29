"""Read-only HU45 disc checks and a separately generated SH-4 test application."""

import argparse
import hashlib
import subprocess
import tempfile
import traceback
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter

import hubin
from ce import COMPONENT
from disc import SECTOR, Disc, map_extent, map_file, read_at
from pe import SH4, load_words
from rom import Directory, Rom, regions

CE_GROUPS = [0x20, 0x21]  # an application's MAIN and SWDL members, each a CE region


def applications(disc):
    names = {name for name in disc.files if name.startswith("HU45/") and name.endswith("_C.HB2")}
    if COMPONENT not in names or len(names) != 14:
        raise ValueError("Expected DVD 1668274600-0001 with 14 HU45 applications")
    return names


def rebuild(blob, name, origin=0):
    """Regenerate both CE regions of the payload at `origin` in `blob`, in bounded parts.

    Yields (part, regenerated). Every regenerated part comes from the ROM writer and has been
    compared with the original at its position. All other HB2 data is opaque.
    """
    offsets = list(regions(blob, origin))
    if len(offsets) != 2:
        raise ValueError(f"{name} has {len(offsets)} CE regions, expected two")
    original = memoryview(blob)
    end = origin
    for start in offsets:
        if start < end:
            raise ValueError(f"{name} has overlapping CE regions")
        yield original[end:start], False
        rom = Rom.read(blob, start)
        for module, load in zip(rom.modules, load_words(rom.base, rom.modules)):
            if module.load != load:
                word = f"load word {module.load:#x}, expected {load:#x}"
                raise ValueError(f"{name}: {module.name} has {word}")
        end = start
        for part in rom.parts():
            # As bytes: comparing two views unpacks them one byte at a time.
            if not original[end : end + len(part)].tobytes().startswith(part):
                raise ValueError(f"{name} differs in the CE region at {start - origin:#x}")
            yield part, True
            end += len(part)
        if end != rom.end:
            raise ValueError(f"{name} has a different CE region length at {start - origin:#x}")
    yield original[end:], False


@contextmanager
def _mapped(mapping):
    """Release the source as soon as its final record has been consumed."""
    try:
        yield mapping
    except BaseException as error:
        # The failed frames still hold views, which would stop the mapping closing.
        traceback.clear_frames(error.__traceback__)
        raise
    finally:
        mapping[0].close()


def rebuild_component(iso, name=COMPONENT):
    """The verified rebuild of one HB2 file as new bytes, from a read-only mapping of the disc."""
    with _mapped(map_file(iso, name)) as (blob, origin):
        return b"".join(part for part, _ in rebuild(blob, name, origin))


def _verify_component(blob, origin, name, source, result):
    if source:
        source.update(memoryview(blob)[origin:])
    total = 0
    for part, rebuilt in rebuild(blob, name, origin):
        if rebuilt:
            total += len(part)
        if result:
            result.update(part)
    return total


def verify(file, disc, all_apps, whole):
    # Compare regenerated fields, stored contents and zero fill independently
    # of the loader. No disk-sized scratch file or mounted volume is needed.
    available = applications(disc)
    apps = available if all_apps or whole else {COMPONENT}
    prefix = disc.emit()
    print(f"Directory trees match ({len(disc.files)} files, {len(prefix):,} metadata bytes)")
    source = result = None
    if whole:
        source = hashlib.sha256(disc.original)
        result = hashlib.sha256(prefix)
    regions_total = 0
    for name, (offset, size) in sorted(disc.files.items(), key=lambda item: item[1][0]):
        if name in apps:
            with _mapped(map_extent(file, offset, size)) as (blob, origin):
                total = _verify_component(blob, origin, name, source, result)
            regions_total += total
            print(f"{Path(name).name}  2 identical regions, {total:,} of {size:,} bytes")
        elif whole:
            # Hash other file bodies unchanged in bounded chunks.
            file.seek(offset)
            remaining = size
            while remaining:
                chunk = file.read(min(4 << 20, remaining))
                if not chunk:
                    raise ValueError(f"Truncated file {name}")
                source.update(chunk)
                result.update(chunk)
                remaining -= len(chunk)
        if whole:
            padding = -size % SECTOR
            source.update(read_at(file, offset + size, padding))
            result.update(bytes(padding))
    print(f"{2 * len(apps)} CE regions matched, {regions_total:,} bytes including stored data")
    if whole:
        if source.digest() != result.digest():
            raise ValueError("Whole-disc streams differ")
        print(
            f"Original and reconstructed streams ({disc.size:,} bytes)  SHA-256 {result.hexdigest()}"
        )
    print("Round trip only. Package authorization, installation and recovery are untested.")


def report_module(file, disc, requested):
    applications(disc)
    payload_at, length = disc.files[COMPONENT]
    blob = read_at(file, payload_at, length)
    for start in reversed(list(regions(blob))):
        rom = Rom.read(blob, start)
        try:
            mod = rom.module(requested)
        except KeyError:
            continue
        print(f"{mod.name}  {COMPONENT}")
        print(f"CE {mod.e32[4]}.{mod.e32[5]}, CPU {rom.cpu:#x}, region at HB2 byte {start:,}")
        print("RVA          Virtual    Stored   ISO sector  +byte   Storage")
        for sec in mod.sections:
            stored = len(sec.stored())
            pos = payload_at + start + rom.offset(sec.ptr)
            loc = f"{pos // SECTOR:11} {pos % SECTOR:6}" if stored else "                  "
            kind = f"{len(sec.pages[1])} LZX pages" if sec.pages else "plain" if stored else "zero"
            print(f"{sec.rva:#010x} {sec.vsize:9} {stored:9}  {loc}   {kind}")
        return
    raise ValueError(f"Module not found in {COMPONENT}: {requested}")


def _region(blob, start, size):
    # Keep CE header pointers inside their own member, even if a directory is damaged.
    with memoryview(blob)[start : start + size] as member:
        try:
            toc = Directory(member, 0)
        except ValueError:
            return None
        return toc.size, toc.cpu


def read_inventory(file, disc, name):
    """(package, CE bytes) of one HB2 file, from its directory and CE region headers."""
    offset, length = disc.files[name]
    with _mapped(map_extent(file, offset, length)) as (blob, origin):
        try:
            package = hubin.walk(blob, origin)
        except ValueError as error:
            raise ValueError(f"{name}: {error}") from error
        found = sorted(
            (group.type, entry.offset, entry.size)
            for group in package.groups
            if group.type in CE_GROUPS
            for entry in group.entries
        )
        expected = CE_GROUPS if name.endswith("_C.HB2") else []
        if [kind for kind, _, _ in found] != expected:
            raise ValueError(f"{name} does not have the expected CE members")
        for _, at, size in found:
            if _region(blob, origin + at, size) != (size, SH4):
                raise ValueError(f"{name}: member at {at:#x} is not an SH-4 CE region of its size")
    return package, sum(size for _, _, size in found)


def _totals(package, ce):
    entries = [entry for group in package.groups for entry in group.entries]
    bodies = sum(entry.size for entry in entries)
    padding = sum(-entry.size % 4 for entry in entries)
    return (
        len(package.groups),
        len(entries),
        sum(not entry.size for entry in entries),
        package.directory,
        bodies,
        ce,
        padding,
        package.length - package.directory - bodies - padding,  # remainder
        package.length,
    )


COLUMNS = (
    "groups",
    "rows",
    "empty",
    "directory",
    "bodies",
    "CE",
    "alignment",
    "remainder",
    "total",
)
WIDTHS = (6, 6, 6, 11, 13, 13, 9, 9, 13)


def _row(values):
    return " ".join(
        f"{value:>{width},}" if isinstance(value, int) else f"{value:>{width}}"
        for value, width in zip(values, WIDTHS)
    )


def inventory(file, disc, requested=None, every=False):
    applications(disc)
    names = [name for name in disc.files if name.startswith("HU45/") and name.endswith(".HB2")]
    if len(names) != 28 or sum(name.endswith("_D.HB2") for name in names) != 14:
        raise ValueError("Expected 14 HU45 applications and 14 HU45 data packages")
    names.sort(key=disc.files.get)
    if not every:
        requested = requested or Path(COMPONENT).name
        names = [name for name in names if Path(name).name == requested]
        if not names:
            raise ValueError(f"No HU45 component named {requested}")
    if every:
        print(f"{'component':14}", _row(COLUMNS))
        sums = []
        for name in names:
            values = _totals(*read_inventory(file, disc, name))
            sums.append(values)
            print(f"{Path(name).name:14}", _row(values))
        print(f"{f'{len(names)} packages':14}", _row([sum(column) for column in zip(*sums)]))
    else:
        package, ce = read_inventory(file, disc, names[0])
        print(names[0])
        print(
            f"{'type':4}  {'label':16} {'files':>6} {'empty':>6} {'bytes':>13} {'start':>13}  folder"
        )
        for group in package.groups:
            files = sum(bool(entry.size) for entry in group.entries)
            size = sum(entry.size for entry in group.entries)
            print(
                f"{group.type:#04x}  {group.label:16} {files:6,} "
                f"{len(group.entries) - files:6,} {size:13,} {group.start:13,}  {group.folder or '-'}"
            )
        for label, value in zip(COLUMNS, _totals(package, ce)):
            print(f"{label:10} {value:13,}")
        if ce:
            print(f"outside CE {package.length - ce:13,}")
    print("Directory layout only (CE is part of bodies). Member contents are not verified.")


@contextmanager
def portable():
    import machine

    with tempfile.TemporaryDirectory() as work:
        # The test doesn't link AppKit, Core Location or the streaming audio driver.
        src = Path(__file__).resolve().parent
        previous = machine.NATIVE
        library = Path(work) / "portable.so"
        subprocess.run(
            [
                "c++",
                "-O1",
                "-std=c++17",
                "-shared",
                "-fPIC",
                str(src / "bus.cpp"),
                str(src / "pages.cpp"),
                str(src / "scanout.cpp"),
                "-o",
                str(library),
            ],
            check=True,
        )
        try:
            machine.NATIVE = library
            yield
        finally:
            machine.NATIVE = previous


def demo(dvd, output, step, graphical=False, xip=False):
    from ce import Image, read_iso
    from dial_sample import build, exercise
    from disc import synthetic
    from resources import Resources

    files = build(step, graphical, xip)
    image = synthetic(files)
    with portable():
        resources = Resources(Image(read_iso(dvd), dvd)) if dvd else None
        exercise(image, resources, step)
    if output:
        with output.open("xb") as file:
            file.write(image)
        names = " and ".join(sorted(files))
        print(f"Created {output} ({len(image):,} bytes). Only {names}. Not an update disc.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    show = actions.add_parser("map", help="locate a CE module on the European 13/22.00 DVD")
    show.add_argument("iso", type=Path)
    show.add_argument("module", help="for example AVUnit.exe")
    test = actions.add_parser(
        "verify", help="rebuild unchanged CE records and compare them in memory"
    )
    test.add_argument("iso", type=Path)
    test.add_argument("--all", action="store_true", help="include all 14 HU45 application packages")
    test.add_argument(
        "--whole-disc",
        action="store_true",
        help="include all packages and hash both complete streams",
    )
    listing = actions.add_parser("inventory", help="summarise HU45 package directories")
    listing.add_argument("iso", type=Path)
    which = listing.add_mutually_exclusive_group()
    which.add_argument("name", nargs="?", help=f"package file, default {Path(COMPONENT).name}")
    which.add_argument("--all", action="store_true", help="one line per HU45 package and totals")
    sample = actions.add_parser("demo", help="build and run our own non-bootable compass test ISO")
    sample.add_argument(
        "--dvd",
        type=Path,
        help="run the program against the DVD's coredll and check the Navi compass",
    )
    sample.add_argument(
        "--degrees",
        type=int,
        choices=(10, 15),
        default=15,
        help="manual turn size encoded in the SH-4 component (default 15)",
    )
    sample.add_argument(
        "--instrument",
        action="store_true",
        help="build the program that draws its own screen and check pixels when --dvd is given",
    )
    sample.add_argument(
        "--xip",
        action="store_true",
        help="put both programs in one CE ROM region (record layout only, not bootable)",
    )
    sample.add_argument("--save", type=Path, help="save the synthetic test disc to a new file")
    args = parser.parse_args()
    start = perf_counter()
    try:
        if args.action == "demo":
            demo(args.dvd, args.save, args.degrees * 10, args.instrument, args.xip)
        else:
            with args.iso.open("rb") as file:
                disc = Disc.read(file)
                if args.action == "map":
                    report_module(file, disc, args.module)
                elif args.action == "inventory":
                    inventory(file, disc, args.name, args.all)
                else:
                    verify(file, disc, args.all, args.whole_disc)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(f"Elapsed {perf_counter() - start:.2f} s")


if __name__ == "__main__":
    main()
