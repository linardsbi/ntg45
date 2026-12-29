---
name: ntg45-navigation
description: Trace NTG4.5 navigation startup, map media, GPS acquisition, compass direction, route guidance and speech in the COMAND Windows CE VM.
---

# Verify navigation in stages

## Identify the input

The Telematics DVD supplies the application and language resources. The road
database comes from [separate navigation media](../../../docs/hu45-disc-layout.md#navigation-media).
Set `MAPS` to the mounted V20 directory.
Confirm `MelcoMapUpdateSenario_45.sce`, `HDD2` and `HDD3` are there. Keep the
drive read-only. [The map reader](../../../tools/comand-mac/qemu_maps.py) serves
compressed blocks on demand. A run with these volumes tests the mounted data,
leaving installation on hardware unverified.

## Separate acquisition, heading and motion

Use the [SiRF driver check](../../../tools/comand-mac/qemu_gps_checks.py) with
no position, then a synthetic fix. Both runs use temporary storage.

```sh
dvd=1668274600_0001.iso
env -u HU45_TEST_ACQUIRE -u HU45_GPS_POSITION /usr/bin/python3 -EsB tools/comand-mac/qemu_gps_checks.py "$dvd"
HU45_TEST_ACQUIRE=1 /usr/bin/python3 -EsB tools/comand-mac/qemu_gps_checks.py "$dvd"
```

Check successive guest epochs after lock. A stationary fix gives no direction of
travel. The VM's interactive host location option takes one snapshot. For a compass
issue, check map orientation, compass visibility and guest heading separately.
The interpreter's [host location path](../../../docs/comand-mac-emulation.md#host-location)
can supply continuous updates.

## Exercise a route

With the board and offline amplifier built, run the existing
[synthetic drive](../../../tools/comand-mac/qemu_maps_checks.py) from the project root.
Substitute the mounted map folder if it differs.

```sh
/usr/bin/python3 -EsB tools/comand-mac/qemu_maps_checks.py 1668274600_0001.iso --maps "$MAPS" --capture target/comand-mac/route-check
```

Allow several minutes for the database to open. Distinguish the startup notice,
first map, compass and zoom, address entry, direct distance, wheel-driven motion,
road matching and recalculation. On failure report the last completed step and
the next expected guest event. Check complete [SSI0 voice transfers](../ntg45-audio/SKILL.md)
against DMA counts. Preserve the synthetic inputs for repeat runs.
