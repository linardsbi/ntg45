---
name: ntg45-orchestrate
description: Plan or coordinate NTG4.5 fidelity work across the Windows CE VM, application interpreter and guest SDK. Use for roadmaps, progress reports, work splits and handoffs.
---

# Plan NTG4.5 work

Start with the user action and the result that would settle the question. Use the
[project guide](../../../AGENTS.md) to pick the owning skill. For a single subsystem,
work directly from that skill.

## Choose where to test

| Question | Strongest relevant local evidence | What remains open |
| --- | --- | --- |
| Which files, modules and resources shipped together? | Local disc inventory, component and module mapping | What is installed in a particular car |
| Which menu choices does a handler produce? | Original SH-4 process with known inputs and observed output | Services supplied by the interpreter |
| Do CPU backends agree? | Same inputs in the interpreter and QEMU process probe | Shared rendering and service assumptions |
| Does Windows CE drive the device? | Original driver, board transaction and guest-visible result in the full VM | Fidelity of the model to physical hardware |
| Can our app run under CE? | CE loading an SDK build and executing its entry point | Stock deployment and recovery |

For the goal of running the ISO, prefer the board when the question spans processes
or drivers. Use the interpreter for quick isolation. Before retiring a host adapter,
repeat the same interaction through CE, including Back, re-entry and any relevant
failure. Keep the two results distinct in the [coverage notes](../../../docs/comand-mac-emulation.md#extending-coverage).

## Coordinate a change

- Find the first observable difference from the expected behavior. Pick the smallest
  change that can explain it. State the next measurement that would disprove it.
- When splitting work, give each owner the build, inputs, files, shared interface and
  expected guest result. Keep one writer for shared board wiring. Agree on a trace
  or test case before changing both sides of an interface.
- A clean worktree lacks the ignored ISO, probes, toolchain and profiles. Check
  [setup](../../../README.md#build-prerequisites) before promising an end-to-end run.
  Use separate temporary disks and capture directories for concurrent checks.
- Verify the combined route once. Report the tested mode and release, what still
  comes from the host, and any missing input. Separate an unavailable test from a
  guest failure. Record reproducible findings in the [owning notes](../../../docs/README.md).
