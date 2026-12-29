# Inside the NTG4.5 Telematics DVD

Status: research (2026-12-29). QEMU runs the Windows CE image and DSP firmware from 1668274600-0001. The guest plays USB tracks and can use separate map data. Installation and recovery on hardware remain unverified.

The emulator targets HU45 ECE 13/22.00, application A1729022805 and
language data A1729028403. The application contains the Windows CE kernel,
drivers and programs. Road maps come from separate navigation media.

## Reproduce the inventory

Run these commands at the project root with the original disc image. The first
shows the candidate, the second the recorded data release and the third all builds.

```sh
python3 -B tools/comand-mac/package.py inventory 1668274600_0001.iso
python3 -B tools/comand-mac/package.py inventory 1668274600_0001.iso E293EX_D.HB2
python3 -B tools/comand-mac/package.py inventory 1668274600_0001.iso --all
```

The [inspector](../tools/comand-mac/package.py) checks both disc trees, each
[HB2 directory](../tools/comand-mac/hubin.py) and the bounds, size and SH-4
type of each CE region. The CE column counts bytes already in the bodies column.
The inventory checks directory structure and bounds. Use the
[packaging checks](hu45-packaging.md) to compare reconstructed data.

## ECE application layout

Offsets start at zero in `E311E1_C.HB2`. Lengths in this table include alignment.

| Start | Bytes | Contents |
| ---: | ---: | --- |
| 0 | 142,240 | Header, 40 groups and 1,354 file records |
| 142,240 | 1,489,560 | Four TGW members and four padding bytes |
| 1,631,800 | 13,282,956 | SWDL, 156 modules and 14 files |
| 14,914,756 | 62,021,984 | MAIN, 184 modules and 35 files |
| 76,936,740 | 44,188,528 | Remaining files and 1,051 padding bytes |
| **121,125,268** | **0** | End of file |

Both CE tables list `nk.exe`, `Diag.exe` and `HMIManager.exe`. They share
151 module names. Only MAIN lists AVUnit, Browser, CarConditioner, CommManager,
DataServer, Navi, PIM and Telephone. That split and the shared base address
(`0x93700000`) hold in all 14 builds. The names and contents suggest separate
update and normal environments. They do not establish the boot sequence or a
second copy of the running system.

## Processor and memory

