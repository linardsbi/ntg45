"""Silent DOOM walkthrough in Windows CE, including a save across two QEMU boots."""

import argparse
import tempfile
import zlib
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, patch

import mac_panel
import qemu_doom
import qemu_sdk

# SDK key masks and the matching AppKit hardware key codes.
UP, ESC, ENTER, FIRE, TAB, W, Y, ONE, F2, F3, DELETE = (1 << i for i in (0, 5, 6, 7, 9, 10, 14, 16, 29, 30, 31))
CODES = {UP: 126, ESC: 53, ENTER: 36, FIRE: 3, TAB: 48, W: 13, Y: 16, ONE: 18, F2: 120, F3: 99, DELETE: 51}
# Count game tics, not screen updates. The melt transition renders extra frames.
PLAY = {
    3: ESC, 6: ENTER, 9: ENTER, 12: ENTER,
    **dict.fromkeys(range(39, 51), FIRE), **dict.fromkeys(range(65, 80), W),
    85: TAB, 90: TAB, 96: F2, 100: ENTER, 104: W, 106: DELETE, 110: ONE, 114: ENTER,
    127: ESC, 130: UP, 133: ENTER, 136: Y,
}
LOAD = {3: F3, 8: ENTER, 38: ESC, 42: UP, 45: ENTER, 48: Y}
TITLE = 0x000B8CE9
GAME = {
    1: ("title", TITLE), 4: ("menu", 0xCB857352), 30: ("hangar", 0x899D43E7),
    45: ("fire", 0xB74682BE), 86: ("automap", 0xF2EFCD68), 118: ("saved", 0xF41B49E2),
}
RESTORED = {4: ("load", 0x5939F44F), 35: ("restored", 0x1D1DC78F)}
# The three v1.9 recordings play on E1M5, E1M3 and E1M7.
DEMOS = {
    1500: ("demo1", 0x307AA77A), 6500: ("demo2", 0xEB5BAEA3),
    10000: ("demo3", 0xDAE6F923), 11574: ("return-to-title", TITLE),
}
MAPS = (0x1A7BC116, 0x0C999FD0, 0x5449BB6E, 0x6024D826, 0x005EE3C7,
        0x055D0BBB, 0x98D8DBB7, 0xDF998BF2, 0x66B13F85)


class Walk(qemu_doom.DoomPanel):
    tour = None

    def __init__(self, route, checkpoints, capture, window=False):
        # Exercise interactive playback up to the device boundary without opening speakers.
        self.driver = Mock()
        with patch.object(qemu_sdk, "load_audio", return_value=self.driver):
            super().__init__(window=window, audio=window)
        self.route, self.checkpoints, self.capture = route, dict(checkpoints), capture
        self.tic, self.held, self.effects, self.shot = 1, 0, 0, 0

    def poll(self):
        if self.tour:
            assert monotonic() - self.started < 180, "COMAND did not reach USB storage"
            action = self.tour()
            if action:
                # Exercise the original controller responder before the same
                # window switches to the game's held-key input.
                code = {16: 126, 1: 36, 17: 125}[action]
                assert self.mac.mac_input(code, b"", 0, 0, 0)
                assert super().poll() == action
                return action
        return super().poll()

    def keys(self):
        if not self.frames:
            return super().keys()
        assert self.extended
        self.tic += 1
        key = self.route.get(self.tic, 0)
        if self.mac:
            # Exercise the window's own responder, including taps shorter than a tic.
            if self.tic == 2:
                assert self.mac.mac_input(12, b"q", 0, 0, 0)
                assert self.mac.mac_input(12, b"q", 0, 0, 8)
                assert self.poll() == 0
                assert self.mac.mac_input(CODES[W], b"w", 0, 0, 0)
                assert self.mac.mac_input(56, b"", 0, 0, 64 | 32)
                assert self.mac.mac_sdk_keys(1) == W | (1 << 8)
                assert self.mac.mac_sdk_keys(0) == 0
                assert self.mac.mac_input(CODES[W], b"w", 0, 0, 8)
                assert self.mac.mac_input(56, b"", 0, 0, 64)
            if self.held and self.held != key:
                assert self.mac.mac_input(CODES[self.held], b"", 0, 0, 8)
                self.held = 0
            if key and not self.held:
                assert self.mac.mac_input(CODES[key], b"", 0, 0, 0)
                if self.route.get(self.tic + 1) == key:
                    self.held = key
                else:
                    assert self.mac.mac_input(CODES[key], b"", 0, 0, 8)
            assert super().keys() == key, f"AppKit input at tic {self.tic}"
        return key

    def paint(self, palette, pixels):
        self.tour = None
        elapsed = super().paint(palette, pixels)
        if self.tic in self.checkpoints:
            name, expected = self.checkpoints.pop(self.tic)
            actual = zlib.crc32(self.frame)
            assert actual == expected, f"{name}: got {actual:08x}, expected {expected:08x}"
            print(f"{name}, tic {self.tic}, RGBA {actual:08x}", flush=True)
            if self.capture:
                mac_panel.png(self.frame, self.capture / f"{name}.png")
        return elapsed

    def pcm(self, samples):
        super().pcm(samples)
        if any(samples):
            assert memoryview(samples).cast("h")[::2] == memoryview(samples).cast("h")[1::2]
            self.effects += len(samples) // 4
            if 39 <= self.tic <= 64:
                self.shot += len(samples) // 4


