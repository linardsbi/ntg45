"""Run the original CarConditioner.exe through its first journey, offline and without a window.

`python3 -B process_checks.py ISO` adds timings and the 2,000-press heap check.
"""

import gc
import struct
import sys
import weakref
from datetime import datetime
from math import ceil
from time import perf_counter

import ce
from ccn import CarConditioner
from machine import GuestError
from process import MAPPINGS, Process
from process_vm_checks import check_process_vm
from resources import Resources
from unit import ACKNOWLEDGED, KEYS, Screen

SYSTEM, SETTINGS, DISPLAY, BRIGHTNESS = 0, 1, 3, 8
NIGHT, AUTOMATIC = 2, 0


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND process check failed: {what}")


def executable(process):
    return {
        (module.name, address): process.read(address, len(data))
        for module in process.modules.values()
        for address, data, mode in module.sections
        if mode & 2
    }


def check_program(process):
    """The host supplies CE services. All application code still comes from the DVD."""
    for module in process.modules.values():
        for start, data, mode in module.sections:
            if mode & 2:
                check(process.read(start, len(data)) == data, f"original {module.name} code")
            if module.name != "coredll.dll":
                check(
                    not any(start <= pc < start + len(data) for pc in process.callbacks),
                    f"no host callback in {module.name}",
                )


def journey(unit, screen):
    """Boot, System, Settings, Display, night, automatic, brightness, Back, Back."""

    def press(name, active, focus, changed=True):
        before, seen = screen.frame, unit.keys_seen
        unit.key(KEYS[name])
        if active == DISPLAY and name == "enter":
            # The design selection can be painted one 50 ms refresh later.
            unit.tick(50)
        check(unit.keys_seen == seen + 2, "the program counts press and release")
        check(unit.active == active, f"{name} opens dialog {active}, not {unit.active}")
        check(unit.focus == focus, f"{name} selects {focus}, not {unit.focus}")
        check((screen.frame != before) == changed, f"{name} redraws the screen")
        return screen.frame

    root = screen.frame
    check(root and len(root) == 800 * 480 * 4 and len(set(root)) > 4, "System pixels")
    check(unit.active == SYSTEM and unit.focus == 0, "System after boot")
    check(unit.state == {"language": 1, "design": AUTOMATIC, "brightness": 10}, "profile")
    press("right", SYSTEM, 1)
    check(press("left", SYSTEM, 0) == root, "left undoes right")

    settings = press("enter", SETTINGS, 0)
    press("enter", DISPLAY, 0)
    press("down", DISPLAY, 1)
    press("down", DISPLAY, 2)
    day = screen.frame
    press("enter", DISPLAY, 2)
    check(unit.state["design"] == NIGHT, "night design")
    press("down", DISPLAY, 3)
    press("enter", DISPLAY, 3)
    check(unit.state["design"] == AUTOMATIC, "automatic design")
    check(screen.frame != day, "automatic is marked")

    press("up", DISPLAY, 2)
    press("up", DISPLAY, 1)
    press("up", DISPLAY, 0)
    press("enter", BRIGHTNESS, -1)
    slider = press("down", BRIGHTNESS, -1)
    press("enter", DISPLAY, 0)
    check(unit.state["brightness"] == 9, "one step darker, committed")
    check(screen.frame != slider, "editor closed")
    check(press("back", SETTINGS, 0) == settings, "Back restores Settings")
    check(press("back", SYSTEM, 0) == root, "Back restores System")


def check_queues(unit):
    """The journey's commands came over the unit's queue; anything else fails the run."""
    seen = {command for command, _ in unit.sub_cpu_requests.requests}
    check(seen == {0xA104, 0xA902, 0xB304}, f"sub CPU commands {sorted(map(hex, seen))}")

    def command(number, size, data=b""):
        return struct.pack("<II", number, size) + data

    for mailbox, function, arguments, what in (
        (unit.sub_cpu_requests, 0, command(0xDEAD, 0), "an unknown sub CPU command"),
        (unit.sub_cpu_requests, 0, command(0xA902, 1, b"\0"), "a wrong sub CPU size"),
        (unit.sub_cpu_requests, 0, command(0xA104, 1), "missing sub CPU data"),
        (unit.sub_cpu_requests, 0, command(0xA104, 1, b"\x0c"), "brightness over 11"),
        (unit.sub_cpu_requests, 0, command(0xB304, 1, b"\x03"), "an unknown equipment query"),
        (unit.monitor, 99, b"", "an unknown monitor call"),
        (unit.monitor, 18, b"", "a wrong monitor size"),
    ):
        try:
            mailbox.answer(function, arguments)
        except GuestError:
            pass
        else:
            check(False, what + " fails")


