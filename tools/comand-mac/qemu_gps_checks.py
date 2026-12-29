"""Follow the guest SiRF driver from PLL lock to a GPS record on disposable storage."""

import os
import struct
import sys
from pathlib import Path

import ce
from machine import GuestError
from qemu_boot import REBOOT, board, drives, reach


def check(iso):
    image = ce.load(iso)
    with drives(image, None) as (args, _), board(image, False, args) as (guest, region):
        reach(guest, 0xC079C168, "GPS clock locked")
        if reach(guest, 0xC0773334, "SiRF tracker start returned")[0]:
            raise GuestError("SiRF tracker startup failed")
        reach(guest, 0x9370D27C, "GPS interrupt dispatched to SYSINTR 22")
        reach(guest, 0xC0776F10, "SiRF tracker worker")
        guest.breakpoint(0xC0772C0C)  # Stop before the first record indicates recovery.
        guest.debug.settimeout(45)
        guest.breakpoint(REBOOT)
        position = os.getenv("HU45_GPS_POSITION")
        if os.getenv("HU45_TEST_ACQUIRE") == "1":
            position = "0,20"
        if position:
            latitude, longitude = map(float, position.split(","))
            channel = reach(guest, 0xC0778D48, "Channel acquisition")[4]
            index = int.from_bytes(guest.read(channel + 68, 4), "little")
            # The second consistent handover sets state 4 and records
            # time of week in 20 ms units.
            guest.debug.settimeout(180)
            sync = reach(guest, 0xC0777E88, "Consecutive GPS handover words")
            elapsed = int.from_bytes(guest.read(sync[8] + 72, 4), "little")
            if guest.read(sync[10], 2) != b"\x04\0" or not 8_100_000 <= elapsed < 8_100_300:
                raise GuestError("Unexpected GPS subframe time or synchronization state")
            reach(guest, 0xC0777076, "Next tracking cycle")
            base = channel - index * 416
            for i in range(12):
                state = guest.read(base + i * 416, 206)
                ticks = int.from_bytes(state[72:76], "little")
                if state[204] != 7 or not state[108] & 8 or ticks != elapsed + 5:
                    raise GuestError(f"Channel {i} did not maintain synchronized tracking")
            satellites = set()
            for _ in range(4):
                eph = reach(guest, 0xC07AEBDE, "New ephemeris")
                if eph[6:8] != (162000, 2451):
                    raise GuestError("Incorrect orbit epoch")
                satellites.add(eph[5])
                guest.step()
            if len(satellites) != 4:
                raise GuestError("Too few distinct satellite orbits")

        # A stock SH-4 FDIV translation caused a hot reboot two seconds
        # after first lock. Require successive GPS epochs beyond that point.
        epochs = set()
        for _ in range(15):
            read = reach(guest, region.module("gps.dll").address("GPS_Read"), "GPS_Read")
            done = reach(guest, 0xC079994E, "GPS_Read return")
            if read[6] != 164 or done[0] != 164:
                raise GuestError("Incomplete GPS record")
            record = guest.read(read[5], 164)
            if not position:
                if record[10] == 2:
                    raise GuestError("Unexpected GPS time lock without observations")
                print("Verified a complete 164-byte GPS read without time lock")
                return
            if record[10] == 2 and record[37] >= 4:
                lat, lon = struct.unpack_from("<ii", record, 12)
                if abs(lat / 3600000 - latitude) > 0.003 or abs(lon / 3600000 - longitude) > 0.003:
                    raise GuestError("Position differs from the synthetic receiver")
                epochs.add(record[7:10])
                if len(epochs) == 5:
                    print(f"Verified five GPS epochs, last using {record[37]} satellites")
                    return
            elif epochs:
                raise GuestError("GPS lock lost after first fix")
        raise GuestError("No sustained fix after ephemeris reception")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