def check(args):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        data = root / "DOOM1.WAD"
        data.write_bytes(qemu_doom.wad())
        if args.capture:
            args.capture.mkdir(parents=True, exist_ok=True)
        start = monotonic()
        exe = qemu_doom.build(args.iso)
        print(f"Built {len(exe):,} bytes in {monotonic() - start:.2f} s", flush=True)

        def walk(app, route, checkpoints, *, window=False, usb=None):
            panel = Walk(route, checkpoints, args.capture, window)
            if usb and window:
                from qemu_usb_checks import usb_tour
                panel.tour = usb_tour(panel)
            limit = max(route) + 400
            files, state = ([], None) if usb else ([data], root)
            assert qemu_sdk.run(args.iso, app, files, panel, limit, state=state, usb=usb) == 0
            assert not panel.checkpoints and panel.tic == max(route) and panel.frames < limit
            assert panel.effects > 0
            if route is PLAY:
                assert panel.shot > 0, "No SSI0 audio while firing the pistol"
            if window:
                blocks = panel.driver.audio_pcm.call_args_list
                assert sum(call.args[1] for call in blocks) == panel.effects * 4
                for i, call in enumerate(blocks):
                    samples, size, first, ssi = call.args
                    assert any(samples) and len(samples) == size and first == (i == 0) and ssi
                panel.driver.audio_stop.assert_called_once()
                panel.driver.audio_drain.assert_called_once()
            else:
                assert panel.receiver is None
            print(f"Observed {panel.effects:,} SSI0 pairs in non-silent blocks", flush=True)

        walk(exe, PLAY, GAME, window=args.window and not args.usb)
        walk(exe, LOAD, RESTORED)
        if args.usb:
            # Use only the stick for the executable and WAD. The stock Audio
            # menu must switch the subprocessor to USB before CE starts the app.
            app = qemu_doom.build(args.iso, warp=1, usb=True)
            stick = qemu_doom.usb_game(args.iso, root, app, data.read_bytes())
            route = {40: ESC, 43: UP, 46: ENTER, 49: Y, **dict.fromkeys(range(10, 25), FIRE)}
            walk(app, route, {1: ("usb-hangar", 0x77D8CFEF), 19: ("usb-fire", 0x95441668)},
                 window=args.window, usb=stick)
        if args.episode:
            walk(exe, {11580: ESC, 11583: UP, 11586: ENTER, 11590: Y}, DEMOS)
            for number, expected in enumerate(MAPS, 1):
                app = qemu_doom.build(args.iso, warp=number)
                walk(app, {47: ESC, 50: UP, 53: ENTER, 56: Y}, {30: (f"E1M{number}", expected)})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--window", action="store_true", help="Drive the USB boot, or the first boot, through AppKit")
    parser.add_argument("--usb", action="store_true", help="Also select USB in COMAND, play Hangar and exit")
    parser.add_argument("--episode", action="store_true", help="Also play all demos and boot each map")
    args = parser.parse_args()
    if args.window:
        mac_panel.host(lambda: check(args))
    else:
        check(args)
