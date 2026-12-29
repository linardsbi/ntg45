"""Run the HU45 DSP startup check directly from the ECE 13/22.00 DVD."""

import argparse
import struct
import subprocess
import tempfile
from pathlib import Path

import aac_fixture
import ce
import wma_fixture
from hubin import walk
from mp3_fixture import check_pcm, check_tones, tone


def images(iso):
    image = ce.load(iso)
    files = {}
    for group in walk(image.blob, image.origin).groups:
        if group.type != 2 or group.folder.rstrip("\\") != "disc on chip\\rdata":
            continue
        for entry in group.entries:
            name = entry.name.lower()
            if name in ("bootcode.img", "da810fw.img"):
                offset = image.origin + entry.offset
                files[name] = image.blob[offset : offset + entry.size]
    if len(files) != 2:
        raise ValueError("Missing DA810 firmware")
    return files["bootcode.img"] + files["da810fw.img"]


def play(runner, firmware, mode, *tracks):
    separator = firmware if mode == "--restart" else b""
    data = separator.join(struct.pack("<I", len(t)) + t for t in tracks)
    result = subprocess.run(
        [runner, mode] if mode else [runner],
        input=firmware + data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if mode and mode != "--voice" else None,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode() if result.stderr else "DA810 startup or stream failed")
    pcm = memoryview(result.stdout)
    captures = []
    for _ in range(len(tracks) + (mode in ("--voice", "--multi"))):
        pairs = struct.unpack_from("<I", pcm)[0]
        if len(pcm) < 4 + pairs * 8:
            raise ValueError("Incomplete stereo capture")
        captures.append(pcm[4:4 + pairs * 8])
        pcm = pcm[4 + pairs * 8:]
    if pcm:
        raise ValueError("Unexpected trailing DSP output")
    return captures


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument("--all-rates", action="store_true", help="exercise all MP3 and AAC sample rates")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        runner = Path(work) / "da810"
        source = Path(__file__).with_suffix(".c")
        subprocess.run(["cc", "-std=c11", "-Wall", "-O2", source, "-lm", "-o", runner], check=True)
        firmware = images(args.iso)
        def verify(rate, left, right, gain, mode="--signal"):
            aac = mode == "--aac"
            generate = aac_fixture.tone if aac else tone
            tracks = [generate(rate, left, gain=gain, right_line=right) * 5]
            if not mode:
                tracks.append(aac_fixture.tone(44100, 15, gain=182, right_line=8) * 5)
            captures = play(runner, firmware, mode, *tracks)
            check_pcm(captures[0], rate, left, right, gain, frame_size=1024 if aac else 1152,
                      unity_gain=200 if aac else 210)
            print(f"Verified {'AAC' if aac else 'MP3'} {rate} Hz ({left}, {right}) "
                  f"across {len(captures[0]) // 8:,} pairs", flush=True)
            if not mode:
                check_pcm(captures[1], 44100, 15, 8, 182, frame_size=1024, unity_gain=200)
                print("Verified MP3 → Stop → AAC → Stop without a DSP reset", flush=True)

        verify(44100, 12, 24, 198, None)
        # Assert reset during playback. Re-upload both images over the old
        # RAM, then check every slot for samples left over from the first song.
        before, after = play(runner, firmware, "--restart",
                             tone(44100, 12, right_line=24, gain=198) * 5,
                             tone(44100, -1, stereo=True, gain=186) * 5)
        check_pcm(before, 44100, 12, 24, 198)
        check_pcm(after, 44100, -1, -1, 186)
        print("Verified DSP reset during playback, re-upload and exact silence", flush=True)
        verify(48000, 12, 24, 186)
        verify(44100, 8, 15, 182, "--aac")
        wma, = play(runner, firmware, "--wma", wma_fixture.tone())
        wma_fixture.check_pcm(wma)
        print(f"Verified WMA v2 stereo across {len(wma) // 8:,} pairs", flush=True)
        if args.all_rates:
            play(runner, firmware, "--mix")
            print("Verified McASP1 and McASP2 input mixing on McASP2 AXR1", flush=True)
            short = tone(44100, 12, right_line=24, gain=194)[:12 * 417]
            sequence = b"".join(tone(44100, l, right_line=r, gain=194)[:len(short)]
                                for l, r in ((18, 8), (22, 10)))
            segments = play(runner, firmware, "--transport", short[:200], short, sequence)
            for samples, (left, right) in zip(segments, ((12, 24), (18, 8), (22, 10))):
                check_pcm(samples, 44100, left, right, 194)
            print("Verified truncated input, EOF, next track, pause and resume", flush=True)
            mp3, aac, wma, recording = play(
                runner, firmware, "--multi",
                tone(44100, 12, right_line=24, gain=194) * 5,
                aac_fixture.tone(44100, 8, right_line=15, gain=184) * 5,
                wma_fixture.tone(),
            )
            check_pcm(mp3, 44100, 12, 24, 194)
            check_pcm(aac, 44100, 8, 15, 184, frame_size=1024, unity_gain=200)
            wma_fixture.check_pcm(wma)
            check_tones(recording, (500, 1000), 8000 / 32768, window_size=8820)
            print("Verified voice, parallel MP3/AAC/WMA on AXR7–9 and recording → MP3 playback", flush=True)
            for rate in (8000, 11025, 12000, 16000, 22050, 24000, 32000):
                verify(rate, 12, 24, 194)
                verify(rate, 8, 15, 182, "--aac")
            verify(48000, 8, 15, 182, "--aac")
            verify(44100, -1, -1, 182, "--aac")
