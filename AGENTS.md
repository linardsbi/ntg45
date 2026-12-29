# Working on NTG4.5

Read [README.md](README.md) and the [technical notes](docs/README.md) for the part you change.
Run commands from this repository's root. Keep the emulator independent of the Xentry checkout.

## Choose the relevant skill

Start with the subsystem that owns the behavior. For work across several
subsystems, use the planning guide to identify which boundary to test first.

| Task | Guide |
| --- | --- |
| Plan work, report progress or hand off a cross-system change | [ntg45-orchestrate](.agents/skills/ntg45-orchestrate/SKILL.md) |
| Inspect DVD packages, map CE modules or verify a rebuild | [ntg45-firmware](.agents/skills/ntg45-firmware/SKILL.md) |
| Build QEMU, boot Windows CE or change board devices | [ntg45-board](.agents/skills/ntg45-board/SKILL.md) |
| Trace menu input, focus, guest handlers or rendered frames | [ntg45-hmi](.agents/skills/ntg45-hmi/SKILL.md) |
| Check DA810 firmware, media, FM, speech or EQ | [ntg45-audio](.agents/skills/ntg45-audio/SKILL.md) |
| Test maps, GPS, the compass or guidance | [ntg45-navigation](.agents/skills/ntg45-navigation/SKILL.md) |
| Build SH-4 apps or test a launch from virtual USB | [ntg45-sdk](.agents/skills/ntg45-sdk/SKILL.md) |
| Review changes, performance or claims about hardware fidelity | [ntg45-review](.agents/skills/ntg45-review/SKILL.md) |

## Local media and tests

Keep automated COMAND walks and tests silent. Use offline rendering and DSP
counters for audio checks. Use speaker output only when the operator asks to hear it.
Use OpenCode Browse (`browse`) for browser work instead of T3 Code's built-in browser.

Keep this project private. Never publish or commit vendor files, firmware, game data,
keys, licence files, car identifiers or guest disks. Leave original inputs read-only.
Use `target/comand-mac/` for builds and captures. Preserve saved profiles in
`reference/comand-mac/` and use temporary disks for tests. Keep tests offline and
do not write to a vehicle, multiplexer or head unit.

Run `./run --test` for interpreter changes. For board changes, capture a silent
[VM boot](README.md#run-comand) and check the affected guest behavior.
Use the [SDK checks](docs/comand-ce-sdk.md#verification-and-performance) for guest apps.
Update the relevant notes when behavior changes.
When reporting a result, name the release, execution mode, observable guest
behavior and any part supplied by the host. Commit only the intended changes.
