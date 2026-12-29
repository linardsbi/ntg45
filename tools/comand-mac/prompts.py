"""Resolve favourite shortcuts and display requests using the original ECE 13/22 HMI Manager."""

from struct import unpack

from machine import GuestError
from menu import quiet
from widgets import DialogVM, Panel, Row


class HMI(DialogVM):
    def __init__(self, resources):
        super().__init__(resources, "hmi", "hmimanager.exe")
        self.buf = self.alloc(32)
        self.dialog = self.alloc(256)
        self.buttons = self._handles[self._list(self.dialog, 0)]
        self.request = self.message = None

        # OpeManagerGarnet and its registered interfaces. The timer never
        # expires because a local receiver always replies synchronously.
        self.ops, self.agent, self.event = self.alloc(512), self.alloc(128), self.alloc(96)
        self.put32(self.ops, 0x263A74)
        self.put16(self.ops + 348, 26)
        self.put32(self.agent + 36, self.ops)
        action = self._device({14: self._action})
        self.put32(self.ops + 8, self._device({53: lambda *_: action}))
        self.put32(self.ops + 184, self._device({2: quiet, 4: quiet}))
        self.put32(self.ops + 196, self._device({41: self._screen}))
        self.put32(self.ops + 200, self._device({69: lambda *_: 1, 98: lambda *_: self.assigned}))

    def _device(self, methods):
        obj = self.alloc(64)
        self.put32(obj, self.table(methods, "favourite"))
        return obj

    def _action(self, _, tag, *args):
        self.put32(self.event + 64, self.args(5)[4])
        self.put32(self.event + 68, tag)
        return 0

    def _screen(self, _, route, *args):
        self.route = route
        return 0

    def favourite(self, assigned):
        self.assigned = assigned
        self.route = None
        self.put(self.event, bytes(96))
        # Favourite key release, then the original HMI agent's event loop.
        self.invoke(0x87BF4, self.ops, 56)
        if self.u32(self.event + 68):
            self.invoke(0x1A530, self.agent, self.event)
        return self.u32(self.event + 64), self.route

    def show(self, request):
        out = self.buf
        self.put(out, bytes(32))
        if not self.invoke(
            0xBDB18, request, out, out + 4, out + 12, out + 16, out + 20, out + 24, out + 28
        ):
            raise GuestError(f"unknown HMI display request {request:#x}")
        _, self.message, _, _, style, _, default, _ = unpack("<8I", self.read(out, 32))
        self.request = request
        # UI_HMITelopDialogNR204 builds the buttons and selects the default.
        # A timed notification has no buttons. Keep it until acknowledged.
        self._size(self.buttons.address, 0)
        self.buttons.cursor = 0
        self.invoke(0xC16B8, self.dialog, self.invoke(0xBDBF0, style), default)

    @property
    def panel(self):
        rows = self.rows(self.buttons) or (Row(self.resources.text("hmi", 47)),)
        return Panel(
            rows,
            self.buttons.cursor,
            self.resources.text("hmi", self.message),
            style="notice",
            width=650,
        )

    def move(self, delta):
        self.buttons.select(self.panel.rows, delta)

    def answer(self, index):
        request = self.request
        self.message = self.request = None
        return request, 9 if index == 0 or self.buttons.count <= 1 else 10
