"""A program that types with CarConditioner's keyboard, as PIM and Browser do.

The keyboard belongs to CarConditioner. The program only hands its messages over and takes the
answers, so whoever owns both processes relays between them:

- `keyboard_request`: the program asked for the keyboard. Forward `payload` unchanged; its first
  six bytes are the observer the answers go back to.
- `keyboard_event(code, info, payload)`: a CarConditioner keyboard notification (code 123).
- `refresh`: a request the program waits on until `refreshed()`.
- `close_requested`: it asked to close the keyboard. After its notices have been answered, close
  it and call `finish(origin, data)` with CarConditioner's answer.
- It also sends commands about its field on to the keyboard (`FORWARDED`).

`on_ask(kind, message)` is called for each of them, `kind` being "keyboard", "refresh", "close"
or "forward".
"""

import struct

from ipi import NOTIFY, REQUEST
from machine import GuestError
from notices import NoticeClient

# Commands to and from the program.
OPEN_KEYBOARD, REFRESH, CLOSE_KEYBOARD = 0xA17, 0x60000001, 0xA18
FORWARDED = (12, 13, 14)  # the field tells the keyboard what it takes
FIELD = struct.Struct("<IH")  # an observer: process id and proxy


class KeyboardClient(NoticeClient):
    keyboard_request = refresh = on_ask = None
    close_requested = False

    def _peers(self):
        super()._peers()
        self.peer.handlers[OPEN_KEYBOARD, None] = self._ask_keyboard
        self.peer.handlers[REQUEST, REFRESH] = self._ask_refresh
        self.peer.handlers[CLOSE_KEYBOARD, None] = self._ask_close
        for code in FORWARDED:
            self.peer.handlers[NOTIFY, code] = lambda message: self._ask("forward", message)

    def _ask(self, kind, message):
        if self.on_ask:
            self.on_ask(kind, message)

    def _ask_keyboard(self, message):
        if len(message.payload) < FIELD.size:
            raise GuestError("keyboard request is cut short")
        self.keyboard_request, self.close_requested = message, False
        self._ask("keyboard", message)

    def _ask_refresh(self, message):
        self.refresh = message
        self._ask("refresh", message)
        return False  # acknowledged by `refreshed`, once the keyboard has changed

    def _ask_close(self, message):
        self.close_requested = True
        self._ask("close", message)

    # --- answers from the keyboard ---

    def keyboard_event(self, code, info, payload=b""):
        self.command(code, payload, arg=info)
        self._settle(tick=True)

    def refreshed(self):
        if not self.refresh:
            raise GuestError("no refresh was asked for")
        message, self.refresh = self.refresh, None
        self.peer.acknowledge(message)
        self.process.run()
        self._settle(tick=True)

    def finish(self, origin, data):
        """End the keyboard, as HMI Manager's relay at 0xba02c does through ipi.dll."""
        p = self.process
        ipi = p.modules["ipi.dll"]
        info, source = p.alloc(64), p.alloc(len(data))
        try:
            p.put(source, data)
            p.call(ipi.address(137), info)
            try:
                p.call(ipi.address(1010), info, source)
                status = self.peer._slot(44, info, *FIELD.unpack(origin))
                if status:
                    raise GuestError(f"keyboard completion returned {status}")
            finally:
                p.call(ipi.address(399), info)
        finally:
            p.free(info)
            p.free(source)
        self.keyboard_request, self.close_requested = None, False
        p.run()
        self._settle(tick=True)
