"""Run the DVD's HMI Manager and System menu offline, with a fixed clock."""

import argparse
import ctypes as c
import json
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import ce
import hmi_process as hp
import machine
from av_checks import SYSTEM_ROOT, SYSTEM_TAB, png
from process_checks import (
    AUTOMATIC,
    DISPLAY,
    NIGHT,
    SETTINGS,
    SYSTEM,
    check,
    check_program,
)
from resources import Resources
from unit import KEYS

# Controller input, screenshot name, expected dialog and focus.
TOUR = (
    (None, "time", SYSTEM, 1),
    ("left", "settings", SYSTEM, 0),
    ("right", "time", SYSTEM, 1),
    ("left", "settings", SYSTEM, 0),
    ("enter", "settings-list", SETTINGS, 0),
    ("enter", "display", DISPLAY, 0),
    ("down", "day", DISPLAY, 1),
    ("down", "night", DISPLAY, 2),
    ("enter", "night-selected", DISPLAY, 2),
)


@contextmanager
def system_session(iso):
    image = ce.load(iso)
    now = datetime(2026, 1, 1, 10, 10)
    with closing(
        hp.Session(image, Resources(image), now=now, programs=(hp.System,))
    ) as session:
        session.equip()
        session.select(SYSTEM_TAB)
        session.tick(100, 150, 500)
        check(session.route == SYSTEM_ROOT, "HMI Manager opened System")
        yield session


def capture(iso, folder):
    """Return one digest per raw RGBA frame, independent of PNG compression."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    digests = []
    with system_session(iso) as session:
        for index, (key, name, dialog, focus) in enumerate(TOUR):
            if key:
                session.key(KEYS[key], 100, 100, 100)
            app = session.front
            check(session.route == SYSTEM_ROOT, f"{name} stays in System")
            check((app.active, app.focus) == (dialog, focus), f"{name} selection")
            check(app.keys_seen == 2 * index, f"{name} received press and release")
            design = NIGHT if name == "night-selected" else AUTOMATIC
            check(app.state["design"] == design, f"{name} display design")
            # With no HMI overlay the System plane is the entire visible display.
            check(not any(session.hmi.frame[3::4]), f"{name} unobscured")
            frame = app.frame
            path = folder / f"{index:02d}-{name}.png"
            png(frame, path)
            digest = sha256(frame).hexdigest()
            print(
                f"{path} hmi_steps={session.hmi.process.steps} system_steps={app.process.steps} "
                f"rgba_sha256={digest}",
                flush=True,
            )
            if index:
                check(digest != digests[-1], f"{key} redraws {name}")
            else:
                check(app.submissions and len(set(frame)) > 4, "nonblank System screen")
            digests.append(digest)
        check(digests[:2] == digests[2:4], "Time and Settings redraw identically")
        for unit in session.units:
            check_program(unit.process)
    return digests


def window(iso):
    """Present only the guest planes in the existing Mac window, without the menu adapters."""
    mac = c.CDLL(str(machine.NATIVE))
    mac.mac_texture.argtypes = [c.c_int, c.c_void_p, c.c_uint, c.c_int, c.c_int]
    mac.mac_paint.argtypes = [c.c_char_p]
    mac.mac_poll.argtypes = [c.c_int, c.POINTER(c.c_int), c.POINTER(c.c_int)]
    mac.mac_close.restype = None
    x, y = c.c_int(), c.c_int()
    with system_session(iso) as session:
        check(mac.mac_start(), "AppKit started")
        try:
            previous = ()
            while True:
                layers = session.frames
                if layers != previous:
                    commands = []
                    for token, (name, frame) in enumerate(layers, 1):
                        check(mac.mac_texture(token, frame, len(frame), 800, 480), name)
                        commands.append(["texture", 0, 0, 800, 480, token, 1])
                    check(mac.mac_paint(json.dumps(commands).encode()), "display frame")
                    if not previous:
                        check(mac.mac_open(), "Mac window opened")
                    elif not mac.mac_present():
                        return
                    previous = layers
                action = mac.mac_poll(100, c.byref(x), c.byref(y))
                if action < 0:
                    return
                if action == 2:  # Escape or Delete
                    action = KEYS["back"]
                if action in KEYS.values():
                    session.key(action, 100, 100, 100)
                else:
                    session.tick(100)
        finally:
            mac.mac_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument(
        "folder", type=Path, nargs="?", help="where to write the nine PNGs"
    )
    parser.add_argument(
        "--qemu",
        action="store_true",
        help="use QEMU and compare captures with the interpreter",
    )
    parser.add_argument(
        "--window",
        action="store_true",
        help="skip captures and drive System with arrows, Enter, Escape and Q",
    )
    args = parser.parse_args()
    if not args.window and args.folder is None:
        parser.error("provide a capture folder or use --window")
    backend = nullcontext()
    if args.qemu:
        from qemu_process import Backend

        backend = patch.object(machine, "load_library", Backend)
        if not args.window:
            baseline = capture(args.iso, args.folder / "interpreter")
    with backend:
        if args.window:
            from main import host

            host(lambda: window(args.iso))
            return
        frames = capture(args.iso, args.folder)
    if args.qemu:
        for index, digest in enumerate(frames):
            check(
                digest == baseline[index],
                f"QEMU matches interpreter at {index:02d}-{TOUR[index][1]}",
            )
        print(f"All {len(frames)} QEMU frames match the interpreter byte for byte.")


if __name__ == "__main__":
    main()
