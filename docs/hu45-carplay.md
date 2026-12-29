# CarPlay feasibility

The NTG5.1 receiver targets ARM Thumb and CE 7. HU45 runs SH-4 and CE 6.
Four of the nine libraries imported by `CarPlay.exe` are absent. A port
would require a compatible receiver, device integration and an approved
deployment path. The current VM has no working CarPlay receiver.

## What the original code did

We ran selected SH-4 functions from the second CE region of all 14 `_C.HB2` applications
in the [host interpreter](../tools/comand-mac/machine.py).
These tests use synthetic inputs. Board wiring and timing remain unknown.
We compare with Apple's published 2016–17 targets. Confirm current requirements through MFi.

**Audio.** We submitted 2,688 PCM format queries, 96 per driver per image. All 14 agreed.
Only these combinations passed the test matrix.

| Driver | Query routine RVA | Direction | Channels | Hz | Bits |
| --- | --- | --- | --- | --- | --- |
| `wavedev.dll` | `0x1e4c` | Input | 1 or 2 | 16,000 | 16 |
| `wavedev2.dll` | `0x4010` | Output | 1 | 11,025 / 16,000 / 22,050 | 8 or 16 |

Neither endpoint directly covers [Apple's published audio targets, slides 56–57](https://devstreaming-cdn.apple.com/videos/wwdc/2016/722x2eefo3u2rp8k8qs/722/722_developing_carplay_systems_part_1.pdf?dl=1#page=56)
of 16-bit stereo output up to 48 kHz and 16-bit mono input at 24 kHz or above.
Resampling alone cannot recover lost microphone bandwidth or a second output channel.

**Audio DSP.** `default.fdf` registers five separate digital signal processor drivers.
`dsp1.dll` names `DspIoDevMicInit` and `dsp2.dll` names `DspIoDevIssueSetSmplRate`.
We ran `DSP_Write` in `dsp3.dll` through `dsp5.dll` against guest RAM with a synthetic
open context in state 1 and simulated CE services. Across 1,260 cases, each of six 64 KiB
blocks accepted a full block or a 1,920-byte chunk at either edge. A chunk crossing the
boundary by four bytes failed. The cursor wrapped after 384 KiB. At 48 kHz, 16-bit stereo,
1,920 bytes would carry 10 ms of audio. The code only demonstrated byte buffering.
Trace `DspIoDevPrepareForPlay` and `DspIoDevSetPlayHeader` (ECE `dsp3.dll` RVAs
`0x8f48` and `0xa2f8`) before assuming a codec or sample rate.

**Video and controls.** All 14 `GraphicsLib.dll` screen records and system metrics 1001/1002
gave 800 × 480. In ECE 13/22.00, 96 calls to `AVUnit.exe` at VA `0x971f4` with synthetic monitor
state reached `NVideoSurface::Show` 18 times and `Hide` 12 times. Six of 12 modes requested
800 × 480 or a centered 640 × 480 at x=80. We intercepted the calls before rendering.
`mon.dll` names `VdecoderInitRear` and `TVP5147M`, an [analog video decoder family](https://www.ti.com/product/TVP5147M1).
We found no `H264`, `H.264`, `avc1` or `HEVC` in 31 ECE modules including `AVUnit.exe`,
`dvd.dll`, `dtd.dll` and `mon.dll` (ASCII and UTF-16LE, ignoring case). This search could miss
a separate decoder chip.
ECE `NDeviceLib.dll` ordinals 412, 2289 and 413 serialized and recovered seven synthetic
rotary events, 28 bytes each. The physical controller mapping remains unknown.

**USB.** All 14 `ceconfig.h` files include TCP/IP, Winsock and NDIS. We found no NCM
registration in `default.fdf`. The six case-insensitive matches for NCM per file occur in
`AsyncMac`. The [OTG feature](https://www.usb.org/sites/default/files/documents/usb_otg_and_eh_3-0_release_1_1_10may2012.pdf#page=24)
`USB_FEATURE_B_HNP_ENABLE` in `ohci2.dll` is conditional. In ECE 13/22.00 the method at RVA
`0x6cd0` calls a helper at `0xbb14` that returns zero. The flag read at `0x7afe` (object
offset `0x84`) stayed clear for matching IDs 1–127 across the equivalent paths in all
14 builds (1,778 calls, locks stubbed). This tests one host driver branch.
The [wired role change and NCM link](https://developer.apple.com/videos/play/wwdc2017/717/)
remain unproven. [Mercedes LI82.85-P-058582](https://static.nhtsa.gov/odi/tsbs/2014/MC-10135630-9999.pdf#page=1)
also documents no Apple charging on the standard console USB for the listed Gen1/1.5
configurations, including some W212s. Media Interface (518) is separate.

## What would justify a native build

1. **Establish access and deployment.** [Apple describes providing communication plug-in source](https://developer.apple.com/videos/play/wwdc2016/722/).
   Confirm SH-4 portability, iAP2 support, required components and certification through [MFi](https://mfi.apple.com/en/how-it-works).
   Obtain the CE toolchain, board support package and a supported load and [recovery path](open-questions.md#installation-and-recovery)
   for a matching spare. The DVD alone provides no verified way to install or roll back a build.
2. **Trace the phone connection.** Verify power through the socket and any hub, the
   [switch from USB host to device](https://developer.apple.com/videos/play/wwdc2016/722/) and two-way IP over NCM.
   A fixed host-only path rules out unchanged wired operation. [Wireless](https://developer.apple.com/videos/play/wwdc2017/717/)
   needs Bluetooth setup, a Wi-Fi access point, positioning, speed and dead reckoning.
   None of the 14 registry templates names Wi-Fi, WLAN, WZCSVC or 802.11.
3. **Prove the decoder and display.** Run a synthetic full-range
   [H.264 High Profile level 3.1 stream](https://devstreaming-cdn.apple.com/videos/wwdc/2016/722x2eefo3u2rp8k8qs/722/722_developing_carplay_systems_part_1.pdf?dl=1#page=53)
   through the hardware decoder to a 24-bit display at 800 × 480 and 30 fps under navigation load.
   Record dropped frames, latency and free memory. [Apple also supports HEVC](https://developer.apple.com/videos/play/wwdc2023/10150/)
   and recommends retaining H.264.
4. **Prove integration.** Verify stereo separation, simultaneous microphone capture, echo
   cancellation, [prompts over FM](https://developer.apple.com/videos/play/wwdc2016/722/),
   calls, rotary selection, Back, Siri press/release, volume and camera priority.