MAIN contains the operating system as well as the applications. Both regions
in the ECE candidate include `kernel.dll`, `device.dll` and `gwes.dll`.
Both copies of `nk.exe` identify the SH7775
at RVA `0x19f4`. The binaries require SH-4 instruction emulation on an ARM64 host.
The [SH7775 uses an SH-4A core](https://linuxdevices.org/in-car-navigation-processor-gains-3d-engine/).
QEMU already models [SH-4A in its SH7785 CPU](https://github.com/qemu/qemu/blob/master/target/sh4/cpu.c#L228-L235).
That gives a new machine a CPU to try. The existing [R2D board](https://github.com/qemu/qemu/blob/master/hw/sh4/r2d.c)
uses an SH7751R, the SH7750 peripherals and an SM501 display controller.

One mismatch is measurable before boot. Applying [QEMU's direct address mapping](https://github.com/qemu/qemu/blob/master/target/sh4/helper.c#L357-L382)
to MAIN's ROM base puts its 62,021,984 bytes at `0x13700000` through
`0x1722615f`. R2D's 64 MiB SDRAM covers `0x0c000000` through `0x0fffffff`.
The machine needs a mapping for MAIN. This calculation describes QEMU's view,
without assuming where COMAND stores the image on the physical board.

## Windows CE boot

The [HU45 machine](../tools/comand-mac/qemu_board.c) runs the kernel and
starts the original HMI Manager.
The [boot check](../tools/comand-mac/qemu_boot.py) verifies the 62,021,984
bytes of MAIN in RAM. The default starts at `0x93700000` and assumes the
loader has already run. Windows CE handles process creation. The trace passes USB clock
setup, the timer interrupt, `filesys.dll`, `device.dll`, `sys.dll`, `DTD_Init`
and `gwes.dll`. Because user addresses overlap, the check requires user mode,
the CE startup return address and 128 live bytes matching the DVD after the
first instruction at `0x000cfd78`.

With `--reset`, the CPU starts at `0xa0000000` with SR `0x700000f0`.
It executes the DVD's V3.13 loader from temporary external NOR. The
loader sets up DDR, checks and streams KALE V05, then reads MAIN via
SD commands and DMA. Its own checksum passes at `0x8000ee92`. It jumps
to MAIN without a host preload or PC override. All 62,021,984 bytes
matched the DVD after 5.92 seconds. CE then reached HMI Manager and
drew the FM dial. A separate trial with a damaged installation record
entered the loader's recovery path at `0xa8020000`.

The loader's tables describe a 4 MiB NOR with eight 8 KiB bottom
sectors and 63 64 KiB sectors. The VM reconstructs an installed
descriptor at `0x80000` and places MAIN after the 64 MiB resource
partition on a temporary 128 MiB card. These placements do not establish
the original card layout. The board counts configuration bytes and
models the FPGA handshake and idle SUB response. The FPGA logic itself
does not execute. The board uses QEMU's SH7785 core for the
SH7775 identified by the kernel. Physical straps and flash IDs remain
unverified. This test does not run the update installer.

The board implements a subset of the MMU registers and TLB arrays, timer
interrupts, USB clock, CFI02 NOR, GPIO and MBX status registers. With
256 MiB at `0x08000000`, pin 119 high allows startup. Holding that input low
reaches `RaiseException(0xffffffff)` in the system driver's startup path
and then a HAL reboot request. Its physical idle level is unknown. A separate
288 MiB low-input run reached the exception without a reboot in 20 seconds.

The current board uses a 50 MHz timer input. MAIN sets channel zero
to divide by four with a reload of 12,498. Its interrupt handler at
`0x93708a68` advances the CE millisecond count by one. The measured
virtual interrupt interval changed from 0.833 ms at 60 MHz to 1.000 ms.
This calibrates CE time without establishing the physical oscillator.

The interactive run uses instruction-based time and two 256 MiB banks at
`0x08000000` and `0x58000000`. The board build preserves the high physical
page bits for the second bank. Otherwise a guest clear at `0x5f000000`
aliases the processor registers at `0x1f000000` and disables translation.
The [resource card](../tools/comand-mac/qemu_sd.py) gives the guest SD
driver a 64 MiB FAT16 volume with the DVD's 716 graphics files
(33,786,812 bytes) and three navigation resources
(`FLVoice.dat`, `CT_c_njtan.a` and `KR_k_njbase.a`). The guest DSP drivers
also name `BootCode.img` and `DA810FW.img` under `rdata`. Including these
files changes the initial card hash, so the launcher gives the new layout
a separate profile and retains the old one. QEMU models the SD
controller, DMA and interrupts.
The guest mounts the volume and reads its own artwork. It creates `Backup1`
and `Backup2` and uses 64 KiB flash sectors. Direct interactive boots reuse the
card and a 16 MiB flash image. The flash part IDs and capacity are estimates.
On window close the SUB sends `0x8185`. The guest replies with `0x8106`,
flushes state and sends `0x8107` before the launcher exits.

Two fresh ECE 13/22.00 trials on 2026-12-28 started with erased NOR.
One closed on FM, the other on System after selecting Night design.
The final NOR images were byte-identical. Only two 64 KiB sectors changed.

* At startup, `0x1c0000` acquired the `NTG45BKUPTBL` directory. Its header
  and 55 named records match `NSystemInfoLib.dll`. The seven groups marked
  `disc on chip` list 44 files, exactly the names in `Backup2` on both cards,
  including `HMI_SYS` and `AV_DAT`. Other entries describe exception records,
  monitor settings and part numbers. A directory entry alone gives no
  evidence of a populated record.
* Between window close and the guest's shutdown confirmation only
  `0x1e0000` changed. The sector had 65,490 zero bytes and 46 nonzero
  bytes. This coincides with the system driver's SRAM flush to the flash
  driver. The meanings of the individual fields are unverified.

A third boot with only the saved System card and erased NOR restored
Night design and the System clock without input. These trials start at
MAIN and cannot establish the NOR contents of a factory unit.

Restoring saved state exposed an illegal instruction at `0x4106082c` in
`Navi_dll.dll`. The board build follows the [interpreter](comand-mac-emulation.md)
and accepts `FLDI0` and `FLDI1` with `FPSCR.PR` set. This compatibility choice
goes beyond the [SH-4A manual, sections 10.3.8–9](https://www.renesas.com/en/document/mas/sh-4a-software-manual#page=406).
The same saved card now reaches System. The CPU's actual behavior here is unknown.

The ATA controller at `0xffc60100` delegates identification and programmed
I/O to QEMU IDE. For 28-bit DMA reads and writes the guest supplies address and length
pairs through register +0x98. Bit zero marks the last address. Completion
raises interrupt `0x5e0`. DMA completion supplies its own ATA status.
Reusing the status of an earlier rejected command caused a 0.44-second
reset and retry when reading the root directory.

Without map media the sparse 80 GB disk uses three primary and two
logical FAT16 volumes in five 512 MiB slots. The remaining space includes raw guest writes near
sector 156,241,808. The physical geometry remains unknown. The guest's
`NEventWatcher.exe` mounts `DSK2:` partitions `Part00` through `Part04`
as `HDD` through `HDD5`. Navi reported all five available. The DVD supplies
105 files for `HDD` and `HDD4` from [A1729028403](#language-and-navigation-data).
An independent directory walk matched all 425,876,208 file bytes to the
package. The initial sparse HDD occupies about 430 MB.

The [storage check](../tools/comand-mac/qemu_storage_checks.py) matched
sector zero, all five FAT reads (65,536 bytes each)
and the first 4 KiB of each of the six navigation resources. It compared
462 DMA writes with the resulting disk sectors. Twelve changed existing
bytes. The controller checks the complete descriptor chain before writing.

With a USB image attached the board adds a high-speed EHCI controller at
`0x1fe70000`. The shared USB interrupt at `0x580` reaches the guest handler
at `0x9370cf50` with the EHCI status bit set. OHCI stays inactive. The
[USB check](../tools/comand-mac/qemu_usb_checks.py) reached `USBDeviceAttach`
and `DSK_Init`. It checks sector zero, the FAT at 32 and the root at
4128 on a disposable 128 MiB FAT32 volume. The synthetic MP3 starts in
cluster 64 (sector 4190), outside the 16-sector directory read. A directory
entry in guest RAM establishes enumeration only. With the stick attached
at boot, NEventWatcher's mount code ran through `0xe107a` and `0xe1cc0`.
A separate run matched AVUnit instructions at `0x4fd5c` and `0x4d57c`
after 114.7 seconds. This confirms entry to the media checks without
identifying the volume being checked at those instructions.

### DSP startup and clocking

The guest loads all five DSP stream drivers. The [board](../tools/comand-mac/qemu_board.c)
wires GPIO 48 to reset and maps the 16-bit [host port](../tools/comand-mac/da810_hpi.h)
at SH physical address `0x18000000`. The driver uses its alias `0xb8000000`.
It pulses reset for 10 ms, uploads 6,976 bytes from `BootCode.img` to
`0x80000000`, verifies those bytes, the version and entry point, then raises
DSPINT. The VM models the on-chip boot ROM handoff at this edge.
This ROM is separate from the SH-4A loader. The host port tracks
halfword pairs, eight-word prefetch and four-word write bursts. A
partial burst times out after an estimated 160 SYSCLK2 ticks. Bus
contention and the resulting host wait time remain unmeasured.

From that point the [C674x interpreter](../tools/comand-mac/da810.h) runs
the original instructions. The bootstrap posts `0x77777777` at `0x1181fff8`
and raises HINT on pin 163. CE acknowledges at `0xc0b4baa0` and completes
the second transfer at `0xc0b4beac`. The bootstrap polls through this
transfer, posts `0x99999999` and branches to `0xc022f000` in the image
from the 16 records of `DA810FW.img`. At `0xc0316fa4` all 335,421 bytes
copied from 344 initialization records matched their destinations in a
standalone boot. The scheduler reaches `0xc0145248`. A reset during playback
requires another upload. A silence test after that upload found no samples
from the preceding track.

- Integer and floating-point packets share registers, predicates, branches
  and a delayed write queue. The [loop buffer](../tools/comand-mac/da810_loop.h)
  overlaps instructions across iterations and drains on interrupts. Stores
  capture their operands in E1. Loads and stores touch the bus in E3 and
  loads retire in E5. A cross-register-file dependency can hold the pipeline
  for a clock while peripherals continue. Parallel accesses that contend
  for the same L1D bank add one clock in E3. A missed stall on loop replay
  raises an exception only for an active consumer. In a separate fault
  injection test, the original handler at `0x80001c20` distinguished this
  from NMI, recorded the cause and stopped in its fault loop. See the
  [CPU manual, chapters 3–7](https://www.ti.com/lit/ug/sprufe8b/sprufe8b.pdf).
- The [memory model](../tools/comand-mac/da810_cache.h) tracks L1P, L1D,
  L2, evictions, cache operations and snooping of local L2 RAM.
  Following the [C6747 memory map, table 3-4](https://www.ti.com/lit/ds/symlink/tms320c6747.pdf),
  CPU accesses through the local and global L2 windows share storage.
  CPU and DMA writes leave the reconstructed ROM tables intact. HPI and
  EDMA access external backing memory. The guest writes back alternating
  55,296-byte output buffers at `0xc0214000` and `0xc0221800`. Disabling
  local snooping in a comparison run stalled bootstrap communication.
  The model lets four stores queue and drains posted writes on a miss.
  A block writeback keeps its word count busy and publishes each dirty
  line to RAM as the transfer completes. With a 16-bit SDR bus at 48 MHz
  and CAS 3, a cold 128-byte read takes 402 core clocks and a write takes
  384. This assumes an open row without refresh or competing masters.
  See [SPRUFK5A, chapter 4](https://www.ti.com/lit/ug/sprufk5a/sprufk5a.pdf).
- Timer64P0, EDMA3 region 1 and UHPI raise events 4, 8 and 34 through
  the guest interrupt mux. The board advances the DSP on each host access
  and every 100 µs of virtual time. A host interrupt schedules an earlier
  check at 8 µs. A PLL change affects only the remaining time in the interval.
  The firmware reads 24 MHz at
  `0xc012b994` and programs timer period 24,000. With that input the
  programmed PLL ratio gives 288 MHz. A separate firmware constant says
  300 MHz. Physical clock measurements are still missing.
- [McASP](../tools/comand-mac/da810_pins.h) clocks individual slots. The
  model shifts data through the programmed serializers, handles underrun
  and overrun, and supplies [EDMA](../tools/comand-mac/da810_dma.h) events.
  TC0 can queue four transfers. An early completion interrupt reports
  acceptance. A normal one waits for the last destination write.
  The model assumes an external 16.9344 MHz McASP0 clock for 44.1 kHz audio.
  The internal dividers give 15,625 and 7,812.5 Hz on the other ports.
  See the [peripheral manual, chapters 8 and 26](https://www.ti.com/lit/ug/spruh92d/spruh92d.pdf).

### What the firmware actually plays

The [USB walk](../tools/comand-mac/qemu_usb_checks.py) attaches a synthetic
FAT32 disk. Windows CE selects USB and opens the tracks. At `0xc0b87d98`
all three driver copies matched the 180,144-byte MP3. The independent
offline decoder checks only the first 8 KiB of this input. The playback
signal comes from the firmware. The common mailbox at `0x11800400` and
DEC1 at `0x11800480` carry the guest commands. The DSP requests data via
`0x11`. The driver sends `0x12` and marks the last buffer. The firmware
signals completion via `0x31`, then the driver stops, prepares and plays
the next track.

On 2026-12-29 a silent walk from processor reset took 439 seconds and
saw 42 buffer acknowledgements. At the guest's completion signals the
receiver had counted 499,968 stereo pairs for MP3 and 96,768 for the
38,698-byte WMA v2 track. Counts vary with the final DMA buffer.
CE then restarted the MP3 on repeat-all. The
walk checks tone frequency, gain and channel separation in successive
windows and sends 57,600 pairs through the host amplifier offline to
verify neutral, balance and mute. QEMU forwards 576 pairs of signed Q31
samples per message from McASP0 AXR7 to the [receiver](../tools/comand-mac/receiver.py).
The interactive USB path needs no debugger or host codec.

The [standalone checks](../tools/comand-mac/da810_checks.py) use the
same DSP model with a test host in place of CE. Add `--all-rates` for
nine MP3 and AAC-LC input rates from 8 to 48 kHz, WMA v2, truncated
input, EOF, pause and resume. A concurrent check plays distinct tones
on AXR7, AXR8 and AXR9 while DSP2 records stereo PCM to MP3. DEC1 then
plays that recording on the same core. DSP1 microphone and speech checks
inject samples at the serial pins. The mix test verifies which stereo
inputs reach each output of McASP2. They never open a host microphone.

The [execution shortcuts](../tools/comand-mac/da810_idle.h) cache runs of
the scheduler, audio filters and FFT. The interpreter first executes the
instructions and records dependencies. A hit requires matching code, data,
registers and relevant pending results, with enough time before the next
event. In standalone trials the ordinary, concurrent and transport checks
matched the interpreter with shortcuts disabled, including sample output,
memory, caches and CPU state at the comparison points.

This is functional emulation of the exercised firmware paths. The
[on-chip ROM model](../tools/comand-mac/da810_rom.h) generates the AAC
lookup tables the decoder uses. Exact silicon reciprocal tables, bus
latencies, clock sources, analogue wiring and amplifier response remain
unverified. In synthetic
probes WMA v1 yielded silence and HE-AAC used only its AAC core. Short
AAC input could leave one repeated buffer at the end. Neither uninterrupted
real-time output nor all codec profiles have been demonstrated.

### Navigation media

The ECE 13/22.00 updater recognizes several types of map media.
AVUnit at `0x4d57c` checks for `MelcoMapUpdateMain_45.dat` then
`MelcoMapUpdateMain.dat`. Type 15 selects the map path. At `0xa1ba8`
it sends `0x40a` for disc, `0x40b` for SD or `0x40c` for USB.
`diag.exe` dispatches these at `0x118a04`. At `0x114fb0` it builds paths
under `\CD-ROM`, `\SD` or `\UH` for `MelcoMapUpdateSenario_45.sce` (spelling
as shipped) and `DBINFO.ME`. At `0x11ddf6` and `0x121e2c` the updater
stages `MelcoMapUpdateMain_45.dat` and, conditionally, the scenario on `\HDD2`.
It also renames `ALLDATA.KWI` and `STARTUP.ME` during the update. The
legacy filename check alone does not establish installer support.
The VM tests the resulting files independently of this installer.

The separate European update identifies itself in `DBINFO.ME` as HERE
21Q2, 2022/2023 V20.0, `ES3540-00`. The [map reader](../tools/comand-mac/qemu_maps.py)
uses the NTG4.5 scenario to lay out two FAT32 volumes with 32 KiB clusters.
An independent walk matched all 248 file chains, 37,948,059,420 bytes on
HDD2 and 3,641,234,989 on HDD3. QEMU reads the corresponding ATA sectors
through a private Unix socket. The reader inflates the 5,132 gzip streams
on demand and caches eight chunks. It rejects writes overlapping map
data. Other writes go to the local sparse disk.

The larger database exposed a guest startup watchdog in NStandardLib.
The callback at `0x406296b0` reached the reset path after a missed reply
at `0x40629760`. Map sessions use 8 ns per emulated SH-4 instruction
instead of 16 ns. Two independent boots reached the same Rīga map
without resetting. This is a timing assumption. The watchdog stays enabled.

The [GPS check](../tools/comand-mac/qemu_gps_checks.py) took 24 seconds
without observations and 64 seconds with a synthetic position.
The guest sees PLL2 locked at `0xffc8006c` and a SiRF tracker at `0xffd00000`.
The test follows interrupt `0xd60` through SYSINTR 22 to the tracker worker
and a 164-byte `GPS_Read` without satellite time lock. The 100 ms period
comes from the worker's counter at `0xc0776e9a`. The tracker identification
values are assumptions. After identification, `sirftrk.dll` at `0xc0779dc2`
expects the first reply byte to be `0x0d` for the two-byte status transaction
`08 00`. The corrected response prevented recovery for 36 seconds with
eight observed reads and one tracker start. The guest reads 12 measurement
channels at `0xc0776fb6`. With `HU45_TEST_ACQUIRE=1` the board supplies
synthetic phase counts, correlator samples and five navigation bits
per channel per tick. The driver accepts two successive handover words at
`0xc0777e88`. On the next cycle all 12 channels remain in state 7 and
advance five 20 ms units together. The test constellation supplies broadcast orbits,
carrier phase, code phase and Doppler using the driver's nominal clock
offset of 1/16368. With eight satellites in use the original receiver
reported a fix within 70 m of the stationary test point at 0° N, 20° E.
A second trial at 56.95° N, 24.10° E was within 65 m.
The observations use GPS week 2451 and an orbit epoch of 162000 seconds.
Default boots still receive no synthetic signal.

Two seconds after the first fix, CE requested a hot restart following
an illegal instruction in `gps.dll` at `0xc07e0e94`. The board build
interprets `FDIV FR2,FR3` (0xf323) as single precision when PR is set.
This is a compatibility assumption for that encoding across the board,
unverified on hardware. The test requires five distinct locked epochs.

CE launches AVUnit, CarConditioner, Navi, Telephone, PIM, Browser,
CommManager and DataServer. The guest serial driver at `0xffe47000`
exchanges framed messages with the [subprocessor model](../tools/comand-mac/qemu_sub.py).
After `0x8504` and `0x8503` it receives station and equipment state.
The model sends controller events (`0x0181`) and host local time (`0xb382`,
estimated ten-second interval). AVUnit previews an FM station (`0x920a`)
and confirms the selection (`0x9209`). The [tuner](../tools/comand-mac/tuner.py)
checks the station ID and channel and returns the tuned frequency and RDS
information. The amplifier answers `0x9102` with `0x9182` and takes bass
and treble changes via `0x9402`. The host handles audio playback. The model
does not reproduce RF reception or the physical audio circuitry.

The drawing unit at `0x1fe80000` reports the list address, target and pitch
(registers +0x48, +0x50 and +0x5c) on DMA start. The
[panel](../tools/comand-mac/qemu_panel.py) reads the list from shared RAM,
then acknowledges it so the guest can reuse the buffer. A layer 1 flip
at `0x1ff80000` +0x200 presents the rendered menu. The private debugger
still checks application startup. The
[window test](comand-mac-emulation.md#running-windows-ce-in-qemu)
reaches FM, Sound, Time and Settings through the guest CE services.

The bank mapping, interrupt priorities, timing and overlapping layer order
remain assumptions. The board now accepts MBX data and primitive boundaries
at `0x1d800000` and `0x1dc00000`. The shared [renderer](../tools/comand-mac/mbx_scene.py)
handles the observed daytime compass triangle format. A synthetic SH-4
program writes both ports. The test checks completion status and compares
the full destination in the second RAM bank with the interpreter result.
Completion raises event `0x7a0` when enabled and unmasked. The synthetic
test verifies interrupt entry, acknowledgement and return. A forced
event after Navi startup also reached MAIN at `0x9370d124`. The handler
set mask `0x2000` and cleared enable with a halfword store through the
`0xfd000130` alias.

Without maps, five volumes and the DVD data package brought up a
compass background and a request for navigation DVD No. 1. With V20
the [navigation walk](../tools/comand-mac/qemu_maps_checks.py) drives the
original CE menus. Navi draws the map through graphics lists and a
separate display plane. The board combines that plane with the menu
and compass, respecting the opacity bit on RGB555 pixels. The wheel
changes the scale from 500 m to 200 m. The guest accepts a destination
through Latvia → Town → Abavnieki. At the synthetic Rīga start, it
initially reported “Off road” and a direct distance of 71 km. After
32 seconds of wheel samples over the subprocessor link (`0x0285`),
it matched the position to a road. In the 14 min 24 s run from processor
reset, Navi showed 80 km and drew a split-screen junction diagram at
Muitas iela. After another 23 seconds of driving straight past the turn,
Navi displayed a U-turn, 81 km and a revised arrival time. The host
supplies the storage, controller and sensor inputs.

Navigation speech uses a separate path from USB playback. The guest
opens a Windows CE wave device. Its `wavedev2.dll` drives SSI0 at
`0xffe00000` and alternates two 1,024-pair buffers on DMA channel 5.
At 22,050 Hz the board raises event `0xc00` after each buffer. The
handler in MAIN at `0x9370d0b4` acknowledges it and wakes the driver.
The receiver collects the signed 16-bit pairs until STOP. In the same
cold boot, four complete prompts produced 185,344 stereo pairs, matching
the DMA counts for each prompt. The walk also checks balance and mute
offline using the first prompt.

The [SUB model](../tools/comand-mac/qemu_sub.py) acknowledges playback
status and route requests with `0x0382` and `0x9584` using the request
token. In the V850 audio code, `0x3bf28` selects ducking
for both `0x61` and `0x41` in byte two of command `0x9504`. The 171
coefficients at `0x45f0` represent half-dB steps. Equal program and
prompt levels select index 18, a program multiplier of 726/2048.
The host applies it while the buffered direction plays. The physical
mix, overlapping prompts and speaker response remain unverified.

## Build the QEMU probes

Use the QEMU 11.2.0 source release on Apple Silicon with Clang, GLib,
pkg-config, Pixman, Python 3.12 and Ninja. Set SOURCE to the source directory
and BUILD to an empty external build directory. From the project root run

```sh
(
  cd "$BUILD" || exit 1
  "$SOURCE/configure" --target-list=sh4-softmmu --python="$(command -v python3.12)" \
    --ninja="$(command -v ninja)" --without-default-features --enable-tcg \
    --enable-plugins --enable-pixman --enable-cocoa --disable-werror --disable-docs
  nice -n 16 ninja -j 4 qemu-system-sh4
)
tools/comand-mac/run --help
/usr/bin/python3 -EsB tools/comand-mac/qemu_build.py "$BUILD"
/usr/bin/python3 -EsB tools/comand-mac/qemu_boot.py 1668274600_0001.iso --low
/usr/bin/python3 -EsB tools/comand-mac/qemu_boot.py 1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/qemu_boot.py 1668274600_0001.iso --reset
/usr/bin/python3 -EsB tools/comand-mac/qemu_boot.py 1668274600_0001.iso --observe 65
/usr/bin/python3 -EsB tools/comand-mac/qemu_storage_checks.py 1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/qemu_storage_checks.py 1668274600_0001.iso --reset
/usr/bin/python3 -EsB tools/comand-mac/qemu_gps_checks.py 1668274600_0001.iso
HU45_TEST_ACQUIRE=1 /usr/bin/python3 -EsB tools/comand-mac/qemu_gps_checks.py 1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/da810_checks.py 1668274600_0001.iso --all-rates
/usr/bin/python3 -EsB tools/comand-mac/qemu_usb_checks.py 1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/mbx_checks.py --board
tools/comand-mac/run --vm
```

The [build script](../tools/comand-mac/qemu_build.py) links two local
binaries under `target/comand-mac` and leaves the installed QEMU unchanged.
Both use private sockets and temporary RAM. See the [launcher instructions](comand-mac-emulation.md#running-windows-ce-in-qemu)
for storage and shutdown options. Neither guest has a network connection.

## Device coverage

Two more `ce-serial` runs on 2026-12-27 counted every distinct physical
data address outside guest RAM through the USB wait. Both saw **97 addresses
in 21 different 4 KiB pages**. One board probe alone touched 16 adjacent
bytes. Counting addresses measures the observed boot path. A single device
can span several pages and the menu can require additional devices.

QEMU's object monitor showed a 48-byte timer window at `0xffd80000` and a
40-byte serial window at `0xffe42000`. Seven timer and six serial addresses
fell inside them. Of the 84 outside, the guest read 42 and only wrote to
the other 42. A discarded write can matter later. The kernel wrote to the
memory translation control register at `0xff000010`. With both CPUs paused
and no image loaded, a QTest write of 1 there read back as 0 on `ce-serial`
and 1 on R2D. Both retained a control write to RAM at `0x0c001000`.

The normal image's `default.fdf` has 49 immediate children under
`HKLM\Drivers\BuiltIn`, excluding the bus enumerator itself. Of these,
44 reference 43 distinct DLLs in MAIN. Two entries use `waveapi.dll`.
Resolving imports against the image's own export tables found 23 DLLs
importing both `InterruptInitialize` and `InterruptDone`, including display,
USB, SD and audio drivers. Imports indicate possible later dependencies.
Which devices must respond before the first frame remains untested.

## Outside the two CE images

These are sums of the nonempty file lengths by group and filename extension.
They exclude both CE members.

| Contents | Files | Bytes |
| --- | ---: | ---: |
| Graphics, layouts, language tables and 3D models | 722 | 38,579,228 |
| TGW, Boot, KALE, Bluetooth, audio and DSP groups | 13 | 5,426,752 |
| AV and navigation prompts, dictionaries and speech parameters | 62 | 1,666,930 |
| Certificate folder entry, size only | 1 | 4,123 |
| Header and directory | | 142,240 |
| Alignment | | 1,055 |
| **Total** | **798** | **45,820,328** |

The 13 hardware-related files include a 7,922-byte TGW boot entry,
a 393,216-byte `BLD` member immediately after MAIN and a 6,988-byte
`BootCode.img` in the DSP group. The catalogue has no separate HU45 bootloader
package. These are members of the application bundle. We can trace some
[group types](#how-the-updater-reads-a-package) to their handlers. Which
members the unit selects, their physical destinations and recovery after
interruption remain unverified.

| Application | ECE part | BLD filename version | Market builds with identical BLD bytes |
| --- | --- | --- | ---: |
| 12/17.01 | A2319024302 | V6.03 | 4 |
| 13/22.00 | A1729022805 | V3.13 | 4 |
| 13/30.00 | A1669023506 | V10.07 | 6 |

Direct comparison found three distinct BLD bodies. Their version labels do
not increase with the application date. These labels alone cannot establish
a hardware match.
The IRIS FPGA, KALE and OS81050 files match across all 14 applications.

### What the directory records mean

All 28 files use `HUBIN_FORMAT_V02`. Offsets below are relative to the start
of each record. Numeric fields listed here are little-endian 32-bit integers.

| Record | Length | Observed fields |
| --- | ---: | --- |
| Header | 96 | Group count at 16, unpadded body total at 20 |
| Group | 304 | Type at 0, row count at 4, label at 8, unpadded byte total at 24, folder at 32 |
| File | 96 | Zero-based group index at 0, offset within HB2 at 16, length at 20, filename at 24 |

All groups precede all file records. The first body follows the last record.
Advance each length to the next multiple of four. A separate read checked
all 17,996 alignment bytes across the packages and found only zeros. The
inspector verifies the lengths and positions. Other fields remain uninterpreted.

Only type 6 groups, labelled `DEL`, have zero-length records. The updater
routes these to its delete handler. Of 8,127 empty entries, 3,522 have a
nonempty counterpart under the same case-folded folder and filename.
In every pair the empty entry comes first. In ECE 13/22.00 the groups
list 23 AV, 4 clock, 526 off-road and
1 backup-related name. Of these, 251 off-road PNG names recur with file data.
The final `DEL_NBACKUP` record names `NBACKUP_FILE_FORMAT_VERSION` at EOF
with length zero in every application. It carries no backup image. We have
not observed a deletion or ruled out other backup mechanisms.

### How the updater reads a package

An offline test exercised the SH-4 directory readers from both ECE
13/22.00 copies of `Diag.exe`.
Each received only the original HB2 directory through an in-memory stream.
The [host interpreter](../tools/comand-mac/machine.py) supplied the caller
context, memory allocation, text conversion and log stubs. Both readers
checked the format tag, read the header in two parts (32 and 64 bytes),
then read 304-byte groups and 96-byte file records. Each agreed with the
[independent reader](../tools/comand-mac/hubin.py) on the types and counts
in all 957 groups and on 22,540 names, lengths and offsets across 28 packages.

We ran two SWDL dispatch tables independently, stopping before their
handlers. The first saw all 957 groups, the second the 955 with records.
Together the tests covered all 25 types present on this disc.

| Group type | Groups | Records | Observed branch |
| --- | ---: | ---: | --- |
| 2 | 577 | 14,087 | Individual HDD files |
| 6 | 138 | 8,127 | HDD cleanup, two tables empty |
| 32 and 33 | 28 | 28 | Separate branches for MAIN and SWDL images |
| 48–63 | 144 | 144 | Separate screen labels, common handler |
| 8 and 14 | 28 | 28 | Separate KALE and boot branches |
| 4, 16 and 17 | 42 | 126 | Bluetooth, audio and TGW took the default branches here |

Each application package supplies MAIN and SWDL as one record apiece.
The directory gives the updater no entries for individual CE modules.
The tests did not run media selection, acceptance or storage I/O, or
determine how other routines handle the three types on the default branches.

The SWDL program also uses `SWDL_BACKUP_V001` in a 32 KiB buffer during
part number initialization. This observation alone gives no evidence that
the updater preserves the previous MAIN image for rollback.

## Screen resources

The ECE 13/22.00 graphics total is 84.2% of the space outside CE. It includes
668 loose PNG, GIF and BMP files (18,504,032 bytes), eight image archives
(7,334,896), six day/night frame buffers (4,792,416), eight language tables
(3,388,970), eight symbol sets (2,030,566), eight layout files (1,623,488)
and 16 models (904,860). The archive directories contain 162 GIF and 41 PNG
entries. The models contain 6,783 triangles. The compass dial has 3,989,
the day needle four and the night needle six.

Across both application and data packages, file signatures and dimensions
matched all 10,631 loose PNG, GIF and BMP entries with bodies. The 178 image
archives point to 4,226 GIF and 1,374 PNG entries. All 240 `.FB` files have
a 16-byte header declaring 798,720 bytes. Each fits 480 rows of 1,664 bytes
with a constant final 64-byte strip per row, consistent with an 800-pixel
display at two bytes per pixel and a wider storage stride.

For the European and US 13/22.00 packages, 791 ordinary files matched by
type, case-folded folder and name. All 791 matched byte-for-byte. Of the six
differently named frame buffers, both DI files matched and the four Wait
and RVC files differed. This comparison excludes the CE and certificate entries.

Checking the record bounds in **every** nonempty `.scrn` file found 9,492
application records in 158 files. These include 2,688 Silver and 408 diagnostic records
in the six 13/30.00 builds. Each has 964 records across two themes and two
diagnostic files, compared with 457 in ECE 13/22.00. The 20 navigation layout
files in the data packages add 2,924 records. Counts include duplicates across
packages and do not measure unique or reachable menus.

## Language and navigation data

The recorded A1729028403 data package (`E293EX_D.HB2`, 11/32.00) holds
105 files. Its 425,890,396 bytes include 14,128 directory and 60 alignment bytes.
Summing file lengths gives 214,263,469 for TTS, 174,050,266 for `VOICE003.ME`,
30,501,865 for SDS, 4,092,266 for navigation screens, 2,791,424 for
`POI_DATA_ORG` and 176,918 for the remaining databases and metadata.

* The voice file has eight banks with 6,820 entries. The tables store
  big-endian counts and express the offsets and lengths in two-byte units.
  Across all data packages the 64 banks hold 70,369 contiguous entries.
  This checks boundaries only. No audio was played.
* The navigation folder supplies 143 layouts, 1,424 populated symbol entries,
  17 images and 914 text IDs. The [host profile](comand-mac-emulation.md#navigation-data)
  uses this data release. Shared filenames across releases can have different contents.
* `POI_DATA_ORG` and, on other builds, `TG_DATA_ORG` have numbered 2,048-byte
  pages. Only the first 12 or 20 bytes of each numbered page contain any data.
  The files are over 99.4% zero, consistent with empty stores. There was no
  `STARTUP.ME` or `ALLDATA.KWI` among 2,128 distinct disc, HB2 and CE basenames.
* On 2026-12-28 the guest tried to open `DBINFO.ME`, `ALLDATA.KWI` and
  `STARTUP.ME` on `HDD2`. It also looked for the underscored variants
  of the last two files and several `MelcoMapUpdate` files. A case-insensitive
  inventory of 205 ISO members, 22,512 HB2 entries and 28 CE directories
  found none of the three named map files. The [map trial](#navigation-media)
  supplies them from separate ECE media on the virtual HDD. The board
  has no emulated navigation DVD transport yet.

## Whole-disc check

The ISO 9660 and Joliet trees agree on 205 files. The [disc reader](../tools/comand-mac/disc.py)
reproduced the 322-sector prefix in memory. All file extents follow consecutively
to the final sector. The catalogue references 68 distinct packages, each with
one payload, one script and one definition file.

| Allocation | Bytes |
| --- | ---: |
| 14 HU45 applications | 2,063,842,224 |
| 14 HU45 data packages | 4,637,344,388 |
| 40 amplifier, TV, media interface and radio receiver payloads | 144,274,316 |
| Catalogue, 68 scripts and 68 definitions | 68,637 |
| Disc metadata and system area | 659,456 |
| Zero padding to 2,048-byte sectors | 303,651 |
| **Entire image** | **6,846,492,672** |

The 28 HB2 directories describe 957 groups, 14,413 nonempty files and
8,127 zero-length records. Directory bytes (2,457,456), file bodies
(6,698,711,160) and internal alignment (17,996) exhaust the 6,701,186,612
bytes. This establishes physical coverage. Definition files and the certificate
entries were counted by size only. See [open questions](open-questions.md#installation-and-recovery)
for the remaining deployment limits.
