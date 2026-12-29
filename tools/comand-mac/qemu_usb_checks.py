"""Read a FAT32 volume and select USB storage in the original AVUnit on disposable media."""

import argparse
import ctypes as c
import struct
import tempfile
import zlib
from pathlib import Path
from time import monotonic, sleep

import ce
import wma_fixture
from av_sources import USB
from machine import GuestError
from mp3_fixture import check_pcm, tone
from qemu_boot import board, control, drives, reach, usb_drive
from qemu_panel import Panel, startup_notice
from qemu_sd import write_stick
from receiver import Receiver, load_audio


# ECE 13/22.00 dsp3.dll, after PrepareForPlay, memcpy, IssuePlay.
PREPARE, COPIED, PLAY = 0xC0B8910C, 0xC0B87D98, 0xC0B894BA
HPI_WRITE = 0xC0B32AFC
# In hpi.dll the first two MOV.W loads have now retired. At function
# entry a new CE stack page may still be missing from the SH-4 TLB.
HPI_HEADER = 0xC0B32B30
DEC1, EVENT = 0x11800480, 0x118004A0


def decoder_bytes(guest, regs):
    # After memcpy, R0 is the destination. The caller's fifth/sixth
    # arguments are still above the 72-byte frame (SH-4 home area included).
    address = regs[0]
    size = int.from_bytes(guest.read(regs[15] + 92, 4), "little")
    if not 0 < size <= 65536:
        raise GuestError(f"Unexpected DEC1 write length {size}")

    # Follow the kernel TLB miss handler at 0x93721da4. A whole DMA
    # transfer need not still be present in the SH-4 translation cache.
    def word(pointer):
        if not 0x88000000 <= pointer <= 0x97FFFFFC:
            raise GuestError(f"Invalid CE page table address {pointer:#x}")
        return struct.unpack_from("<I", guest.mem, pointer - 0x88000000)[0]

    directory = word(word(0x8869EA00) + 44)
    data = bytearray()
    while len(data) < size:
        table = word(directory + ((address >> 20) & 0xFFC))
        entry = word(table + ((address >> 10) & 0xFFC))
        page = entry & ~4095
        if not entry & 0x100 or not (
            0x08000000 <= page < 0x18000000 or 0x58000000 <= page < 0x68000000
        ):
            raise GuestError(f"Unmapped decoder page {address:#x} ({entry:#x})")
        offset = page - (0x48000000 if page >= 0x58000000 else 0x08000000) + (address & 4095)
        count = min(size - len(data), 4096 - (address & 4095))
        if offset + count > len(guest.mem):
            raise GuestError("Decoder page outside guest RAM")
        data.extend(guest.mem[offset : offset + count])
        address += count
    return bytes(data)


def make_stick(path):
    payload = tone(44100, 12, gain=198, right_line=24) * 12
    wma = wma_fixture.tone()
    write_stick(path, ((b"TEST    MP3", payload), (b"TRACK2  WMA", wma)))
    return payload, wma


# ECE 13/22.00 menu pixels, with the clock excluded. Each step waits for
# the original application to draw the selection before moving again.
TOUR = {
    0x01C5E9D8: 16,  # FM to Audio
    0xBDE18756: 1,
    0x20BC28AF: 17,  # Radio
    0xC793AB74: 17,  # Disc
    0xF414D1EF: 17,  # Memory card
    0x4946C81A: 17,  # Music Register
    0x210F0ED3: 1,  # USB storage
}


def usb_tour(panel):
    """Return a controller poll that follows the original Audio menu to USB."""
    frame = menu = due = None

    def poll():
        nonlocal frame, menu, due
        now = monotonic()
        if panel.frame is not frame:
            frame = panel.frame
            crc = zlib.crc32(memoryview(frame)[3200 * 63 : 3200 * 477])
            if crc != menu:
                menu = crc
                due = now + 0.6
        if due is None or now < due:
            return 0
        due = None
        if startup_notice(frame):
            key = 1  # missing map DVD or drive unavailable
        elif menu in TOUR:
            key = TOUR[menu]
        else:
            return 0
        print(f"USB menu {menu:#010x}, key {key}", flush=True)
        # A pending modal can consume the key and restore the same
        # selection. Retry only after a fresh flip with that menu.
        menu = None
        return key

    return poll


