# Running COMAND

| Mode | Entry point | What runs |
| --- | --- | --- |
| Full VM | `./run --vm --no-audio` | The DVD’s Windows CE kernel, drivers and applications on the emulated board |
| Application interpreter | `./run --no-audio --no-location` | Original SH-4 programs with host implementations of OS services and equipment |
| SDK | `./run --sdk myapp.c` | A development build loaded by Windows CE in a temporary guest |

Use the VM for driver and integration work. Use the interpreter to isolate menu
behavior and test additional equipment. The [SDK guide](comand-ce-sdk.md) covers
native apps and virtual USB launch.

## Running Windows CE in QEMU

After [building the HU45 machine](hu45-disc-layout.md#build-the-qemu-probes),
run `tools/comand-mac/run --vm` from the project root. With no ISO argument
it reads `1668274600_0001.iso` there. The first boot opens FM. The host automatically
plays the selected [weather relay](#fm-radio). M mutes it locally.
Add `--no-audio` to stay offline. Captures and timed runs are silent.

To start at the processor reset vector, run
`tools/comand-mac/run --vm --reset --no-audio`. The original V3.13 loader
reads and checks Windows CE before starting it. This mode uses temporary
storage and discards settings on exit. The default starts directly at
MAIN and supports saved profiles. Both paths use the same CE applications.

- Left and Right tune the receiver. From the dial, press Down, Right twice
  and Return to open Sound. Press Return on Bass, Up twice and Return to
  set +2. Escape twice returns to the dial.
- If the missing map data notice appears over FM, press Return on OK.
  After startup, press Up, Left and Return from the dial to open Navi.
  An early selection can show “Reading data…” and return to FM. Once
  ready, Navi opens the map if attached. Otherwise it asks for the
  separate navigation update DVD.
- From the dial, press Up, Right three times and Return to open System.
  Select Time or Settings with the arrows and Return. The clock uses the
  host’s local time. If an early Return leaves System highlighted, wait for
  startup to settle and press Return again.
- Escape goes back. Q closes the window and asks COMAND to save. Wait for
  `Guest shutdown complete` before restarting. The VM waits up to 45 seconds
  for acknowledgement. Once CE acknowledges, it allows up to two minutes
  from window close for the final power-off signal.

Interactive sessions without `--fresh` or `--reset` reuse the SD card, NOR flash and hard disk in
`reference/comand-mac`, grouped by the contents of MAIN and the initial
card. The launcher creates a separate sparse disk per data package.
An existing profile keeps its settings. The 80 GB virtual disk initially
uses about 430 MB of host storage and grows as the guest writes.
Try Settings → Display → Night design, return to System, close with
Q and start the VM again. System should reopen in Night mode. On confirmed shutdown the VM
saves the external amplifier's treble, bass, balance and fader in the same
profile. Other settings may reset. Use `--fresh` for a
temporary session that leaves the saved profile alone. Timed runs and
captures also use temporary storage.

The initial card now includes both DA810 firmware files. The first launch
with this card creates a new profile and retains the old one.

## Navigation data

Set `MAPS` to the mounted V20 folder containing `MelcoMapUpdateSenario_45.sce`,
`HDD2` and `HDD3`. Keep the drive connected while the VM runs.

```sh
MAPS="/path/to/NTG45_Maps"
./run --vm --maps "$MAPS" --no-audio
```

The VM reads compressed files from the drive on demand and keeps a
separate local disk for that map release. Allow several minutes for the
first map to appear. Scroll or press + and − to turn the controller.
Select Navi → Map settings → Compass on map to choose when to display
the compass. For a silent test of zoom, address entry and guidance run

```sh
python3 tools/comand-mac/qemu_maps_checks.py 1668274600_0001.iso --maps "$MAPS"
```

The [navigation test](hu45-disc-layout.md#navigation-media) supplies
synthetic position and wheel data. It waits for COMAND to match the
car to a road, display a turn and finish sending voice samples to the
virtual sound device. It checks every prompt against the DMA counters and
renders the first through the host amplifier offline. In an audible window
the receiver waits for a complete direction before playing it. This delays
the prompt but keeps slow emulation from breaking it up mid-sentence.
At nominal levels, directions lower the program by about 9 dB.
In an interactive session, add
`--mac-location` to take one Core Location
reading at startup. The launcher waits up to five seconds and starts without
a signal if the reading is unavailable. The virtual tracker generates
satellite observations for that stationary point. The original CE driver
calculates the fix. Satellite time is synthetic. Use `--fresh` to discard
any position the guest saves. A single reading cannot track motion or heading.

## USB audio

Use `tools/comand-mac/run --vm --fresh --usb-image /path/to/stick.img`
to attach a read-only raw USB image to a temporary VM. Use a whole disk
image with 512-byte sectors. The launcher accepts ordinary files only.
Select Audio → USB storage. Windows CE reads the FAT32 volume and passes
the compressed tracks to the virtual DA810. Its firmware decodes them.
M mutes the host receiver. MP3 → WMA v2 → MP3 works with repeat-all.
Allow several minutes for startup. Playback can break up when the VM
runs slower than the sample clock.

After building the VM and audio library, test silently with
`python3 tools/comand-mac/qemu_usb_checks.py 1668274600_0001.iso`.
Both the USB and navigation checks accept `--reset`.
For a faster check of the DSP alone, run
`python3 tools/comand-mac/da810_checks.py 1668274600_0001.iso --all-rates`.
See [what the firmware actually plays](hu45-disc-layout.md#what-the-firmware-actually-plays).

To capture changed frames without opening a window, or run the interactive
[window test](../tools/comand-mac/qemu_window_checks.py), respectively, use

```sh
tools/comand-mac/run --vm --capture target/comand-mac/boot --observe 75
/usr/bin/python3 -EsB tools/comand-mac/qemu_window_checks.py 1668274600_0001.iso target/comand-mac/tour
```

The window check tunes FM, adjusts bass, changes the display to Night and
reboots to check persistence using temporary storage. It uses a test receiver
and waits for the selected region to settle before sending the next input.
Startup notices can cover the active menu. Dismiss them before retrying.

## Application interpreter

Run `./run --test` for a silent CPU, loader and menu check. For interactive use,
`./run --no-audio --no-location` uses simulated position and keeps radio offline.
Add `--language de` for German or `--all-sources` for extra equipment.

[AppKit](../tools/comand-mac/mac.mm) runs on the main thread. A single
[worker](../tools/comand-mac/main.py) owns the emulated processes and
publishes the finished frame. The worker interprets queued keys when they
reach the front, so a letter typed immediately after opening the keyboard
goes to the editor. Closing the window or pressing Ctrl-C drops pending
input and lets the current operation finish before cleanup.

| Area | How to exercise it |
| --- | --- |
| Radio | Seek with Left and Right. Open Info to inspect simulated station text. Digital radio uses synthetic stations with `--all-sources`. |
| Media | Press C to insert or eject an SD card. With `--all-sources`, U does the same for USB. On a keyboard these keys enter text. |
| Telephone and address book | Press 3 to open the dial screen. Use [PIM](../tools/comand-mac/pim.py) to follow contact state and [telephone](../tools/comand-mac/telephone.py) for call handling. |
| System | Press 5 for System. Follow [CarConditioner](../tools/comand-mac/system_menu.py) for the clock and display controls. |
| Online | Press 6 to open the guest [browser](../tools/comand-mac/browser.py). |

### FM radio

The [host receiver](../tools/comand-mac/receiver.py) starts after the first frame.
It maps five simulated frequencies to live [NOAA Weather Radio](https://www.weather.gov/nwr/)
speech through [WXRadio](https://noaaweatherradio.org/about.php) community relays.
The frequencies belong to the simulation. The relays can lag or drop out and
should never be used for emergency alerts.

### Host location

Opening Compass starts the [Core Location helper](../tools/comand-mac/location.mm).
macOS may ask for [location access](https://developer.apple.com/documentation/corelocation/requesting-authorization-to-use-location-services).
Leaving Compass closes the pipe and stops updates. The helper sends fixes only
to the emulator. They stay in memory. A screenshot taken with S can contain
the coordinates. Tests, capture tours and `--no-location` use the simulated
position and let left and right rotate the dial in 15-degree steps.
An [independently written SH-4 program](hu45-packaging.md#original-module-on-test-media)
handles manual turns in a separate Windows CE process. The optional `--compass-disc`
argument loads its EXE and DLL from a synthetic test ISO. When that disc
was built with `--instrument`, **I** switches between the program's own
GraphicsLib screen and the Navi dial. Left, right, wheel and host course
updates use the same guest application in both views.

The [position adapter](../tools/comand-mac/location.py) prefers the reported
[direction of travel](https://developer.apple.com/documentation/corelocation/cllocation/course).
If course is missing, it calculates a bearing after the displacement exceeds
both five metres and the sum of the two accuracy radii. Below 0.5 m/s it
ignores course. When the [heading service](https://developer.apple.com/documentation/corelocation/cllocationmanager/headingavailable%28%29)
is available it can also use true or magnetic heading while stationary.

Without a current bearing the dial keeps its last course or starts north-up.
See [test media](hu45-packaging.md#original-module-on-test-media) for the
separate compass application.

## What counts as a working menu

Opening a menu must run a guest handler. Its output determines the entries,
available actions and destinations. A real selection must change guest state or
request a simulated service. Back must leave the parent usable with its selection
intact. A decoded screen, translated label or screenshot alone cannot establish
reachability. Record the guest entry, service boundary and test for each family.
Compare journeys with the [COMAND manual](https://www.mbusa.com/content/dam/mb-nafta/us/owners/manuals/2013/audio-and-comand/MY13_NTG45_COMAND.pdf)
and distinguish equipment and market differences.

## Checking System with QEMU

This separate test compares isolated processes.
After [building both QEMU probes](hu45-disc-layout.md#build-the-qemu-probes),
run these commands from the project root for the interactive window and the
automated comparison respectively. Use arrows, Return and Escape to navigate
and Q to close.

```sh
/usr/bin/python3 -EsB tools/comand-mac/screen_probe.py 1668274600_0001.iso --qemu --window
/usr/bin/python3 -EsB tools/comand-mac/screen_probe.py 1668274600_0001.iso target/comand-mac/screen-probe/qemu --qemu
```

The [screen probe](../tools/comand-mac/screen_probe.py) runs the DVD's
HMI Manager and CarConditioner (System) in separate SH-4 QEMU processes.
The [process backend](../tools/comand-mac/qemu_process.py) uses flat writable
memory and yields at service calls. The host supplies CE services, equipment
and a fixed clock, then renders the guest display lists. This test runs
without the CE kernel. Its alignment handling and register layout apply only
to the process probe.

The nine 800 × 480 frames from Time through Settings, Display and Night
selection matched the interpreter byte for byte. The test checks key presses and releases, focus, design
state and executable code against the DVD. Both runs share the display
renderer, so the comparison checks CPU execution on this route and leaves
physical display fidelity open.

## Extending coverage

Replace individual service adapters when the running CE process handles
the same journeys. Check keyboard, mouse, equipment changes, Back and
reopening against the disc's own display. Keep map data, a paired phone
and online services separate from the application under test.

## Guest memory

The window maps the application and navigation data components
[read-only](../tools/comand-mac/disc.py). Processes share the source image.
Each still gets private guest state. Keep the ISO intact while the window
is open. Truncating a mapped file can crash the process on its next access.

An untouched guest page shares one read-only zero page. The
[memory bus](../tools/comand-mac/bus.cpp) checks permissions and reports
device writes even when a program stores zero. It allocates a private page
when the guest first writes to it.

## Performance budgets

| Wait | Workload | Target | Measurement |
| --- | --- | --- | --- |
| Open the window | One ECE payload and initial 800 × 480 frame | 3 s warm, 8 s including a cold native build | Launcher elapsed time over five starts |
| First entry | System, Telephone or address book, then Online | 1 s for System, 1.5 s each for Telephone and PIM, 3 s for Online | First usable frame |
| Shared keyboard | Open or close on a form | 100 ms p95 | 50 visits |
| Application switch | Two already running processes | 100 ms p95 | 50 round trips |
| Display | One 800 × 480 scanout | 16 ms p95 | Display submissions |
| Memory | Image and five programs | 450 MB | Resident footprint |
| Input | One controller action in an initialized tab | 50 ms at p95 including redraw | Scripted tour, excluding waits for presentation |
| FM playback | Initial station or single retune, with a working relay | 5 s | First nonzero frames before mute |
| Silence on retune | Old station | 300 ms | Output callback after station change |
| Offline audio checks | Three input rates and guest adjustments | 2 s | Synthetic packet decode and offline render |
| Local verification | Two source sets and guest dialog smoke tests | 10 s warm | Elapsed self-test time |

These are development tool targets on the host. Device operations and a native
CarPlay receiver are outside the emulation boundary.
