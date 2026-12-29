"""Check that original programs quit when asked, and the scheduler rules that takes, offline.

`python3 -B shutdown_checks.py ISO` after `run` has built the native library. The programs
stay unmodified. A passed quit is the program's own request to end its process with status 0,
with any other threads it leaves live counted, not joined.
"""

import sys
from contextlib import closing
from datetime import datetime
from time import perf_counter, process_time
from types import SimpleNamespace

import ce
from av import AVUnit
from ccn import CarConditioner
from machine import GuestError
from pim import PIM
from process import CURRENT_PROCESS, INFINITE, KDATA, TIMED_OUT, Process, process_steps
from process_checks import check_program
from resources import Resources
from unit import KEYS, Program

NOW = datetime(2013, 6, 26, 8, 53)
# Each with a controller action that shows on its first screen.
PROGRAMS = (CarConditioner, "right"), (PIM, "up"), (AVUnit, "right")
OTHER_ID = 0x1234  # a process id unlike the current-process handle


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND shutdown check failed: {what}")


def refused(act, message):
    try:
        act()
    except GuestError as error:
        check(message in str(error), f"refused with {error}, not {message}")
    else:
        check(False, f"not refused: {message}")


class Distinct(Process):
    """KDATA gives the program a process id that is not its current-process handle."""

    def _enter(self, t):
        super()._enter(t)
        self.put32(KDATA + 0x80C, OTHER_ID)


def start(p, export, first, second=0):
    """A program thread inside one coredll export."""
    thread = p.create_thread(p.core.address(export), first)
    thread.reg[5] = second
    return thread


def waiter(p, handle, timeout=INFINITE):
    return start(p, "WaitForSingleObject", handle, timeout)


def event(p, name, manual=False):
    p.create_event(name, manual)
    return p.named[name]


def check_waits(p):
    def close(handle):
        check(p.call(p.core.address("CloseHandle"), handle) == 1, "a handle closes")

    def stale(handle):
        refused(lambda: p.call(p.core.address("WaitForSingleObject"), handle, 0), "bad handle")

    # Signalled, then closed and recreated before the waiter is resumed.
    old = event(p, "example")
    thread = waiter(p, old)
    p.run()
    check(thread.waits == (old,), "the wait shows its handle")
    p.signal("example")
    close(old)
    new = event(p, "example")
    check(new != old, "the name went with the last handle")
    p.run()
    check(thread.done and thread.result == 0 and not thread.waits, "the waiter keeps its object")
    check(not p.objects[new].set, "the new event is untouched")
    stale(old)

    shared = event(p, "twice")
    check(event(p, "twice") == shared, "a second create opens the event")
    close(shared)
    check(p.named["twice"] == shared, "an open handle keeps the name")
    close(shared)
    check("twice" not in p.named, "the last close removes the name")

    for manual in (False, True):
        handle = event(p, f"manual {manual}", manual)
        pair = waiter(p, handle), waiter(p, handle)
        p.run()
        p.signal(f"manual {manual}")
        p.run()
        check(sum(t.done for t in pair) == 1 + manual, f"manual {manual} wakes")
        check(p.objects[handle].set == manual, f"manual {manual} reset")
        p.signal(f"manual {manual}")
        p.run()
        check(all(t.done for t in pair), "both waiters end")

    # The signal and the deadline arrive together: the signal wins, once.
    handle = event(p, "late")
    pair = waiter(p, handle, 100), waiter(p, handle, 100)
    p.run()
    p.signal("late")
    close(handle)
    p.now += 100
    p.run()
    check(sorted(t.result for t in pair) == [0, TIMED_OUT], "signal and timeout together")

    # Closing a thread's handle ends neither the thread nor a wait on it.
    go = event(p, "go")
    worker = waiter(p, go)
    joiner = waiter(p, worker.handle)
    p.run()
    close(worker.handle)
    stale(worker.handle)
    check(not worker.done, "the thread outlives its handle")
    p.signal("go")
    p.run()
    check(worker.done and joiner.done and joiner.result == 0, "the thread is still joined")


def check_sections(p):
    section = p.alloc(20)
    leave, init, delete = (
        lambda name=f"{name}CriticalSection": p.call(p.core.address(name), section)
        for name in ("Leave", "Initialize", "Delete")
    )
    refused(leave, "unowned critical section")  # never initialised
    init()
    before = p.read(section, 20)
    leave()
    check(p.read(section, 20) == before, "leaving a free section changes nothing")
    holder = start(p, "EnterCriticalSection", section)
    p.run()
    check(holder.done and holder.result == 1, "and it can still be taken")
    refused(leave, "unowned critical section")  # another thread holds it
    delete()
    refused(leave, "unowned critical section")


