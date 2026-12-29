"""Check the calls the VM answers itself and the waits the scheduler keeps, offline.

`python3 -B process_vm_checks.py ISO` after `run` has built the native library.
"""

import gc
import sys
import weakref
from datetime import datetime
from types import SimpleNamespace

from machine import MASK, VM, GuestError
from process import INFINITE, NO_HANDLE, Process


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND process VM check failed: {what}")


def check_answers(p):
    """The VM's own answers leave what the Python services leave, and decline the rest."""
    export = p.core.address
    check(p.call(export("SetLastError"), MASK - 1) == 0 and p.error == MASK - 1, "last error set")
    check(p.call(export("GetLastError")) == MASK - 1, "last error read")
    p.error = 0

    src, out = p.alloc(1200), p.alloc(1200)

    def outcome(function, args):
        p.fill(out, 0xAA, 1200)
        try:
            value = function(*args)
        except GuestError:
            value = "refused"
        return value, p.read(out, 1200), p.read(src, 1200)

    def compare(name, served, args, text, native):
        """Run one call as shipped and again with the Python service alone."""
        p.put(src, text.ljust(1200, b"\x55"))
        address = export(name)
        check(address in p._native, f"{name} is answered in the VM")
        python = p.callbacks[address]
        reached = []
        p.callbacks[address] = lambda *a: reached.append(a) or python(*a)
        try:
            first = outcome(lambda *a: p.call(address, *a), args)
        finally:
            p.callbacks[address] = python
        check(bool(reached) != native, f"{name} {args} {'stays in the VM' if native else 'declines'}")
        p.put(src, text.ljust(1200, b"\x55"))
        check(outcome(lambda *a: served(*a, 0, 0, 0, 0), args) == first, f"{name} {args} {text[:16]}")

    def types(text, count, native=True):
        args = 0x409, 1, src, count, out
        compare("GetStringTypeExW", p._string_type, args, text.encode("utf-16le"), native)

    units = "".join(map(chr, range(256)))
    types(units, 256)
    types(units, 0)
    types(units * 2, 257, False)
    types("a\u0100b", 3, False)
    types("\u3042\u4e00", 2, False)

    def widen(text, count, cap, page=1252, native=True):
        args = page, 0, src, count, out, cap
        compare("MultiByteToWideChar", p._widen, args, text, native)

    ascii_bytes = bytes(range(1, 128))
    for page in (0, 932, 1252, 65001):
        widen(ascii_bytes + b"\0tail", MASK, 260, page)
        widen(ascii_bytes, len(ascii_bytes), 260, page)
    widen(b"abc\0", MASK, 0)
    widen(b"abc\0", 0, 0)
    widen(b"a\0b", 3, 3)
    widen(b"x" * 511 + b"\0", MASK, 512)
    widen(b"x" * 512 + b"\0", MASK, 600, native=False)
    widen(b"x" * 513, 513, 600, native=False)
    widen(b"\x80\xe4\0", MASK, 16, native=False)
    widen(b"\x82\xa0\0", MASK, 16, 932, native=False)
    widen(b"\xd6\xd0\0", MASK, 16, 54936, native=False)
    check(p.wide(out) == "\u4e2d", "GB18030 maps the two-byte character")
    p.put_wide(src, "Font.TTF")
    for locale in (0x409, 0x411, 0x804):
        p.put_wide(out, "")
        length = p.call(export("LCMapStringW"), locale, 0x100, src, MASK, out, 16)
        check(length == 9 and p.wide(out) == "font.ttf", f"ASCII font name in locale {locale:#x}")


def check_narrow(p):
    """A short buffer is CE's error 122, not a truncation or a host failure."""
    narrow = p.core.address("WideCharToMultiByte")
    src, out = p.alloc(16), p.alloc(16)
    p.put(src, "abc\0".encode("utf-16le"))
    p.fill(out, 0xAA, 16)
    p.error = 0
    check(p.call(narrow, 1252, 0, src, MASK, out, 3, 0, 0) == 0, "short buffer refused")
    check(p.error == 122 and p.read(out, 16) == b"\xaa" * 16, "insufficient buffer error")
    check(p.call(narrow, 1252, 0, src, MASK, out, 4, 0, 0) == 4, "exact buffer")
    check(p.read(out, 4) == b"abc\0", "converted text")
    p.error = 0


