"""The Mac window's two threads: native input order, closing, Ctrl-C and failures.

`python3 -B window_checks.py ISO` after `run` has built the runtime. Every case is a
process of its own that shows one window without taking focus, so a deadlock ends as
a timeout. Input goes through the window's own responder. Names are synthetic.
"""

import ctypes as c
import os
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from threading import Thread, Timer, current_thread, main_thread
from time import perf_counter, sleep

import main as app
from av_window_checks import settle
from ce import Image, read_iso
from display import Display
from hmi import BROWSER, TELEPHONE
from hmi_window_checks import OTHER_ENTRY, check
from machine import GuestError
from menu import Menu

HERE = Path(__file__).resolve().parent
RETURN, ESCAPE, DELETE, DOWN = 36, 53, 51, 125
OPTION, REPEAT, COMMAND = 1, 2, 4
CLOSE_BUTTON = -2


def press(view, code, char="", flags=0):
    return view.mac.mac_input(code, char.encode(), 0, 0, flags)


def on_screen():
    """Whether the window server still shows a window of this process."""
    cg = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg.CGWindowListCopyWindowInfo.restype = c.c_void_p
    cg.CGWindowListCopyWindowInfo.argtypes = [c.c_uint32, c.c_uint32]
    cf.CFArrayGetCount.restype, cf.CFArrayGetCount.argtypes = c.c_long, [c.c_void_p]
    cf.CFArrayGetValueAtIndex.restype = cf.CFDictionaryGetValue.restype = c.c_void_p
    cf.CFArrayGetValueAtIndex.argtypes = [c.c_void_p, c.c_long]
    cf.CFDictionaryGetValue.argtypes = [c.c_void_p, c.c_void_p]
    cf.CFNumberGetValue.argtypes = [c.c_void_p, c.c_int, c.c_void_p]
    cf.CFRelease.argtypes = [c.c_void_p]
    key = c.c_void_p.in_dll(cg, "kCGWindowOwnerPID")
    windows = cg.CGWindowListCopyWindowInfo(1, 0)  # on screen only
    pid, found = c.c_int32(), False
    for i in range(cf.CFArrayGetCount(windows)):
        info = cf.CFArrayGetValueAtIndex(windows, i)
        cf.CFNumberGetValue(cf.CFDictionaryGetValue(info, key), 3, c.byref(pid))  # SInt32
        found = found or pid.value == os.getpid()
    cf.CFRelease(windows)
    return found


class Window:
    """A shown window on the rebooted programs, with the inputs the guest was given."""

    def __init__(self, iso, strict=True):
        self.menu = Menu(Image(read_iso(iso), iso))
        self.view = Display(self.menu)
        self.view.dialogs.fixed_time = datetime(2013, 6, 26, 8, 53)
        self.view.dialogs.strict = strict
        self.ctrl = app.Controller(self.view)
        self.given = []
        key = self.ctrl.key
        self.ctrl.key = lambda *a: (self.given.append(a[0]), key(*a))
        self.view.screen()
        self.view.show()

    def drain(self):
        """What `play` does with each queued input, without ending at the empty queue."""
        while (event := self.view.poll(0))[0] > 0:
            self.ctrl.key(*event)
            self.view.screen()

    def step(self, *keys):
        for k in keys:
            check(app.native_input(self.view, k), f"queued {k}")
            self.drain()
            settle(self.view.dialogs)
            self.ctrl.settle()
            self.view.screen()

    def wait(self, milliseconds):
        self.view.dialogs.hmi.tick(milliseconds)
        self.ctrl.settle()
        self.view.screen()

    def close(self):
        self.view.close()
        self.menu.close()


def after(seconds, action):
    """Run `action` from another thread while the guest thread is busy."""

    def run():
        sleep(seconds)
        action()

    thread = Thread(target=run, daemon=True)
    thread.start()
    return thread


