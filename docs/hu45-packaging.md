# NTG4.5 application packaging

Status: research (2026-12-27). The offline tool reproduces unchanged DVD data in memory and runs an independently written SH-4 program from a synthetic ISO. A modified update for a head unit remains unverified.

The emulator reads stock firmware from the DVD. The packaging tools can
reconstruct unchanged data in memory and load a separate test application.
For native apps under Windows CE, see the [SDK](comand-ce-sdk.md).

## Original module on test media

Use a fresh folder for each run. From the project root, build a small test
ISO, then start COMAND with the original DVD still in place. The second disc
contains only our demonstration. It cannot update a head unit.

```sh
lab=$(mktemp -d)
dvd=1668274600_0001.iso
python3 -B tools/comand-mac/package.py demo --xip --instrument --dvd "$dvd" --save "$lab/dial.iso"
tools/comand-mac/run --rebuild-app --no-location --no-audio --compass-disc "$lab/dial.iso"
```

Open **Navi → Position → Compass**. With the simulated position, our dial
starts at 90°. Press Right once to read 105°. Press **I** to see how the
DVD's own Navi program displays the same course. Press **Q** to close.

To check that the step size comes from the test disc, keep the same host
program and build a second disc with a different DLL. The same turn now
gives 100°.

```sh
python3 -B tools/comand-mac/package.py demo --xip --instrument --degrees 10 --dvd "$dvd" --save "$lab/dial10.iso"
tools/comand-mac/run --rebuild-app --no-location --no-audio --compass-disc "$lab/dial10.iso"
```

## Reproduce the checks

The [package tool](../tools/comand-mac/package.py) uses Python 3, a C++17
compiler and bsdtar. Use the same shell and the first test ISO above.
`--save` creates a new file and refuses to replace an existing one.

```sh
python3 -B tools/comand-mac/package.py map "$dvd" AVUnit.exe
python3 -B tools/comand-mac/package.py verify "$dvd" --all
python3 -B tools/comand-mac/package.py verify "$dvd" --whole-disc
python3 -B tools/comand-mac/package_checks.py
python3 -B tools/comand-mac/package_checks.py "$dvd"
tools/comand-mac/run --test --compass-disc "$lab/dial.iso"
python3 -B tools/comand-mac/instrument_checks.py "$dvd" --compass-disc "$lab/dial.iso" --measure --all-bearings
python3 -B tools/comand-mac/instrument_checks.py "$dvd" --compass-disc "$lab/dial.iso" --all-releases --all-bearings
```

Omit `--xip` to package the executable and library directly as PE files.
Omit `--instrument` for the shared heading alone.

The standalone package checks use synthetic fixtures. Pass the DVD path to
run the startup, failure and shutdown checks with the original CE libraries.
The instrument checker accepts earlier graphical discs, including those
that finish their main thread on `WM_QUIT` and have no readiness event.

## What the round trip proves

[Disc](../tools/comand-mac/disc.py) rebuilds the ISO 9660 and Joliet directory
records and path tables. Both trees must associate each name with the same
extent. Three volume descriptors and one sector marked POWERISO are carried
through. The label alone cannot establish provenance.

[Rom](../tools/comand-mac/rom.py) parses both CE regions per application,
then writes new buffers from the headers, module and file entries, section
descriptors, copy records, names and compressed page tables. Compressed page
bodies, plain section contents, embedded files, the initial 64 bytes of each
region and data outside the regions stay unchanged. It neither recompresses
modified sections nor generates supplier authorization data.
The [read-only inventory](hu45-disc-layout.md#reproduce-the-inventory)
checks where the CE images and every other member sit inside each HB2 file.

The loader must respect the smaller of stored and virtual size for uncompressed
sections. In the 184-module application region of A1729022805, blindly taking
the rounded sizes produces 199 apparent overlaps. For example, another module
occupies part of the 76 bytes following AVUnit's first section. Using the
declared live sizes leaves no overlaps. Of 635 sections, 295 are compressed.

## Who launches the programs

In all 28 regions, the CE startup registry names NEventWatcher.exe and
HMIManager.exe as Launch150 and Launch160. Both depend on 30. Neither
entry specifies which of the two runs first. In the ECE build, exercising
HMI Manager's four application clients separately reached `CreateProcessW`
for Navi, AVUnit, PIM and CarConditioner. Each supplied a bare executable
name and an empty, non-null UTF-16 command line. A second
[check](../tools/comand-mac/hmi_process_checks.py) ran the original manager,
let it start CarConditioner and PIM and switched between them. The emulator
implements the CE startup calls.

The 14 menu builds look like a fixed set of applications. Each HMI Manager
imports nine named IPI clients for Navigation, AVUnit, Diagnosis, Telephone,
PIM, Browser, CarConditioner, DataServer and Communicator. Three Japanese
builds also import Mailer. The same six AppLineLib bindings appear in all
14 builds. Four retain names for initialization, drawing, status, animation,
construction and destruction.

A resource name alone cannot show that a program launches. Twelve component
directories contain `COMPASS.scrn`. None of the 28 CE regions lists
`COMPASS.EXE`. The smaller region of every component has an application
name table yet its manager imports only the Diagnosis client.

The [USB launch experiment](comand-ce-sdk.md#launch-from-usb-in-comand)
uses a temporary CE companion. See [open questions](open-questions.md#installation-and-recovery)
for the distinction between an emulator test and a hardware release.
