"""Run one Windows CE program as a process: its modules, threads and the CE services it calls.

Guest code is never patched. A service is a stop on the coredll export; any other coredll
routine runs as shipped, and reaching a kernel call that nobody serves fails the run.
Applications and their surroundings live elsewhere: this file names none.
"""

import bisect
import ctypes as c
import struct
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

from machine import FAILURES, HEAP, MASK, RETURN, VM, GuestError, U

KDATA = 0x5000
STACKS, STACK_SIZE, STACK_STEP = 0x20000000, 0x40000, 0x50000
MAPPINGS = 0x60000000
INFINITE, TIMED_OUT, NO_HANDLE = MASK, 258, MASK
SLICE = 3_000_000
PASSES, PATIENCE = 4000, 60_000  # bounds on one wait: scheduler passes and guest milliseconds
CORE = "coredll.dll"
# What GetCurrentProcess returns: a handle for whoever calls, not a process id.
CURRENT_PROCESS = 0x42
# Kernel calls that coredll makes, served at the address it jumps to: an API set and method.
TERMINATE_PROCESS = 0xFFFFFE01 - 2 * ((2 << 8) | 2)
TERMINATE_THREAD = 0xFFFFFE01 - 2 * ((1 << 8) | 9)
CODE_PAGES = {0: "cp1252", 932: "cp932", 1252: "cp1252", 54936: "gb18030", 65001: "utf-8"}


class _Block(Exception):
    def __init__(self, poll, timeout, late=TIMED_OUT):
        self.poll, self.timeout, self.late = poll, timeout, late


class Tail(Exception):
    """A service that continues in guest code with the same arguments and return address."""

    def __init__(self, pc, first):
        self.pc, self.first = pc, first


class _Exit(Exception):
    """A service that ends the process and does not return to the guest."""


class Object:
    """An event, mutex, file mapping, file, device or thread behind a handle."""

    def __init__(self, kind, **fields):
        self.kind, self.name, self.refs = kind, None, 1
        self.__dict__.update(fields)


class Thread:
    def __init__(self, number, pc, arg, stack):
        self.id, self.arg = number, arg
        self.reg = (U * 58)()
        self.tls = stack + STACK_SIZE - 0x1000
        self.reg[4], self.reg[15], self.reg[16] = arg, stack + STACK_SIZE - 0x2000, pc
        self.reg[17], self.reg[23] = RETURN, 0x40001  # FPSCR as CE starts a thread
        self.block, self.waits = None, ()
        self.seen = -1  # the epoch in which the block's poll last failed
        self.done, self.suspended, self.result, self.handle = False, False, 0, 0


def load_order(image, root):
    """The root module and everything it imports, dependencies first, the root last.

    A library the image does not have stays unlinked: calling into it fails the run."""
    order, seen = [], set()

    def visit(name):
        if name not in seen and name in image.directory:
            seen.add(name)
            for _, dependency, _ in image.module(name).imports:
                visit(dependency)
            order.append(name)

    visit(root)
    return order


_step_counts = ContextVar("process_step_counts", default=None)


@contextmanager
def process_steps():
    """Sum instructions by process, including its libraries and any restarted instances."""
    counts = Counter()
    token = _step_counts.set(counts)
    try:
        yield counts
    finally:
        _step_counts.reset(token)


