"""HMI Manager's display: its overlay plane and the window transitions of its driver.

Besides the usual submissions the driver captures the layers below into an offscreen target,
shows that capture with a separate flip, and once hides the boot loader's layer. Only what was
observed on ECE 13/22.00 is served: a capture that contributes nothing, so it comes out
transparent. On a language switch the driver paints a separate plane without displaying it.
Any other source, alpha plane, weight, layer or packet fails.

Before each capture the guest reads register 0x1a8 and takes the low byte as the capture's
weight. The boot's register write clears it, and showing HMI Manager's layer in mode 1 leaves
0x700 there, as the DVD's DTD.dll does, so the weight it reads is zero.
"""

import struct
from collections import Counter

import scanout as s
from dtd import MASK, OWN_LAYER, PITCH, PLANE, TARGET, capture, require
from unit import ALPHA, BASE, LIST_END, SIZE, SUBMIT, Screen

ALPHA_TARGET = MASK - PLANE
LANGUAGE_TARGET = BASE + 0x46A000
STARTS = (0, BASE + 0x400)
# A submission names eight layers of ten words each.
UNUSED = (0, 0, 0, 0, 0, -1, 0, 0, 0, -1)
SHOWN = (0, 1, 0, 0, 0, 1, 255, 1, 1, -1)
LOADER_OFF = (-1,) + UNUSED[1:]
SET_REGISTERS = 0x80000008  # a count, then (register, value, mask) triplets
WEIGHT_REGISTER = 0x1A8  # the register belongs to HMI Manager's layer


class Overlay(Screen):
    """The frame is HMI Manager's plane, shown above every program."""

    def __init__(self):
        super().__init__()
        self.transitions = Counter()  # ordinary pairs, captures, flips and so on
        self.weight_register = None
        self._alpha = False  # an alpha list waits for its colour list
        self._targets = set()
        self._offscreen = None
        self._captured = self._under = None  # the capture, and the frame it was taken over

    def set_registers(self, process, ib, il):
        count = process.u32(ib)
        require(count <= 64 and il == 4 + 12 * count, "register list")
        for register, value, mask in struct.iter_unpack("<3I", process.read(ib + 4, il - 4)):
            if register == WEIGHT_REGISTER:
                require((value, mask) == (0, 0xFFFFFFFF), "weight register reset")
                self.weight_register = value

    def read_weight_register(self):
        require(self.weight_register == 0x700 and self._captured is None, "weight read")
        self.transitions["read"] += 1
        return self.weight_register

    def _show_layers(self, layers):
        row = layers[OWN_LAYER]
        require(self.weight_register is not None and row[5] == 1, "layer mode")
        self.weight_register = 0x700  # what mode 1 writes, after the driver's mask

    def __call__(self, process, code, ib, il):
        start, target, pitch, mode, reserved = struct.unpack("<5I", process.read(ib, 20))
        require(start in STARTS, "list start")
        if code == ALPHA:
            require(start and self._captured is None and not self._alpha, "alpha order")
            require(
                (il, target, pitch, mode, reserved) == (20, ALPHA_TARGET, PITCH, 1, 0), "alpha"
            )
            self._targets.add(target)
            self._alpha = True
        else:
            require((code, il, mode, reserved) == (SUBMIT, 340, 0, 0), "submission")
            table = struct.iter_unpack("<10i", process.read(ib + 20, 320))
            layers = {i: row for i, row in enumerate(table) if row != UNUSED}
            if not start:
                require(not (target or pitch or self._alpha), "window operation")
                if layers == {5: LOADER_OFF}:
                    require(not self.transitions["loader"] and self._captured is None, "loader")
                    self.transitions["loader"] += 1
                else:
                    self._flip(layers)
                return
            if target == LANGUAGE_TARGET:
                # These lists include blits and glyphs. They must not touch the live plane.
                require(
                    pitch == PITCH and not layers and not self._alpha and self._captured is None,
                    "language plane",
                )
                if self._offscreen is None:
                    self._offscreen = s.Scanout()
                self._offscreen.submit(process.read, BASE, SIZE, start, LIST_END)
                self.transitions["offscreen"] += 1
                return
            require((target, pitch) == (TARGET, PITCH) and self._captured is None, "target")
            self._targets.add(target)
            if not self._alpha:
                return self._take(process, start, layers)
            require(layers in ({1: SHOWN}, {1: (1,) + SHOWN[1:]}), "layers")
            self._show_layers(layers)
            self._alpha = False
            self.transitions["pair"] += 1
        super().__call__(process, code, ib, il)

    def _take(self, process, start, layers):
        require(not layers and not self._targets & {BASE, MASK}, "capture source")
        self._under = self.frame
        planes = process.read(BASE, 2 * PLANE), process.read(MASK, PLANE)
        self._captured = capture(self.scan, *planes, start)
        self.transitions["capture"] += 1

    def _flip(self, layers):
        require(layers == {1: SHOWN} and self._captured is not None, "flip")
        require(self.frame is self._under, "drawn between capture and flip")
        self._show_layers(layers)
        self.transitions["changed"] += self.frame != self._captured
        self.frame, self._captured, self._under = self._captured, None, None
        self.transitions["flip"] += 1
