"""Check the C SDK in one silent Windows CE boot."""

import argparse
import tempfile
import wave
from pathlib import Path
from time import monotonic

import mac_panel
from qemu_sdk import AppPanel, run, sdk_build

UP, ACTION, BACK = 1, 16, 32

# A large file, unaligned reads across 4 MiB, a partial read and EOF. Exercise
# both sides of the CE ABI, including CreateFileW's three stack arguments.
PROBE = r"""
#include "sdk.h"
static volatile unsigned length = 12 << 20;
int app_main(void) {
    unsigned start = sdk_millis();
    sdk_sleep(50);
    if (sdk_millis() - start < 45) return 1;
    unsigned char *p = malloc(length);
    if (!p) return 2;
    memset(p, 7, length);
    if (p[length-1] != 7 || sdk_palette[255] || sdk_pixels[199][319]) return 3;
    if (sdk_open(L"\\Windows\\missing.bin")) return 4;
    sdk_file f = sdk_open(L"\\Windows\\fixture.bin");
    if (!f || sdk_size(f) != length + 15) return 5;
    if (!sdk_seek(f, length-3) || sdk_read(f, p, 4096) != 18) return 6;
    if (memcmp(p, "abcdefghijklmnopqr", 18) || sdk_read(f, p, 1)) return 7;
    if (!sdk_seek(f, 0) || sdk_read(f, p, length) != (int)length) return 8;
    if (memcmp(p, "HELLO", 5) || memcmp(p+length-3, "abc", 3)) return 9;
    if (memcmp(p+(4<<20)-2, "TEST", 4)) return 10;
    sdk_close(f);
    memcpy(p, "example", 8);
    memmove(p+1, p, 8);
    if (strlen((char *)p) != 8 || memcmp(p, "eexample", 9)) return 11;
    free(p);

    int16_t samples[4096];
    for (unsigned i = 0; i < 4096; ++i) samples[i] = (i & 32) ? 4096 : -4096;
    if (!sdk_play_pcm(samples, 4096)) return 12;
    memset(samples, 0, sizeof(samples));
    sdk_sleep(330);

    const unsigned keys[] = { SDK_UP, SDK_ACTION, SDK_BACK };
    for (unsigned frame = 0; frame < 3; ++frame) {
        for (unsigned i = 0; i < 256; ++i)
            sdk_palette[i] = (i << 16) | (frame * 100 << 8) | 0x5a;
        for (unsigned y = 0; y < 200; ++y)
            for (unsigned x = 0; x < 320; ++x)
                sdk_pixels[y][x] = x + y + frame;
        sdk_present();
        if (sdk_keys() != keys[frame]) return 13 + frame;
    }
    return -42;  // Distinguish a signed CE exit status from a closed window.
}
"""


class ProbePanel(AppPanel):
    def keys(self):
        if self.mac:
            return super().keys()
        return (0, UP, ACTION, BACK)[self.frames]

    def paint(self, palette, pixels):
        frame = self.frames
        elapsed = super().paint(palette, pixels)
        # Compare the entire 4:3 image and both margins after palette conversion.
        border = b"\0\0\0\xff" * 80
        colours = [bytes((i, frame * 100, 0x5A, 255)) * 2 for i in range(256)]
        rows = [
            border + b"".join(colours[(x + y + frame) % 256] for x in range(320)) + border
            for y in range(200)
        ]
        assert self.frame == b"".join(rows[y * 200 // 480] for y in range(480)), f"frame {frame}"
        if self.mac:
            def post(code, flags=0):
                assert self.mac.mac_input(code, b"", 0, 0, flags)

            if frame == 0:
                post(126)  # Hold Up.
            elif frame == 1:
                post(126, 2)  # Repeat immediately before release, then tap Space.
                post(126, 8)
                post(49)
                post(49, 8)
            else:
                # Return and keypad Enter release independently.
                post(36)
                post(76)
                assert self.keys() == ACTION
                post(36, 8)
                assert self.keys() == ACTION
                post(76, 8)
                assert not self.keys()
                post(53)  # Escape
        return elapsed


def check(args):
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        fixture = tmp / "fixture.bin"
        with fixture.open("wb") as file:
            file.write(b"HELLO")
            file.seek((4 << 20) - 2)
            file.write(b"TEST")
            file.seek((12 << 20) - 3)
            file.write(b"abcdefghijklmnopqr")
        source = tmp / "probe.c"
        source.write_text(PROBE)
        start = monotonic()
        exe = sdk_build.build(args.iso, [source])
        print(f"Built {len(exe):,} bytes in {monotonic() - start:.2f} s", flush=True)
        panel = ProbePanel(args.capture or tmp, args.window)
        result = run(args.iso, exe, [fixture], panel)
        assert result == -42, f"CE SDK probe returned {result}"
        assert panel.frames == 3
        assert panel.sound, "No SSI0 audio captured"
        with wave.open(str(panel.folder / "sound.wav")) as audio:
            assert audio.getparams()[:3] == (2, 2, 22050)
            assert audio.readframes(4096) == (b"\x00\xf0" * 64 + b"\x00\x10" * 64) * 64
            assert not any(audio.readframes(audio.getnframes()))
        print("CE read 12 MiB, matched 4,096 SSI0 sample pairs and 3 RGBA frames, and received all keys")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument("--capture", type=Path, help="Keep the three PNGs and offline WAV")
    parser.add_argument("--window", action="store_true", help="Drive the keys through AppKit")
    args = parser.parse_args()
    if args.window:
        mac_panel.host(lambda: check(args))
    else:
        check(args)
