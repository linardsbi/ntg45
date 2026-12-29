"""Raise the unit's three startup events with the DVD's own libraries. Check only.

NDeviceLib, NStandardLib and NStorageLib export their initializers by number alone. `locate`
takes the numbers from the release's own neventwatcher.exe, whose import table and call sites
are read and never run. `produce` makes those calls in one short process. It is not
NEventWatcher: the workers never run, and the process is closed, not shut down.
"""

import struct
from datetime import datetime

import ce
from graphics_owner import LIBRARY as GRAPHICS
from graphics_owner import READY as GRAPHICS_READY
from machine import GuestError
from process import Process
from process_checks import check_program
from unit import BOOT_EVENTS, GRAPHICS_BOOT

WATCHER = "neventwatcher.exe"
DEVICE, LOG, FILE = "ndevicelib.dll", "nstandardlib.dll", "nstoragelib.dll"
PID = 0x45  # not the client's or the graphics owner's


def need(ok, what):
    if not ok:
        raise GuestError("boot events: " + what)


def only(found, what):
    found = list(found)
    need(len(found) == 1, f"{len(found)} of {what}")
    return found[0]


def occurrences(module, token, code=False):
    for base, data, mode in module.sections:
        if code and not mode & 2:
            continue
        blob = bytes(data)
        at = blob.find(token)
        while at >= 0:
            yield base, data, at
            at = blob.find(token, at + 1)


def references(module, address):
    """Where SH-4 `MOV.L @(disp,PC),Rn` loads `address`: its literal is at most 1 KiB ahead."""
    for base, data, at in occurrences(module, struct.pack("<I", address), code=True):
        if (base + at) % 4:
            continue
        for pos in range(max(0, at - 1024), at, 2):
            if data[pos + 1] >> 4 == 13 and ((base + pos + 4) & ~3) + 4 * data[pos] == base + at:
                yield base + pos


def calls(watcher, cells, begin, end):
    """Calls through an import cell: load its address, maybe move another register, read the
    cell and `JSR`. Yields (address, cell, library, ordinal, delay slot)."""
    for pc in range(begin, end, 2):
        (ins,) = struct.unpack("<H", watcher.get(pc - watcher.base, 2))
        if ins >> 12 != 13:
            continue
        r = (ins >> 8) & 15
        cell = watcher.word(((pc + 4) & ~3) + 4 * (ins & 255) - watcher.base)
        if cell not in cells:
            continue
        a, b, delay, d = struct.unpack("<4H", watcher.get(pc + 2 - watcher.base, 8))
        if a & 0xF00F == 0x6003 and (a >> 8) & 15 != r:
            a, b, delay = b, delay, d
        if a & 0xF0FF == 0x6002 | (r << 4) and b == 0x400B | (a & 0xF00):
            yield pc, cell, *cells[cell], delay


def member(watcher, pc, store):
    """The receiver's field for one call: the watcher stores the pointer as it constructs the
    object and reads that field back as R4 to initialize it."""
    start = pc if store else pc - 20
    fields = []
    for pos in range(start, start + (24 if store else 16), 2):
        a, b, c, d = struct.unpack("<4H", watcher.get(pos - watcher.base, 8))
        r = (a >> 8) & 15
        if a >> 12 != 14 or b & 0xFF0F != 0x6003 or c != 0x600C | (r << 8) | (r << 4):
            continue
        if (d & 0xFF0F == 6 | (r << 8)) if store else (d == 0x040E | (r << 4)):
            fields.append(a & 255)
    return only(fields, "receiver fields")


