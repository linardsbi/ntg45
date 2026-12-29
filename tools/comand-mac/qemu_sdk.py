"""Build and run C apps in a disposable Windows CE session on the HU45 board."""

import argparse
import ctypes
import re
import socket
import struct
import sys
import tempfile
import wave
from pathlib import Path
from time import monotonic
from typing import NamedTuple

import ce
import mac_panel
import pe
import rom
from av_sources import USB
from machine import GuestError
from qemu_boot import (
    PROCESS_RETURN, RAM_BASE, REBOOT, WindowClosed, board, control, drives, enter, matches, reach, usb_drive,
)
from qemu_guest import OUTPUT
from qemu_panel import Panel
from receiver import Receiver, load_audio
from sdk import sdk_build

EXE = "Playground.exe"
LIMIT = 0x98000000  # next aperture is video RAM
SDK = Path(__file__).parent / "sdk"


def init_pair(number, name):
    """HKLM\\Init binary dependency on task 30 followed by its launch string."""
    def value(kind, key, data):
        key = (key + "\0").encode("utf-16le")
        header = struct.pack("<5H", 6 + len(key) + len(data), 2, kind, len(key) // 2, len(data))
        return header + key + data

    return (value(3, f"Depend{number}", struct.pack("<H", 30)) +
            value(1, f"Launch{number}", (name + "\0").encode("utf-16le")))


def launch_files(memory, toc, exe, data, *, alongside=False):
    """Build the development file table in private VM RAM before CE starts."""
    files = list(toc.entries(rom.FILE))
    row_size = struct.calcsize(rom.FILE)
    rows = toc.delta + struct.calcsize(rom.HEADER) + toc.header[4] * struct.calcsize(rom.MODULE)
    if rows + len(files) * row_size != toc.size or toc.base != 0x93700000:
        raise GuestError("Expected the ECE MAIN file table at the end of the image")
    try:
        index, reg = next((i, r) for i, (n, r) in enumerate(files) if n == b"default.fdf")
    except StopIteration:
        raise GuestError("Missing default.fdf in ECE MAIN") from None
    fdf = ce.expand(toc.take(reg[6], reg[4]), reg[3])
    old = init_pair(160, "HMIManager.exe")
    if fdf.count(old) != 1:
        raise GuestError("Expected a single Launch160 for HMI Manager")
    if alongside:
        if any(s.encode("utf-16le") in fdf for s in ("Launch161\0", "Depend161\0")):
            raise GuestError("CE init entry 161 already in use")
        fdf = bytearray(fdf.replace(old, init_pair(161, EXE) + old))
        struct.pack_into("<I", fdf, 4, len(fdf))
    else:
        fdf = fdf.replace(old, init_pair(160, EXE))
    names = {name.lower() for kind in (rom.FILE, rom.MODULE) for name, _ in toc.entries(kind)}
    base = (toc.base & 0x1FFFFFFF) - RAM_BASE
    cursor = toc.size + row_size * (1 + len(data))

    def store(blob):
        nonlocal cursor
        pos = (cursor + 3) & ~3
        cursor = pos + len(blob)
        if toc.base + cursor > LIMIT:
            raise GuestError("SDK files exceed the free space before video RAM")
        memory[base + pos : base + cursor] = blob
        return toc.base + pos

    def record(number, name, contents):
        struct.pack_into(
            rom.FILE, memory, base + rows + number * row_size,
            7, reg[1], reg[2], len(contents), len(contents), name, store(contents),
        )

    record(index, reg[5], fdf)
    record(len(files), store(EXE.encode() + b"\0"), exe)
    names.add(EXE.lower().encode())
    for i, path in enumerate(data, len(files) + 1):
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}", path.name):
            raise GuestError(f"Use a short ASCII filename for {path.name}")
        name = path.name.encode("ascii")
        if name.lower() in names:
            raise GuestError(f"Duplicate Windows filename {path.name}")
        names.add(name.lower())
        if not path.is_file() or path.stat().st_size > LIMIT - toc.base - cursor:
            raise GuestError(f"Expected a regular file that fits before video RAM: {path}")
        record(i, store(name + b"\0"), path.read_bytes())
    struct.pack_into("<I", memory, base + toc.delta + 12, toc.base + ((cursor + 3) & ~3))
    struct.pack_into("<I", memory, base + toc.delta + 48, len(files) + 1 + len(data))


