---
name: ntg45-board
description: Build the NTG4.5 QEMU probes or diagnose SH-4 startup, reset, interrupts, display, storage and other board devices under the DVD's Windows CE kernel.
---

# Trace the HU45 board

Start with the [board notes](../../../docs/hu45-disc-layout.md#windows-ce-boot).
The full machine runs CE and the original services. The separate `qemu-process`
probe runs individual processes with host services.

## Check the build

`./run --help` builds the host runtime. The launcher reuses the QEMU executables
in `target/comand-mac/`. After changing board C code or included headers, rebuild
with [qemu_build.py](../../../tools/comand-mac/qemu_build.py). It needs a compiled
QEMU 11.2.0 SH-4 tree, including Ninja state and `compile_commands.json`.
Follow the [build recipe](../../../docs/hu45-disc-layout.md#build-the-qemu-probes)
if that tree is missing. Set `BUILD` to the compiled tree's directory.
An installed system QEMU alone cannot link these probes.

```sh
/usr/bin/python3 -EsB tools/comand-mac/qemu_build.py "$BUILD"
```

## Isolate startup

Run from the repository root. Choose a new capture directory for each run.

```sh
dvd=1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/qemu_boot.py "$dvd"
/usr/bin/python3 -EsB tools/comand-mac/qemu_boot.py "$dvd" --reset
./run --vm --reset --no-audio --capture target/comand-mac/reset-check --observe 75
```

Direct MAIN starts at `0x93700000` and skips the loader. Reset starts at
`0xa0000000` with the disc's V3.13 loader in temporary external NOR. Neither
path establishes what a particular physical unit has in flash. Record which
path reaches kernel entry, the first timer interrupt, GWES, HMI Manager and
the first usable display. Use `--low` on
the Python probe only for the GPIO 119 reboot control. Treat a gap between display
flips as a reason to compare guest time, interrupts and disk progress before calling
it a hang.

## Follow one transaction

Find the guest access, register width and side effects in
[qemu_board.c](../../../tools/comand-mac/qemu_board.c). Check the response,
interrupt assertion, driver acknowledgement and next guest action. Preserve
unrelated bits and test the repeat or reset path. Keep application decisions in CE.

For disk changes run [qemu_storage_checks.py](../../../tools/comand-mac/qemu_storage_checks.py)
with the ISO and repeat with `--reset` when the loader is affected. For persistence,
follow the [two-boot window check](../../../docs/comand-mac-emulation.md#running-windows-ce-in-qemu).
A shutdown acknowledgement precedes final power-off. Wait for `Guest shutdown complete`
before reopening a saved profile.