def typing(iso):
    w = Window(iso)
    view, dialogs = w.view, w.view.dialogs
    w.step(33, *OTHER_ENTRY)
    w.wait(500)
    book = dialogs.hmi.router.program
    check(not dialogs.typing, "letters are shortcuts before the keyboard opens")

    # Return opens the keyboard. Everything behind it is already waiting by then,
    # and every letter is also a shortcut: q closes, s saves a shot, 1 changes tab.
    w.given.clear()
    press(view, RETURN)
    for char in "qsfim1x":
        press(view, 0, char)
    press(view, DELETE)
    press(view, ESCAPE)
    press(view, RETURN)
    check(not w.given, "queued before the guest took any")
    w.drain()
    check(w.given == [1, *(256 + ord(c) for c in "qsfim1x"), 9, 2, 1], f"took {w.given}")
    w.wait(3000)
    check(not dialogs.typing and book.names == ["qsfim1"], f"saved {book.names}")

    # And back out of the keyboard: the same characters are shortcuts again, in order.
    w.given.clear()
    press(view, 0, "1")
    press(view, 0, "w")  # nothing without Command
    press(view, 0, "q")
    press(view, 0, "2")  # behind the close: never taken
    start = perf_counter()
    app.play(w.ctrl)
    check(w.given == [31] and w.menu.active == 1000, f"took {w.given}, tab {w.menu.active}")
    check(view.poll(0)[0] == -1 and not press(view, 0, "2"), "closed for good")
    w.close()
    print(f"typing: letters typed, then shortcuts; closed {1000 * (perf_counter() - start):.0f} ms")


def command_close(iso):
    w = Window(iso)
    view = w.view
    w.step(33, *OTHER_ENTRY)
    w.wait(500)
    w.given.clear()
    press(view, RETURN)
    w.drain()
    for char in "é Жя€":  # read from the queue, past the guest
        press(view, 0, char)
        check(view.poll(0)[0] == 256 + ord(char), f"typed {char!r}")
    press(view, 0, "a")
    press(view, 0, "w", COMMAND)  # closes even while typing, after what came before it
    press(view, 0, "b")
    app.play(w.ctrl)
    check(w.given == [1, 256 + ord("a")], f"took {w.given}")
    w.close()
    print("command-w: closed in order while typing")


def repeat(iso):
    w = Window(iso)
    view = w.view
    check(press(view, DOWN), "first press")
    dropped = sum(not press(view, DOWN, flags=REPEAT) for _ in range(30))
    check(dropped == 30, f"{dropped} of 30 repeats dropped while one input waits")
    w.drain()
    check(w.given == [17], f"one press taken, not {w.given}")
    check(press(view, DOWN, flags=REPEAT), "a repeat is taken once the guest has caught up")
    check(not press(view, DOWN, flags=REPEAT), "and only one waits")
    w.drain()
    check(w.given == [17, 17], f"took {w.given}")
    w.close()
    print("repeat: a held key never piles up")


def media_keys(iso):
    """C and U work the synthetic media once per press, and type on the original keyboard."""
    w = Window(iso)
    view, dialogs = w.view, w.view.dialogs
    for char in "cu":
        check(press(view, 0, char), "queued")
        w.drain()
        press(view, 0, char, REPEAT)  # held down: nothing more
        w.drain()
    check(w.given == [11, 12] and dialogs.inserted == "SD card", f"{w.given} {dialogs.inserted!r}")
    w.step(33, *OTHER_ENTRY)  # the card starts PIM, whose New has the focus
    w.wait(500)
    w.given.clear()
    press(view, RETURN)
    w.drain()
    for char in "cu":
        press(view, 0, char)
    w.drain()
    check(w.given == [1, 256 + ord("c"), 256 + ord("u")], f"typed, not {w.given}")
    check(dialogs.inserted == "SD card", "typing leaves the card in")
    w.close()
    print("media: C and U once per press, and typed on the keyboard")


def interrupted(iso, how):
    """Close or Ctrl-C while the guest boots COMAND Online, with input waiting behind."""
    w = Window(iso)
    view = w.view
    check(not w.view.dialogs.hmi.router._programs.keys() & {BROWSER}, "Online not yet booted")
    for k in (36, 31, 32):
        app.native_input(view, k)
    times = {}
    check(on_screen(), "the window server shows the window")

    def close():
        times["asked"] = perf_counter()
        if how == "button":
            check(press(view, CLOSE_BUTTON), "close button")
        else:
            os.kill(os.getpid(), signal.SIGINT)
        while on_screen() and perf_counter() - times["asked"] < 2:
            sleep(0.001)
        times["gone"] = perf_counter()

    thread = after(0.3, close)
    start = perf_counter()
    app.play(w.ctrl)
    done = perf_counter()
    thread.join()
    check(w.given == [36], f"only the input in hand was finished, not {w.given}")
    check(times["gone"] < done, "gone while the guest was still busy")
    check(not press(view, DOWN), "no window left")
    gone = 1000 * (times["gone"] - times["asked"])
    check(gone < 150, f"the window stayed {gone:.0f} ms after closing")
    print(
        f"{how}: boot took {1000 * (done - start):.0f} ms, off screen {gone:.0f} ms after asking, "
        f"loop left {1000 * (done - times['asked']):.0f} ms after asking"
    )
    start = perf_counter()
    w.close()
    print(f"{how}: cleanup {1000 * (perf_counter() - start):.0f} ms")