class AppPanel(Panel):
    title = b"CE SDK"

    def __init__(self, folder=None, window=False, *, audio=False):
        super().__init__(folder, window)
        self.started = monotonic()
        self.transfer = 0.0
        self.sound = None
        self.receiver = Receiver(load_audio()) if window and audio else None
        self.extended = False
        if self.mac:
            self.mac.mac_sdk_keys.restype = ctypes.c_int64
            self.mac.mac_sdk_keys.argtypes = [ctypes.c_int]

    def __exit__(self, *exc):
        if self.receiver:
            self.receiver.close()
        if self.sound:
            self.sound.close()
        super().__exit__(*exc)

    def pcm(self, samples):
        if self.receiver:
            if self.receiver.driver.audio_state() == 3:
                raise GuestError("Could not start Mac audio. Check the output device or omit --audio.")
            self.receiver.pcm(samples, ssi=True)
        if self.folder:
            if not self.sound:
                self.sound = wave.open(str(self.folder / "sound.wav"), "wb")
                self.sound.setparams((2, 2, 22050, 0, "NONE", "not compressed"))
            self.sound.writeframesraw(samples)

    def keys(self):
        if not self.mac:
            return 0
        keys = self.mac.mac_sdk_keys(self.extended)
        if keys < 0:
            raise WindowClosed
        return keys

    def idle(self):
        if not self.frames:
            # Start tracking held keys and handle Ctrl-C during boot.
            self.keys()
        elif self.poll() == -1:
            raise WindowClosed

    def paint(self, palette, pixels):
        self.scan.lib.scan_indexed(self.scan.fb, palette, pixels)
        elapsed = monotonic() - self.transfer
        self.present(self.scan.fb.raw, 0)
        if self.frames == 1:
            if self.mac:
                self.mac.mac_status(self.title)
            print(f"First frame in {monotonic() - self.started:.2f} s", flush=True)
        return elapsed


class UsbLaunch(NamedTuple):
    stick: Path
    launcher: bytes
    name: str


def enter_usb(guest, program, launcher, panel):
    """Route the original AVUnit's source change to the CE companion, then follow its child."""
    helper = pe.Module(launcher, EXE)
    tag = helper.address("sdk_message")
    buttons = helper.address("sdk_buttons")
    exchange = helper.address("sdk_exchange") + 2
    done = helper.address("sdk_return")
    entry = program.entry + 2

    def display(packet):
        if panel.io(guest, packet) and panel.mac and panel.frames == 1:
            panel.mac.mac_status(f"Select Audio > USB storage to launch {program.name}".encode())

    def controller():
        key = poll()
        if key == -1:
            raise WindowClosed
        control(guest, key)

    capture = panel.folder
    if capture:
        panel.folder = capture / "comand"
        panel.folder.mkdir(exist_ok=True)
    poll = panel.poll
    if not panel.mac:
        from qemu_usb_checks import usb_tour
        poll = usb_tour(panel)
    guest.display = display
    guest.idle = controller
    for pc in (entry, exchange, done):
        guest.breakpoint(pc)
    selected = False
    while True:
        regs = guest.resume()
        pc = regs[16]
        if pc == REBOOT:
            raise GuestError("CE rebooted during USB startup")
        if not panel.mac and monotonic() - panel.started > 180:
            raise GuestError("Timed out selecting USB storage in COMAND")
        if pc == entry and selected and regs[17] == PROCESS_RETURN and matches(guest, program):
            for stop in (entry, exchange, done):
                guest.breakpoint(stop, False)
            guest.display = None
            guest.idle = panel.idle if panel.mac else None
            panel.folder, panel.frames = capture, 0
            if panel.mac:
                panel.mac.mac_status(f"Loading {program.name} from USB...".encode())
            return regs
        if regs[2] == tag:
            if pc == done and regs[17] == PROCESS_RETURN:
                raise GuestError(f"CE USB launcher exited before the app started (error {regs[0]})")
            if pc == exchange and regs[4] == buttons and regs[5] == 0 and guest.sub.av.active == USB:
                print("AVUnit selected USB storage, signalling the CE companion", flush=True)
                guest.write_word(buttons, 16)  # SDK_ACTION
                selected = True
        guest.step()


