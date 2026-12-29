"""Play the supplied DOOM 1.9 shareware episode using linuxdoom 1.10 in the Windows CE VM."""
import hashlib
import io
import re
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep

import qemu_sdk
from qemu_boot import STATE
from qemu_sd import write_stick
from sdk import sdk_build

HERE = Path(__file__).resolve().parent
PORT = HERE / "doom"
ENGINE = HERE / "DOOM-master.zip"
SHAREWARE = HERE / "doom19s.zip"


def wad(archive=SHAREWARE):
    # The two DOS installer volumes concatenate to a self-extracting ZIP.
    try:
        with zipfile.ZipFile(archive) as outer:
            parts = outer.read("DOOMS_19.1") + outer.read("DOOMS_19.2")
        with zipfile.ZipFile(io.BytesIO(parts)) as inner:
            data = inner.read("DOOM1.WAD")
    except (KeyError, zipfile.BadZipFile) as exc:
        raise ValueError(f"Expected the two-volume DOOM 1.9 shareware archive at {archive}") from exc
    if hashlib.sha256(data).hexdigest() != "1d7d43be501e67d927e415e0b8f3e29c3bf33075e859721816f652a526cac771":
        raise ValueError("Expected the DOOM 1.9 shareware IWAD")
    return data


def adapt(name, text):
    # This SDK has no Unix headers. Our CE declarations cover the single-player build.
    text = re.sub(r'^#include\s+(<.*?>|"stdlib\.h")', '', text, flags=re.M)
    if name == "m_bbox.h":
        text = '#include "doomtype.h"\n' + text
    elif name == "doomdef.h":
        text = re.sub(r"^#define SNDSERV.*$", "", text, flags=re.M)
    elif name == "dstrings.c":
        # Two missing commas join separate quit prompts into lines too long for M_Drawer.
        text = re.sub(r'"\n(\s*// (?:QuitDOOM II|FinalDOOM))', r'",\n\1', text)
    elif name == "s_sound.c":
        text = re.sub(r"(\nS_ChangeMusic\s*\([^)]*\)\s*\{).*?\n}", r"\1\n}", text, flags=re.S)
    elif name == "g_game.c":
        # The WAD's three recorded demos are from 1.9. Their command format is unchanged.
        text = text.replace("*demo_p++ != VERSION", "(*demo_p++ != 109 && demo_p[-1] != VERSION)")
        text = text.replace("M_WriteFile (name, savebuffer, length);",
                            "boolean saved = M_WriteFile (name, savebuffer, length);")
        text = text.replace("= GGSAVED;", '= saved ? GGSAVED : "SAVE FAILED";')
    elif name == "m_misc.c":
        text = text.replace("close (handle);", "if (close (handle)) return false;", 1)
    elif name == "p_spec.c":
        # getNextSector returns NULL for one-sided lines. GCC otherwise emits an abort.
        lookup = "s2 = getNextSector(s1->lines[0],s1);"
        text = text.replace(lookup, lookup + "\n        if (!s2) continue;")
        text = text.replace("(!s2->lines[i]->flags & ML_TWOSIDED)", "!(s2->lines[i]->flags & ML_TWOSIDED)")
    elif name in ("d_main.c", "d_net.c"):
        text = re.sub(r"\+\+(eventhead|eventtail)", r"\1 + 1", text)
        # The original NetUpdate tests singletics only after queuing a second input.
        text = text.replace("void NetUpdate (void)\n{", "void NetUpdate (void)\n{\n    if (singletics) return;")
    elif name == "m_fixed.c":
        # Use the upstream integer division path on the no-FPU target.
        text = re.sub(r"#if 0\n(.*?)#endif.*?\n}", r"\1}", text, flags=re.S).replace("a<<16", "a * FRACUNIT")
    elif name == "am_map.c":
        text = re.sub(r"^(\s*(?:static|register)\s+)(\w+\s*(?:= 0;|;))", r"\1int \2", text, flags=re.M)
    elif name == "r_data.c":
        text = text.replace("} maptexture_t;", "} __attribute__((packed, aligned(2))) maptexture_t;")
    elif name == "r_things.c":
        # sprnames has exactly NUMSPRITES elements, with no trailing NULL.
        text = text.replace("while (*check != NULL)", "while (check < namelist + NUMSPRITES && *check)")
        text = text.replace("intname = *(int *)namelist[i];", "memcpy(&intname, namelist[i], 4);")
    elif name == "w_wad.c":
        # Unused profiling code reserves another 100,000 bytes of static storage.
        text = text.split("// W_Profile\n")[0]
    elif name == "m_menu.c":
        text = text.replace("detailLevel = 1 - detailLevel;", "detailLevel = 0;")
    return text


