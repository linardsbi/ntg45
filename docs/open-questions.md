# Open questions

Use the full Windows CE VM for questions about drivers and interactions between
programs. Use the interpreter to isolate a menu handler. A result from either
environment still needs independent evidence before we can claim hardware parity.

## Boot and timing

The [board](hu45-disc-layout.md#windows-ce-boot) can start the DVD's V3.13 loader
from temporary NOR or enter MAIN directly. Neither path establishes the contents
of factory flash or reproduces physical power-on from the processor's boot ROM.
Compare the first device accesses and memory state with a reference boot trace
when one becomes available.

The VM models instruction time differently for maps and ordinary boots. A long
pause on the first screen can occur while the guest is still running. Record
guest time, timer interrupts, DMA completion and display flips together to locate
the wait before changing the clock model.

## Menus and saved settings

The [System comparison](comand-mac-emulation.md#checking-system-with-qemu)
matched nine frames using shared services and rendering. Repeat that route in
the full VM and compare focus, Back and the final screen with a physical unit.
The window test already checks Night mode and bass after a clean restart.
Extend it to other settings and check which ones survive a cold boot.

The interpreter still needs coverage in these areas.

- **Telephone and address book.** Trace a dial request across both processes.
  Check whether an unavailable function restores the list and selection. Check
  entry of ё and ł on the corresponding language keyboards.
- **Disc changer.** Follow the end of one track into the next and verify the
  selected slot in the HMI. Compare the observed `NDiskStatEvent` sequence
  `(0, slot)`, `(1, slot)`, `(5, 0)` with the guest's response.
- **Screen coverage.** Count a screen as reachable only after recording the
  input sequence and a working exit. Resource counts alone include layouts
  that depend on equipment or market.

## Navigation and audio

The [map test](../tools/comand-mac/qemu_maps_checks.py) exercises V20 data,
route recalculation and four prompts with synthetic movement. The VM takes one
host location fix at startup. The interpreter can receive continuous updates.
Test loss and reacquisition of a fix, then compare course, compass and map
orientation while moving along the same route.

The [DA810 firmware](hu45-disc-layout.md#what-the-firmware-actually-plays)
runs after a modeled boot ROM handoff. Physical timing and amplifier response
remain unverified. WMA v1 is silent, HE-AAC uses the AAC core and short AAC
clips can repeat buffered samples. Compare offline PCM and buffer counters
across track changes and overlapping guidance. Keep FM stream availability
and synthetic DAB stations separate from tuner hardware coverage.

## Native applications

[Virtual USB launch](comand-ce-sdk.md#launch-from-usb-in-comand) uses a temporary
CE companion registered as `Launch161`. Without it, stock Audio enumerated the
directory and reported “No playable files”. It did not open the EXE or WAD.
Look for a documented application registration mechanism and verify who starts
the process using the [CE startup sequence](hu45-packaging.md#who-launches-the-programs).
USB storage support alone does not establish a stock app launcher.

## Installation and recovery

[Packaging checks](hu45-packaging.md) cover unchanged image reconstruction and
synthetic media. They leave three separate questions open.

1. Can a supplier toolchain, board support package and image definition rebuild
   the target release from source?
2. Will the supported update process validate a changed package for the exact
   hardware and software combination? A readable ISO alone cannot answer this.
3. Is there a supported backup and recovery path? Compare two independent
   exports against a manifest of boot, application and unit-specific data.
   An update disc or a cached package cannot establish full readback. Recovery
   after an interrupted write needs separate evidence on matching spare hardware.

## NTG5.1 features

The [CarPlay study](hu45-carplay.md) identifies missing evidence for USB roles,
video decoding, audio and input integration.

An in-memory test alternated Radio and Media across 13 source pairs. It verified
selection requests only. Check playback and persistence after restart. Store
function IDs and recheck availability when equipment changes. Media Interface
moved from row 5 to row 7 while retaining ID `2014`.

For favourites, follow `UI_CCNFavoritesDialog`, `CCN_FavoritesIDEvent` and
`OPM_FavoriteTimer` to determine which destinations the existing programs can
save. For search and cover browsing, trace AV labels 2043 and 2044 to a media
library query and verify the results with indexed content.