def early(iso):
    """Ctrl-C before there is a window: none is opened and the loop ends at once."""
    os.kill(os.getpid(), signal.SIGINT)
    sleep(0.1)  # the main thread is told by its run loop
    w = Window(iso)
    check(not press(w.view, DOWN), "no window")
    app.play(w.ctrl)
    check(not w.given, "no input")
    w.close()
    print("early: interrupted before the window, nothing opened")


def guest(iso):
    w = Window(iso, strict=False)
    view, dialogs = w.view, w.view.dialogs
    w.step(33)

    def fail(*_):
        raise GuestError("simulated fault")

    dialogs.hmi.router.program.key = fail
    w.given.clear()
    for k in (17, 36):
        app.native_input(view, k)
    press(view, 0, "q")
    app.play(w.ctrl)
    check(dialogs.hmi.failed == {TELEPHONE: "simulated fault"}, f"{dialogs.hmi.failed}")
    check(w.given == [17, 36] and w.menu.active == 6000, "the other programs carry on")
    w.close()
    print("guest: a failed program left the window and the other programs running")


CASES = {
    "typing": typing,
    "command-w": command_close,
    "repeat": repeat,
    "media-keys": media_keys,
    "close-button": lambda iso: interrupted(iso, "button"),
    "ctrl-c": lambda iso: interrupted(iso, "ctrl-c"),
    "early": early,
    "guest": guest,
}


def worker(iso):
    """An error on the guest thread reaches the caller after the real session cleaned up."""
    shown = []
    key = app.Controller.key

    def fail(self, *_):
        shown.append(self.v)
        raise RuntimeError("simulated worker error")

    def press_two():
        while not shown:
            sleep(0.01)
        while not press(shown[0], 0, "2"):
            sleep(0.01)

    class Spy(Display):
        def show(self):
            super().show()
            shown.append(self)

    app.Controller.key, app.Display = fail, Spy
    sys.argv = ["comand", str(iso), "--no-audio", "--no-location"]
    after(0, press_two)
    try:
        app.main()
    except RuntimeError as exc:
        check(str(exc) == "simulated worker error", f"raised {exc}")
    else:
        check(False, "the error was swallowed")
    app.Controller.key = key
    check(current_thread() is main_thread() and not press(shown[-1], 0, "2"), "window left open")
    print("worker: error raised on the main thread after cleanup")


def external(iso):
    """Ctrl-C to the whole app from outside, as a terminal sends it."""
    process = subprocess.Popen(
        [sys.executable, "-EsB", str(HERE / "main.py"), str(iso), "--no-audio", "--no-location"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "COMAND_TIMING": "1"},
        start_new_session=True,
    )
    watchdog = Timer(60, process.kill)  # a deadlock here would otherwise never report
    watchdog.start()
    lines = []
    for line in process.stdout:
        lines.append(line)
        if line.startswith("Click the window"):
            break
    sleep(1)
    start = perf_counter()
    os.killpg(process.pid, signal.SIGINT)
    rest = process.communicate(timeout=20)[0]
    watchdog.cancel()
    check(process.returncode == 0, f"exit {process.returncode}: {''.join(lines)}{rest}")
    check("Traceback" not in rest, rest)
    print(f"external ctrl-c: exit 0 in {1000 * (perf_counter() - start):.0f} ms")
    print("  " + rest.strip())


def run_case(name, iso):
    if name == "worker":
        worker(iso)
    else:
        os.environ["COMAND_TIMING"] = "1"
        app.host(lambda: CASES[name](iso))


def run_all(iso):
    failed = []
    for name in (*CASES, "worker"):
        result = subprocess.run(
            [sys.executable, "-EsB", str(HERE / "window_checks.py"), str(iso), name],
            check=False,  # Collect all failed cases before reporting.
            capture_output=True,
            text=True,
            timeout=120,
        )
        print(result.stdout, end="")
        if result.returncode:
            print(result.stderr, end="")
            failed.append(name)
    external(iso)
    if failed:
        raise SystemExit(f"window checks failed: {', '.join(failed)}")
    print("Passed the Mac window: input order, repeats, media keys, closing, Ctrl-C and failures")


if __name__ == "__main__":
    iso = Path(sys.argv[1]).resolve()
    if len(sys.argv) > 2:
        run_case(sys.argv[2], iso)
    else:
        run_all(iso)
