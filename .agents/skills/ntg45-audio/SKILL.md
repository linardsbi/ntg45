---
name: ntg45-audio
description: Diagnose NTG4.5 DA810 firmware, USB decoding, navigation speech, app sound, radio or EQ. Trace samples to the correct device and validate audio silently.
---

# Trace COMAND audio offline

Choose the signal path first. A working volume control can coexist with a
silent decoder. Identify the first point where samples diverge.

| Source | Where to observe it |
| --- | --- |
| USB compressed tracks | CE driver, DA810 host port and mailbox, decoder, McASP0 AXR7 sample blocks |
| Navigation voice and CE SDK effects | CE wave driver, SSI0 and DMA channel 5, 22,050 Hz stereo pairs |
| FM and sound settings | Guest tuning and amplifier commands, [host receiver](../../../tools/comand-mac/receiver.py) and offline render. The live relay is a host input. |

## Separate firmware from the host mix

Start at the [DSP startup notes](../../../docs/hu45-disc-layout.md#dsp-startup-and-clocking)
for a boot problem. GPIO reset and the host-port upload precede DSPINT. The
chip ROM handoff is modeled. [The C674x interpreter](../../../tools/comand-mac/da810.h)
executes the uploaded bootstrap and main firmware. Check the first missing
transfer, acknowledgement or interrupt before modifying the decoder.

For a firmware change, use the standalone check first. It compiles the local
C runner and feeds synthetic signals. For changes to the CE driver interaction,
rebuild the [board probe](../ntg45-board/SKILL.md) and run the USB check. The
offline host amplifier needs `audio.dylib`, which `./run --test` builds.

```sh
dvd=1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/da810_checks.py "$dvd" --all-rates
/usr/bin/python3 -EsB tools/comand-mac/qemu_usb_checks.py "$dvd"
```

The [USB walk](../../../docs/hu45-disc-layout.md#what-the-firmware-actually-plays)
checks guest track transitions and the output signal. Distinguish input validated
by a host decoder from PCM produced by the DSP. Record sample rate, channel order,
active pairs and completion. Final buffer counts can vary. Check pitch, level and
separation over a stable interval, then compare neutral, adjusted and muted output.

For speech use the [navigation walk](../ntg45-navigation/SKILL.md). For guest
apps use the [SDK probe](../ntg45-sdk/SKILL.md). Check for a complete prompt or
effect and a clean stop. Keep all automated runs offline and silent.