class Process(VM):
    def __init__(self, image, root, path, now):
        self.order = load_order(image, root)
        self._step_counts = _step_counts.get()
        super().__init__(image, self.order)
        self.path = path
        self.now = 1000  # virtual milliseconds
        self.clock = now, self.now
        self.zone, self.dst = bytes(172), 0
        self.map(0, 0x1000, 0)  # CE code may read, never write, the null page
        self.map(KDATA, 0x1000)
        self.threads, self.messages = [], {}
        self.objects, self.named = {}, {}
        self._native = set()  # exports whose calls the VM answers itself
        self.handle, self.error, self.stack_top = 0x100, 0, STACKS
        self.files, self.devices = {}, {}
        self.mailboxes = []  # peers served once every thread waits, before time moves
        self.live, self.free_blocks = {}, defaultdict(list)
        self.mapping_top, self.free_mappings = MAPPINGS, defaultdict(list)
        self.views = {}  # view address -> (mapping handle, number of views at that address)
        self.current = None
        # Goes up whenever a failed poll could now succeed: after guest code has run, after a
        # mailbox was served and on each `run`, before which the host may change anything.
        # Time is the exception, as only deadlines depend on it. Failed polls change nothing.
        self.epoch = 0
        self.pid = 0x42  # one program on its own; peers that exchange messages need their own
        # The status the program ended itself with. A main thread that returns sets none.
        self.exit_code = None
        self._sections = set()  # critical sections the program initialised
        self._stack_words = c.create_string_buffer(16)  # arguments five to eight
        self._stack_format = struct.Struct("<4I")
        self.symbols = sorted(
            (address, module.name, module.by_ord.get(ordinal, ordinal))
            for module in self.modules.values()
            for ordinal, address in module.exports.items()
        )
        self._starts = [row[0] for row in self.symbols]
        self.host = self._thread(RETURN, 0)  # runs calls made for peers and hardware
        self.main = None
        self._install()

    @property
    def calls(self):
        """Calls by export, those the VM answered itself included."""
        self._fold()
        return self._calls

    @calls.setter
    def calls(self, counter):
        self._calls = counter

    def _fold(self):
        """Move the VM's own counts into `_calls`. They are lost with the VM or its answer."""
        if self.ptr:
            for address in getattr(self, "_native", ()):
                if hits := self.lib.vm_hits(self.ptr, address):
                    self._calls[self.labels[address]] += hits

    def close(self):
        self._fold()
        if self.ptr and self._step_counts is not None and self.order:
            self._step_counts[self.order[-1]] += self.steps
        super().close()

    @property
    def error(self):
        """The last error, which the VM holds so SetLastError needs no exit."""
        return self.lib.vm_error(self.ptr)

    @error.setter
    def error(self, value):
        self.lib.vm_set_error(self.ptr, value)

    # --- services ---

    def service(self, name, function):
        """Serve a coredll export. The function gets eight argument words."""
        address = self.core.address(name)
        if address not in self.callbacks:
            self.hook(address, function, (CORE, name))
        else:
            self._in_python(address)
            self.callbacks[address] = function

    def hook(self, address, callback, key=None):
        self._in_python(address)
        return super().hook(address, callback, key)

    def _in_python(self, address):
        """An override replaces the VM's own answer, so it sees every call."""
        if address in getattr(self, "_native", ()):
            self._fold()
            self._native.remove(address)
            self.lib.vm_native(self.ptr, address, 0, 0)

    def symbol(self, address):
        i = bisect.bisect_right(self._starts, address) - 1
        if i < 0:
            return hex(address)
        base, module, name = self.symbols[i]
        return f"{module}!{name}+{address - base:x}"

    # --- heap ---

    def alloc(self, size, *_):
        size = max(16, (size + 15) & ~15)
        if self.free_blocks[size]:
            address = self.free_blocks[size].pop()
            self.fill(address, 0, size)
        else:
            address = super().alloc(size)
        self.live[address] = size
        return address

    def free(self, address, *_):
        if address:
            if address not in self.live:
                raise GuestError(
                    f"free of unknown block {address:08x} from {self.symbol(self.reg[17])}"
                )
            size = self.live.pop(address)
            self.free_blocks[size].append(address)
        return 0

    def realloc(self, address, size, *_):
        result = self.alloc(size)
        if address:
            self.put(result, self.read(address, min(size, self.live[address])))
            self.free(address)
        return result

    @property
    def heap_used(self):
        """Bytes of guest heap ever handed out. Freed blocks are reused, not returned."""
        return self.top - HEAP

    # --- strings ---

    def wide(self, address, cap=260):
        if not address:
            return None
        raw, end = bytearray(), 2 * cap
        while len(raw) < end:
            at = address + len(raw)
            # Whole units up to the page end, so a short string never touches the next page.
            chunk = self.read(at, max(2, min(64, end - len(raw), 4096 - (at & 4095)) & ~1))
            for i in range(0, len(chunk), 2):
                if not (chunk[i] or chunk[i + 1]):
                    raw += chunk[:i]
                    return raw.decode("utf-16le", "replace")
            raw += chunk
        return raw.decode("utf-16le", "replace")

    def put_wide(self, address, text):
        self.put(address, (text + "\0").encode("utf-16le"))

    # --- handles ---

    def _handle(self, obj, name=None):
        self.error = 0
        if name and name in self.named:
            handle = self.named[name]
            self.objects[handle].refs += 1
            self.error = 183  # ERROR_ALREADY_EXISTS
            return handle
        self.handle += 4
        self.objects[self.handle] = obj
        if name:
            obj.name = name
            self.named[name] = self.handle
        return self.handle

    def _object(self, handle, kind=None):
        obj = self.objects.get(handle)
        if not obj or (kind and obj.kind != kind):
            raise GuestError(f"bad {kind or 'handle'} {handle:#x}")
        return obj

    def close_handle(self, handle, *_):
        """The last close removes the handle and name. Waiters and threads keep running."""
        obj = self._object(handle)
        obj.refs -= 1
        if not obj.refs:
            del self.objects[handle]
            if obj.name:
                del self.named[obj.name]
            # Reuse clears every page, including any unread part of a mapped font.
            if obj.kind == "mapping" and obj.address and obj.length <= self.heap_size:
                self.free_mappings[obj.length].append(obj.address)
        return 1

    def create_event(self, name, manual):
        """Create a named event before the program does, as the process that owns it would."""
        self._handle(Object("event", manual=manual, set=False), name)

    def signal(self, name):
        """Set a named event, as another process would."""
        self._object(self.named[name], "event").set = True

    # --- threads ---

    def _thread(self, pc, arg):
        stack, self.stack_top = self.stack_top, self.stack_top + STACK_STEP
        self.map(stack, STACK_SIZE)
        t = Thread((stack - STACKS) // STACK_STEP + 1, pc, arg, stack)
        t.handle = self._handle(Object("thread", thread=t))
        self.messages[t.id] = []
        return t

    def create_thread(self, pc, arg, suspended=False):
        t = self._thread(pc, arg)
        t.suspended = suspended
        self.threads.append(t)
        return t

    def _enter(self, t):
        self.current, self.reg = t, t.reg
        # The thread, the time GetTickCount answers and CE's kernel data: TLS, thread, process.
        if self.lib.vm_enter(self.ptr, t.id, self.now & MASK, KDATA + 0x800, t.tls, self.pid):
            raise GuestError("kernel data is not mapped")

    def resume(self, t):
        """Run one thread until it returns, waits or uses up its time slice."""
        if self.exit_code is not None:
            raise GuestError("the program has exited")
        self._enter(t)
        try:
            return self._run_slice(t)
        finally:
            self.epoch += 1  # after the slice, so what its services polled is stale too

    def _run_slice(self, t):
        r, lib, vm = t.reg, self.lib, self.ptr
        stack, read_stack = self._stack_words, self._stack_format.unpack_from
        end = self.steps + SLICE
        while True:
            status = lib.vm_go(vm, r, end)
            pc = r[16]
            if status == 5:
                return "slice"
            if status:
                if status == 4 and pc >= 0xF0000000:
                    caller = self.symbol(lib.vm_trace(vm, 1))
                    raise GuestError(f"unserved kernel call in {caller}, from {self.symbol(r[17])}")
                raise GuestError(
                    f"{FAILURES[status]} at {lib.vm_fault(vm):08x}, pc {self.symbol(pc)}, "
                    f"pr {self.symbol(r[17])}, thread {t.id}"
                )
            if pc == RETURN:
                t.done, t.result = True, r[0]
                return "done"
            function = self.callbacks.get(pc)
            if not function:
                raise GuestError(f"unimplemented {self.labels.get(pc, hex(pc))}")
            self._calls[self.labels.get(pc, pc)] += 1
            if lib.vm_io(vm, r[15] + 16, stack, 16, 0):
                raise GuestError(f"stack of {self.symbol(r[17])} is not mapped")
            try:
                value = function(r[4], r[5], r[6], r[7], *read_stack(stack))
            except Tail as tail:
                r[4], r[16] = tail.first, tail.pc
                continue
            except _Block as wait:
                deadline = None if wait.timeout == INFINITE else self.now + wait.timeout
                t.block = wait.poll, deadline, wait.late
                r[16] = r[17]
                return "block"
            except _Exit:
                return "exit"
            r[0], r[16] = (value or 0) & MASK, r[17]

    def run(self, until=None):
        """Run every ready thread until all wait. With `until`, move time on until it holds.

        Nothing runs after the program has ended itself."""
        if until and until():
            return
        self.epoch += 1
        self._run(until)

    def _run(self, until=None):
        """`run` without the news that the host may have changed something."""
        start = self.now
        for _ in range(PASSES):
            if self.exit_code is not None:
                if until:
                    raise GuestError("the program has exited")
                return
            if self.now - start > PATIENCE:
                break
            progressed = False
            for t in list(self.threads):
                if t.done or t.suspended:
                    continue
                if t.block:
                    poll, deadline, late = t.block
                    value = None if t.seen == self.epoch else poll()
                    if value is None:
                        if deadline is None or self.now < deadline:
                            t.seen = self.epoch
                            continue
                        value = late
                    t.reg[0], t.block, t.waits = value, None, ()
                self.resume(t)
                progressed = True
                if until and until():
                    return
                if self.exit_code is not None:
                    break
            if not progressed:
                for mailbox in self.mailboxes:
                    progressed |= mailbox.serve()
                if progressed:
                    self.epoch += 1  # a reply is signalled after the last guest code ran
                    if until and until():
                        return
                    continue
                if not until:
                    return
                deadline = self.next_deadline()
                if deadline is None:
                    raise GuestError("all threads wait forever")
                self.now = max(self.now + 1, deadline)
        raise GuestError("process does not come to rest")

    @property
    def workers(self):
        """How many threads besides the main one have not ended."""
        return sum(not t.done for t in self.threads if t is not self.main)

    def next_deadline(self):
        if self.exit_code is not None:
            return None
        deadlines = [t.block[1] for t in self.threads if t.block and t.block[1] is not None]
        return min(deadlines, default=None)

    def advance(self, milliseconds):
        """Let guest time pass, running whatever becomes due."""
        end = self.now + milliseconds
        self.run()
        while True:
            deadline = self.next_deadline()
            if deadline is None or deadline > end:
                break
            self.now = max(self.now + 1, deadline)
            self._run()  # only time has passed since everything came to rest
        self.now = max(self.now, end)

    def call(self, pc, *args):
        """Call a guest function to completion on the host's own thread."""
        t = self.host
        caller = self.current
        stack = t.tls - 0x1000
        sp = (stack - max(128, 4 * len(args))) & ~7
        t.done, t.block = False, None
        t.reg[15], t.reg[16], t.reg[17] = sp, pc, RETURN
        for i, value in enumerate(args):
            if i < 4:
                t.reg[4 + i] = value & MASK
            else:
                self.put32(sp + 4 * i, value)
        try:
            for _ in range(16):
                status = self.resume(t)
                if status != "slice":
                    break
            if status != "done":
                raise GuestError(f"host call {self.symbol(pc)} did not return: {status}")
            return t.result
        finally:
            if caller:
                self._enter(caller)

    def boot(self):
        """Attach the DLLs, then create the program's main thread without running it."""
        root = self.order[-1]
        for name in self.order[:-1]:
            module = self.modules[name]
            if name == CORE or module.entry == module.base:
                continue
            t = self.create_thread(module.entry, module.base)
            t.reg[5] = 1  # DLL_PROCESS_ATTACH
            self.run(until=lambda t=t: t.done)
            if t.result not in (0, 1):
                raise GuestError(f"{name} did not attach: {t.result}")
        self.main = self.create_thread(self.modules[root].entry, 0)

    # --- CE services ---

    def _wait(self, handles, timeout, extra=None):
        me = self.current.id
        # Looked up once: a waiter keeps its object after the last handle is closed.
        objects = [self._object(handle) for handle in handles]

        def poll():
            for i, obj in enumerate(objects):
                if self._take(obj, me):
                    return i
            return extra() if extra else None

        value = poll()
        if value is not None:
            return value
        if not timeout:
            return TIMED_OUT
        self.current.waits = tuple(handles)
        raise _Block(poll, timeout)

    def _wait_many(self, count, handles, wait_all, timeout, *_):
        if wait_all:
            raise GuestError("waiting for all objects is not served")
        return self._wait([self.u32(handles + 4 * i) for i in range(count)], timeout)

    def _wait_or_message(self, count, handles, timeout, *_):
        # The scheduler polls while another thread is current, so hold this one's queue.
        queue = self.messages[self.current.id]
        return self._wait(
            [self.u32(handles + 4 * i) for i in range(count)],
            timeout,
            lambda: count if queue else None,
        )

    def _take(self, obj, me):
        if obj.kind == "event":
            if not obj.set:
                return False
            obj.set = obj.manual
        elif obj.kind == "mutex":
            if obj.owner not in (0, me):
                return False
            obj.owner, obj.count = me, obj.count + 1
        elif obj.kind == "thread":
            return obj.thread.done
        else:
            raise GuestError(f"wait on a {obj.kind}")
        return True

    # The VM holds the critical sections and answers the calls that need no wait.

    def _enter_section(self, address, *_):
        me = self.current.id

        def poll():
            if self.lib.vm_lock(self.ptr, address, me):
                return 1

        if poll():
            return 1
        raise _Block(poll, INFINITE)

    def _init_section(self, address, *_):
        self._sections.add(address)
        return self.fill(address, 0, 20)

    def _delete_section(self, address, *_):
        self._sections.discard(address)
        return self.lib.vm_forget_lock(self.ptr, address)

    def _leave_section(self, address, *_):
        me = self.current.id
        if not self.lib.vm_unlock(self.ptr, address, me):
            # CE ignores leaving an initialised section that nobody holds, as CarConditioner
            # does when it quits. Taking it here shows that nobody else holds it.
            if address not in self._sections or not self.lib.vm_lock(self.ptr, address, me):
                raise GuestError(f"unowned critical section {address:08x}")
            self.lib.vm_unlock(self.ptr, address, me)
        return 0

    def _release_mutex(self, handle, *_):
        mutex = self._object(handle, "mutex")
        if mutex.owner != self.current.id:
            return 0
        mutex.count -= 1
        if not mutex.count:
            mutex.owner = 0
        return 1

    def _event(self, handle, action, *_):
        if action not in (2, 3):  # reset, set; pulse is not served
            raise GuestError(f"event action {action}")
        self._object(handle, "event").set = action == 3
        return 1

    def _from_coredll(self, export, offset):
        """A kernel call is served only for the coredll routine seen making it."""
        if self.reg[17] != self.core.address(export) + offset:
            raise GuestError(f"unserved kernel call from {self.symbol(self.reg[17])}")

    def _terminate_thread(self, handle, code, *_):
        self._from_coredll("TerminateThread", 0x4A)
        t = self._object(handle, "thread").thread
        if t not in self.threads or t in (self.current, self.main) or t.done or code:
            raise GuestError(f"unserved end of thread {t.id} with status {code}")
        t.done, t.result, t.block, t.waits = True, code, None, ()
        return 1

    def _terminate_process(self, process, code, *_):
        self._from_coredll("TerminateProcess", 0x42)
        if process != CURRENT_PROCESS or self.current is not self.main:
            raise GuestError(f"unserved end of process {process:#x} by thread {self.current.id}")
        self.exit_code = code
        raise _Exit

    def _sleep(self, milliseconds, *_):
        raise _Block(lambda: None, max(milliseconds, 1), 0)

    def _post(self, thread, message, wparam, lparam, *_):
        queue = self.messages.get(thread)
        if queue is None:
            return 0
        queue.append((message, wparam, lparam))
        return 1

    def _peek(self, out, window, _low, _high, flags, *_):
        queue = self.messages[self.current.id]
        if window:
            raise GuestError("window messages are not served")
        if not queue:
            return 0
        self.put(out, struct.pack("<7I", 0, *queue[0], self.now & MASK, 0, 0))
        if flags & 1:
            queue.pop(0)
        return 1

    def _get_message(self, out, window, *_):
        me = self.current.id
        queue = self.messages[me]

        def poll():
            if queue:
                message = queue.pop(0)
                self.put(out, struct.pack("<7I", 0, *message, self.now & MASK, 0, 0))
                return int(message[0] != 0x12)  # WM_QUIT ends the loop

        if window:
            raise GuestError("window messages are not served")
        value = poll()
        if value is not None:
            return value
        raise _Block(poll, INFINITE)

    def _mapping(self, file, _attributes, _protect, _high, size, name, *_):
        mapping = Object("mapping", size=size, address=0, data=None)
        if file != NO_HANDLE:
            source = self._object(file, "file")
            mapping.data = source.data
            mapping.size = size or len(source.data)
            mapping.font = source.path.startswith("windows\\") and source.path.endswith(".ttf")
        return self._handle(mapping, self.wide(name))

    def _map_view(self, handle, _access, _high, low, size, *_):
        mapping = self._object(handle, "mapping")
        if not mapping.address:
            # Guest string compares may run a little past a short mapping.
            length = (max(mapping.size, size, 65536) + 0xFFF) & ~0xFFF
            data, seeded = mapping.data, False
            if self.free_mappings[length]:
                mapping.address = self.free_mappings[length].pop()
                self.fill(mapping.address, 0, length)
            else:
                mapping.address = self.mapping_top
                # A new view of a whole font file takes its pages at their first use.
                if getattr(mapping, "font", False) and mapping.size == len(data) <= self.heap_size:
                    seeded = self.seed(mapping.address, length, 1, data)
                if not seeded:
                    self.map(mapping.address, length)
                self.mapping_top += (length + 0x1FFFF) & ~0xFFFF
            mapping.length = length
            if data is not None and not seeded:
                self.put(mapping.address, bytes(data[: mapping.size]))
        # A view keeps the mapping alive even if its creator closes the handle first.
        address = mapping.address + low
        mapping.refs += 1
        self.views[address] = handle, self.views.get(address, (handle, 0))[1] + 1
        return address

    def _unmap_view(self, address, *_):
        if address not in self.views:
            return 0
        handle, count = self.views[address]
        if count == 1:
            del self.views[address]
        else:
            self.views[address] = handle, count - 1
        return self.close_handle(handle)

    def add_file(self, path, data):
        self.files[path.lower()] = data

    def _create_file(self, name, *_):
        name = self.wide(name)
        if name.endswith(":"):
            if name not in self.devices:
                raise GuestError("unknown device " + name)
            if self.devices[name] is None:  # known to the host, not fitted
                self.error = 2
                return NO_HANDLE
            return self._handle(Object("device", device=name))
        data = self.files.get(name.lower())
        if data is None:
            self.error = 2
            return NO_HANDLE
        return self._handle(Object("file", data=data, position=0, path=name.lower()))

    def _read_file(self, handle, out, size, done, *_):
        file = self._object(handle, "file")
        chunk = bytes(file.data[file.position : file.position + size])
        if chunk:
            self.put(out, chunk)
        file.position += len(chunk)
        if done:
            self.put32(done, len(chunk))
        return 1

    def _file_size(self, handle, high, *_):
        if high:
            self.put32(high, 0)
        return len(self._object(handle, "file").data)

    def _seek(self, handle, offset, _high, method, *_):
        file = self._object(handle)
        if file.kind == "device":  # a stream driver without seek, as CE reports it
            self.error = 6
            return NO_HANDLE
        base = (0, file.position, len(file.data))[method]
        file.position = max(0, min(base + c.c_int32(offset).value, len(file.data)))
        return file.position

    def _device_control(self, handle, code, ib, il, ob, ol, done, _):
        name = self._object(handle, "device").device
        self.devices[name](code, ib, il, ob, ol)
        if done:
            self.put32(done, ol)
        return 1

    def _try_section(self, address, *_):
        return self.lib.vm_lock(self.ptr, address, self.current.id)

    def _counter(self, out, *_):
        self.put(out, struct.pack("<Q", self.steps))
        return 1

    def _file_time(self, src, out, *_):
        """Volume files carry no times, so only the zero FILETIME is converted."""
        if self.read(src, 8) != bytes(8):
            raise GuestError("only the zero file time is converted")
        self.put(out, struct.pack("<8H", 1601, 1, 1, 1, 0, 0, 0, 0))
        return 1

    def _time(self, out, *_):
        base, at = self.clock
        value = base + timedelta(milliseconds=self.now - at)
        self.put(
            out,
            struct.pack(
                "<8H",
                value.year,
                value.month,
                value.isoweekday() % 7,
                value.day,
                value.hour,
                value.minute,
                value.second,
                value.microsecond // 1000,
            ),
        )
        return 0

    def _set_time(self, address, *_):
        y, month, _, day, hour, minute, second, ms = struct.unpack("<8H", self.read(address, 16))
        base = self.clock[0].replace(
            year=y, month=month, day=day, hour=hour, minute=minute, second=second
        )
        self.clock = base.replace(microsecond=ms * 1000), self.now
        return 1

    def _set_zone(self, address, *_):
        self.zone = self.read(address, 172)
        return 1

    def _get_zone(self, address, *_):
        self.put(address, self.zone)
        return self.dst

    def _set_daylight(self, active, *_):
        self.dst = 2 if active else 1
        return 1

    @staticmethod
    def _cased(text, upper):
        # These controls map one UTF-16 unit at a time, sometimes in place.
        # Leave pairs and expansions (e.g. sharp s to SS) alone.
        convert = str.upper if upper else str.lower
        if text.isascii():
            return convert(text)
        mapped = []
        for ch in text:
            other = convert(ch)
            single = ord(ch) <= 0xFFFF and len(other) == 1 and ord(other) <= 0xFFFF
            mapped.append(other if single else ch)
        return "".join(mapped)

    def _map_case(self, locale, flags, src, count, out, cap, *_):
        if locale not in (0x409, 0x411, 0x804) or flags not in (0x100, 0x200) or count != MASK:
            raise GuestError("only lowercase and uppercase mapping is served")
        text = self._cased(self.wide(src), flags == 0x200)
        data = (text + "\0").encode("utf-16le")
        if cap:
            if cap * 2 < len(data):
                self.error = 122
                return 0
            self.put(out, data)
        return len(data) // 2

    def _change_case(self, value, upper):
        """CharUpperW and CharLowerW take one character, or a string changed in place."""
        if value < 0x10000:
            return ord(self._cased(chr(value), upper))
        self.put_wide(value, self._cased(self.wide(value, 4096), upper))
        return value

    @staticmethod
    def _codec(codepage):
        codec = CODE_PAGES.get(codepage)
        if not codec:
            raise GuestError(f"code page {codepage} is not served")
        return codec

    def _widen(self, codepage, _flags, src, count, out, cap, *_):
        if count == MASK:
            raw = bytearray()
            while not raw.endswith(b"\0"):
                raw += self.read(src + len(raw), 1)
        else:
            raw = self.read(src, count)
        wide = bytes(raw).decode(self._codec(codepage), "replace").encode("utf-16le")
        if cap:
            if len(wide) > 2 * cap:
                raise GuestError("multibyte conversion overflow")
            self.put(out, wide)
        return len(wide) // 2

    def _narrow(self, codepage, _flags, src, count, out, cap, *_):
        if count == MASK:
            text = self.wide(src, 4096) + "\0"
        else:
            text = self.read(src, 2 * count).decode("utf-16le", "replace")
        raw = text.encode(self._codec(codepage), "replace")  # '?' as CE substitutes
        if cap:
            if len(raw) > cap:
                self.error = 122  # ERROR_INSUFFICIENT_BUFFER, as CE answers
                return 0
            self.put(out, raw)
        return len(raw)

    def _string_type(self, _locale, kind, src, count, out, *_):
        """CT_CTYPE1, which coredll's own iswctype and printf parsing ask for."""
        if kind != 1 or count == MASK:
            raise GuestError(f"string type {kind} of {count:#x} units is not served")
        for i in range(count):
            self.put16(out + 2 * i, self._char_type(chr(self.u16(src + 2 * i))))
        return 1

    @staticmethod
    def _char_type(ch):
        flags = (
            ch.isupper(),
            ch.islower(),
            ch.isdecimal(),
            ch.isspace(),
            ch.isprintable() and not ch.isalnum() and not ch.isspace(),
            ord(ch) < 32 or ord(ch) == 127,
            ch in " \t",
            ch in "0123456789abcdefABCDEF",
            ch.isalpha(),
        )
        return sum(bool(flag) << bit for bit, flag in enumerate(flags))

    def _module_name(self, _module, out, cap, *_):
        name = self.path[: max(0, cap - 1)]
        self.put_wide(out, name)
        return len(name)

    def _copy_s(self, dst, cap, src, count, *_):
        if count > cap:
            raise GuestError("copy exceeds destination")
        self.put(dst, self.read(src, count))
        return 0

    def _increment(self, address, step):
        value = (self.u32(address) + step) & MASK
        self.put32(address, value)
        return value

    def _exchange(self, address, value, *_):
        old = self.u32(address)
        self.put32(address, value)
        return old

    def _compare_exchange(self, address, value, expected, *_):
        old = self.u32(address)
        if old == expected:
            self.put32(address, value)
        return old

    def _last_error(self, value, *_):
        self.error = value
        return 0

    def _nothing(self, *_):
        return 0

    def _yes(self, *_):
        return 1

    def _install(self):
        services = {
            # memory
            "??2@YAPAXI@Z": self.alloc,
            "??_U@YAPAXI@Z": self.alloc,
            "??3@YAXPAX@Z": self.free,
            "??_V@YAXPAX@Z": self.free,
            "malloc": self.alloc,
            "free": self.free,
            "realloc": self.realloc,
            "_msize": lambda address, *_: self.live[address],
            "LocalAlloc": lambda _flags, size, *_: self.alloc(size),
            "LocalFree": self.free,
            "HeapCreate": self._yes,
            "GetProcessHeap": self._yes,
            "HeapAlloc": lambda _heap, _flags, size, *_: self.alloc(size),
            "HeapFree": lambda _heap, _flags, address, *_: self.free(address) + 1,
            "HeapSize": lambda _heap, _flags, address, *_: self.live[address],
            "memcpy_s": self._copy_s,
            # synchronisation
            "CreateEventW": lambda _a, manual, initial, name, *_: self._handle(
                Object("event", manual=bool(manual), set=bool(initial)), self.wide(name)
            ),
            "EventModify": self._event,
            "CreateMutexW": lambda _a, own, name, *_: self._handle(
                Object("mutex", owner=self.current.id if own else 0, count=int(bool(own))),
                self.wide(name),
            ),
            "ReleaseMutex": self._release_mutex,
            "CloseHandle": self.close_handle,
            "WaitForSingleObject": lambda handle, timeout, *_: self._wait([handle], timeout),
            "WaitForMultipleObjects": self._wait_many,
            "MsgWaitForMultipleObjectsEx": self._wait_or_message,
            "InitializeCriticalSection": self._init_section,
            "EnterCriticalSection": self._enter_section,
            "TryEnterCriticalSection": self._try_section,
            "LeaveCriticalSection": self._leave_section,
            "DeleteCriticalSection": self._delete_section,
            "InterlockedIncrement": lambda address, *_: self._increment(address, 1),
            "InterlockedDecrement": lambda address, *_: self._increment(address, -1),
            "InterlockedExchange": self._exchange,
            "InterlockedCompareExchange": self._compare_exchange,
            "Sleep": self._sleep,
            # threads and processes
            "CreateThread": self._create_thread,
            "ResumeThread": self._resume_thread,
            "CeSetThreadPriority": self._yes,
            "GetOwnerProcess": self._nothing,
            "GetProcessVersion": lambda *_: 0x60000,
            "GetThreadTimes": self._yes,
            "ActivateService": self._nothing,
            "DisableThreadLibraryCalls": self._yes,
            "PostThreadMessageW": self._post,
            "PeekMessageW": self._peek,
            "GetMessageW": self._get_message,
            "__GetUserKData": lambda offset, *_: self.u32(KDATA + 0x800 + offset),
            "__security_gen_cookie2": lambda *_: 0x1234,
            # mappings, files and devices
            "CreateFileMappingW": self._mapping,
            "MapViewOfFile": self._map_view,
            "UnmapViewOfFile": self._unmap_view,
            "CreateFileW": self._create_file,
            "ReadFile": self._read_file,
            "GetFileSize": self._file_size,
            "SetFilePointer": self._seek,
            "DeviceIoControl": self._device_control,
            "RegCreateKeyExW": lambda *_: 2,  # no registry
            # time
            "GetTickCount": lambda *_: self.now,
            "QueryPerformanceCounter": self._counter,
            "FileTimeToSystemTime": self._file_time,
            "GetLocalTime": self._time,
            "GetSystemTime": self._time,
            "SetLocalTime": self._set_time,
            "SetSystemTime": self._set_time,
            "SetTimeZoneInformation": self._set_zone,
            "GetTimeZoneInformation": self._get_zone,
            "SetDaylightTime": self._set_daylight,
            # errors, strings and logging
            "GetLastError": lambda *_: self.error,
            "SetLastError": self._last_error,
            "IsValidCodePage": self._yes,
            "IsBadWritePtr": self._nothing,
            "LCMapStringW": self._map_case,
            "CharLowerW": lambda value, *_: self._change_case(value, False),
            "CharUpperW": lambda value, *_: self._change_case(value, True),
            "GetStringTypeExW": self._string_type,
            "MultiByteToWideChar": self._widen,
            "WideCharToMultiByte": self._narrow,
            "GetModuleFileNameW": self._module_name,
            "OutputDebugStringW": self._nothing,
            "NKDbgPrintfW": self._nothing,
        }
        for name, function in services.items():
            if name in self.core.names:
                self.service(name, function)
        self.hook(TERMINATE_PROCESS, self._terminate_process, ("kernel", "TerminateProcess"))
        self.hook(TERMINATE_THREAD, self._terminate_thread, ("kernel", "TerminateThread"))
        table = struct.pack("<256H", *(self._char_type(chr(unit)) for unit in range(256)))
        if self.lib.vm_ctype(self.ptr, table):
            raise MemoryError()
        for name, op, operand in (
            ("GetTickCount", 8, 0),
            ("SetLastError", 5, 0),
            ("GetStringTypeExW", 6, 0),
            ("MultiByteToWideChar", 7, 0),
            ("EnterCriticalSection", 1, 0),
            ("LeaveCriticalSection", 2, 0),
            ("InterlockedIncrement", 3, 1),
            ("InterlockedDecrement", 3, MASK),
            ("__GetUserKData", 4, KDATA + 0x800),
        ):
            if name in self.core.names:
                address = self.core.address(name)
                if self.lib.vm_native(self.ptr, address, op, operand):
                    raise GuestError("invalid stop")
                self._native.add(address)

    def _create_thread(self, _attributes, _stack, pc, arg, flags, out, *_):
        t = self.create_thread(pc, arg, bool(flags & 4))
        if out:
            self.put32(out, t.id)
        return t.handle

    def _resume_thread(self, handle, *_):
        self._object(handle, "thread").thread.suspended = False
        return 1
