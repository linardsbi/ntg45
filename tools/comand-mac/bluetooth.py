"""Bluetooth Audio: the messages between the running AVUnit.exe and Telephone.exe.

The host only carries each genuine message to the program it is for, in the order sent, and
each reply back to the asker. It writes no state, answers nothing itself and builds no data.
AVUnit's side is the Telephone server in its own process and Telephone's is the AVUnit
server in its own, so a message is read at one program's IPI boundary and sent through the
other's IPI client, with both programs at rest.
"""

import struct

from ipi import NOTIFY, REQUEST, HMIManager, replies
from machine import GuestError

TO_PHONE = 32  # notifications kept for a program that is not connected yet
PROFILE = 282  # AVUnit's Bluetooth profile, sent at its start
FAVOURITE_LIST, BT_COMMAND = 264, 215
# The profile for the fitted Bluetooth Audio equipment, checked against AVUnit's own.
AV_READY = struct.pack("<I108x4I", 3, 1, 0, 1, 1)
# AVUnit's requests: update, search for devices, stop, and the paired devices.
AV_REQUESTS = (700, 701, 702, 706)


class AVServer(HMIManager):
    """The AVUnit application's server, in Telephone's process."""

    LIBRARY, CONSTRUCTOR = "ipi_avunit.dll", 18
    MUTEX = "NMSG_SYNC_ipi_AVUnit_server"


class Link:
    """Built by `AVUnit.connect`, which calls `pump` whenever AVUnit is at rest."""

    def __init__(self, av, phone):
        if not phone.to_av:
            raise GuestError("Telephone has nothing to say about Bluetooth Audio")
        self.av, self.phone, self.notices = av, phone, phone.notices
        self.pending = {}  # (seq, code) of a request: the asker's (pid, observer)
        server = av.phone_server
        for code in AV_REQUESTS:
            server.handlers[REQUEST, code] = av._to_phone.append
        server.strict = True
        for attached in phone.peer._attached:
            attached.strict = True
        self._server = server

    @property
    def busy(self):
        """Something is under way between the two programs."""
        av, phone = self.av, self.phone
        return bool(
            self.pending
            or av._to_phone
            or phone.to_av
            or phone.pending_inquiry
            or self.notices.active
        )

    def pump(self):
        """Move one step. True if a program got something, so AVUnit runs again."""
        moved = False
        while self.av._to_phone:
            self._to_telephone(self.av._to_phone.popleft())
            moved = True
        for reply in replies(self.phone.process, self.phone.client):
            self._to_asker(reply)
            moved = True
        while self.phone.to_av:
            message = self.phone.to_av.popleft()
            self._send(self.av, message, 0)
            moved = True
        return moved

    @staticmethod
    def _send(program, message, seq):
        """Send `message` on through `program`'s IPI client: slot 14 request, 16 notify."""
        p, data = program.process, message.payload
        buffer = p.alloc(len(data)) if data else 0
        try:
            if data:
                p.put(buffer, data)
            program.send(
                message.kind + 1, message.code, message.info, seq, message.arg, len(data), buffer
            )
        finally:
            if buffer:
                p.free(buffer)

    def _to_telephone(self, message):
        if message.code == PROFILE and message.payload != AV_READY:
            raise GuestError("AVUnit's Bluetooth profile is not the one Telephone started with")
        seq = 0
        if message.kind == REQUEST:
            seq = message.seq
            if (seq, message.code) in self.pending:
                raise GuestError(f"AVUnit repeats request {message.code} {seq}")
            self.pending[seq, message.code] = message.pid, message.observer
        elif message.kind != NOTIFY:
            raise GuestError(f"unexpected message kind {message.kind} for Telephone")
        self._send(self.phone, message, seq)
        self.phone._settle(True)

    def _to_asker(self, reply):
        asker = self.pending.pop((reply.seq, reply.code), None)
        if asker is None:
            raise GuestError(f"Telephone answers {reply.code} {reply.seq}, which was not asked")
        p = self.av.process
        data = p.alloc(len(reply.data)) if reply.data else 0
        try:
            if data:
                p.put(data, reply.data)
            self._server._slot(
                14, reply.status, reply.code, reply.seq, reply.arg, len(reply.data), data, *asker
            )
            p.run()
        finally:
            if data:
                p.free(data)
