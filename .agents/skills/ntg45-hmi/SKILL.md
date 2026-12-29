---
name: ntg45-hmi
description: Reproduce COMAND menu, rendering, focus, rotary input and Back behavior in NTG4.5. Compare guest handlers, the host application interpreter and full CE screen captures.
---

# Verify a COMAND interaction

Use [the menu acceptance criteria](../../../docs/comand-mac-emulation.md#what-counts-as-a-working-menu).
Pin the initial tab, language, equipment, medium, selected row and any startup
notice. Specify the press, release or rotation and the state change the user
should see. Different source lists can change the number of detents.

## Trace the owner

- In the interpreter, start at [main.py](../../../tools/comand-mac/main.py).
  Follow controller events through [HMI Manager](../../../tools/comand-mac/hmi_process.py)
  to the owning CE process and back through its display submission. Record the
  module with every address. Multiple executables share the same virtual base.
- In the full VM, follow [the panel](../../../tools/comand-mac/qemu_panel.py)
  and [the subprocessor](../../../tools/comand-mac/qemu_sub.py). Establish whether
  CE received the input, whether the handler ran and whether the display flipped.
  A resource record establishes that a screen exists. Reach it through the
  controller to prove it is selectable.
- Keep menu choices, focus and destinations in guest logic. When a peer is
  missing, identify its request and reply before changing the host. Exercise
  both the successful path and the relevant missing-device or cancel path.

## Check the result

Run `./run --test` for the interpreter. For a System rendering or CPU discrepancy,
compare the same interactions across both backends with the local QEMU process probe.

```sh
/usr/bin/python3 -EsB tools/comand-mac/screen_probe.py 1668274600_0001.iso target/comand-mac/system-compare --qemu
```

[This comparison](../../../docs/comand-mac-emulation.md#checking-system-with-qemu)
shares the renderer and CE service implementations. For a claim about a complete
CE boot, use the [board walk](../ntg45-board/SKILL.md) and check the visible guest action.

For a new journey, pair the expected frame region with a guest state change
or outgoing request. Exclude changing clock pixels. Wait for the intended
selection, handle covering notices and verify that Back restores the parent
selection and that reopening still works. Keep failed captures outside Git.