def run(iso, exe, data, panel, frames=0, *, state=None, usb=None):
    """Let filesys and the CE loader bind and start the application themselves."""
    program = pe.Module(exe, usb.name if usb else EXE)
    try:
        exchange = program.address("sdk_exchange") + 2
        done = program.address("sdk_return")
        buttons = program.address("sdk_buttons")
        # Older SDK executables have no log buffer.
        message = program.address("sdk_message") if "sdk_message" in program.names else None
        palette = program.address("sdk_palette")
        pixels = program.address("sdk_pixels")
    except KeyError:
        raise GuestError("Expected a Windows CE app built with this SDK") from None
    if not any(a <= buttons <= a + len(body) - 4 and mode & 1 for a, body, mode in program.sections):
        raise GuestError("SDK button word must be in application data")
    image = ce.load(iso)
    toc = rom.Directory(image.blob, image.start)
    stick = usb_drive(usb.stick) if usb else ()
    # Give the game the same 8 ns instruction time as navigation while the
    # rest of COMAND is running. Standalone SDK apps keep the board default.
    with drives(image, state, shift=3 if usb else None) as (extra, _), board(
        image, False, (*extra, *stick)
    ) as (guest, _), panel:
        if usb:
            launch_files(guest.mem, toc, usb.launcher, [], alongside=True)
            print("CE development session with HMI Manager and a USB companion", flush=True)
        else:
            launch_files(guest.mem, toc, exe, data)
            print(f"CE development session, Launch160 = {EXE}", flush=True)
        guest.debug.settimeout(45)
        guest.breakpoint(REBOOT)
        page = 0
        start = None
        total = 0.0
        status = 0
        try:
            if usb:
                initial = enter_usb(guest, program, usb.launcher, panel)
            else:
                if panel.mac:
                    guest.idle = panel.idle
                initial = enter(guest, program)
            guest.ssi = panel.pcm
            if initial[22] & (1 << 30) or initial[17] != PROCESS_RETURN:
                raise GuestError("Expected CE to enter the SDK program in user mode")
            print(f"CE user entry in {monotonic() - panel.started:.2f} s", flush=True)
            for pc in (exchange, done):
                guest.breakpoint(pc)
            while not frames or panel.frames < frames:
                regs = guest.resume()
                pc, addr, op = regs[16], regs[4], regs[5]
                if pc == REBOOT:
                    raise GuestError("CE requested a reboot while running the SDK app")
                # Other CE processes share these virtual addresses. Never service
                # a transfer (especially a button write) in another process.
                if usb and regs[2] != message:
                    guest.step()
                    continue
                if regs[22] & (1 << 30):
                    raise GuestError("Unexpected kernel-mode SDK breakpoint")
                if pc == done:
                    if page or regs[17] != PROCESS_RETURN or regs[15] != initial[15]:
                        raise GuestError("App did not restore its CE entry stack")
                    guest.breakpoint(done, False)
                    returned = reach(guest, PROCESS_RETURN, "CE process return", verbose=False)
                    if returned[15] != initial[15] or returned[0] != regs[0]:
                        raise GuestError("Unexpected return to the CE loader")
                    status = returned[0] if returned[0] < 1 << 31 else returned[0] - (1 << 32)
                    print(f"app_main returned {status}")
                    break
                if pc != exchange:
                    raise GuestError("Unexpected SDK request")
                if op in (0, 19) and not page and addr == buttons:
                    panel.extended = op == 19
                    guest.write_word(buttons, panel.keys())
                elif op == 18 and not page and addr == message:
                    raw = guest.read(addr, 256).split(b"\0", 1)[0]
                    print(raw.decode("utf-8", "replace").rstrip(), flush=True)
                elif op == 1 and not page and addr == palette:
                    panel.transfer = monotonic()
                    colours = guest.read(addr, 1024)
                    indices = bytearray()
                    page = 2
                elif 2 <= op == page <= 17 and addr == pixels + len(indices):
                    # The private debug transport hex-encodes replies in a 4 KiB packet.
                    size = min(4096, 64000 - len(indices))
                    for i in range(0, size, 1536):
                        indices.extend(guest.read(addr + i, min(1536, size - i)))
                    page += 1
                    if len(indices) == 64000:
                        total += panel.paint(colours, bytes(indices))
                        if start is None:
                            start = monotonic()
                        page = 0
                else:
                    raise GuestError(f"Unexpected SDK transfer {op} at {addr:#x}")
                guest.step()
        except WindowClosed:
            pass
        if start is not None and panel.frames > 1:
            elapsed = monotonic() - start
            print(f"{panel.frames} frames, {(panel.frames - 1) / elapsed:.1f} fps, "
                  f"mean panel transfer {total * 1000 / panel.frames:.2f} ms")
        return status


