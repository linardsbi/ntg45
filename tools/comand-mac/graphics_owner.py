"""GraphicsLib's owner: a short process of its own, as the unit has one, so that a program of
ours draws as a client like every other application.

It attaches the DVD's graphicslib.dll, runs its initializer and takes what that shares: the
view `CLS_GRAPHICSHAREDMEMORY` and the written pages of graphics memory. `join` hands the view
to another process, with the event that says it is there; that process's display writes the
pages when it maps graphics memory. The owner is closed, not shut down, and its graphics
memory is copied: later writes do not reach other programs.
"""

from collections import namedtuple
from datetime import datetime

from machine import GuestError
from process import NO_HANDLE, Process
from unit import BASE, SIZE, Program

LIBRARY = "graphicslib.dll"
READY, VIEW = "CLS_GRAPHICS_INITIALIZER", "CLS_GRAPHICSHAREDMEMORY"
PID = 0x44  # not the client's
PAGE, CHUNK = 4096, 1 << 20


class Graphics(namedtuple("Graphics", "view pages")):
    """What the owner shared: the view's bytes and {address: page} of graphics memory."""

    def join(self, process):
        """Give `process` the event, raised, and the view, before it first uses GraphicsLib."""
        process.create_event(READY, manual=True)
        process.signal(READY)
        name = process.alloc(64)
        process.put_wide(name, VIEW)
        mapping = process._mapping(NO_HANDLE, 0, 4, 0, len(self.view), name)
        process.put(process._map_view(mapping, 2, 0, 0, len(self.view)), self.view)
        process.free(name)


class Owner(Program):
    """The display hardware of the owner, which submits nothing and opens no fonts."""

    def __init__(self, process):
        self.process, self.display, self.submissions = process, self._refuse, 0
        self._hardware()
        del process.devices["FNT0:"]

    def _refuse(self, *_):
        raise GuestError("the graphics owner submitted a display list")

    def take(self):
        p = self.process
        p.boot()
        # The loader attaches a library too; `boot` leaves the root module's entry to us.
        p.main.reg[4], p.main.reg[5] = p.modules[LIBRARY].base, 1  # DLL_PROCESS_ATTACH
        p.run(until=lambda: p.main.done)
        if p.main.result != 1:
            raise GuestError(f"{LIBRARY} did not attach: {p.main.result}")
        self._open_graphics()
        ready = p.objects.get(p.named.get(READY))
        view = p.objects.get(p.named.get(VIEW))
        if not (ready and ready.set and view and view.address):
            raise GuestError("the graphics owner shared no event and view")
        pages, empty = {}, bytes(PAGE)
        for start in range(BASE, BASE + SIZE, CHUNK):
            chunk = p.read(start, CHUNK)
            if chunk != bytes(CHUNK):
                for at in range(0, CHUNK, PAGE):
                    if chunk[at : at + PAGE] != empty:
                        pages[start + at] = chunk[at : at + PAGE]
        return Graphics(p.read(view.address, view.size), pages)


def start_graphics(image):
    """Run the owner for what it shares, and close its process whatever happens."""
    process = Process(image, LIBRARY, "\\Windows\\" + LIBRARY, datetime(2026, 1, 1))
    try:
        process.pid = PID
        return Owner(process).take()
    finally:
        process.close()
