"""Name, the address book and Receive: the messages between Telephone.exe and PIM.exe.

Each program has the other's HMI Manager server in its own process. `Link` carries what one
asks of the other through the other's IPI client, with both at rest, and returns the reply the
same way. It also does what HMI Manager and CE do for the address book: it gives PIM the queue
it publishes changes on and gives Telephone the named memory those changes describe. It
answers nothing itself, builds no data and writes no program state.

With removable media, what PIM shares about them goes to Telephone with each publication;
Telephone reads no device report.

Telephone's requests start PIM, because it waits for the answers; its subscription and
notifications wait for that. PIM's notifications with no Telephone to hear them are dropped,
as Telephone reads the book when it starts. PIM asks nothing of a Telephone it has not heard
from: it greys Receive.
"""

import struct
from collections import deque

from av_sources import USB
from bluetooth import Link as Bluetooth
from ipi import NOTIFY, REQUEST, HMIManager, replies
from machine import GuestError
from media import BankView
from process import Object

BOOK_MAP = "IPI_PIM_SM_ADDRESSBOOK"
# What PIM shares about the media once it has scanned one: each medium's folders, and which
# parts of extended memory hold them. It changes the book's memory and publishes it after them.
MEDIA_MAPS = (
    "IPI_PIM_SM_FOLDER_SD",
    "IPI_PIM_SM_FOLDER_USB",
    "NExtendedMemoryInfo",
    "NExtendedMemoryTable",
)
# A subscription to the book, and a change PIM publishes to a subscriber.
SUBSCRIBE, PUBLISH = 0x104, 0x101
SUBSCRIPTION = struct.Struct("<IHIHB")  # process id, observer, sequence, kind, active
CHANGE = struct.Struct("<IH256sII")  # PUBLISH, version, mapping name, info, record
NAME = 24  # Telephone asks for PIM's phone list
WAITING = 4  # messages kept for a PIM that nothing has asked anything of yet
USB_EQUIPMENT = 0x44  # the byte of the settings extension that fits the USB socket


class Media(BankView):
    """A program with the synthetic card slots and their memory windows. List it before the
    program's class. A `USB` socket is fitted if the application line has one."""

    def __init__(
        self, media, image, resources, display=True, now=None, line_status=None, **options
    ):
        self.media = media
        self._usb = USB in (line_status or ())
        super().__init__(image, resources, display, now, line_status, **options)

    def _fitted(self):
        return super()._fitted() + ((USB_EQUIPMENT,) if self._usb else ())

    def _peers(self):
        super()._peers()
        self.media.attach(self.process)


class _Peer(HMIManager):
    """The other program's server. What it receives waits in `queue` for the `Link`, and
    anything the `Link` does not carry is an error."""

    REQUESTS = NOTIFICATIONS = ()

    def __init__(self, process):
        super().__init__(process)
        self.queue = deque()
        for kind, codes in ((REQUEST, self.REQUESTS), (NOTIFY, self.NOTIFICATIONS)):
            for code in codes:
                self.handlers[kind, code] = self.queue.append

    def _receive(self, body):
        super()._receive(body)
        kind, code = self.messages[-1].kind, self.messages[-1].code
        if (kind, code) not in self.handlers:
            raise GuestError(f"unserved message {kind:#x} {code} to {self.MUTEX}")


class PIMServer(_Peer):
    """The PIM application's server, in Telephone's process."""

    LIBRARY, CONSTRUCTOR = "ipi_pim.dll", 12
    MUTEX = "NMSG_SYNC_ipi_PIM_server"
    REQUESTS, NOTIFICATIONS = (NAME, 300, 301, 302), (180, 181, 184)

    def __init__(self, process):
        super().__init__(process)
        self.handlers[SUBSCRIBE, None] = self.queue.append


class TelephoneServer(_Peer):
    """The Telephone application's server, in PIM's process."""

    LIBRARY, CONSTRUCTOR = "ipi_telephone.dll", 15
    MUTEX = "NMSG_SYNC_ipi_Telephone_server"
    REQUESTS, NOTIFICATIONS = (400, 402, 403), (53, 172, 173, 174)