def check_locks_case_and_times(p):
    export = p.core.address
    section, text, out, stamp = p.alloc(20), p.alloc(32), p.alloc(32), p.alloc(16)
    contender = p.create_thread(export("TryEnterCriticalSection"), section)
    check(p.call(export("TryEnterCriticalSection"), section) == 1, "a free section is taken")
    p.run()
    check(contender.done and contender.result == 0, "a held section is not waited for")
    p.call(export("LeaveCriticalSection"), section)

    for locale in (0x409, 0x411, 0x804):
        p.put_wide(text, "New")
        length = p.call(export("LCMapStringW"), locale, 0x200, text, MASK, out, 16)
        check(length == 4 and p.wide(out) == "NEW", f"uppercase in locale {locale:#x}")
    check(p.call(export("CharUpperW"), ord("a")) == ord("A"), "one character")
    check(p.call(export("CharLowerW"), text) == text and p.wide(text) == "new", "in place")

    p.put_wide(text, "ü")
    case = export("LCMapStringW")
    check(p.call(case, 0x409, 0x200, text, MASK, out, 2) == 2 and p.wide(out) == "Ü", "PIM search")
    p.put_wide(text, "üß")
    p.put16(text + 6, 0xABCD)
    p.call(export("CharUpperW"), text)
    check(p.wide(text) == "Üß" and p.u16(text + 6) == 0xABCD, "in-place case keeps its size")
    p.put_wide(text, "\U0001f4de")
    p.fill(out, 0xAA, 6)
    check(p.call(case, 0x409, 0x200, text, MASK, 0, 0) == 3, "count both units and NUL")
    check(not p.call(case, 0x409, 0x200, text, MASK, out, 2), "short case buffer")
    check(p.error == 122 and p.read(out, 6) == b"\xaa" * 6, "short case buffer untouched")
    p.error = 0

    p.fill(stamp, 0, 16)
    check(p.call(export("FileTimeToSystemTime"), stamp, out) == 1, "file time")
    check(p.read(out, 16)[:8] == bytes((0x41, 6, 1, 0, 1, 0, 1, 0)), "1601-01-01, a Monday")
    p.fill(stamp, 0xAA, 16)
    check(p.call(export("QueryPerformanceCounter"), stamp) == 1, "counter")
    check(p.u32(stamp) <= p.steps and not p.u32(stamp + 4), "counts guest instructions")


def check_time(p):
    """The VM answers GetTickCount with the process's time, and no count is lost."""
    tick = p.core.address("GetTickCount")
    check(tick in p._native, "GetTickCount is answered in the VM")
    before = p.calls["coredll.dll", "GetTickCount"]
    check(p.call(tick) == p.now, "the tick count")
    p.advance(250)
    check(p.call(tick) == p.now, "the tick count after time has passed")
    # An override replaces the answer before anyone has read these two calls.
    p.service("GetTickCount", lambda *_: 7)
    check(p.call(tick) == 7, "an override sees the tick count")
    check(p.calls["coredll.dll", "GetTickCount"] == before + 3, "tick counts are kept")


