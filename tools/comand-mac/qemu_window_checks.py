"""Drive the whole-board VM through its own AppKit window, without global key events."""

import sys
import tempfile
import zlib
from contextlib import closing
from pathlib import Path
from time import monotonic
from unittest.mock import Mock

import qemu_boot
from mac_panel import host
from machine import GuestError
from qemu_panel import Panel, startup_notice
from receiver import Receiver

# CRC32s of the guest's stable menu pixels (rows 63..476) on ECE 13/22.00.
# Wait for the expected screen before sending the next physical keycode.
RIGHT, LEFT, UP, DOWN, RETURN, ESCAPE, CLOSE = 124, 123, 126, 125, 36, 53, -2
TOUR = (
    ("Atlanta", 0x01C5E9D8, RIGHT),
    ("Dallas", 0x5C4FF9AE, LEFT),
    ("Atlanta", 0x01C5E9D8, DOWN),
    ("Radio menu", 0xD83F575E, RIGHT),
    ("Presets", 0xEACEDE21, RIGHT),
    ("Sound", 0xDB50E17A, RETURN),
    ("Sound panel", 0x7EB63C19, RETURN),
    ("Bass", 0xE6659907, UP),
    ("Bass +1", 0x2E8D441B, UP),
    ("Bass +2", 0xC3FBE177, RETURN),
    ("Sound with bass +2", 0x72A11C63, ESCAPE),
    ("Sound closed", 0xDB50E17A, ESCAPE),
    ("Back to Atlanta", 0x01C5E9D8, UP),
    ("Audio tab", 0xBDE18756, RIGHT),
    ("Tel tab", 0xD2C7C5F2, RIGHT),
    ("Video tab", 0xA5C95D9A, RIGHT),
    ("System tab", 0xB9C60DF6, RETURN),
    # Compare only the footer on System. Its clock face changes every minute.
    ("Time", 0xA40F3F17, RETURN, "footer"),
    ("Time menu", 0x389D0B43, ESCAPE, "footer"),
    ("Time closed", 0xA40F3F17, LEFT, "footer"),
    ("Settings button", 0x95A97EB9, RETURN, "footer"),
    ("Settings", 0x4E5532FD, RETURN, "left"),
    ("Display", 0xA3FC159C, DOWN),
    ("Day design", 0x2249EF09, DOWN),
    ("Night design", 0x1490C650, RETURN),
    ("Night selected", 0x2C918B92, ESCAPE),
    ("Night settings", 0xE6A97D0B, ESCAPE, "left"),
    ("Night System", 0x96913C53, CLOSE, "footer"),
)


def check(iso, folder):
    remaining = list(TOUR)

    class Window(Panel):
        ready = None
        last = None
        retry = None
        notice = False

        def io(self, guest, packet):
            if not super().io(guest, packet):
                return False
            if not remaining:
                return True
            # A startup notice can consume a key on any of the tabs.
            # Retry it only if the previous selection actually reappears.
            menu = zlib.crc32(memoryview(self.frame)[3200 * 63 : 3200 * 477])
            self.notice = startup_notice(self.frame)
            if self.notice:
                self.retry = self.last
                self.ready = monotonic() + 0.6
                return True
            # If time arrived after opening System, focus can still be on
            # Settings. Move once to the now-enabled Time button.
            footer = zlib.crc32(memoryview(self.frame)[3200 * 417 : 3200 * 477])
            if remaining[0][0] == "Time" and footer == 0x95A97EB9:
                remaining.insert(0, ("System", footer, RIGHT, "footer"))
            # The guest can move focus to the current setting after
            # briefly highlighting Night as the submenu opens.
            if menu == 0x7BA7947B:
                if remaining[0][0] == "Night selected":
                    remaining.insert(0, self.last)
                if remaining[0][0] == "Night design":
                    remaining.insert(0, ("Automatic", menu, UP))

            def matches(step):
                _, expected, _, *area = step
                if area != ["left"]:
                    return expected == (footer if area == ["footer"] else menu)
                # The menu covers the left half. The clock behind it redraws
                # independently, including the right side of the footer.
                pixels = memoryview(self.frame)
                actual = 0
                for y in range(63, 477):
                    actual = zlib.crc32(pixels[3200 * y : 3200 * y + 1600], actual)
                return actual == expected

            self.ready = None
            if matches(remaining[0]):
                self.retry = None
                # Give the guest time to finish the transition while it is
                # running. The first flip can precede acceptance of input.
                self.ready = monotonic() + 0.6
            elif self.retry and matches(self.retry):
                self.ready = monotonic() + 1.2
            return True

        def poll(self):
            if self.ready is not None and monotonic() >= self.ready:
                self.ready = None
                if self.notice:
                    label, key = "Startup notice", RETURN
                elif self.retry:
                    label, _, key, *_ = self.retry
                    self.retry = None
                else:
                    self.last = remaining.pop(0)
                    label, _, key, *_ = self.last
                print(f"Verified {label}", flush=True)
                if not self.mac.mac_input(key, b"", 0, 0, 0):
                    raise GuestError(f"Window rejected input on {label}")
            return super().poll()

    # Exercise the receiver but never open a network stream or speakers.
    audio = Mock()
    audio.audio_state.return_value = 2

    restored = False

    class Restart(Panel):
        def io(self, guest, packet):
            nonlocal restored
            if super().io(guest, packet):
                # No input or cached frame. Both System and Night must come
                # from the guest after the new QEMU process reads its stores.
                pixels = memoryview(self.frame)
                # Startup timing can leave focus on either Settings or Time.
                header = zlib.crc32(pixels[3200 * 63 : 3200 * 121])
                footer = zlib.crc32(pixels[3200 * 417 : 3200 * 477])
                if header == 0x5B0B8BC1 and footer in (0x96913C53, 0x65475D96):
                    if guest.sub.av.amplifier.levels != (0, 2, 0, 0):
                        raise GuestError("Lost bass setting on cold boot")
                    restored = True
                    print("Verified Night System after cold boot", flush=True)
                    raise qemu_boot.WindowClosed
                return True
            return False

    with tempfile.TemporaryDirectory() as root:
        state = Path(root)
        with closing(Receiver(audio)) as receiver:
            # The observation deadline covers both the walk and the save.
            host(
                lambda: qemu_boot.trace(
                    iso, False, 360, folder, True, panel_type=Window, receiver=receiver, state=state
                )
            )
        if remaining:
            raise GuestError(f"Stopped before {remaining[0][0]}")
        qemu_boot.trace(
            iso, False, 75, (folder or state) / "restart", panel_type=Restart, state=state
        )
        if not restored:
            raise GuestError("Guest did not restore Night System after cold boot")
    audio.audio_settings.assert_called_with(0, 2, 0, 0, False)
    feeds = [call.args[0].split(b"-")[-1] for call in audio.audio_play.call_args_list]
    if feeds != [b"KEC80", b"KEC56", b"KEC80"]:
        raise GuestError(f"Unexpected FM tuning sequence {feeds}")
    if {"peers", "unit", "hmi_process", "process", "av", "main"} & sys.modules.keys():
        raise GuestError("Whole-board run imported the process simulator")


if __name__ == "__main__":
    check(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
