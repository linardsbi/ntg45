"""The HMI Manager as a program sees it: the IPI server it sends its requests to.

The program's own IPI library creates the server, its queue and its worker thread. The host
reads each message as the worker dequeues it, and answers only the commands it has a handler
for, through the same library. Anything else is recorded and left unanswered.
"""

import struct
from collections import deque, namedtuple

from machine import GuestError

# Message kinds. Commands of these two kinds can be answered, each through its own slot.
REQUEST, NOTIFY = 13, 15
REPLIES = {REQUEST: 14, NOTIFY: 16}
START_SCREEN = 0xA0B  # the program hands the screen to another application
COMMAND = struct.Struct("<IIHIIIIH")  # kind, pid, observer, two values, code, info, length
TARGET = struct.Struct("<II")  # kind, application screen
# NStandardLib releases the queue mutex here after each dequeue, with the status in R8,
# the address of the size in R11 and the received bytes in R13.
DEQUEUED = 0x40621840
LIMIT = 64  # messages kept, and commands that may wait for one dispatch

# `code`, `info`, `arg` and `seq` are None for messages that are not commands; `payload` then
# follows the kind.
# Payloads and arguments can carry what the user entered, so only a handler sees them.
# `seq` and `arg` are the two values of a command. A request's reply repeats `seq`; a transfer
# keeps its device and categories in `arg`.
Message = namedtuple("Message", "kind code info payload pid observer arg seq")
REPLY_HEADER = struct.Struct("<IIIIH")  # seq, arg, code, status, length of the data
Reply = namedtuple("Reply", "seq arg code status data")


def replies(process, client):
    """Take the replies queued for a program's own IPI client, oldest first."""
    p = process
    library = p.modules["nstandardlib.dll"]
    queue, capacity = client + 28, p.u32(client + 84)  # as the client reads it
    buffer = p.alloc(capacity + 4)
    try:
        taken = []
        while p.call(library.address(477), queue):
            if p.call(library.address(910), queue, buffer, capacity, buffer + capacity, 0):
                raise GuestError("IPI reply receive")
            size = p.u32(buffer + capacity)
            if not 62 <= size <= capacity or p.u32(buffer) != 4:
                raise GuestError(f"IPI reply of {size} bytes")
            seq, arg, code, status, length = REPLY_HEADER.unpack(p.read(buffer + 44, 18))
            if size != 62 + length:
                raise GuestError(f"IPI reply of {size} bytes for {length} bytes of data")
            taken.append(Reply(seq, arg, code, status, p.read(buffer + 62, length)))
        return taken
    finally:
        p.free(buffer)


def _servers(p):
    """Server by queue mutex. One ReleaseMutex stop serves all of a process's servers."""
    if not hasattr(p, "ipi_servers"):
        p.ipi_servers = servers = {}

        def release(handle, *_):
            if handle in servers:
                servers[handle]._released()
            return p._release_mutex(handle)

        p.service("ReleaseMutex", release)
    return p.ipi_servers


class HMIManager:
    LIBRARY, CONSTRUCTOR = "ipi.dll", 114
    MUTEX = "NMSG_SYNC_ipi_HMIManager_server"
    strict = False  # a request without a handler is an error: its sender would wait for ever
    # forward(message, packet), if set, sees each message first. True means that it belongs to
    # another process, which then answers it.
    forward = None

    def __init__(self, process):
        self.process = process
        self.messages = deque(maxlen=LIMIT)  # the latest received, oldest first
        # (kind, code): handler(message) with the full payload, called with the program at rest.
        # Code is None for messages that are not commands; a command is acknowledged if true.
        self.handlers = {}
        self.target = None  # application screen last asked for
        self._pending = deque()
        self._attached = []  # further servers in the process, dispatched with this one

    def open(self):
        """Create the server queue. Do this before the program's first instruction."""
        p = self.process
        self._server = p.alloc(512)
        constructor = p.modules[self.LIBRARY].address(self.CONSTRUCTOR)
        if p.call(constructor, self._server) != self._server:
            raise GuestError(f"IPI server {self.MUTEX}")
        self._slot(1)
        self._slot(11, 245)
        worker = p.u32(self._server + 24)
        self._thread = next(t for t in p.threads if t.arg == worker)
        self._mutex = p.named[self.MUTEX]
        _servers(p)[self._mutex] = self

    def attach(self, server):
        """Open another server in the same process. Do this before it runs."""
        server.open()
        self._attached.append(server)

    def _slot(self, slot, *args):
        p = self.process
        return p.call(p.u32(p.u32(self._server) + 4 * slot), self._server, *args)

    def _released(self):
        p = self.process
        r = p.reg
        if p.current is self._thread and r[17] == DEQUEUED and not r[8]:
            size = p.u32(r[11])
            if not 4 <= size <= 4096:
                raise GuestError(f"IPI message of {size} bytes")
            self._receive(p.read(r[13], size))  # the guest reuses the buffer

    def _receive(self, body):
        (kind,) = struct.unpack_from("<I", body)
        if kind in (13, 14, 15):
            _, pid, observer, seq, arg, code, info, length = COMMAND.unpack_from(body)
            if len(body) != COMMAND.size + length:
                raise GuestError(f"HMI Manager command {code:#x} is cut short")
            message = Message(kind, code, info, body[COMMAND.size :], pid, observer, arg, seq)
        else:
            message = Message(kind, None, None, body[4:], None, None, None, None)
        if self.forward and self.forward(message, body):
            return
        if kind == START_SCREEN:
            self.target = TARGET.unpack_from(body)[1]
        self.messages.append(message._replace(payload=b"", arg=None, seq=None))
        if (kind, message.code) in self.handlers:
            if len(self._pending) == LIMIT:
                raise GuestError("HMI Manager commands pile up unanswered")
            self._pending.append(message)
        elif self.strict and kind == REQUEST:
            raise GuestError(f"unserved request {message.code} to {self.MUTEX}")

    def dispatch(self):
        """Run the handlers for what has arrived. Call with the program at rest.

        True when any ran: the program then has to run again."""
        ran = bool(self._pending)
        while self._pending:
            message = self._pending.popleft()
            handled = self.handlers[message.kind, message.code](message)
            if handled and message.kind in REPLIES:
                self.acknowledge(message)
        for server in self._attached:
            ran |= server.dispatch()
        return ran

    def acknowledge(self, message):
        """Answer a command with success and no data."""
        self._slot(
            REPLIES[message.kind],
            message.info,
            message.code,
            0,
            0,
            0,
            0,
            message.pid,
            message.observer,
        )

    def notice_reply(self, flags, tag, pid, observer, result=1, show=1, token=0):
        """Tell the observer how a notice ended. `show` is that of the request answered,
        and `token` the 16-bit number the program put in it, if it tells notices apart."""
        self._slot(39, show, flags, tag, token, result, pid, observer)
