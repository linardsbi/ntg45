---
name: ntg45-firmware
description: Inspect an NTG4.5 Telematics ISO offline, map HB2 members and Windows CE modules to the disc, and verify an unchanged round trip. Use for release identification and packaging evidence.
---

# Identify the release and component

Start with the exact input and [disc layout](../../../docs/hu45-disc-layout.md).
Record market, code and data components separately. The emulator targets ECE 13/22.00. A matching
language package alone cannot identify the installed executable.

## Follow the original bytes

```sh
dvd=1668274600_0001.iso
/usr/bin/python3 -EsB tools/comand-mac/package.py inventory "$dvd" --all
/usr/bin/python3 -EsB tools/comand-mac/package.py map "$dvd" AVUnit.exe
```

Inventory checks layout. For module claims use the chain from the
[disc trees](../../../tools/comand-mac/disc.py) to the
[HB2 directory](../../../tools/comand-mac/hubin.py), then the
[CE regions](../../../tools/comand-mac/rom.py) and module sections.
Label each address as guest VA, module RVA, HB2 byte offset or ISO sector and
byte. Use the mapping output for compressed pages. Keep MAIN and SWDL distinct
and name the release before applying any known address.

## Select the evidence

- Parser edge cases can use `/usr/bin/python3 -EsB tools/comand-mac/package_checks.py`
  with synthetic fixtures and no disc.
- For a writer change run `/usr/bin/python3 -EsB tools/comand-mac/package.py verify 1668274600_0001.iso --all`.
  It compares both CE regions for all application builds. For disc layout or
  padding changes use `--whole-disc` in place of `--all`.
- Explain [which bytes the writer reconstructs](../../../docs/hu45-packaging.md#what-the-round-trip-proves)
  and which it carries unchanged. A byte match on the original input leaves
  modified-media acceptance, installation and recovery unverified. Keep
  test media local and distinct from the original.
- For a feature from another generation, compare the architecture, CE version,
  imports and device dependencies. Use the [CarPlay study](../../../docs/hu45-carplay.md).
  The projection experiment lives on `mac/ntg45-carplay-port`. Inspect its scope
  with `git ls-tree -r --name-only mac/ntg45-carplay-port -- tools/hu45-projection`
  without switching the working tree.

Keep the reproducible command, module, observation and remaining unknowns in the
owning note. Leave all extracts and captures out of Git.