def check_audio(data):
    # Decode the guest DMA bytes offline, independently of the guest DSP.
    driver = load_audio()
    render = driver.audio_render_offline
    render.argtypes = [c.c_char_p, c.c_size_t, c.POINTER(c.c_float), c.c_int]
    out = (c.c_float * 48000)()
    frames = render(data, len(data), out, 24000)
    if frames < 16000 or any(max(map(abs, out[i : 2 * frames : 2])) < 0.01 for i in (0, 1)):
        raise GuestError("No stereo signal in USB transfer")
    print(f"Decoded {frames} stereo frames from guest RAM offline")


def check_amplifier(signal, *, voice=False):
    # Exercise both serial inputs with the same 10 dB EQ headroom.
    driver = load_audio()
    render = driver.audio_render_voice_offline if voice else driver.audio_render_pcm_offline
    render.argtypes = [c.c_char_p, c.c_size_t, c.POINTER(c.c_float), c.c_int]
    source, kind, scale = ("SSI0", "h", 1 << 15) if voice else ("McASP", "i", 1 << 31)
    samples = memoryview(signal).cast(kind)
    n = len(samples) // 2
    out = (c.c_float * (2 * n))()
    for balance, muted in ((0, False), (10, False), (0, True)):
        driver.audio_settings(0, 0, balance, 0, muted)
        if render(signal, len(signal), out, n) != n:
            raise GuestError(f"Lost {source} samples at the amplifier")
        gains = (0 if balance or muted else 1, 0 if muted else 1)
        for i, sample in enumerate(samples):
            expected = sample * gains[i % 2] * 10 ** -0.5 / scale
            if abs(out[i] - expected) > 0.00001:
                raise GuestError(f"{source} stereo gain mismatch at {i}, {out[i]} vs {expected}")
    driver.audio_settings(0, 0, 0, 0, False)
    driver.audio_drain()
    print(f"Verified {n:,} {source} stereo pairs, balance and mute offline")


def check_boot_transfer(guest):
    for pc, level in ((0xC0B4B296, 1), (0xC0B4B2A4, 0)):
        reach(guest, pc, "DSP reset", verbose=False)
        regs = reach(guest, 0xC0B4C34C, "GPIO write", verbose=False)
        if regs[2] != 0xFFC41008 or (regs[3] >> 16) & 1 != level:
            raise GuestError(f"Expected GPIO 48 reset level {level} on GPIO1")

    # Let the driver compare its own buffers. Its version and entry-point
    # checks are only reached after the first-stage transfer succeeds.
    for address, count in ((0x80000000, 0xDA0), (0x1181FFFC, 2), (0x11800000, 2)):
        for pc in (HPI_WRITE, 0xC0B32A20):
            regs = reach(guest, pc, "HPI transfer", verbose=False)
            if regs[5] != address or regs[7] != count:
                raise GuestError(f"Unexpected DSP transfer at {regs[5]:#x}, {regs[7]} halfwords")
    reach(guest, 0xC0B4BD58, "DSP entry point verified")
    first = reach(guest, 0xC0B328CA, "HPIC first half", verbose=False)
    second = reach(guest, 0xC0B328D4, "HPIC second half", verbose=False)
    if first[2] != 1 or second[2] != 3 or second[3] != first[3] + 2:
        raise GuestError("HPI driver did not raise DSPINT after verifying the entry")
    reach(guest, 0xC0B4BAA0, "DSP bootstrap interrupt acknowledged")
    reach(guest, 0xC0B4BEAC, "DSP second-stage transfer complete")
    reach(guest, 0xC0B4C02C, "DSP connection acknowledged")
    reach(guest, 0xC0B4A65A, "DSP microphone status received")


