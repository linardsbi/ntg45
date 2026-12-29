"""Boot the DVD’s Windows CE image and watch its COMAND display in QEMU."""

import argparse
import fcntl
import hashlib
import socket
import struct
import tempfile
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from time import monotonic

import ce
import hubin
from amplifier import Amplifier
from av_sources import USB
from disc import map_file
from machine import GuestError
from qemu_guest import Guest
from rom import Directory
from qemu_panel import Panel
from qemu_sd import HDD_SIZE, resource_card, write_hdd
from qemu_sub import Sub

# NEventWatcher command 0x0181, one press followed by a zero release.
BUTTONS = {16: 0x51, 19: 0x53, 17: 0x55, 18: 0x57, 1: 0x59, 2: 0x5A}

RAM_BASE = 0x08000000
REBOOT = 0x93708764
# User executables share virtual addresses. Require the CE process startup
# caller as well as an exact match of the live instructions with the DVD.
PROCESS_RETURN = 0x4002D9D2
PROGRAMS = (
    "avunit.exe",
    "carconditioner.exe",
    "dataserver.exe",
    "commmanager.exe",
    "telephone.exe",
    "pim.exe",
    "browser.exe",
    "navi.exe",
)


def matches(guest, module):
    pc = module.entry
    expected = module.get(pc - module.base, 128)
    return guest.read(pc, 128) == expected


def reach(guest, pc, label, *, verbose=True):
    guest.breakpoint(pc)
    regs = guest.resume()
    if regs[16] != pc:
        raise GuestError(f"Expected {label}, stopped at {regs[16]:#x}")
    guest.breakpoint(pc, False)
    if verbose:
        print(f"{pc:#010x} {label}", flush=True)
    return regs


def enter(guest, module):
    # A breakpoint on the entry itself can precede a TLB miss. Let the
    # guest handle it and retire the first 16-bit instruction.
    regs = reach(guest, module.entry + 2, module.name)
    if not matches(guest, module):
        raise GuestError(f"Live code differs from {module.name}")
    return regs


class WindowClosed(Exception):
    pass


def control(guest, key):
    """Deliver a panel action through the COMAND controller."""
    if key in BUTTONS:
        guest.sub.press(guest.wire, BUTTONS[key])
    elif key in (7, 8):
        guest.sub.turn(guest.wire, -1 if key == 7 else 1)


def observe(guest, region, seconds, panel, window_input, receiver, persistent):
    """Follow subsequent application starts and display requests until the window closes or the deadline expires."""
    programs = {m.entry + 2: m for m in map(region.module, PROGRAMS)}
    for pc in (REBOOT, *programs):
        guest.breakpoint(pc)
    requests = Counter()

    def display(packet):
        requests["draw" if packet[0] else "flip"] += 1
        if panel and panel.io(guest, packet):
            print(f"{monotonic() - start:.2f}s panel frame {panel.frames}", flush=True)

    muted = False
    status = ""
    shutdown_started = None

    def controller():
        nonlocal muted, status, shutdown_started
        if shutdown_started is not None:
            if guest.sub.power_off:
                print("Guest shutdown complete", flush=True)
                raise WindowClosed
            # CE acknowledged in 0.1 s but took 56 s to finish saving on
            # the full board. Only a confirmed request gets extra time.
            timeout = 120 if guest.sub.shutdown_ack else 45
            if monotonic() - shutdown_started >= timeout:
                raise GuestError("Guest did not confirm shutdown. Recent changes may be lost.")
            return
        key = panel.poll()
        if key == -1:
            if not persistent or not guest.sub.active:
                raise WindowClosed
            if receiver:
                guest.pcm = None
                guest.voice = None
                receiver.voice(b"")
                receiver.stop()
            # Drain graphics events without painting into the closed window.
            guest.display = None
            shutdown_started = monotonic()
            print("Waiting for COMAND to finish saving", flush=True)
            guest.sub.shutdown(guest.wire)
            return
        if key == 6:
            muted = not muted
        if receiver and panel.frames:
            levels = guest.sub.av.amplifier.levels
            if guest.sub.av.active == USB:
                title = receiver.sync_usb(levels, muted)
                guest.pcm = receiver.pcm
            else:
                if guest.pcm:
                    guest.pcm = None
                    receiver.stop()
                title = receiver.sync(guest.sub.station, levels, muted, monotonic())
            if title != status:
                panel.mac.mac_status(title.encode())
                status = title
        control(guest, key)

    guest.display = display
    if panel and window_input:
        guest.idle = controller
        if receiver:
            guest.voice = lambda samples: receiver.voice(samples, guest.sub.navigation_gain)
    start = monotonic()
    while not seconds or (left := start + seconds - monotonic()) > 0:
        guest.debug.settimeout(left if seconds else None)
        try:
            regs = guest.resume()
        except (socket.timeout, WindowClosed):
            break
        pc = regs[16]
        if pc == REBOOT:
            raise GuestError("Guest requested reboot after HMI startup")
        if (
            regs[17] == PROCESS_RETURN and not regs[22] & (1 << 30) and matches(guest, programs[pc])
        ):
            print(f"{pc:#010x} {programs[pc].name} verified", flush=True)
            guest.breakpoint(pc, False)
            continue
        guest.breakpoint(pc, False)
        guest.step()
        guest.breakpoint(pc)
    if shutdown_started is not None and not guest.sub.power_off:
        raise GuestError("Observation ended before guest shutdown completed")
    if panel and not panel.frames:
        raise GuestError("No visible panel frame in observation interval")
    print(f"2DG lists {requests['draw']}, DU flips {requests['flip']}")