def check_kernel(image):
    def process(kind=Distinct):
        return closing(kind(image, "coredll.dll", "test", NOW))

    for handle, status, thread, why in (
        (OTHER_ID, 0, "main", "unserved end of process"),
        (0x1000, 0, "main", "unserved end of process"),
        (CURRENT_PROCESS, 0, "worker", "unserved end of process"),
    ):
        with process() as p:
            caller = start(p, "TerminateProcess", handle, status)
            p.main = caller if thread == "main" else None
            refused(p.run, why)
            check(p.exit_code is None, f"process {handle:#x} did not end by the {thread} thread")

    with process() as p:
        go = event(p, "go")
        worker = waiter(p, go)
        p.run()
        joiner = waiter(p, worker.handle)
        p.main = start(p, "TerminateThread", worker.handle)
        p.run()
        check(p.main.done and p.main.result == 1, "a local worker is ended")
        check(worker.done and not worker.waits and not worker.block, "with its wait")
        check(joiner.done and joiner.result == 0, "and its joiner wakes")
        p.signal("go")
        p.run()
        check(p.objects[go].set and p.exit_code is None, "a dead worker takes nothing")
        for target, status in ((worker, 0), (None, 0), (waiter(p, event(p, "no")), 1)):
            p.main = start(p, "TerminateThread", 0, status)
            p.main.reg[4] = (target or p.main).handle
            refused(p.run, "unserved end of thread")
            p.main.done = True

    for status in (0, 1):
        with process() as p:
            worker = waiter(p, event(p, "never"), 100)
            p.main = start(p, "TerminateProcess", CURRENT_PROCESS, status)
            later = waiter(p, p.named["never"])
            p.run()
            check(p.exit_code == status and not p.main.done, "the process ends itself")
            check(p.workers == 2 and not worker.done and not later.done, "workers are counted")
            mark = p.steps, p.now
            p.advance(500)
            p.run()
            check(p.steps == mark[0], "nothing runs after the end")
            refused(lambda: p.run(until=lambda: False), "has exited")
            refused(lambda: p.call(p.core.address("GetLastError")), "has exited")
            if status:
                ended = SimpleNamespace(process=p)
                refused(lambda ended=ended: Program.shutdown(ended), "status 1")

    with process(Process) as p:
        p.main = start(p, "GetLastError", 0)
        p.run()
        check(p.main.done and p.exit_code is None, "a main return is not a process exit")


def open_program(cls, resources):
    return closing(cls(resources.image, resources, display=True, now=NOW))


def check_short_budgets(resources):
    with open_program(CarConditioner, resources) as unit:
        for limits in ({"limit_steps": 1000}, {"limit_ms": 100}):
            refused(lambda limits=limits: unit.shutdown(**limits), "did not quit in time")
            check(unit.process.exit_code is None, "a short budget is not an exit")
        check(unit.shutdown().status == 0, "it still quits when given time")


def check_quit(cls, key, resources, message):
    wall = perf_counter()
    with open_program(cls, resources) as unit:
        boot = perf_counter() - wall
        p = unit.process
        frame = unit.frame
        unit.key(KEYS[key])
        unit.tick(500)  # AVUnit draws its dial a little later
        check(unit.frame != frame, "the controller moves the screen")
        check_program(p)
        now, steps = p.now, p.steps
        wall, cpu = perf_counter(), process_time()
        result = unit.shutdown(message)
        wall, cpu = perf_counter() - wall, process_time() - cpu
        now, steps = p.now - now, p.steps - steps
        check(result.status == p.exit_code == 0 and not p.main.done, "its own exit, status 0")
        live = [t for t in p.threads if t is not p.main and not t.done]
        check(result.workers == len(live), "live workers are counted")
        check_program(p)
        mark = p.steps, p.now
        check(unit.shutdown(message) == result == unit.shutdown(not message), "the same result")
        check((p.steps, p.now) == mark, "asking again runs nothing")
        quit_by = "WM_QUIT" if message else "ProcessQuitEvent"
        print(
            f"{cls.__name__} {quit_by}: boot {boot * 1000:.0f} ms,"
            f" quit {wall * 1000:.0f} ms wall {cpu * 1000:.0f} ms CPU, {now} virtual ms,"
            f" {steps} instructions, {result.workers} workers still live"
        )
        return p.steps


def main():
    iso = sys.argv[1]
    started, cpu = perf_counter(), process_time()
    resources = Resources(ce.load(iso))
    with closing(Process(resources.image, "coredll.dll", "test", NOW)) as p:
        check_waits(p)
        check_sections(p)
    check_kernel(resources.image)
    check_short_budgets(resources)
    with process_steps() as totals:
        expected = {}
        for cls, key in PROGRAMS:
            expected[cls.EXE] = sum(
                check_quit(cls, key, resources, message) for message in (False, True)
            )
    check(totals == expected, "capture totals include both launches and their shutdown work")
    print(
        f"shutdown checks passed in {perf_counter() - started:.2f} s,"
        f" {process_time() - cpu:.2f} s CPU"
    )


if __name__ == "__main__":
    main()