def check_wakes(p):
    """A wait is polled again after whatever could end it, in the run or from the host."""
    export = p.core.address

    def event(name):
        p.create_event(name, manual=False)
        return p.named[name]

    def waiter(handle):
        thread = p.create_thread(export("WaitForSingleObject"), handle)
        thread.reg[5] = INFINITE
        return thread

    # The host signals and closes between two advances; the waiter keeps its object.
    handle = event("host")
    thread = waiter(handle)
    p.advance(10)
    p.signal("host")
    p.close_handle(handle)
    p.advance(10)
    check(thread.done and thread.result == 0, "a host signal wakes the waiter")

    # Another thread signals, before the waiter's turn in the pass or after it.
    for first in (False, True):
        handle = event(f"thread {first}")
        signaller = p.create_thread(export("EventModify"), handle)
        signaller.reg[5], signaller.suspended = 3, True
        thread = waiter(handle)
        if not first:
            p.threads[-2:] = thread, signaller
        p.advance(10)
        check(not thread.done, "an unset event blocks")
        signaller.suspended = False
        p.advance(10)
        check(thread.done and thread.result == 0, "a thread's signal wakes the waiter")

    # A peer answers once every thread waits, with no guest code after its signal.
    thread = waiter(event("peer"))
    owed = [True]
    serve = lambda: bool(owed) and owed.pop() and (p.signal("peer") or True)
    p.mailboxes.append(SimpleNamespace(serve=serve))
    p.run()
    p.mailboxes.pop()
    check(thread.done and thread.result == 0, "a served peer's signal wakes the waiter")


def check_views(p):
    """The same mapping can have more than one view and outlive its handle."""
    create = p.core.address("CreateFileMappingW")
    view = p.core.address("MapViewOfFile")
    unmap = p.core.address("UnmapViewOfFile")
    close = p.core.address("CloseHandle")

    def allocate():
        handle = p.call(create, MASK, 0, 4, 0, 4096, 0)
        return handle, p.call(view, handle, 2, 0, 0, 4096)

    first, a = allocate()
    b = p.call(view, first, 2, 0, 0, 4096)
    p.put32(a, 123)
    p.call(close, first)
    check(p.call(unmap, a), "first view released")
    second, c = allocate()
    check(c != a and p.u32(b) == 123, "a live view keeps its contents after handle close")
    check(p.call(unmap, c), "a view can close before its handle")
    check(p.call(unmap, b), "last view released")
    third, d = allocate()
    check(d == a and not p.u32(d), "only unused ranges are recycled and cleared")
    p.call(close, second)
    p.call(unmap, d)
    p.call(close, third)


def check_private_fills(image):
    """Seeded views copy only what cannot change, privately, and die with their VM."""
    data = bytes(i % 251 for i in range(65540))
    view, shared = memoryview(data), bytearray(data)
    address, length = 0x200000, 0x11000

    def refused(put):
        try:
            put()
        except GuestError:
            return True
        return False

    p, q = VM(image, ()), VM(image, ())
    try:
        # A read-only view of a mutable object still changes through its owner.
        for other in (
            data,
            shared,
            memoryview(shared),
            memoryview(shared).toreadonly(),
            memoryview(data * 2)[::2],
            view[:65535],
        ):
            check(not p.seed(address, length, 1, other), "a source that could change is copied")
        check(not p.seed(address + 1, length, 1, view), "an unaligned view is copied")
        check(len(p._page_sources) == 1, "nothing was deferred")
        for v in (p, q):
            check(v.seed(address, length, 1, view), "a view of bytes is deferred")
        # A zero before the first read replaces only its own bytes.
        p.put(address + 2, bytes(5))
        check(p.read(address, 12) == data[:2] + bytes(5) + data[7:12], "a zero before a read")
        q.put(address + 4095, b"XY")
        check(p.read(address + 4095, 4) == data[4095:4099], "one VM's store stays its own")
        check(q.read(address + 4094, 4) == data[4094:4095] + b"XY" + data[4097:4098], "stored")
        check(q.read(address + len(data) - 1, 3) == data[-1:] + b"\0\0", "the rest reads as zero")
        p._map_section(address * 2, view, 1)
        check(len(p._page_sources) == 2, "a writable section is copied at once")
        p._map_section(address * 3, view, 0)
        check(len(p._page_sources) == 3, "a read-only section is deferred")
        check(refused(lambda vm=p: vm.put(address * 3, b"X")), "a read-only section refuses a store")
        check(p.read(address * 3, len(data)) == data, "section bytes")
    finally:
        p.close()
        q.close()
    check(not p._page_sources and not q._page_sources and not p._supply_page, "sources let go")
    dead = weakref.ref(p), weakref.ref(q)
    del p, q, v
    gc.collect()
    check(all(ref() is None for ref in dead), "a closed VM is not held by its callback")