STATE = Path(__file__).resolve().parents[2] / "reference" / "comand-mac"
NOR_SIZE = 16 << 20


def reset_media(image, card):
    """Build the VM’s temporary V3.13 NOR and extend its SD card with MAIN."""
    groups = hubin.walk(image.blob, image.origin).groups

    def member(kind, name, size):
        (entry,) = (e for g in groups if g.type == kind for e in g.entries)
        if (entry.name, entry.size) != (name, size):
            raise GuestError(f"Expected {name} in the ECE 13/22.00 application")
        start = image.origin + entry.offset
        return image.blob[start : start + size]

    nor = bytearray(b"\xff") * (4 << 20)
    nor[:0x60000] = member(14, "BLD-NR172_V3.13_NK3.bin", 0x60000)
    # V3.13 at 0x8000ce9c reads the first KALE copy, checks its length
    # and word sum, then streams it through the configuration port.
    kale = member(8, "KALE_V05.img", 480160)
    nor[0x210000 : 0x210000 + len(kale)] = kale

    # Keep the resource FAT partition intact. The SD sector is a VM
    # choice. The guest finds it via the second image record at +0x80000.
    # BLD 0x8000ed0c checks the first 240 bytes. 0x8000ee78 checks
    # the loaded image separately, using a little-endian word sum.
    main = memoryview(image.blob)[image.start : image.end]
    sector = len(card) // 512
    info = bytearray(240)
    check = ~sum(main.cast("I")) & 0xFFFFFFFF  # little-endian Mac host
    struct.pack_into("<5I", info, 0, 0x93700000, len(main), check, 0, sector)
    struct.pack_into("<240sI", nor, 0x80000, info, ~sum(info) & 0xFFFFFFFF)
    card.extend(main)
    card.extend(bytes((128 << 20) - len(card)))
    return nor


