"""AppKit event loop and PNG output shared by the process and whole-board displays."""

import ctypes as c
import os
import signal
import struct
import zlib
from threading import Thread

from machine import NATIVE


def host(body):
    """Run `body` on its own thread while the main thread runs AppKit.

    The window, and whatever `body` does with it, stays on that one thread.
    """
    mac = c.CDLL(str(NATIVE))
    mac.mac_run.argtypes = [c.c_int]
    mac.mac_watch.restype = mac.mac_run.restype = mac.mac_quit.restype = None
    failure = []

    def work():
        try:
            body()
        except BaseException as exc:  # noqa: BLE001 - Reraised on the main thread after cleanup.
            failure.append(exc)
        finally:
            mac.mac_quit()

    mac.mac_watch()  # takes Ctrl-C until the loop ends, and closes the window
    interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        thread = Thread(target=work, name="emulation")
        thread.start()
        mac.mac_run("COMAND_TIMING" in os.environ)
        thread.join()
    finally:
        signal.signal(signal.SIGINT, interrupt)
    if failure:
        raise failure[0]


def png(frame, path):
    """Save the simulated display's RGBA bytes without changing their colour order."""
    stride = 800 * 4
    if len(frame) != stride * 480:
        raise ValueError("Unexpected panel size")
    rows = b"".join(b"\0" + frame[i : i + stride] for i in range(0, len(frame), stride))

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", 800, 480, 8, 6, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 3))
        + chunk(b"IEND", b"")
    )
