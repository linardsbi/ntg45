# Native C apps in the COMAND Windows CE VM

Status: current (2026-12-29). The SDK builds SH-4 C apps on macOS. The original DOOM engine runs under the DVD's Windows CE kernel, either directly or from a virtual USB drive alongside COMAND.

## Set up the SDK

Use the [HU45 QEMU build](hu45-disc-layout.md#build-the-qemu-probes)
and ECE 13/22.00 ISO from the [COMAND VM](comand-mac-emulation.md#running-windows-ce-in-qemu).
From the project root, build the cross compiler once.

```sh
tools/comand-mac/sdk/setup.sh
```

The [setup script](../tools/comand-mac/sdk/setup.sh) needs Apple Command
Line Tools and internet access. It checks GNU source archive hashes, builds
binutils 2.44, GCC 14.2.0 and libgcc under `target/comand-mac`, and leaves
the system compiler alone. Pass your C sources or a saved executable to
`--sdk` as in [Make an app](#make-an-app). A saved SDK executable can run without GCC.

## Play DOOM

Use the same board, compiler and DVD as above. Keep your two archives in
`tools/comand-mac` next to the launcher. It expects `DOOM-master.zip`
(linuxdoom 1.10, revision `a77dfb96`) and `doom19s.zip` (the two-volume
shareware 1.9 installer). Both stay local and unchanged.

```sh
tools/comand-mac/run --doom
tools/comand-mac/run --doom --audio --warp 1
```

The first command opens the title screen. Click the window, press Esc,
then select New Game, Knee-Deep in the Dead and a difficulty with Return.
The second command starts in Hangar with sound effects. Press F to
hear the pistol. Use `--warp 1` through `--warp 9` to start on any map
in the episode. Omit `--warp 1` to start at the title with sound.

| Action | Keys |
| --- | --- |
| Walk forward or backward | W/S or Up/Down |
| Turn | Left/Right |
| Strafe | A/D or Option + Left/Right |
| Run | Hold Shift while moving |
| Fire | F or Control |
| Use a door or switch | Space |
| Change weapon | 1–7 |
| Map, zoom or resize view, pause | Tab, −/+, P |
| Open menu, navigate, select, back | Esc, arrows, Return, Delete |
| Confirm or cancel | Y/N |
| Save or load | F2 or F3, with Fn if needed |

For a new save, pick a slot, type a short label such as `1`, then press
Return. Save labels can use W, A, S, D, Y, N and digits 1–7. Quit from
the game menu to return to CE. The six save slots
use the guest's `\disc on chip` volume in a separate VM profile under
`reference/comand-mac/doom`. With `--usb`, `--fresh`, `--frames` or `--capture`
the VM uses temporary disks. Game options reset on launch.

The [builder](../tools/comand-mac/qemu_doom.py) checks the source archive,
joins the two installer volumes in memory and verifies the 4,196,020-byte
`DOOM1.WAD`. It compiles the original engine with a [CE backend](../tools/comand-mac/doom/platform.c)
in a temporary directory. The compiled engine object stays in the ignored
build directory for faster relinks. The engine runs in a Windows CE process,
indexes the WAD's 1,264 entries and renders each frame in software.
The host presents the pixels, supplies keys and paces interactive play at
up to 35 game ticks per second. Headless checks run unpaced.

This port runs single-player in high detail. The [sound backend](../tools/comand-mac/doom/fx.c)
plays one prioritized effect at a time through the CE wave driver.
Music and network play are disabled.

### Launch from USB in COMAND

```sh
tools/comand-mac/run --doom --usb --warp 1
```

Click the COMAND window. Dismiss any startup notice with Return.
From FM, press Up and Return to open **Audio**, then Down four times
to **USB storage** and Return to select it. Wait for each highlight to
move before pressing the next key. Allow about a minute from VM startup
to Hangar in the same window. Omit `--warp 1` for the title screen or add
`--audio` for effects. Quitting the game ends this temporary VM.

The launcher creates a read-only FAT32 image with just `DOOM.EXE`
and `DOOM1.WAD`. Windows CE mounts it at `\UH`. The original HMI Manager
starts as usual. The VM also starts a small [CE companion](../tools/comand-mac/doom/usb.c)
from a temporary Launch161 entry. When the original AVUnit selects USB
on the emulated subprocessor, the VM passes that selection to the companion
as `SDK_ACTION`. The companion calls `CreateProcessW` for `\UH\DOOM.EXE`.
The game checks its path with `GetModuleFileNameW` and reads `\UH\DOOM1.WAD`.
In two checks with one file left off the stick, CE reported file not
found (error 2) without the EXE, and DOOM started but reported no data
files and returned 1 without the WAD.

The stock menu chooses an audio source. The companion provides the launch
action in this VM only. The [stock application manager](hu45-packaging.md#who-launches-the-programs)
and the original ISO stay unchanged. COMAND keeps running while the SDK
handles the game's display and controls. USB mode uses the navigation
VM's 8 ns per instruction to give the game more CPU time. Direct launch
is faster and keeps saves between sessions.

On 2026-12-29 we compared two cold boots of ECE 13/22.00 with the same
two files. We traced QEMU's `scsi_disk_dma_command_READ` events and
matched the sectors to the FAT32 directory. With no companion, selecting
**USB storage** showed “No playable files”. In five minutes of observation
after selection, CE read the directory but neither file. With the
companion, CE read 516 distinct sectors of the EXE
and 3,784 of the WAD before the first Hangar frame. That frame matched
direct launch. This tests the Audio menu in the VM. We haven't found a
stock menu command for launching USB applications.

For a silent check, add `--capture target/comand-mac/doom-usb`. The VM
drives the same menu using controller events. The `comand` subfolder
holds the menu frames. The frame limit counts only game frames.

## Make an app

Save this as `myapp.c`. Hold Left or Right to move the square.

```c
#include "sdk.h"

int app_main(void) {
    sdk_palette[1] = 0x35edd1;
    int x = 160;
    for (;;) {
        unsigned keys = sdk_keys();
        if (keys & SDK_BACK) return 0;
        if ((keys & SDK_LEFT) && x > 0) --x;
        if ((keys & SDK_RIGHT) && x < 312) ++x;
        memset(sdk_pixels, 0, sizeof(sdk_pixels));
        for (int y = 96; y < 104; ++y) memset(&sdk_pixels[y][x], 1, 8);
        sdk_present();
        sdk_sleep(33);
    }
}
```

Compile and run, save the executable, or capture one frame without a window.

```sh
tools/comand-mac/run --sdk myapp.c
tools/comand-mac/run --sdk myapp.c --build target/comand-mac/myapp.exe
tools/comand-mac/run --sdk target/comand-mac/myapp.exe --capture target/comand-mac/myapp
```

Pass multiple C files together. Use `--iso PATH` if the DVD image is
outside the project root. With `--frames N` the VM runs headlessly up to
N frames or until the app returns. With `--capture DIR` it saves a PNG
for each frame and any audio from the guest as `sound.wav`. Capture
defaults to one frame. A frame limit can end the VM before the app exits.

Both `--sdk` and `--doom` start muted. Add `--audio` for interactive
playback on the host's current output device. The [host audio driver](../tools/comand-mac/audio.mm)
streams 22,050 Hz stereo from CE's SSI0 port, skips idle blocks and keeps
up to 250 ms of the newest audio when the guest runs ahead. Captures,
frame-limited runs and builds reject `--audio`.

The [header](../tools/comand-mac/sdk/sdk.h) declares the API.

- Set `sdk_palette` to 256 colours in 0x00RRGGBB format and fill
  `sdk_pixels[y][x]` with 8-bit indices. Call `sdk_present()` for each frame.
  The host centres the 320 × 200 image at 640 × 480 on the 800 × 480 panel.
- `sdk_keys()` returns a bit mask of held keys and new taps. Return and
  Space both set `SDK_ACTION`. Use `sdk_keys_extended()` for distinct
  `SDK_ENTER`, modifiers and the other keys in the header. Test bits
  independently for simultaneous movement. Use `sdk_millis()` and
  `sdk_sleep(ms)` for the guest clock. Its speed relative to wall time varies.
- `sdk_log(text)` prints up to 255 bytes of UTF-8 to the launching terminal.
- `sdk_play_pcm(samples, count)` copies signed 16-bit mono samples at
  22,050 Hz. One effect plays asynchronously. Pass `NULL, 0` to stop it.
  The CE wave driver duplicates each sample onto the two SSI0 channels.
- Repeat `--data PATH` to add read-only files under `\Windows`. For
  `--data assets/level.bin`, call `sdk_open(L"\\Windows\\level.bin")`.
  Names must be unique ignoring case, up to 63 ASCII letters, digits,
  underscores, dots or hyphens, starting with a letter, digit or underscore.
  The EXE and data have about 13.7 MiB together. The launcher checks the
  actual space before video RAM. `sdk_read` returns the number of bytes
  read, zero at EOF or −1 on failure. `sdk_seek` uses absolute offsets.
- Return an integer from `app_main`. The launcher verifies control returns
  to CE and prints the result. Shell exit codes outside 0–255 map to 1.

## What runs inside the VM

The [launcher](../tools/comand-mac/qemu_sdk.py) uses direct MAIN entry.
QEMU first verifies the 62,021,984 bytes of MAIN against the ISO. Before
the CPU starts, the launcher extends the file table in temporary guest
RAM. Direct launch changes Launch160 in the in-memory registry to start
Playground.exe in place of HMI Manager. USB mode keeps Launch160 and
adds only the companion to that table. Windows CE loads the executable,
binds its imports and runs the app in user mode. This leaves the ISO and
saved COMAND profiles untouched. It creates no update media.

The [linker](../tools/comand-mac/sdk/sdk_build.py) builds a fixed-base
little-endian SH-4 PE. It looks up `ce_` functions by name in the local
coredll.dll and writes distinct lookup and address tables for CE. The
[runtime](../tools/comand-mac/sdk/runtime.c) uses the guest for timing,
heap, file and wave calls. Additional `ce_` declarations need the exact
function signature. The assembly bridge covers up to twelve 32-bit
integer or pointer arguments and a 32-bit result. It does not handle
variable arguments, floating-point or structure arguments to CE functions.

C11 is freestanding, with 16-bit wide characters, software floating point
and the library calls in the header. The executable's virtual image has
a 1 MiB SDK limit and a 64 KiB stack. Allocate large buffers on the heap.

The image's desktop display driver does no drawing. The app renders every
pixel. The launcher reads the palette and pixels one resident page at a
time over QEMU's private debug connection and supplies the button word.
Drawing through the unit's own graphics stack and installing on hardware
remain untested. An existing game also needs
its engine sources, data and platform-specific I/O adapted to this API.

## Verification and performance

```sh
/usr/bin/python3 -EsB tools/comand-mac/qemu_sdk_checks.py 1668274600_0001.iso --capture target/comand-mac/sdk-check
/usr/bin/python3 -EsB tools/comand-mac/qemu_sdk_checks.py 1668274600_0001.iso --window
/usr/bin/python3 -EsB tools/comand-mac/qemu_doom_checks.py 1668274600_0001.iso --capture target/comand-mac/doom-check
/usr/bin/python3 -EsB tools/comand-mac/qemu_doom_checks.py 1668274600_0001.iso --usb --window
```

The [DOOM walk](../tools/comand-mac/qemu_doom_checks.py) checks title,
menu, Hangar, pistol flash, automap and save frames. It verifies audio
during firing and loads the same save after restarting QEMU. Add `--usb`
for a third boot that selects USB in COMAND, checks the opening and
firing frames in Hangar and exits through CE. Add `--window` to test AppKit
keys and delivery to a silent audio device on the USB boot if requested,
otherwise on the first boot. Use `--episode` to play all three recorded
demos back to the title and check each of the nine maps. These checks
use their own temporary profile.

The [SDK checks](../tools/comand-mac/qemu_sdk_checks.py) run a small C probe.
It read a 12 MiB file into guest heap memory,
exercised seeks, short reads and EOF, and sent 4,096 matching sample pairs
through the emulated audio DMA. Three complete RGBA frames matched the
expected patterns across all 256 palette entries. The window check also
sends local key events through AppKit. Both runs verified a signed exit status.

| Wait | Workload | Target |
| --- | --- | ---: |
| Compiler setup | GNU sources, four jobs, empty cache | 30 min |
| Edit and build | Runtime and SDK probe, 4,096-byte EXE | 2 s |
| Boot to first frame | Built probe, temporary storage | 15 s |
| Panel handoff | 65,024 bytes and conversion per frame, mean | 16 ms |
| First DOOM build | Local engine sources, four jobs | 10 s |
| Rebuild DOOM | Cached engine, recompile CE backend and link | 2 s |
| Boot DOOM to title | Temporary storage and shareware WAD | 15 s |
| Direct DOOM in the host window | 350 ticks turning, moving and firing in Hangar | 35 ticks/s |
| COMAND to USB DOOM | Cold boot, AppKit menu selection and first Hangar frame | 90 s |
