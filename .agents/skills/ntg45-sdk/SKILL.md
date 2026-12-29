---
name: ntg45-sdk
description: Develop and test freestanding SH-4 C apps, runtime bindings, input, display, files and virtual USB launch in the NTG4.5 Windows CE VM.
---

# Build a native Windows CE app

Check [SDK setup](../../../docs/comand-ce-sdk.md#set-up-the-sdk). C builds need
`target/comand-mac/sdk-toolchain/bin/sh-elf-gcc`. A prebuilt SDK executable
can run without the cross compiler. The board and the correct local DVD image
are needed for guest execution. Run `tools/comand-mac/sdk/setup.sh` to build
the compiler when needed. It verifies source archives and downloads missing ones.

## Follow the application boundary

- Start from the [small C example](../../../docs/comand-ce-sdk.md#make-an-app)
  and [sdk.h](../../../tools/comand-mac/sdk/sdk.h). Implement `app_main` and
  present a first frame before the input loop. Use guest time, a palette and the
  320 × 200 indexed framebuffer. Test key bits independently for held combinations.
- [The builder](../../../tools/comand-mac/sdk/sdk_build.py) produces a fixed-base
  little-endian SH-4 PE. Check the named export in the local CE library and its
  signature before adding a binding. The bridge supports up to twelve 32-bit
  integer or pointer arguments and a 32-bit result. Keep large buffers off the
  64 KiB stack. Check the 1 MiB virtual image limit separately from file size.
- Distinguish the app drawing pixels and CE handling file, clock and wave calls
  from the launcher copying frames and supplying input. A native guest app
  still needs a separate integration path for a physical head unit.

## Prove the launch

Use the C example above as `myapp.c` or substitute an existing source file.
Build into ignored output and run headlessly.

```sh
./run --sdk myapp.c --build target/comand-mac/myapp.exe
./run --sdk target/comand-mac/myapp.exe --capture target/comand-mac/app-frames --frames 3
/usr/bin/python3 -EsB tools/comand-mac/qemu_sdk_checks.py 1668274600_0001.iso --capture target/comand-mac/sdk-check
```

Record CE entry, expected frames and the return value when testing exit. A frame
limit can stop a run before return. The [SDK probe](../../../tools/comand-mac/qemu_sdk_checks.py)
exercises reads across page boundaries, input, PCM and guest return.

Direct launch substitutes Playground.exe at Launch160 in temporary RAM.
[Virtual USB mode](../../../docs/comand-ce-sdk.md#launch-from-usb-in-comand)
keeps HMI Manager and adds a temporary CE companion at Launch161. To test that
route with the supplied archives, run `/usr/bin/python3 -EsB tools/comand-mac/qemu_doom_checks.py 1668274600_0001.iso --usb`.
Verify the original Audio selection, the CE load from `\UH` and a frame after
input. Report the companion dependency when discussing stock COMAND.
