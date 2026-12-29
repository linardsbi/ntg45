"""Equipment attached to the HU45 SUB serial port. No access to guest memory or CE."""

import struct
from datetime import datetime
from time import monotonic

from amplifier import Amplifier
from av_sources import AUX, BT_AUDIO, DISC, RADIO, USB, Devices
from machine import GuestError
from tuner import SOUND_CHANGED, Tuner

# The subprocessor reports display readiness to HMI Manager and AVUnit.
READY = ((0x8585, bytes((0, 3))), (0x8585, bytes((1, 3))))


def packet(code, token, data):
    if len(data) > 250:
        raise GuestError("Subprocessor report exceeds the serial frame")
    frame = struct.pack(">BBHB", 2, len(data) + 5, code, token) + data + b"\x03"
    return frame + bytes((sum(frame[1:]) & 255,))


class Sub:
    def __init__(self, *, logic7=None):
        self.input = bytearray()
        self.av = Devices(
            Tuner(), Amplifier(logic7=logic7), (RADIO, AUX, DISC, BT_AUDIO, USB), cards=True
        )
        self.started = self.active = False
        self.token = 0
        self.dial = None
        self.clock_due = None
        self.shutdown_ack = self.power_off = False
        self.navigation_active = False
        self.navigation_attenuation = 30
        self._duck = 0

    @property
    def navigation_gain(self):
        """Program gain while the local amplifier mixes the navigation prompt."""
        # DlAudio 0x78770 uses signed 12-bit coefficients at 0x45f0.
        # Relative to the dry coefficient of -2048, the ratio stays positive.
        return int(2048 * 10 ** (-self._duck / 40)) / 2048

    @property
    def station(self):
        if self.active and self.av.active == RADIO:
            return self.av.tuner.station
        return None

    def tick(self, wire):
        if self.clock_due is not None and monotonic() >= self.clock_due:
            # ECE expects binary local time. Re-sample instead of advancing
            # from an assumed CPU rate. The reporting interval is estimated.
            t = datetime.now()
            data = bytes((t.year - 2000, t.month, t.day, t.hour, t.minute, t.second, 3))
            wire.sendall(packet(0xB382, self.clock_token, data))
            self.clock_due = monotonic() + 10

    def shutdown(self, wire):
        # HMI Manager asks the other applications to save before power-off.
        self.clock_due = None
        wire.sendall(packet(0x8185, self.token, b""))

    def press(self, wire, key):
        for edge in (key, 0):
            wire.sendall(packet(0x0181, self.token, bytes((edge,))))

    def turn(self, wire, delta):
        # E2 carries an absolute position and the range's sequence number.
        # The guest programs a different range for each menu and for zoom.
        if self.dial is None:
            return
        limit, current, sequence = self.dial
        position = min(limit, max(0, current + delta))
        if position != current:
            self.dial = limit, position, sequence
            data = struct.pack("<BHB", 0xE2, position, sequence)
            wire.sendall(packet(0x0181, self.token, data))

    def receive(self, wire):
        data = wire.recv(4096)
        if not data:
            raise GuestError("SUB serial link closed")
        self.input.extend(data)
        while len(self.input) >= 2 and len(self.input) >= self.input[1] + 2:
            n = self.input[1] + 2
            frame = bytes(self.input[:n])
            del self.input[:n]
            if n < 7 or frame[0] != 2 or frame[-2] != 3 or sum(frame[1:-1]) & 255 != frame[-1]:
                raise GuestError("Bad SUB serial frame")
            code, token = struct.unpack_from(">HB", frame, 2)
            if code == 0x0101:
                # The IPC device shares this host wire, but has its own token.
                if n == 13 and frame[5] == 2:
                    self.dial = struct.unpack_from("<HHB", frame, 6)
                continue
            self.token = token
            events = self.command(code, frame[5:-2])
            for event, body in events:
                wire.sendall(packet(event, self.token, body))

    def command(self, code, data):
        if code == 0x0301 and len(data) == 18:
            # DlAudio 0x80910 returns the playback status with its reserved byte cleared.
            # NEventWatcher 0xa94d0 completes the pending operation by serial token.
            return [(0x0382, data[:1] + bytes(1) + data[2:])]
        if code == 0x9504 and len(data) in (4, 6):
            # DlAudio 0x3bf28 and 0x3c2f4. Route 1 can play without ducking.
            self.navigation_active = bool(data[2] & 1)
            if self.navigation_active and data[2] & 0x40:
                delta = self.navigation_attenuation + 9 - self.av.amplifier.attenuation
                self._duck = max(self._duck, min(170, 2 * delta))
            else:
                self._duck = 0
            # DlAudio 0x34af8 filters the six route flags before 0x34a6c reports
            # them. HMIManager 0xa5406 compares all six with the pending request.
            masks = (5, 5, 0x75, 0xD5, 0x45, 0x45)
            flags = bytearray(b & mask for b, mask in zip(data.ljust(6, b"\0"), masks))
            if flags[3] & 0xD0 not in (0x50, 0x90):
                flags[3] &= ~0xD0
            return [(0x9584, bytes(flags))]
        # V3.13 asks the subprocessor for download status at 0x80012860.
        # Simulate an idle subprocessor on power-up.
        if code == 0x8201 and not data and not self.started:
            return [(0x8281, bytes(1))]
        # End the SUB sensor history with zero records. NEventWatcher
        # starts SRD1: live sampling on receipt of the final 0x028e.
        if code == 0x0206 and len(data) == 2:
            return [(0x028E, bytes(3)), (0x028F, bytes(3))]
        # Wait for the AV ready indication. The earlier 0x8104 can precede
        # opening the receiver's guest message queue.
        if code == 0x8504 and not self.started:
            self.started = True
            return READY
        if code == 0x8503 and self.started and not self.active:
            self.active = True
            self.clock_token = self.token
            self.clock_due = monotonic()
            tuner = self.av.tuner
            sound = SOUND_CHANGED, bytes((1, tuner.band, 0, 0, 0, 0))
            return [
                (0x8189, bytes((0, 0, 0, 1, self.av.amplifier.logic7 is not None)) + bytes(8)),
                tuner.state(),
                sound,
                *tuner.snapshot(),
                *READY,
                (0xA181, bytes((2, 3))),  # controller ready, HMI enables CceLib
            ]
        if code == 0x8106 and not data:
            self.shutdown_ack = True
        if code == 0x8107 and not data and self.shutdown_ack:
            self.power_off = True
        handler = self.av.commands.get((code, len(data)))
        if not self.active or handler is None:
            return []
        try:
            events = handler(data)
        except GuestError as e:
            print(f"SUB ignored {code:#06x}: {e}", flush=True)
            return []
        if self.av.report_due:
            self.av.report_due = False
            events.append(self.av.amplifier.report(self.av.boost))
        return events
