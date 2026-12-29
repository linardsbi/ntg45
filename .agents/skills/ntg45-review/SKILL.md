---
name: ntg45-review
description: Review NTG4.5 emulator changes, investigate performance regressions and audit claims about guest execution, test coverage or hardware fidelity.
---

# Review a COMAND change

Identify the claim and the smallest counterexample that would invalidate it.
Read the affected call path and its existing check. Use the [project guide](../../../AGENTS.md)
to choose the subsystem. For a review request, lead with concrete findings and
the user-visible consequence.

## Check the evidence

- Identify what produced the result. A guest handler, interpreted peer, board
  device and host renderer can all contribute to the same frame. Check for host
  state that predetermines the result the test asserts.
- Trace a user action to an independent observation. Pair a frame with focus or
  guest state, a device response with a driver acknowledgement, or audio sample
  counts with signal content. Test unavailable media, Back, repeat input or
  restart when the change affects that behavior.
- For differential tests name the shared implementation. Two CPU backends can
  agree while using the same incorrect service. If pixels changed, inspect the
  actual region before accepting a new checksum.
- Check whether a board binary was rebuilt after C or header edits. Distinguish
  direct MAIN, reset and the SDK launcher. For persistence, use a disposable
  profile shared by the two test boots. A fresh profile per boot cannot show
  restoration.

## Measure the affected wait

Use the [interpreter budgets](../../../docs/comand-mac-emulation.md#performance-budgets)
or [SDK measurements](../../../docs/comand-ce-sdk.md#verification-and-performance)
for the corresponding workload. Separate compilation, guest boot and steady
interaction. Hold the input release, equipment, storage state and capture mode
constant. Report wall time, guest progress, workload and run count. For a board
stall compare timer, DMA and display progress before attributing it to a device.

## Record the result

Give the file and line, triggering state, observed mismatch and smallest useful
check for each finding. Report any untested modes or missing inputs. For changes
to behavior or evidence, update the relevant [technical note](../../../docs/README.md)
and any section links. Record unresolved issues in
[open questions](../../../docs/open-questions.md) with the next useful test.