def engine_object(tmp):
    """Keep the original engine separate so editing the CE backend only relinks it."""
    flags = (*sdk_build.GCC, *sdk_build.CFLAGS, "-O2", "-DNORMALUNIX", "-DSNDSRV",
             "-fcommon", "-fwrapv", "-fno-strict-aliasing", "-include", PORT / "port.h", "-w")
    key = hashlib.sha256(repr(flags).encode())
    key.update(sdk_build.command(tmp, "gcc", "-dumpfullversion").encode())
    for path in [PORT / "port.h", sdk_build.HERE / "sdk.h", *sorted(tmp.glob("*.[ch]"))]:
        key.update(path.name.encode())
        key.update(path.read_bytes())
    cache = tmp.parent / f"doom-{key.hexdigest()[:20]}.o"
    if not cache.exists():
        def compile_one(path):
            sdk_build.command(tmp, *flags, "-c", path.name)
            return path.with_suffix(".o")

        with ThreadPoolExecutor(4) as pool:
            objects = list(pool.map(compile_one, sorted(tmp.glob("*.c"))))
        sdk_build.command(tmp, *sdk_build.GCC, "-r", "-o", "engine.o", *objects)
        (tmp / "engine.o").replace(cache)
    return cache


def build(iso, archive=ENGINE, *, warp=None, usb=False):
    qemu_sdk.require_compiler()
    raw = archive.read_bytes()
    if hashlib.sha256(raw).hexdigest() != "51a7f4082eaa49259d666c27427b5df3c1f3837078dbcbcfb8f6ca6ceae90033":
        raise ValueError(f"Expected the linuxdoom 1.10 source ZIP at revision a77dfb96 in {archive}")
    with tempfile.TemporaryDirectory(dir=qemu_sdk.OUTPUT) as folder, zipfile.ZipFile(io.BytesIO(raw)) as source:
        tmp = Path(folder)
        for member in source.namelist():
            match = re.fullmatch(r"DOOM-master/linuxdoom-1\.10/(\w+\.[ch])", member)
            if not match or match[1].startswith("i_") and match[1].endswith(".c"):
                continue
            data = adapt(match[1], source.read(member).decode("latin-1"))
            (tmp / match[1]).write_text(data)
        flags = ["-I", tmp, "-fcommon"]
        if usb:
            flags.extend(("-DDOOM_USB", "-DSDK_INIT=0"))
        if warp is not None:
            flags.append(f"-DDOOM_MAP={warp}")
        return sdk_build.build(iso, [engine_object(tmp), PORT / "platform.c", PORT / "fx.c"], cflags=flags)


def usb_game(iso, folder, exe, iwad):
    stick = folder / "doom.img"
    write_stick(stick, ((b"DOOM    EXE", exe), (b"DOOM1   WAD", iwad)))
    helper = sdk_build.build(iso, [PORT / "usb.c"], cflags=("-DSDK_INIT=161",))
    return qemu_sdk.UsbLaunch(stick, helper, "DOOM.EXE")


class DoomPanel(qemu_sdk.AppPanel):
    """Pace one input poll per game tic. Wipes and headless tests run independently."""
    title = b"DOOM - Windows CE"
    next_tick = 0.0

    def keys(self):
        if self.mac and self.frames:
            now = monotonic()
            if self.next_tick > now:
                sleep(self.next_tick - now)
            self.next_tick = max(self.next_tick + 1 / 35, now)
        return super().keys()


def main():
    parser = qemu_sdk.app_parser("--doom", __doc__)
    parser.epilog = "Put DOOM-master.zip and doom19s.zip beside tools/comand-mac/run. See docs/comand-ce-sdk.md."
    parser.add_argument("--fresh", action="store_true", help="Use a temporary VM with empty save slots")
    parser.add_argument("--usb", action="store_true",
                        help="Start COMAND and select Audio > USB storage to launch DOOM in a temporary VM")
    parser.add_argument("--warp", type=int, choices=range(1, 10), help="Start directly on a map in episode 1")
    args = qemu_sdk.app_args(parser)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        iwad = wad()
        start = monotonic()
        exe = build(args.iso, warp=args.warp, usb=args.usb)
        print(f"Built {len(exe):,}-byte SH-4 DOOM in {monotonic() - start:.2f} s", flush=True)
        if not (args.frames or args.capture):
            if args.usb:
                print("Select Audio > USB storage in COMAND. From FM press Up, Return, Down four times, Return.")
                print("This USB session uses temporary save slots.")
            print("Enter selects, Esc opens the menu. Move with WASD, turn with arrows, fire with F, use with Space.",
                  flush=True)
        if args.usb:
            return qemu_sdk.launch(args, exe, [], DoomPanel, usb=usb_game(args.iso, root, exe, iwad))
        data = root / "DOOM1.WAD"
        data.write_bytes(iwad)
        state = None if args.fresh else STATE / "doom"
        return qemu_sdk.launch(args, exe, [data], DoomPanel, state=state)


if __name__ == "__main__":
    qemu_sdk.cli(main)
