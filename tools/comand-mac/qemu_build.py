"""Link separate board and process probes against an existing macOS QEMU 11.2.0 build."""

import argparse
import json
import shlex
import subprocess
import tempfile
from pathlib import Path

from qemu_guest import OUTPUT

HERE = Path(__file__).resolve().parent


def build_probes(build, ninja):
    build = build.resolve(strict=True)
    commands = {c["output"]: c for c in json.loads((build / "compile_commands.json").read_text())}
    line = subprocess.check_output(
        [ninja, "-t", "commands", "qemu-system-sh4-unsigned"], cwd=build, text=True
    ).splitlines()[-1]
    ld = shlex.split(line)
    if ld[1:3] != ["-o", "qemu-system-sh4-unsigned"]:
        raise ValueError("Expected the macOS link command for qemu-system-sh4-unsigned")

    def compile_for(obj, source, *, board=False):
        command = commands[obj]
        original = (build / command["file"]).resolve(strict=True)
        cc = shlex.split(command["command"])
        flags = cc[
            : next(i for i, v in enumerate(cc) if v in ("-MD", "-MMD", "-MF", "-MQ", "-o", "-c"))
        ]
        if source is None and original.name == "helper.c":
            # The HU45 memory controller decodes high physical page bits
            # for the second RAM bank. Keep the CPU's direct mapping for
            # peripherals, including the 0xff... SH registers.
            source = tmp / original.name
            text = original.read_text()
            marker = "cpu_ptel_ppn(env->ptel)"
            if text.count(marker) != 1:
                raise ValueError("Unknown SH-4 page-number layout")
            source.write_text(
                text.replace(
                    marker,
                    """(env->ptel >= 0x58000000u && env->ptel < 0x68000000u)
                  ? env->ptel >> 10 : cpu_ptel_ppn(env->ptel)""",
                )
            )
        elif source is None and board:
            # Like the interpreter, allow the two single-register constants in
            # double mode. Navi uses FLDI0 at 0x4106082c on a restored boot.
            # Keep SH alignment and the disabled-FPU trap intact.
            source = tmp / original.name
            text = original.read_text()
            for opcode in ("0xf08d", "0xf09d"):
                start = text.index("case " + opcode + ":")
                end = text.index("tcg_gen_movi_i32", start)
                check = "        CHECK_FPSCR_PR_0\n"
                if text[start:end].count(check) != 1:
                    raise ValueError(f"Unknown SH-4 constant load {opcode}")
                text = text[:start] + text[start:end].replace(check, "") + text[end:]
            # gps.dll at 0xc07e0e94 divides a float constant in FR3 by
            # FR2, then widens the result via FPUL. PR is still set.
            # Interpret only that FDIV encoding as single precision. Stock
            # QEMU rejects the odd double register and CE hot-restarts.
            division = "if (ctx->tbflags & FPSCR_PR) {\n                TCGv_i64 fp0, fp1;"
            if text.count(division) != 1:
                raise ValueError("Unknown SH-4 floating-point arithmetic dispatch")
            text = text.replace(
                division,
                "if ((ctx->tbflags & FPSCR_PR) && ctx->opcode != 0xf323) {\n"
                "                TCGv_i64 fp0, fp1;",
            )
            source.write_text(text)
        elif source is None:
            # Stand in for OS alignment handling only where QEMU's user
            # mode permits it. Leave all strictly aligned ops alone.
            source = tmp / original.name
            text = original.read_text()
            marker = "#define UNALIGN(C)   MO_ALIGN"
            if text.count(marker) != 1:
                raise ValueError("Unknown SH-4 alignment policy in this QEMU build")
            source.write_text(text.replace(marker, "#define UNALIGN(C)   MO_UNALN"))
        output = tmp / source.with_suffix(".o").name
        subprocess.run(
            [*flags, "-I", original.parent, "-c", source, "-o", output],
            cwd=build,
            check=True,
        )
        return output

    def link(name, objects):
        exe = tmp / name
        subprocess.run([*ld[:2], exe, *objects], cwd=build, check=True)
        subprocess.run(["codesign", "--verify", "--strict", exe], check=True)
        subprocess.run([exe, "--version"], check=True)
        exe.replace(OUTPUT / name)
        print(OUTPUT / name)

    OUTPUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUTPUT) as folder:
        tmp = Path(folder)
        prefix = "libqemu-sh4-softmmu.a.p/"
        board = compile_for(prefix + "hw_sh4_r2d.c.o", HERE / "qemu_board.c")
        objects = ld[3:]
        helper = prefix + "target_sh4_helper.c.o"
        objects[objects.index(helper)] = compile_for(helper, None)
        translate = prefix + "target_sh4_translate.c.o"
        objects[objects.index(translate)] = compile_for(translate, None, board=True)

        def device(path, *edits):
            obj = "libsystem.a.p/hw_" + path + ".c.o"
            original = build / commands[obj]["file"]
            text = original.read_text()
            for old, new in edits:
                if text.count(old) != 1:
                    raise ValueError(f"Unknown QEMU {path} implementation")
                text = text.replace(old, new)
            source = tmp / original.name
            source.write_text(text)
            objects[objects.index(obj)] = compile_for(obj, source)

        # BLD polls TCR.UNF with interrupts disabled. Retain the underflow
        # latch independently of the masked interrupt output.
        device("timer_sh_timer", (
            "s->old_level = s->int_level;\n    s->int_level = new_level;",
            "s->old_level = new_level;",
        ))
        # BLD sets Auto CMD12 even for single-block SCR and SWITCH reads.
        device("sd_sdhci", (
            "if ((s->trnmod & SDHC_TRNS_ACMD12) != 0)",
            "if ((s->trnmod & SDHC_TRNS_ACMD12) && (s->trnmod & SDHC_TRNS_MULTI))",
        ))
        # QEMU 11.2 rechecks card presence once per byte of CMD18.
        # Return the requested portion of the current block in one call.
        device("sd_sd", (
            "    uint8_t *value = buf;",
            "    uint8_t *value = buf;\n    size_t requested = length;",
        ), (
            "*value = sd->data[sd->data_offset++];",
            """if (sd->data_offset >= blk_len || blk_len > sizeof(sd->data)) {
            *value = dummy_byte;
            return 1;
        }
        length = MIN(requested, blk_len - sd->data_offset);
        memcpy(value, sd->data + sd->data_offset, length);
        sd->data_offset += length;""",
        ))
        # SH4 builds the EHCI core for PCI. Reuse it with QEMU's MMIO wrapper.
        usb = "libsystem.a.p/hw_usb_hcd-ehci"
        if usb + "-sysbus.c.o" not in objects:
            core = usb + ".c.o"
            source = (build / commands[core]["file"]).resolve().with_name("hcd-ehci-sysbus.c")
            objects.append(compile_for(core, source))
        link("qemu-board", [board, *objects])
        # Only the single-process probe changes alignment and register layout.
        objects = ld[3:]
        for name, source in (("cpu", HERE / "qemu_cpu.c"), ("translate", None)):
            obj = prefix + f"target_sh4_{name}.c.o"
            objects[objects.index(obj)] = compile_for(obj, source)
        link("qemu-process", objects)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "build", type=Path, help="Configured and compiled sh4-softmmu build directory"
    )
    parser.add_argument("--ninja", default="ninja")
    args = parser.parse_args()
    build_probes(args.build, args.ninja)