def app_parser(mode, description):
    def positive(value):
        count = int(value)
        if count < 1:
            raise argparse.ArgumentTypeError("must be positive")
        return count

    parser = argparse.ArgumentParser(prog=f"tools/comand-mac/run {mode}", description=description, allow_abbrev=False)
    parser.add_argument("--iso", type=Path, default=OUTPUT.parents[1] / "1668274600_0001.iso")
    parser.add_argument("--audio", action="store_true", help="Play CE sound effects on the Mac during interactive play")
    parser.add_argument("--frames", type=positive, help="Run headlessly for at most this many frames")
    parser.add_argument("--capture", type=Path, help="Save PNGs and any CE audio here. Defaults to one frame")
    return parser


def app_args(parser):
    args = parser.parse_args()
    if args.audio and (args.frames or args.capture or getattr(args, "build", None)):
        parser.error("--audio requires an interactive window. Omit --frames, --capture and --build.")
    return args


def launch(args, exe, data, panel_type=AppPanel, *, state=None, usb=None):
    if not (OUTPUT / "qemu-board").is_file():
        raise GuestError("Build qemu-board first. See docs/hu45-disc-layout.md.")
    frames = args.frames or (1 if args.capture else 0)
    if frames:
        panel = panel_type(args.capture)
        status = run(args.iso, exe, data, panel, frames, usb=usb)
        if args.capture and not panel.frames and not panel.sound and not status:
            raise GuestError("Application exited without presenting a frame or audio to capture")
        return status
    result = []
    mac_panel.host(lambda: result.append(run(args.iso, exe, data, panel_type(window=True, audio=args.audio),
                                             state=state, usb=usb)))
    return result[0]


def require_compiler():
    if not (sdk_build.BIN / "sh-elf-gcc").is_file():
        raise GuestError(f"Run {SDK / 'setup.sh'} first to build the cross compiler")


def main():
    parser = app_parser("--sdk", __doc__)
    parser.add_argument("sources", nargs="+", type=Path, help="C files or a built SDK executable")
    parser.add_argument("--data", type=Path, action="append", default=[], help="Add a read-only file to \\Windows")
    parser.add_argument("--build", type=Path, metavar="APP.EXE", help="Compile and save without starting QEMU")
    args = app_args(parser)
    if args.build and (args.capture or args.frames or args.data):
        parser.error("Pass --data, --frames or --capture when running the executable")
    sources = args.sources
    if len(sources) == 1 and sources[0].suffix.lower() == ".exe":
        if args.build:
            parser.error("--build needs C source files")
        exe = sources[0].read_bytes()
    else:
        if not all(p.suffix == ".c" for p in sources):
            parser.error("Specify C source files or one SDK .exe")
        require_compiler()
        t = monotonic()
        exe = sdk_build.build(args.iso, sources)
        print(f"Built {len(exe):,}-byte SH-4 EXE in {monotonic() - t:.2f} s", flush=True)
    if args.build:
        if args.build.suffix.lower() != ".exe":
            parser.error("--build expects a destination ending in .exe")
        # Publish one complete executable, even when replacing an older build.
        with tempfile.TemporaryDirectory(dir=args.build.parent) as tmp:
            target = Path(tmp) / EXE
            target.write_bytes(exe)
            target.replace(args.build)
        return 0
    return launch(args, exe, args.data)


def cli(entry):
    try:
        code = entry()
        sys.exit(code if 0 <= code <= 255 else 1)
    except KeyboardInterrupt:
        sys.exit(130)
    except socket.timeout:
        sys.exit("Timed out waiting for the CE application")
    except (GuestError, ValueError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    cli(main)
