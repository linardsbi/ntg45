"""Walk Navigation on the full ECE board through the normal controller, without a window or sound."""

import argparse
import struct
import tempfile
import zlib
from pathlib import Path
from time import monotonic

from location import Position
from machine import GuestError
from qemu_boot import trace
from qemu_maps import Maps
from qemu_panel import Panel, startup_notice
from qemu_sub import packet

# Stable pixels below the clock on ECE 13/22.00. Check the focus and MBX
# compass on their own layer, the road, river and route on the final scanout.
ENTER, TURN_LEFT, TURN_RIGHT, UP, DOWN, LEFT, CLOSE, DRIVE = 1, 7, 8, 16, 17, 18, -1, -2
ROUTE_BLUE = bytes.fromhex("002098ff")
TOUR = (
    ("FM", 0x01C5E9D8, UP),
    ("Audio tab", 0xBDE18756, LEFT),
    ("Navi tab", 0x1966F12C, ENTER),
    ("Rīga", 0x972DFC6A, ENTER, "map"),
    ("Destination", 0xD2040A97, UP, "footer"),
    ("Full screen", 0x5F8A5BDB, UP, "full"),
    ("Navi", 0xE4D31D4D, ENTER),
    ("Route settings", 0x83C8A8EC, DOWN),
    ("Map settings", 0x91A0FD43, ENTER),
    ("Map orientation", 0x1ED05D39, DOWN),
    ("POI symbols", 0xC44D4BBE, DOWN),
    ("Text information", 0x6B150893, DOWN),
    ("Topographic map", 0xE542384A, DOWN),
    ("Motorway information", 0xB1A8D8EA, DOWN),
    ("City", 0x097E66B3, DOWN),
    ("Next intersecting street", 0xBFF97E7F, DOWN),
    ("Compass on map", 0x20F61976, ENTER),
    ("Never", 0x6CB37329, DOWN),
    ("When off-road", 0x6D416635, DOWN),
    ("When route guidance inactive", 0x3C12E9A3, ENTER),
    ("Compass over Rīga", 0xC3C73FC8, TURN_LEFT, "map"),
    ("200 m", 0x91CFECA0, ENTER, "zoom"),
    ("Destination", 0xD2040A97, ENTER, "footer"),
    ("Address entry", 0x65D33254, ENTER, "address"),
    ("Latvia", 0x9A23B9A1, ENTER),
    ("Town keyboard", 0x6FF69086, UP),
    ("Ābari", 0x382FAB52, TURN_RIGHT),
    ("Abavas pagasts", 0x305E6E30, TURN_RIGHT),
    ("Abavnieki", 0xDB70D2B5, ENTER),
    ("Street", 0x330EB1B8, TURN_RIGHT),
    ("Start", 0xD3510ABC, ENTER),
    ("71 km off-road guidance with route line", 0x212175B5, DRIVE, "route"),
)


def region(frame, x, y, width, height):
    return b"".join(
        frame[p : p + width * 4]
        for p in range(y * 3200 + x * 4, (y + height) * 3200 + x * 4, 3200)
    )