def playback(guest, sizes):
    """Follow both tracks through the real driver and wait for repeat-all."""
    pcm = bytearray()
    guest.pcm = pcm.extend
    reach(guest, PLAY, "DEC1 play acknowledged")
    track = sent = requests = 0
    start = 0
    transitions = []  # After each EOF the driver must stop, prepare and play.
    for _ in range(512):
        regs = reach(guest, HPI_HEADER, "HPI playback", verbose=False)
        addr, buf, count = regs[9], regs[12], regs[10]
        if addr in (DEC1, EVENT):
            fields = struct.unpack(f"<{count}H", guest.read(buf, 2 * count))
            op = fields[0]
            if addr == EVENT and op == 0x8011:
                requests += 1
            elif addr == DEC1 and op == 0x12:
                if count != 15 or requests != 1:
                    raise GuestError("DEC1 filled a buffer without a matching request")
                requests = 0
                sent += (fields[1] << 16) | fields[2]
                size = sizes[track % len(sizes)]
                if sent > size or fields[14] != (2 if sent == size else 0):
                    raise GuestError(f"Incorrect EOF marker after {sent} bytes on track {track + 1}")
            elif addr == EVENT and op == 0x8031:
                if transitions or requests or track >= len(sizes) or sent != sizes[track]:
                    raise GuestError(f"Premature DEC1 completion after {sent} bytes")
                pairs = len(pcm) // 8 - start
                if abs(pairs - (432 * 1152, 48 * 2048)[track]) > 11520:
                    raise GuestError(f"Unexpected playback length of {pairs} pairs")
                # Check the whole steady part, allowing for codec priming and
                # the final partial DMA buffer at the track boundary.
                for end in range(start + 16000, start + pairs - 4608, 4608):
                    window = memoryview(pcm)[(end - 4608) * 8:end * 8]
                    if track == 0:
                        check_pcm(window, 44100, 12, 24, 198)
                    else:
                        wma_fixture.check_pcm(window)
                    del window
                print(f"Track {track + 1} completed, {sent:,} bytes and {pairs:,} stereo pairs", flush=True)
                transitions = [3, 0x13, 2]
            elif addr == DEC1 and op == 0x36:
                pass  # Position polls may interleave with data and EOF.
            elif addr == DEC1 and transitions and op == transitions[0]:
                transitions.pop(0)
                if op == 2:
                    track += 1
                    if count != 6 or fields[2] != track % 2:
                        raise GuestError("Incorrect decoder selected on track change")
                    start, sent = len(pcm) // 8, 0
            else:
                raise GuestError(f"Unexpected HPI command {op:#x} at {addr:#x}")
        guest.step()
        if track == len(sizes) and len(pcm) // 8 >= start + 16000:
            check_pcm(memoryview(pcm)[start * 8:], 44100, 12, 24, 198)
            print("Verified MP3 → WMA → MP3 through CE repeat-all", flush=True)
            guest.pcm = None
            return bytes(pcm[:57600 * 8])
    raise GuestError(f"Playback stalled on track {track + 1} after {len(pcm) // 8} pairs")


