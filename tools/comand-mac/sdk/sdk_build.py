"""Build freestanding C as a fixed-base, little-endian SH-4 Windows CE executable."""

import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path

import ce
import pe

HERE = Path(__file__).resolve().parent
BIN = HERE.parents[2] / "target" / "comand-mac" / "sdk-toolchain" / "bin"
BASE, CORE = 0x10000, "coredll.dll"
GCC = ("gcc", "-ml", "-m4-nofpu", "-nostdlib")
CFLAGS = ("-std=c11", "-Wall", "-Wextra", "-ffreestanding", "-fno-builtin", "-fshort-wchar", "-Os", "-I", HERE)

# Link once at the final addresses. The PE import directory follows the data,
# so the assembler can reference each slot even before we know the image size.
LAYOUT = f"""
ENTRY(sdk_entry)
SECTIONS {{
    .text {BASE + pe.PAGE:#x} : {{
        *(.entry) *(.text .text.*) *(.rodata .rodata.*)
        sdk_text_end = .;
    }}
    .data ALIGN({pe.PAGE}) : {{
        sdk_data = .;
        *(.data .data.*)
    }}
    .bss (NOLOAD) : {{
        *(.bss .bss.*) *(COMMON)
        sdk_end = .;
    }}
    sdk_idata = ALIGN({pe.PAGE});
    /DISCARD/ : {{ *(.eh_frame .comment .note.*) }}
}}
"""

# Reserve eight words above the C stack so the common thunk can always read
# eight stack arguments, even if a caller at the top passes fewer. The first
# instruction is a nop to allow an entry+2 breakpoint in the CE VM.
# CE processes share the same PCs. Tag both SDK stops with this image's
# message address in caller-saved r2. A transfer can evict the entry
# page from the data TLB, so rereading the code is unreliable here.
ENTRY = """
    .section .entry,"ax"
    .align 2
    .global sdk_entry
sdk_entry:
    nop
    sts.l pr,@-r15
    add #-36,r15
    mov.l 1f,r0
    jsr @r0
     nop
    add #36,r15
    lds.l @r15+,pr
    mov.l 2f,r2
    .global _sdk_return
_sdk_return:
    rts
     nop
    .align 2
1:  .long _sdk_start
    .global _sdk_transfer
_sdk_transfer:
    mov.l 2f,r2
    .global _sdk_exchange
_sdk_exchange:
    mov.b @r4,r0
    rts
     nop
    .align 2
2:  .long _sdk_message
"""

# Both ABIs use r4-r7 and return in r0. GCC places argument five at SP, CE
# at SP+16. Keep the saved PR above the 48-byte CE frame and preserve alignment.
CALL = r"""
.Lce_call:
    mov r15,r2
    sts.l pr,@-r15
    add #-52,r15
    .irp offset,16,20,24,28,32,36,40,44
    mov.l @r2+,r0
    mov.l r0,@(\offset,r15)
    .endr
    jsr @r1
     nop
    add #52,r15
    lds.l @r15+,pr
    rts
     nop

    .macro import name,offset
    .align 2
    .global _ce_\name
_ce_\name:
    mov.l 1f,r1
    mov.l 2f,r0
    jmp @r0
     mov.l @r1,r1
    .align 2
1:  .long sdk_idata + \offset
2:  .long .Lce_call
    .endm
"""


def command(folder, tool, *args):
    result = subprocess.run([BIN / ("sh-elf-" + tool), *args], cwd=folder, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"sh-elf-{tool} failed")
    if result.stderr:
        sys.stderr.write(result.stderr)
    return result.stdout


def build(iso, sources, *, cflags=()):
    """Compile SDK source paths and the C runtime into one CE executable."""
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        run = partial(command, tmp)

        # A partial link resolves cross-file references before import discovery.
        run(
            *GCC, *CFLAGS, *cflags, "-r", "-o", "app.o", HERE / "runtime.c",
            *(Path(p).resolve() for p in sources),
        )
        undefined = run("nm", "-u", "-j", "app.o").splitlines()
        if "_app_main" in undefined:
            raise ValueError("Define int app_main(void) in one of the source files")
        exports = ce.load(iso).module(CORE).names
        imports = {}
        for symbol in undefined:
            if symbol.startswith("_ce_"):
                name = symbol[4:]
                if name not in exports:
                    raise ValueError(f"{CORE} does not export {name}")
                imports[name] = exports[name]

        libraries = [(CORE, list(imports.values()))]
        _, slots = pe.import_table(0, libraries, separate=True)
        stub = ENTRY + CALL + "".join(
            f"    import {name},{slots[CORE, ordinal]}\n" for name, ordinal in imports.items()
        )
        (tmp / "startup.s").write_text(stub)
        (tmp / "layout.ld").write_text(LAYOUT)
        run(*GCC, "-Wl,-T,layout.ld", "-o", "app.elf", "startup.s", "app.o", "-lgcc")
        rows = run("nm", "-g", "--defined-only", "app.elf").splitlines()
        symbols = {name: int(addr, 16) for addr, _, name in map(str.split, rows)}

        entry, data, end = symbols["sdk_entry"], symbols["sdk_data"], symbols["sdk_end"]
        idata = symbols["sdk_idata"] - BASE
        table = pe.import_table(idata, libraries, separate=True)[0]
        # Publish only the application's display and log buffers, input word and two
        # execution checkpoints. A saved EXE needs no matching host symbol file.
        names = ("sdk_buttons", "sdk_palette", "sdk_pixels", "sdk_exchange", "sdk_return", "sdk_message")
        export_rva = idata + len(table)
        exports = pe.export_table(
            export_rva, "Playground.exe", {n: symbols["_" + n] - BASE for n in names}
        )
        table += exports
        if idata + len(table) > pe.LIMIT:
            raise ValueError(f"CE image exceeds {pe.LIMIT} bytes")
        run("objcopy", "-O", "binary", "-j", ".text", "-j", ".data", "app.elf", "app.bin")
        raw = (tmp / "app.bin").read_bytes()
        sections = [(b".text", entry - BASE, raw[: symbols["sdk_text_end"] - entry], pe.CODE)]
        # CE zero-fills the rest of .data, including the framebuffer and palette.
        writable = raw[data - entry :]
        sections.append((b".data", data - BASE, writable, pe.DATA))
        sections.append((b".idata", idata, table, pe.DATA))
        directories = {pe.IMPORTS: (idata, 40), pe.EXPORTS: (export_rva, len(exports))}
        return pe.write(BASE, entry - BASE, sections, directories, dll=False, bss=end - data - len(writable))
