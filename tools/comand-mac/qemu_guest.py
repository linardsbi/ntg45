"""Private GDB connection and shared volatile RAM for the two offline QEMU probes."""

import mmap
import os
import select
import socket
import struct
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
from time import monotonic

from machine import GuestError

OUTPUT = Path(__file__).resolve().parents[2] / "target" / "comand-mac"
REGS = struct.Struct("<59I")
MAX_PROMPT_BYTES = 30 * 22050 * 4


class Guest:
    def __init__(self, binary, machine, size, *extra, sub=None, position=None):
        self.stops = set()
        self.debug, peer = socket.socketpair()
        self.wire = self.events = self.display = self.pcm = None
        self.voice = self.ssi = None
        self._prompt = bytearray()
        self.sub = sub
        self.idle = None
        self.debug.settimeout(5)
        self.child = self.mem = None
        try:
            # Unlink the private RAM file as soon as both parties have mapped it.
            with peer, ExitStack() as stack, tempfile.NamedTemporaryFile() as ram:
                ram.truncate(size)
                self.mem = mmap.mmap(ram.fileno(), size)
                fds = [peer.fileno()]
                if sub:
                    self.wire, wire = socket.socketpair()
                    stack.enter_context(wire)
                    fds.append(wire.fileno())
                    extra = (*extra, "-chardev", f"socket,id=hu45-sub,fd={wire.fileno()}")
                    self.events, events = socket.socketpair()
                    stack.enter_context(events)
                    fds.append(events.fileno())
                    extra = (*extra, "-chardev", f"socket,id=hu45-panel,fd={events.fileno()}")
                args = [
                    OUTPUT / binary,
                    "-no-user-config",
                    "-nodefaults",
                    "-display",
                    "none",
                    "-nic",
                    "none",
                    "-monitor",
                    "none",
                    "-serial",
                    "none",
                    "-no-reboot",
                    "-M",
                    f"{machine},memory-backend=mem",
                    "-m",
                    f"{size >> 20}M",
                    "-object",
                    f"memory-backend-file,id=mem,size={size},mem-path={ram.name},share=on",
                    "-cpu",
                    "sh7785",
                    "-accel",
                    "tcg,thread=single",
                    *extra,
                    "-S",
                    "-chardev",
                    f"socket,id=dbg,fd={peer.fileno()}",
                    "-gdb",
                    "chardev:dbg",
                    "-qmp",
                    "stdio",
                ]
                env = None
                if position is not None:
                    env = os.environ.copy()
                    env["HU45_GPS_POSITION"] = (
                        f"{position.latitude / 3600000},{position.longitude / 3600000}"
                    )
                self.child = subprocess.Popen(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    pass_fds=fds,
                    env=env,
                )
                peer.close()
                self.registers()  # QEMU has mapped RAM and is paused.
        except BaseException:
            self.close()
            raise

    def close(self):
        self._prompt = None
        try:
            if self.events is not None:
                self.events.close()  # release any waiting DMA before asking QEMU to quit
            if self.child is not None:
                try:
                    self.child.communicate(
                        b'{"execute":"qmp_capabilities"}\n{"execute":"quit"}\n', timeout=3
                    )
                except subprocess.TimeoutExpired:
                    self.child.terminate()
                    self.child.wait(timeout=3)
        finally:
            self.debug.close()
            if self.wire is not None:
                self.wire.close()
            if self.mem is not None:
                self.mem.close()

    def _voice_packet(self, pairs, rate):
        if pairs > 1024 or rate != 22050:
            self._prompt = None
            raise GuestError("Invalid QEMU SSI0 block")
        if not pairs:  # wavedev2 stopped DMA. Only deliver complete prompts.
            samples, self._prompt = self._prompt, bytearray()
            if self.voice and samples:
                self.voice(bytes(samples))
            return
        samples = self.events.recv(pairs * 4, socket.MSG_WAITALL)
        if len(samples) != pairs * 4:
            self._prompt = None
            raise GuestError("Incomplete QEMU SSI0 block")
        if self.ssi:  # an app can exit before the wave driver's delayed stop
            self.ssi(samples)
        if self._prompt is not None:
            if self.voice and len(self._prompt) + len(samples) <= MAX_PROMPT_BYTES:
                self._prompt.extend(samples)
            else:
                self._prompt = None  # Discard until the next stop.

    def _scanout(self):
        data = self.events.recv(12, socket.MSG_WAITALL)
        if len(data) != 12:
            raise GuestError("Missing QEMU display event")
        packet = struct.unpack("<III", data)
        if packet[0] == 0xFFFFFFFD:
            self._voice_packet(*packet[1:])
            return
        if packet[0] == 0xFFFFFFFE:
            _, frames, rate = packet
            if not 0 < frames <= 2304 or rate != 44100:
                raise GuestError("Invalid QEMU McASP block")
            samples = self.events.recv(frames * 8, socket.MSG_WAITALL)
            if len(samples) != frames * 8:
                raise GuestError("Incomplete QEMU McASP block")
            if self.pcm:
                self.pcm(samples)
            return
        if packet[0] == 0xFFFFFFFF:
            from qemu_panel import render_scene

            _, words, commits = packet
            if not words or not commits or words + commits > 1 << 20:
                raise GuestError("Invalid QEMU MBX stream length")
            size = 0x684 + 4 * (words + commits)
            payload = self.events.recv(size, socket.MSG_WAITALL)
            if len(payload) != size:
                raise GuestError("Incomplete QEMU MBX stream")
            render_scene(self.mem, payload, words)
        elif self.display:
            self.display(packet)
        if packet[0]:
            self.events.sendall(b"+")  # done reading shared RAM

    def _request(self, command):
        """One GDB packet over a private socket. Only hex and stop replies are used."""
        data = command.encode("ascii")
        self.debug.sendall(b"$" + data + b"#%02x" % (sum(data) & 255))
        # AppKit must still respond to input while the guest is running,
        # even when the display driver has no new lists to submit.
        timeout = self.debug.gettimeout()
        end = monotonic() + timeout if timeout is not None else None
        reply = bytearray()
        while len(reply) < 5 or reply[-3] != ord("#"):
            if self.wire and command in ("c", "s"):
                while True:
                    self.sub.tick(self.wire)
                    if self.idle:
                        self.idle()
                    if end is not None and monotonic() >= end:
                        raise socket.timeout()
                    ready = select.select([self.debug, self.wire, self.events], [], [], 0.016)[0]
                    if self.wire in ready:
                        self.sub.receive(self.wire)
                    if self.events in ready:
                        self._scanout()
                    if self.debug in ready:
                        break
            part = self.debug.recv(4096)
            if not part or len(reply) > 4096:
                raise GuestError("Missing or oversized QEMU reply")
            reply.extend(part)
        body = reply[2:-3]
        if not reply.startswith(b"+$") or int(reply[-2:], 16) != sum(body) & 255:
            raise GuestError("Invalid QEMU packet")
        self.debug.sendall(b"+")
        return body

    def _ok(self, command):
        if self._request(command) != b"OK":
            raise GuestError(f"QEMU rejected {command[0]}")

    def breakpoint(self, addr, on=True):
        if (addr in self.stops) != bool(on):
            self._ok(f"{'Z' if on else 'z'}1,{addr:x},2")
            (self.stops.add if on else self.stops.remove)(addr)

    def registers(self):
        return REGS.unpack(bytes.fromhex(self._request("g").decode("ascii")))

    def resume(self):
        stop = self._request("c")
        if stop[:3] not in (b"T05", b"S05"):
            raise GuestError(f"Unexpected QEMU stop {stop[:3]!r}")
        g = self.registers()
        if g[16] not in self.stops:
            raise GuestError(f"Unexpected QEMU breakpoint at {g[16]:08x}")
        return g

    def read(self, address, length):
        data = self._request(f"m{address:x},{length:x}")
        if len(data) != 2 * length:
            raise GuestError(f"Cannot read guest memory at {address:#x}")
        return bytes.fromhex(data.decode("ascii"))

    def write_word(self, address, value):
        self._ok(f"M{address:x},4:" + struct.pack("<I", value).hex())

    def step(self):
        if self._request("s")[:3] not in (b"T05", b"S05"):
            raise GuestError("SH-4 single step failed")