@contextmanager
def drives(image, state, maps=None, *, reset=False, shift=None):
    """Keep SD, NOR and ATA storage together. Only the guest modifies these disks after creation."""
    initial = resource_card(image)
    boot = reset_media(image, initial) if reset else None
    with tempfile.TemporaryDirectory() if reset or state is None else nullcontext(state) as root:
        # A changed resource layout or guest must never pick up an older writable card.
        identity = hashlib.sha256(memoryview(image.blob)[image.start : image.end])
        identity.update(initial)
        folder = Path(root) / identity.hexdigest()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (folder / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise GuestError("COMAND storage in use. Use --fresh for a separate VM.") from None
            sd, nor = folder / "sd.img", folder / "nor.img"
            if not sd.exists() and not nor.exists():
                with sd.open("xb") as card, nor.open("xb") as flash:
                    card.write(initial)
                    flash.write(boot if reset else b"\xff" * NOR_SIZE)
            # Existing profiles keep their settings. The data component can
            # change independently of MAIN, so identify the HDD separately.
            blob, origin = map_file(image.iso, ce.DATA_COMPONENT)
            package = memoryview(blob)[origin:]
            maps_id = f"-{maps.identity}" if maps else ""
            hdd = folder / f"hdd-{hashlib.sha256(package).hexdigest()}{maps_id}.img"
            if not hdd.exists():
                with tempfile.TemporaryDirectory(dir=folder) as temp:
                    pending = Path(temp) / "hdd.img"
                    with pending.open("x+b") as disk:
                        write_hdd(disk, package, maps)
                    pending.replace(hdd)
            del package, blob
            args = []
            for bus, path, size in (
                ("sd", sd, len(initial)),
                ("pflash", nor, len(boot) if reset else NOR_SIZE),
                ("ide", hdd, HDD_SIZE),
            ):
                if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                    raise GuestError(f"Invalid VM storage {path}. Use --fresh for a temporary VM.")
                if bus != "ide":
                    name = str(path.resolve()).replace(",", ",,")
                    args.extend(("-drive", f"if={bus},index=0,file={name},format=raw"))
            del initial
            with hdd.open("rb", buffering=0) as disk, (
                maps.drive(hdd) if maps else nullcontext(str(hdd.resolve()))
            ) as source:
                name = source.replace(",", ",,")
                args.extend(("-drive", f"if=ide,index=0,file={name},format=raw"))
                # With the larger databases the 16 ns instruction time can
                # expire NStandardLib's task watchdog during map startup.
                # Keep the CE timer and watchdog running at their normal rate.
                if shift is None:
                    shift = 3 if maps else 4
                yield (*args, "-icount", f"shift={shift},sleep=off"), disk


@contextmanager
def board(image, low, extra, position=None, *, reset=False):
    """Yield the paused machine at MAIN after either path has verified the image."""
    toc = Directory(image.blob, image.start)
    if toc.base != 0x93700000:
        raise ValueError("Unexpected MAIN base")
    region = ce.Region(image.blob, image.start)
    machine = "hu45-low" if low else "hu45"
    loader = ("-device", f"loader,addr={toc.base:#x},cpu-num=0")
    if reset:
        machine, loader = "hu45-reset", ()
    extended = bool(extra)
    with closing(
        Guest(
            "qemu-board",
            machine,
            (512 if extended else 256) << 20,
            *extra,
            *loader,
            sub=Sub() if extended else None,
            position=position,
        )
    ) as guest:
        guest.debug.settimeout(20)
        offset = (toc.base & 0x1FFFFFFF) - RAM_BASE
        if reset:
            started = monotonic()
            regs = guest.registers()
            if regs[16] != 0xA0000000 or regs[22] != 0x700000F0:
                raise GuestError("Unexpected SH-4A reset PC or SR")
            if guest.read(0xA0000000, 16) != guest.read(0x80000000, 16):
                raise GuestError("Reset and cached NOR aliases differ")
            print("SH-4A reset 0xa0000000, DVD V3.13, simulated NOR and SD layout", flush=True)
            reach(guest, 0x8000D604, "NOR reset trampoline")
            reach(guest, 0x8000E050, "DDR setup")
            reach(guest, 0x8000C854, "startup loader")
            reach(guest, 0x8000CFDE, "KALE transfer complete")
            reach(guest, 0x800135A0, "SD image read")
            reach(guest, 0x8000EE92, "loader accepted image checksum")
            reach(guest, toc.base, "guest jump to MAIN")
            print(f"Reset to MAIN in {monotonic() - started:.2f}s", flush=True)
        else:
            print("Direct MAIN entry, skipping the board loader", flush=True)
            guest.mem[offset : offset + toc.size] = toc.data
        if guest.mem[offset : offset + toc.size] != toc.data or guest.registers()[16] != toc.base:
            raise GuestError("MAIN in guest RAM or startup PC differs")
        print(f"MAIN verified {toc.size:,} bytes at {toc.base:#x}", flush=True)
        yield guest, region


def usb_drive(path):
    if (
        path.is_symlink()
        or not path.is_file()
        or not path.stat().st_size
        or path.stat().st_size % 512
    ):
        raise GuestError("USB storage requires a nonempty raw file of whole 512-byte sectors")
    name = str(path.resolve()).replace(",", ",,")
    return (
        "-drive",
        f"if=none,id=stick,format=raw,readonly=on,file={name}",
        "-device",
        "usb-storage,drive=stick",
    )


def trace(
    iso,
    low,
    seconds,
    capture=None,
    window=False,
    panel_type=Panel,
    receiver=None,
    state=None,
    usb_image=None,
    position=None,
    maps=None,
    board_log=None,
    reset=False,
):
    image = ce.load(iso)
    if reset:
        state = None
    extended = bool(seconds or capture or window)
    usb = usb_drive(usb_image) if usb_image else ()
    log = ("-D", str(board_log)) if board_log is not None else ()
    # Direct MAIN controls use 256 MiB without storage. Reset needs the SD card.
    storage = drives(image, state, maps, reset=reset) if extended or reset else nullcontext(((), None))
    with (
        storage as (extra, disk),
        board(image, low, (*extra, *usb, *log), position, reset=reset) as (guest, region),
    ):
        if extended and state is not None:
            amp = Path(disk.name).with_name("amplifier.bin")
            if amp.exists():
                try:
                    with amp.open("rb") as levels:
                        guest.sub.av.amplifier = Amplifier(struct.unpack("4b", levels.read(5)))
                except (ValueError, struct.error) as error:
                    raise GuestError(f"Invalid amplifier settings in {amp}") from error
        started = monotonic()
        for name in ("nk.exe", "kernel.dll"):
            pe, _ = region.directory[name]
            rva, base = struct.unpack_from("<II", region.blob, pe + 4)
            reach(guest, base + rva, name)
        reach(guest, 0x9370965C, "USB clock setup returned")
        reach(guest, 0x93708A68, "timer interrupt")
        for name in ("filesys.dll", "device.dll", "sys.dll"):
            enter(guest, region.module(name))
        if low:
            reach(guest, 0xC0875298, "GPIO low exception path")
            kernel = region.module("k.coredll.dll")
            if reach(guest, kernel.address("RaiseException"), "RaiseException")[4] != 0xFFFFFFFF:
                raise GuestError("Unexpected GPIO exception")
            if reach(guest, REBOOT, "HAL reboot")[4] != 0x010101AC:
                raise GuestError("Unexpected reboot request")
            return
        reach(guest, region.module("dtd.dll").address("DTD_Init"), "DTD_Init")
        enter(guest, region.module("gwes.dll"))
        regs = enter(guest, region.module("hmimanager.exe"))
        if regs[22] & (1 << 30) or regs[17] != PROCESS_RETURN:
            raise GuestError("Expected HMI Manager user-mode startup")
        print(
            f"HMI Manager running in user mode {monotonic() - started:.2f}s after MAIN. Entry matches ISO.",
            flush=True,
        )
        if extended:
            with panel_type(capture, window) if capture or window else nullcontext() as panel:
                observe(guest, region, seconds, panel, window, receiver, state is not None)
            if state is not None and guest.sub.power_off:
                with tempfile.TemporaryDirectory(dir=amp.parent) as tmp:
                    pending = Path(tmp) / amp.name
                    pending.write_bytes(struct.pack("4b", *guest.sub.av.amplifier.levels))
                    pending.replace(amp)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "iso",
        type=Path,
        nargs="?",
        default=Path(__file__).resolve().parents[2] / "1668274600_0001.iso",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="power on from DVD V3.13 in temporary NOR and SD storage (default: direct MAIN)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--low", action="store_true", help="verify the GPIO 119 low reboot control")
    group.add_argument(
        "--observe",
        type=int,
        default=0,
        metavar="SECONDS",
        help="watch process starts and display activity after HMI Manager starts",
    )
    parser.add_argument(
        "--capture", type=Path, help="save changed panel frames as PNGs (default 75 seconds)"
    )
    parser.add_argument(
        "--window",
        action="store_true",
        help="open COMAND with arrows, Return, Escape and rotary input (scroll or +/-)",
    )
    parser.add_argument(
        "--no-audio", action="store_true", help="keep the Mac receiver offline and silent"
    )
    parser.add_argument(
        "--fresh", action="store_true", help="use temporary VM storage for this run"
    )
    parser.add_argument("--usb-image", type=Path, help="attach a read-only raw USB disk image")
    parser.add_argument("--maps", type=Path, help="read map files from an NTG4.5 update folder")
    parser.add_argument(
        "--mac-location", action="store_true", help="use one Mac location fix at VM startup"
    )
    args = parser.parse_args()
    if args.reset and args.low:
        parser.error("--low is a direct MAIN control")
    if args.mac_location and (not args.window or args.observe or args.capture):
        parser.error("--mac-location requires an interactive VM window")
    if args.usb_image and (args.low or not (args.observe or args.capture or args.window)):
        parser.error("--usb-image needs --window, --observe or --capture on the full board")
    maps = None
    if args.maps:
        if args.low or not (args.observe or args.capture or args.window):
            parser.error("--maps needs --window, --observe or --capture on the full board")
        from qemu_maps import Maps

        try:
            maps = Maps(args.maps)
        except (OSError, ValueError) as error:
            parser.error(f"--maps: {error}")
    if args.observe < 0:
        parser.error("--observe needs a nonnegative duration")
    if args.low and (args.capture or args.window):
        parser.error("--low stops before the display starts")
    if args.window:
        from mac_panel import host
        from receiver import Receiver, load_audio

        def run():
            position = None
            if args.mac_location:
                from location import Location

                position = Location().snapshot()
                if position is None:
                    print("Mac location unavailable. Starting without a GPS fix.", flush=True)
            receiver = None
            if not (args.no_audio or args.capture or args.observe):
                try:
                    receiver = Receiver(load_audio())
                except (OSError, AttributeError) as exc:
                    print(f"FM playback unavailable: {exc}", flush=True)
            with closing(receiver) if receiver else nullcontext():
                state = None if args.fresh or args.observe or args.capture else STATE
                trace(
                    args.iso,
                    False,
                    args.observe,
                    args.capture,
                    True,
                    receiver=receiver,
                    state=state,
                    usb_image=args.usb_image,
                    position=position,
                    maps=maps,
                    reset=args.reset,
                )

        host(run)
    else:
        trace(
            args.iso,
            args.low,
            args.observe or (75 if args.capture else 0),
            args.capture,
            usb_image=args.usb_image,
            maps=maps,
            reset=args.reset,
        )