def visible(panel, expected, area="menu"):
    if area == "footer":
        return zlib.crc32(memoryview(panel.frame)[3200 * 417 : 3200 * 477]) == expected
    if area == "full":
        return zlib.crc32(region(panel.frame, 410, 360, 380, 51)) == expected
    if area == "address":
        # The opaque address menu must cover the compass underneath.
        return zlib.crc32(region(panel.frame, 368, 3, 400, 407)) == expected
    if area == "route":
        # Ignore ETA. The distance appears before the calculated blue line.
        return (
            zlib.crc32(region(panel.frame, 410, 115, 390, 60)) == expected
            and region(panel.frame, 0, 65, 400, 344).count(ROUTE_BLUE) > 2000
        )
    menu = memoryview(panel.menu)[3200 * 63 : 3200 * 477]
    if area in ("map", "zoom"):
        # Compare the RGB of the compass and scale independently from the
        # DU's alpha tags. The final image below exercises the compositing.
        menu = bytearray(menu)
        menu[3::4] = b"\xff" * (len(menu) // 4)
    if zlib.crc32(menu) != expected:
        return False
    if area == "menu":
        return True
    # The receiver can settle a few pixels apart. At 200 m the Daugava
    # occupies more of the view and individual building footprints appear.
    field = panel.frame[3200 * 65 : 3200 * 409]
    water = field.count(bytes.fromhex("6888b8ff"))
    if area == "zoom":
        return water > 23000 and field.count(bytes.fromhex("c8c8c8ff")) > 18000
    return 9000 < water < 20000 and field.count(bytes.fromhex("a098a0ff")) > 100000


def voice_counts(log):
    """Look for dual mono, refills, a silent tail and the guest's own DMA stop."""
    expected = []
    blocks = active = last = 0
    with log.open() as stream:
        for line in stream:
            if line == "SSI0 stopped\n":
                if blocks:
                    expected.append((blocks * 1024, active, not last))
                blocks = active = 0
            elif line.startswith("SSI0 bank=") and line.endswith("\n"):
                counts = {k: int(v) for k, v in (part.split("=") for part in line.split()[1:])}
                if (
                    counts["bank"] != blocks % 2
                    or counts["rate"] != 22050
                    or counts["pairs"] != 1024
                    or counts["unequal"]
                ):
                    raise GuestError("Unexpected navigation voice DMA counters")
                blocks += 1
                last = counts["nonzero"]
                active += last
    return expected, blocks


def check(iso, root, folder, *, reset=False):
    remaining = list(TOUR)
    maps = Maps(root)
    inflate = maps.inflate
    loaded = None
    finished = False
    received = []

    def prompt(samples):
        if not isinstance(samples, bytes) or not samples or len(samples) % 4096:
            raise GuestError("Expected complete SSI0 DMA blocks")
        active = 0
        for left, right in struct.iter_unpack("<hh", samples):
            if left != right:
                raise GuestError("Unexpected stereo difference in a mono prompt")
            active += left != 0
        if not received:
            from qemu_usb_checks import check_amplifier

            check_amplifier(samples, voice=True)
        received.append((len(samples) // 4, active, not any(samples[-4096:])))

    def track(path, size):
        nonlocal loaded
        data = inflate(path, size)
        # Defer the controller press until the guest has opened the map
        # application database. This can take minutes on a fresh volume.
        if path.name == "CITN_AVL.000" and loaded is None:
            loaded = monotonic()
        return data

    maps.inflate = track

    class Walk(Panel):
        ready = None
        bridge = previous = None
        reports = moved = 0
        distance = road = turn = None

        def __init__(self, folder, window):
            super().__init__(folder, False)

        def io(self, guest, packet):
            guest.voice = prompt
            self.guest = guest
            if not super().io(guest, packet):
                return False
            if self.bridge is not None:
                row = self.bridge_row()
                if row is not None:
                    self.moved = max(self.moved, row - self.bridge)
                self.guidance()
                return True
            # The DVD drive can report unavailable while the map disk is
            # still loading. Acknowledge only the finished startup notice.
            if remaining[0] in TOUR[:3] and startup_notice(self.menu):
                notice = zlib.crc32(memoryview(self.menu)[3200 * 63 : 3200 * 477])
                remaining.insert(0, ("Startup notice", notice, ENTER))
            _, expected, _, *area = remaining[0]
            self.ready = monotonic() + 1.2 if visible(self, expected, *area) else None
            return True

        def bridge_row(self):
            # The route crosses the Daugava and exits at the left edge.
            for y in range(63, 417):
                if self.frame[y * 3200 : y * 3200 + 4] == ROUTE_BLUE:
                    return y
            return None

        def guidance(self):
            # The blue route can enter the full-width map several flips after
            # the distance. The lane arrows then replace the entire footer.
            if not self.road:
                footer = zlib.crc32(region(self.frame, 155, 417, 207, 60))
                self.distance = {0xACC73B6D: 80, 0x418F1EEE: 81}.get(footer, self.distance)
                if self.distance and region(self.frame, 0, 63, 400, 354).count(ROUTE_BLUE) > 1000:
                    self.road = self.distance
                    print(f"Verified {self.road} km road route after map matching", flush=True)
            if self.road and not self.turn:
                view = zlib.crc32(region(self.frame, 410, 70, 380, 345))
                if view == 0x7C97C385:
                    self.turn = "U-turn"
                    print("Verified U-turn instruction", flush=True)

        def drive(self):
            nonlocal finished
            # Follow SRD1:'s read pointer, which advances once per five
            # 20 ms samples. Feed the SUB at guest speed, never host time.
            read = struct.unpack_from("<I", self.guest.mem, 0x247004)[0]
            if read == self.previous:
                return 0
            self.previous = read
            # Each leg starts with one second at rest and ends with two.
            # Drive 32 s to the junction, wait for the matched route, then
            # go straight for 23 s past the turn so CE has to recalculate.
            if self.reports == 350 and not self.road:
                return 0
            if self.reports == 610:
                if not self.turn:
                    return 0
                expected, pending = voice_counts(log)
                finished = not pending and len(received) >= len(expected)
                return CLOSE if finished else 0
            pulses = 8 if 10 <= self.reports < 330 or 360 <= self.reports < 590 else 0
            wheels = struct.pack("<BB20h", 0x3F, 0, *([pulses] * 20))
            self.guest.wire.sendall(packet(0x0285, self.guest.sub.token, wheels))
            self.reports += 1
            if self.reports == 350:
                if self.moved < 25:
                    raise GuestError("No northward progress after wheel samples")
                print(f"Verified motion, the bridge moved {self.moved} pixels", flush=True)
            return 0

        def poll(self):
            if self.bridge is not None:
                return self.drive()
            if self.ready is None or monotonic() < self.ready:
                return 0
            if remaining[0] == TOUR[2] and (loaded is None or monotonic() - loaded < 3):
                return 0
            self.ready = None
            label, _, key, *_ = remaining.pop(0)
            print(f"Verified {label}", flush=True)
            if key == DRIVE:
                self.bridge = self.bridge_row()
                if self.bridge is None:
                    raise GuestError("Expected route over the Daugava")
                return 0
            return key

    # Synthetic test fix near the east bank of the Daugava, chosen so the
    # wheels take it onto the route. Never query Core Location in a test.
    position = Position(86756688, 205020000, None, None)
    with tempfile.TemporaryDirectory() as temp:
        log = Path(temp) / "board.log"
        trace(
            iso, False, 1800, folder, True, panel_type=Walk,
            maps=maps, position=position, board_log=log, reset=reset,
        )
        if remaining:
            raise GuestError(f"Stopped before {remaining[0][0]}")
        if not finished:
            raise GuestError("No complete road route and turn instruction after the drive")
        expected, pending = voice_counts(log)
        if expected != received:
            raise GuestError(f"SSI0 DMA counts {expected} differ from received prompts {received}")
        if pending or not any(active > 2048 and silent for _, active, silent in received):
            raise GuestError("Expected complete SSI0 voice prompt followed by a stop")
        pairs = sum(n for n, _, _ in received)
        print(f"Verified SSI0 at 22,050 Hz, {pairs:,} pairs, {len(received)} complete prompts", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument("--maps", type=Path, required=True)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--reset", action="store_true", help="start at the V3.13 reset vector")
    args = parser.parse_args()
    check(args.iso, args.maps, args.capture, reset=args.reset)