def check_navigation(image):
    """Navi's modules, MSVCR80 as a CE 4.20 one, map beside each other and its larger heap."""
    navi = image.navigation()
    process = Process(navi, "navi.exe", "\\Windows\\Navi.exe", datetime(2013, 6, 26))
    try:
        process.map_module(navi.module("mbx.dll"))
        process.reserve_heap(32 << 20)
        last = process.alloc(24 << 20) + (24 << 20) - 4
        process.put32(last, 1)
        check(process.u32(last) == 1 and "msvcr80.dll" in process.modules, "Navi's process")
    finally:
        process.close()
    check("msvcr80.dll" not in image.directory, "MSVCR80 is Navi's alone")


def check_process(resources):
    check_process_vm(resources.image)
    check_navigation(resources.image)
    screen = Screen()
    unit = CarConditioner(
        resources.image, resources, display=screen, now=datetime(2013, 6, 26, 8, 53)
    )
    try:
        process = unit.process
        journey(unit, screen)
        check_queues(unit)
        settled, submitted = screen.frame, unit.submissions
        unit.tick(1000)
        check(unit.submissions == submitted and screen.frame == settled, "idle time draws nothing")
        check_program(process)
        try:
            process.devices["DTD1:"](max(ACKNOWLEDGED) + 1, 0, 0, 0, 0)
        except GuestError:
            pass
        else:
            check(False, "an unknown device request fails")
        print(
            f"Passed original CarConditioner process, {len(process.modules)} modules, "
            f"{unit.keys_seen} key events and {unit.submissions} rendered frames"
        )
    finally:
        unit.close()


def measure(resources, presses):
    """Timings and heap growth. Numbers are reported, not asserted, apart from the heap."""
    started = perf_counter()
    unit = CarConditioner(resources.image, resources, display=Screen())
    print(f"boot {perf_counter() - started:.2f} s, heap {unit.process.heap_used >> 10} KiB")
    try:
        unit.key(KEYS["enter"])  # Settings
        unit.key(KEYS["enter"])  # Display
        samples, warm, used = [], None, 0
        for i in range(presses):
            name = ("down", "down", "down", "up", "up", "up")[i % 6]
            begin = perf_counter()
            unit.key(KEYS[name])
            samples.append(perf_counter() - begin)
            if i == 99:
                warm = unit.process.heap_used
        used = unit.process.heap_used
        samples.sort()
        print(
            f"{presses} presses, median {samples[len(samples) // 2] * 1000:.1f} ms, "
            f"p95 {samples[ceil(0.95 * len(samples)) - 1] * 1000:.1f} ms"
        )
        print(
            f"heap after 100 {warm >> 10} KiB, after all {used >> 10} KiB, growth {used - warm} B"
        )
        process = unit.process
        print(
            f"handles {len(process.objects)}, threads {len(process.threads)}, "
            f"mappings {(process.mapping_top - MAPPINGS) >> 10} KiB"
        )
        idle = []
        for _ in range(200):
            begin = perf_counter()
            unit.tick(250)
            idle.append(perf_counter() - begin)
        idle.sort()
        print(f"250 ms idle tick p95 {idle[189] * 1000:.2f} ms")
        check(presses <= 100 or used - warm <= 64 << 10, "heap growth over 64 KiB")
    finally:
        unit.close()


def check_mapping(copied, iso):
    """The mapped disc reads as the byte image does, and both mappings go with their last view."""
    mapped = ce.load(iso)
    navigation = copied.navigation().directory
    check(list(navigation) == list(mapped.navigation().directory), "mapped modules")
    for name in navigation:
        a, b = (image.navigation().module(name) for image in (copied, mapped))
        for field in ("base", "entry", "sections", "exports", "names", "imports"):
            check(getattr(a, field) == getattr(b, field), f"mapped {name} {field}")
    check(copied.fonts == mapped.fonts, "mapped fonts")

    def directory(image):
        return [
            (name, memoryview(image.blob)[at : at + size])
            for name, at, size in ce.manifest(image.blob, image.origin)
        ]

    check(directory(copied) == directory(mapped), "mapped resource directory")
    wanted, resources = Resources(copied), Resources(mapped)
    wanted.load_navigation()
    resources.load_navigation()
    check(list(wanted.entries) == list(resources.entries), "mapped resource order")
    check(wanted.entries == resources.entries, "mapped resources")
    mappings = [weakref.ref(mapped.blob), weakref.ref(resources.entries["NAVI.scrn"].obj)]
    unit = CarConditioner(mapped, resources, display=True)
    screen = weakref.ref(unit.display)
    unit.close()
    check(screen() is None, "a closed program keeps its display buffers until garbage collection")
    del unit, mapped, resources, a, b
    gc.collect()
    check(not any(ref() for ref in mappings), "a mapping outlives the image")


if __name__ == "__main__":
    import resource

    iso = sys.argv[1]
    loaded = Resources(ce.Image(ce.read_iso(iso), iso))
    started = perf_counter()
    check_mapping(loaded.image, iso)
    check_process(loaded)
    print(f"process checks {perf_counter() - started:.2f} s")
    measure(loaded, 2000)
    print(f"peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 20} MiB")
