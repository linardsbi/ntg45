"""SH-4 process backend for the offline System screen probe.

One private QEMU per CE process. QEMU executes instructions, the existing
Process scheduler handles service stops, and scanout reads graphics lists
from the same sparse RAM. There is no CE kernel in this test.
"""

import ctypes as c
import socket
import struct

from machine import GuestError
from qemu_guest import Guest, REGS

SIZE = 1 << 31
EXCEPTION = 0x100  # VBR is zero in this process model.


class Backend(Guest):
    """The vm_* calls that Process uses, with one instance per machine.VM."""

    def __init__(self):
        super().__init__("qemu-process", "none", SIZE, "-icount", "shift=0")
        self.steps = self.error = 0
        self.locks = {}

    def vm_new(self):
        try:
            # Switch out of the reset register bank before the first thread.
            self._ok("G" + bytes(REGS.size).hex())
            self.breakpoint(EXCEPTION)
        except BaseException:
            self.close()
            raise
        return 1  # opaque live handle used by VM.close

    def vm_free(self, _):
        self.close()

    def vm_stop(self, _, addr, on):
        self.breakpoint(addr, on)
        return 0

    def vm_go(self, _, r, end):
        # Yield at the first service boundary after a scheduling quantum.
        if self.steps >= end:
            return 5
        if r[16] in self.stops:
            return 0
        # The SH-4 stub orders GBR, VBR, MACH, MACL, SR after PC and PR.
        # qemu_cpu.c uses the last 16 slots for the inactive floating point bank.
        data = REGS.pack(*r[:18], r[19], 0, r[20], r[21], r[18], *r[22:40], 0, 0, *r[40:56])
        self._ok("G" + data.hex())
        try:
            g = self.resume()
        except socket.timeout as exc:
            raise GuestError(f"QEMU did not reach a service from {r[16]:08x}") from exc
        self.steps = g[41] | g[42] << 32
        if g[16] == EXCEPTION:
            raise GuestError(f"SH-4 exception at {g[19]:08x}, PR {g[17]:08x}")
        r[:18] = g[:18]
        r[18:22] = g[22], g[18], g[20], g[21]
        r[22:40] = g[23:41]
        r[40:56] = g[43:59]
        return 0

    def vm_steps(self, _):
        return self.steps

    def vm_map(self, _, addr, n, flags, data):
        # Flat writable RAM. The probe checks executable sections against the DVD.
        if not 0 <= addr <= SIZE - n:
            return 6
        if data is not None:
            self.mem[addr : addr + n] = data
        return 0

    def vm_seed(self, _, addr, n, flags, length, token, fill):
        # Both processes see every page, so populate seeded sections before executing.
        if not 0 < length <= n or not 0 <= addr <= SIZE - n:
            return 6
        for a in range(addr, addr + length, 4096):
            if not fill(token, a, c.addressof(c.c_char.from_buffer(self.mem, a))):
                return 6
        return 0

    def vm_io(self, _, addr, buf, n, write):
        if not 0 <= addr <= SIZE - n:
            return 2
        if write:
            self.mem[addr : addr + n] = c.string_at(buf, n)
        else:
            c.memmove(buf, self.mem[addr : addr + n], n)
        return 0

    def vm_enter(self, _, tid, now, kdata, tls, pid):
        struct.pack_into("<I", self.mem, kdata, tls)
        struct.pack_into("<II", self.mem, kdata + 8, tid, pid)
        return 0

    def vm_error(self, _):
        return self.error

    def vm_set_error(self, _, value):
        self.error = value

    # Leave all service breakpoints with Process's Python handlers, including
    # those normally accelerated inside the Mac interpreter.
    def vm_native(self, *args):
        return 0

    vm_hits = vm_ctype = vm_native

    def vm_lock(self, _, addr, tid):
        owner, depth = self.locks.get(addr, (tid, 0))
        if owner != tid:
            return 0
        self.locks[addr] = tid, depth + 1
        return 1

    def vm_unlock(self, _, addr, tid):
        owner, depth = self.locks.get(addr, (None, 0))
        if owner != tid:
            return 0
        if depth == 1:
            del self.locks[addr]
        else:
            self.locks[addr] = tid, depth - 1
        return 1

    def vm_forget_lock(self, _, addr):
        return int(self.locks.pop(addr, None) is not None)