def check_font_views(p):
    """A whole font file maps page by page; every other file is copied, as before."""
    data = memoryview(bytes(i % 253 for i in range(70000)))
    path_buffer = p.alloc(128)
    paths = ("Windows\\check.ttf", "Windows\\check.bin")
    for path in paths:
        p.add_file(path, data)  # two names for the same contents
    views = []
    for path in paths:
        p.put_wide(path_buffer, path)
        sources = len(p._page_sources)
        file = p._create_file(path_buffer)
        mapping = p._mapping(file, 0, 0, 0, 0, 0)
        at = p._map_view(mapping, 0, 0, 0, 0)
        p.close_handle(file)
        p.close_handle(mapping)
        views.append(at)
        check((len(p._page_sources) > sources) == path.endswith(".ttf"), f"{path} deferred")
        p.put(at + 4095, b"XY")
        check(p.read(at + 4095, 2) == b"XY" and data[4095] == 4095 % 253, f"{path} is private")
        check(p.read(at, 4095) == data[:4095], f"{path} bytes")
    for path, at in zip(paths, views):
        check(p._unmap_view(at), "a file view holds its mapping until unmapped")
        p.files.pop(path.lower())
        # A later anonymous mapping must not inherit any still-unread font page.
        handle = p._mapping(NO_HANDLE, 0, 0, 0, len(data), 0)
        fresh = p._map_view(handle, 0, 0, 0, 0)
        check(fresh == at and not any(p.read(fresh, len(data))), "file view reuse is clean")
        p.close_handle(handle)
        p._unmap_view(fresh)
    p.free(path_buffer)


def check_process_vm(image):
    p = Process(image, "carconditioner.exe", "\\Windows\\CarConditioner.exe", datetime(2026, 1, 1))
    try:
        export = p.core.address
        section, word = p.alloc(20), p.alloc(4)
        enter, leave = export("EnterCriticalSection"), export("LeaveCriticalSection")
        increment = export("InterlockedIncrement")

        check(p.call(enter, section) == 1 and p.call(enter, section) == 1, "recursive section")
        contender = p.create_thread(enter, section)
        p.run()
        p.call(leave, section)
        p.run()
        check(not contender.done, "a held section blocks another thread")
        p.call(leave, section)
        p.run()
        check(contender.done and contender.result == 1, "a released section wakes its waiter")
        before = p.current
        try:
            p.call(leave, section)
        except GuestError:
            pass
        else:
            check(False, "a thread cannot release another thread’s section")

        check(p.current is before, "a failed call restores its caller")
        check_views(p)
        check_answers(p)
        check_narrow(p)
        check_locks_case_and_times(p)
        check_time(p)
        check_wakes(p)
        check_font_views(p)

        # Forwarding an observed leave to the original service must release
        # the same lock as the native path.
        p.service("LeaveCriticalSection", lambda *args: p._leave_section(*args))
        p.call(enter, section + 4)
        p.call(leave, section + 4)
        check(p.call(increment, word) == 1, "increment")
        check(p.call(export("InterlockedDecrement"), word) == 0, "decrement")
        check(p.calls["coredll.dll", "EnterCriticalSection"] == 4, "calls are counted")
        p.service("InterlockedIncrement", lambda *_: 7)
        check(p.call(increment, word) == 7 and p.u32(word) == 0, "an override sees the call")

        waiter = p.create_thread(export("MsgWaitForMultipleObjectsEx"), 0)
        waiter.reg[6] = INFINITE
        other = p.create_thread(export("InterlockedDecrement"), word)
        p.run()
        check(other.done and p.u32(word) == MASK and not waiter.done, "a message wait blocks")
        p.run(until=lambda: other.done)
        p.messages[waiter.id].append((0x400, 0, 0))
        p.run()
        check(waiter.done and waiter.result == 0, "a message wakes the thread that waits for it")
    finally:
        p.close()
    check_private_fills(image)


if __name__ == "__main__":
    import ce

    check_process_vm(ce.Image(ce.read_iso(sys.argv[1]), sys.argv[1]))
    print("process VM checks passed")