class Link:
    """`phone()` gives the running Telephone and `book(boot)` the running PIM, which it starts
    if `boot`; else None. Call `step` with every program at rest until it returns None."""

    def __init__(self, phone, book):
        self._phone, self._book = phone, book
        self.close()

    def close(self):
        """Forget the two processes. Their queues and memory end with them."""
        self.screen = None  # the screen a program asked for while answering the other
        self._queues = {}  # observer name: (PIM's queue, buffer, wait event)
        self._subscribed = set()
        self._views = {}  # name: Telephone's handle of a copy of PIM's memory

    def step(self):
        """Move one message. Returns what moved, or None if nothing waits."""
        phone, book = self._phone(), self._book()
        if book and phone and (change := self._change(book)):
            self._publish(book, phone, *change)
            return "publication"
        if book and (queue := book.telephone.queue):
            if phone:
                return self._pass(queue.popleft(), book, book.telephone, phone)
            if any(message.kind == REQUEST for message in queue):
                raise GuestError("PIM asks for a Telephone that is not running")
            queue.clear()
        if phone and (queue := phone.pim.queue):
            if not book and any(message.kind == REQUEST for message in queue):
                book = self._book(True)
            if book:
                message = queue.popleft()
                if message.kind == SUBSCRIBE:
                    self._subscribe(book, message)
                    return "subscription"
                return self._pass(message, phone, phone.pim, book)
            if len(queue) > WAITING:
                raise GuestError("Telephone's messages for PIM pile up")
        return None

    # --- requests and notifications ---

    def _pass(self, message, source, server, target):
        """Give `target` what `source` sent its server, and `source` the reply to a request."""
        earlier, target.peer.target = target.peer.target, None
        Bluetooth._send(target, message, message.seq)
        target._settle(tick=True)
        self.screen = target.peer.target or self.screen
        target.peer.target = earlier
        if message.kind == NOTIFY:
            return f"notification {message.code}"
        answers = replies(target.process, target.client)
        if [(a.seq, a.code) for a in answers] != [(message.seq, message.code)]:
            raise GuestError(f"request {message.code} {message.seq} got {len(answers)} replies")
        self._answer(source, server, message, answers[0])
        return f"request {message.code}"

    @staticmethod
    def _answer(source, server, message, reply):
        p = source.process
        data = p.alloc(len(reply.data)) if reply.data else 0
        try:
            if data:
                p.put(data, reply.data)
            server._slot(
                14, reply.status, reply.code, reply.seq, reply.arg, len(reply.data), data,
                message.pid, message.observer,
            )  # fmt: skip
            p.run()
            source._settle(tick=True)
        finally:
            if data:
                p.free(data)

    # --- the address book ---

    def _subscribe(self, book, message):
        """Give PIM Telephone's subscription, with the queue HMI Manager publishes it on."""
        if len(message.payload) != SUBSCRIPTION.size:
            raise GuestError("unexpected address book subscription")
        pid, observer, _, _, active = SUBSCRIPTION.unpack(message.payload)
        if active not in (0, 1):
            raise GuestError(f"unexpected address book subscription state {active}")
        name = f"ipi_PIM_observer_{pid:X}_{observer}"
        p = book.process
        if active and name not in self._queues:
            library = p.modules["nstandardlib.dll"]
            queue, buffer = p.alloc(256), p.alloc(4100)
            p.put_wide(buffer, name)
            if p.call(library.address(79), queue) != queue:
                raise GuestError(name + " queue")
            if p.call(library.address(514), queue, buffer, 4096, 1) != 1:
                raise GuestError(name + " queue did not open")
            self._queues[name] = queue, buffer, p.named["NMSG_WAIT_" + name]
        data = struct.pack("<I", message.kind) + message.payload
        buffer = p.alloc(len(data))
        try:
            p.put(buffer, data)
            book.send(34, buffer, len(data), 0)
            book._settle(tick=True)
        finally:
            p.free(buffer)
        if active:
            self._subscribed.add(name)
        else:
            self._subscribed.discard(name)
            if name in self._queues:
                while self._receive(p, *self._queues[name]):
                    pass  # nothing is owed to an observer that has left

    def _change(self, book):
        """The oldest change PIM has published and nobody has passed on. Cheap when none."""
        p = book.process
        for name in self._subscribed:
            if body := self._receive(p, *self._queues[name]):
                return body
        return None

    @staticmethod
    def _receive(p, queue, buffer, wait):
        event = p.objects[wait]
        if not event.set:
            return None
        library = p.modules["nstandardlib.dll"]
        if not p.call(library.address(477), queue):
            event.set = False
            return None
        if p.call(library.address(910), queue, buffer, 4096, buffer + 4096, 0):
            raise GuestError("address book publication receive")
        size = p.u32(buffer + 4096)
        if size != CHANGE.size or p.u32(buffer) != PUBLISH:
            raise GuestError(f"unexpected address book publication of {size} bytes")
        _, version, name, info, record = CHANGE.unpack(p.read(buffer, size))
        return version, name.decode("utf-16le").partition("\0")[0], info, record

    def _publish(self, book, phone, version, name, info, record):
        """Show Telephone the memory PIM changed, then deliver the change."""
        if name != BOOK_MAP:
            raise GuestError("unserved address book mapping " + name)
        self._share(book, phone, name)
        for media in MEDIA_MAPS:
            if media in book.process.named:
                self._share(book, phone, media)
        p = phone.process
        text = p.alloc(256)
        try:
            p.put_wide(text, name)
            phone.pim._slot(35, version, text, info, record)
            phone._settle(tick=True)
        finally:
            p.free(text)

    def _share(self, book, phone, name):
        """Copy PIM's named memory into Telephone's. One mapping of each is kept and refreshed,
        as CE shares one, so changes do not take new address space."""
        p = book.process
        source = p.objects.get(p.named.get(name))
        if not source or source.kind != "mapping" or not source.address:
            raise GuestError("PIM published without " + name)
        data = p.read(source.address, source.size)
        p = phone.process
        if name not in self._views:
            mapping = Object("mapping", size=source.size, address=0, data=None)
            self._views[name] = p._handle(mapping, name)
        view = p._object(self._views[name], "mapping")
        if view.size != source.size:
            raise GuestError(f"{name} is {view.size} bytes in Telephone, {source.size} in PIM")
        view.data = data  # for a view Telephone has yet to map
        if view.address:
            p.put(view.address, data)