def check(iso, output=False, *, reset=False):
    image = ce.load(iso)
    with tempfile.TemporaryDirectory() as root, drives(image, None, reset=reset) as (args, _):
        stick = Path(root) / "probe,usb.img"
        payload, wma = make_stick(stick)
        log = Path(root) / "reads"
        extra = (*args, *usb_drive(stick), "-trace", "scsi_disk_dma_command_READ", "-D", str(log))
        with board(image, False, extra, reset=reset) as (guest, region), Panel() as panel:
            reach(guest, 0x9370CF50, "USB interrupt")
            reach(guest, 0xC0A6362C, "USBDeviceAttach")
            reach(guest, 0xC0A73130, "DSK_Init")

            # Attachment alone also occurs before a usable partition exists.
            # Observe the notification that the original CE library receives.
            report = region.module("ndevicelib.dll").address(628)
            guest.debug.settimeout(60)
            for _ in range(16):
                event = reach(guest, report, "USB status", verbose=False)
                # The QEMU stick report grows from 152 to 160 bytes when
                # its first partition adds the UTF-16 topology name "1-1".
                if event[17] == 0x405BB0AE and event[6] == 160:
                    print("NDeviceLib received the USB partition report", flush=True)
                    break
                guest.step()
            else:
                raise GuestError("No mounted USB partition in CE device reports")

            poll = usb_tour(panel)
            guest.display = lambda packet: panel.io(guest, packet)
            guest.idle = lambda: control(guest, poll())
            guest.debug.settimeout(720)
            check_boot_transfer(guest)
            regs = reach(guest, 0x40592A9C, "AVUnit USB request")
            path = "UH\\TEST.MP3\0".encode("utf-16le")
            expected = struct.pack("<4I", 1, 0x8001, 0, len(path)) + path
            if regs[7] != len(expected) or guest.read(regs[6], regs[7]) != expected:
                raise GuestError("AVUnit did not request the test track")
            result = reach(guest, 0x40592AA8, "AVUnit USB result")
            if result[0] != 0:
                raise GuestError(f"USB request failed with {result[0]:#x}")
            pending = {}
            reach(guest, PREPARE, "DEC1 prepared for playback")
            if guest.sub.av.active != USB:
                raise GuestError("AVUnit lost the USB source")
            decoder = region.module("dsp3.dll").address("DSP_Write")
            received = bytearray()
            while len(received) < len(payload):
                regs = reach(guest, decoder, "DEC1 input")
                address, size = regs[5:7]
                if not 0 < size <= min(65536, len(payload) - len(received)):
                    raise GuestError(f"Unexpected DEC1 write length {size}")
                # The input may be unmapped in the SH-4 TLB until the
                # driver's memcpy has actually read the caller's pages.
                copy = reach(guest, 0xC0B87D94, "DEC1 buffer copy")
                if copy[5] != address or copy[6] != size:
                    raise GuestError("DEC1 did not copy the full write")
                done = reach(guest, COPIED, "DEC1 buffer copied")
                data = decoder_bytes(guest, done)
                pending[done[0]] = data
                if done[0] != copy[4] or len(data) != size:
                    raise GuestError("Unexpected decoder destination or size")
                received.extend(data)
            if received != payload or b"".join(pending.values()) != payload:
                raise GuestError("DEC1 input differs from the USB test file")
            print(f"Verified {len(received):,} bytes at DSP_Write", flush=True)
            check_audio(bytes(received[:8192]))
            for _ in range(32):
                command = reach(guest, HPI_HEADER, "HPI", verbose=False)
                if command[9] == DEC1:
                    if command[10] != 6 or command[3] & 0xFFFF != 2:
                        raise GuestError("Unexpected decoder command after input")
                    print("Verified DEC1 play request")
                    break
                guest.step()
            else:
                raise GuestError("Missing DEC1 play request")
            signal = playback(guest, (len(payload), len(wma)))
            check_amplifier(signal)
            if output:
                driver = load_audio()
                receiver = Receiver(driver)
                try:
                    receiver.sync_usb((0, 0, 0, -8), False)
                    receiver.pcm(signal)
                    deadline = monotonic() + 4
                    while driver.audio_frames() < 48000 and monotonic() < deadline:
                        sleep(0.05)
                    if driver.audio_frames() < 48000 or driver.audio_dropped():
                        raise GuestError("USB output stalled or dropped frames")
                    print(f"Rendered {driver.audio_frames():,} frames on the Mac")
                finally:
                    receiver.close()
        reads = log.read_text()
        reports = [
            dict(item.split("=") for item in line.split()[1:])
            for line in reads.splitlines() if line.startswith("DA810 ")
        ]
        if not reports or not any(r["dec1"] == "8013" for r in reports):
            raise GuestError("Missing firmware PrepareForPlay response")
        play_report = next((r for r in reports if r["dec1"] == "8002"), None)
        if not play_report or int(play_report["frames"]) <= int(reports[0]["frames"]):
            raise GuestError("Missing firmware Play response or stalled McASP output")
        print(f"McASP at Play: {play_report['frames']} frames, {play_report['nonzero']} nonzero words")
        changes = [r["dec1"] for r in reports if r["dec1"] in ("8013", "8002", "8003")]
        if changes != ["8013", "8002", "8003"] * 2 + ["8013", "8002"]:
            raise GuestError(f"Missing DEC1 track change acknowledgements, got {changes}")
        positions = []
        for report in reports:
            if report["dec1"] == "8003":
                break
            if report["dec1"] == "8036":
                positions.append(int(report["position"]))
        if not positions or positions != sorted(positions) or not 65535 < positions[-1] <= len(payload):
            raise GuestError("DEC1 byte position stalled, reversed or wrapped at 64 KiB")
        transfers = sum(r["dec1"] == "8012" for r in reports)
        print(f"DEC1 data acknowledgements: {transfers}, McASP nonzero words: {reports[-1]['nonzero']}")
        if not all(f"(sector {sector}," in reads for sector in (0, 32, 4128, 4190)):
            raise GuestError("Missing USB boot sector, FAT, directory or track read")
        print("Verified synthetic FAT32 USB reads")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iso", type=Path)
    parser.add_argument("--output", action="store_true", help="play a quiet test tone on the Mac")
    parser.add_argument("--reset", action="store_true", help="start at the V3.13 reset vector")
    args = parser.parse_args()
    check(args.iso, args.output, reset=args.reset)
