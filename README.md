# NTG4.5 COMAND on macOS

Run COMAND from a local Telematics DVD image without a vehicle connection.
Boot Windows CE in QEMU, inspect individual applications in the host interpreter
or build SH-4 apps for the guest.

See [open questions](docs/open-questions.md) for known gaps and ways to test them.

## Run COMAND

After [building the QEMU probes](docs/hu45-disc-layout.md#build-the-qemu-probes),
run this command from the project root with `1668274600_0001.iso` in place.

```sh
./run --vm --no-audio
```

The first boot opens the FM screen. Use the arrow keys, Return and Escape.
Add `--fresh` for temporary disks. Without `--no-audio`, the interactive VM can
play live radio through the host. Captures and timed runs stay silent.

| Task | Command |
| --- | --- |
| Show the board options | `./run --vm --help` |
| Try the application interpreter | `./run --no-audio --no-location` |
| Test the interpreter and disc reader offline | `./run --test` |
| Capture a silent VM boot | `./run --vm --capture target/comand-mac/boot --observe 75` |
| Build and run a C app | `./run --sdk myapp.c` |
| Start DOOM from the virtual USB drive | `./run --doom --usb --warp 1` |

The root [launcher](run) forwards arguments to [tools/comand-mac/run](tools/comand-mac/run).
Commands in the [technical notes](docs/README.md) use the longer path and work from here.
The [agent guide](AGENTS.md#choose-the-relevant-skill) links the repository skills for
development, testing and review.

## Build prerequisites

1. Install Apple's Command Line Tools on macOS with Apple silicon. Supply your own
   ECE 13/22.00 Telematics DVD image as `1668274600_0001.iso` in the project root.
   Run `./run --help` to compile the host runtime.
2. For the VM, [build the HU45 QEMU board](docs/hu45-disc-layout.md#build-the-qemu-probes).
   For navigation, [point the VM at your map media](docs/comand-mac-emulation.md#navigation-data).
3. For C apps, [build the SH-4 toolchain](docs/comand-ce-sdk.md#set-up-the-sdk).
   The [DOOM port](docs/comand-ce-sdk.md#play-doom) also needs the original
   source and shareware ZIP files in `tools/comand-mac/`.

Keep this repository private. Firmware, maps, game archives, build output under
`target/` and saved guest disks under `reference/` stay outside Git. Keep a
backup of the disks if you need to preserve settings or saved games.