def locate(image):
    """((library, constructor, method, object size) for each of `BOOT_EVENTS`)."""
    # `ce.Image` leaves the watcher out. Keep the extra directory to ourselves.
    if WATCHER not in image.directory:
        watcher = ce.Region(image.blob, image.start, {WATCHER}).module(WATCHER)
    else:
        watcher = image.module(WATCHER)
    cells = {cell: (library, symbol) for cell, library, symbol in watcher.imports}

    def sites(library, symbol):
        cell = only((c for c, key in cells.items() if key == (library, symbol)), "import cells")
        return references(watcher, cell)

    def verify(call):
        _, cell, library, symbol, _ = call
        module = image.module(library)
        target = module.exports.get(module.names.get(symbol, symbol))
        need(target and watcher.word(cell - watcher.base) == target, "import bound elsewhere")
        need(
            any(mode & 2 and a <= target < a + len(d) for a, d, mode in module.sections),
            "import of no code",
        )
        return symbol

    def before_graphics(symbol, count):
        """The two calls made before each use of GraphicsLib's `symbol`: log, then file."""
        found = []
        for pc in sites(GRAPHICS, symbol):
            three = list(calls(watcher, cells, pc - 128, pc + 2))[-3:]
            need(len(three) == 3 and three[2][0] == pc, "graphics anchor")
            a, b, anchor = three
            need(verify(anchor) == symbol, "graphics anchor")
            need((a[2], b[2]) == (LOG, FILE) and a[1] != b[1], "initializer family")
            fields = tuple(member(watcher, call[0], symbol == GRAPHICS_BOOT[0]) for call in three)
            need(fields == tuple(range(fields[0], fields[0] + 12, 4)), "initializer layout")
            found.append((verify(a), verify(b), fields))
        need(len(found) == count and len(set(found)) == 1, "ambiguous watcher call sequence")
        return found[0]

    ctors = before_graphics(GRAPHICS_BOOT[0], 2)
    methods = before_graphics(GRAPHICS_BOOT[1], 1)
    need(ctors[2] == methods[2], "different initializer receivers")
    need(ctors[0] != methods[0] and ctors[1] != methods[1], "initializer aliases")

    # The device event's name has one use, at the start of an exported constructor.
    device = image.module(DEVICE)
    name = (BOOT_EVENTS[0] + "\0").encode("utf-16le")
    base, _, at = only(occurrences(device, name), "device event names")
    ref = only(references(device, base + at), "device event uses")
    ordinal = only((n for n, a in device.exports.items() if 0 <= ref - a < 32), "constructors")
    pc = only(sites(DEVICE, ordinal), "device constructor calls")
    pair = list(calls(watcher, cells, pc, pc + 16))
    need([(c[0], c[2]) for c in pair] == [(pc, DEVICE), (pc + 8, DEVICE)], "device calls")
    need(pair[0][4] == pair[1][4] and pair[0][4] & 0xFF0F == 0x6403, "different device receiver")
    ctor, method = map(verify, pair)
    need(ctor == ordinal and ctor != method, "device exports")
    return (
        (DEVICE, ctor, method, 16),
        (LOG, ctors[0], methods[0], 12),
        (FILE, ctors[1], methods[1], 4),
    )


def produce(image, plan, client):
    """Raise each startup event `client` blocks on, in the order it asks.

    The producer's name for an event is the client's object, so the library opens that very one.
    When NDeviceLib reports ready is our choice: there are no device drivers to decide it."""
    steps = dict(zip(BOOT_EVENTS, plan))
    raised = []
    process = Process(image, DEVICE, "\\Windows\\" + DEVICE, datetime(2026, 1, 1))
    try:
        process.pid = PID
        modify = process.callbacks[process.core.address("EventModify")]

        def watch(handle, action, *args):
            event = process._object(handle, "event")
            if event.name in BOOT_EVENTS:
                pc = process.lib.vm_trace(process.ptr, 0)  # holds through tail calls, unlike PR
                need(
                    action == 3
                    and any(
                        mode & 2 and a <= pc < a + len(data)
                        for a, data, mode in process.modules[LOG].sections
                    ),
                    "event not set by the library",
                )
                raised.append(event.name)
            return modify(handle, action, *args)

        process.service("EventModify", watch)
        process.boot()
        # `boot` leaves the root module's entry to us: DLL_PROCESS_ATTACH.
        process.main.reg[4], process.main.reg[5] = process.modules[DEVICE].base, 1
        process.run(until=lambda: process.main.done)
        need(process.main.result == 1 and not set(BOOT_EVENTS) & process.named.keys(), "attach")
        for _ in BOOT_EVENTS:
            waits = [client.objects[h].name for h in client.main.waits]
            need(
                waits[:1] == ["ProcessQuitEvent"] and len(waits) == 2 and waits[1] in steps,
                f"client waits on {waits}",
            )
            name = waits[1]
            library, ctor, method, size = steps.pop(name)
            event = client.objects[client.named[name]]
            process._handle(event, name)
            address = process.modules[library].address
            receiver = process.alloc(size)
            need(process.call(address(ctor), receiver) == receiver, "constructor of " + name)
            need(not event.set, "raised before its initializer: " + name)
            need(process.call(address(method), receiver) == 1, "initializer of " + name)
            need(event.manual and event.set and raised[-1:] == [name], "not raised: " + name)
            process.close_handle(process.named[name])  # the library's open of the name
            client.run()
            need(event.refs == 1, "client did not wake on " + name)
        need(len(raised) == len(BOOT_EVENTS), "events raised again")
        need(GRAPHICS_READY not in process.named, "the producer raised the graphics event")
        check_program(process)
    finally:
        process.close()
