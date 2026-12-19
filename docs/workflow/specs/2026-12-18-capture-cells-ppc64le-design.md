# Capture tool cells on ppc64le (#3882)

## Problem

`capture_cells.options()` records each non-x86_64 functional and `unsupported` capture cell as
`blocked`: 68 ppc64le contract cells prove nothing. The bodies also state x86_64 facts: the
`Command line:` record, the `x86_64` machine name, a core identity from QEMU's VMCOREINFO note.

## Scope

One unit: capture producer, opt-in console polling and tests. No product code.

- `options()` has no architecture refusal. A functional `vmcore.fetch/fadump` cell gets new
  `fadump` options: `force_crash`, the default `crashkernel`, `debug.fadump`. The x86_64
  `unsupported` fadump cell keeps `live`.
- `capture_cells` selects the frame: the fadump cell uses `on_catalog_system` with 4096 MiB,
  the fadump floor. An admission refusal with reason `pseries_fadump_unsupported` is `blocked`.
- The fadump body requires `systems.get` to advertise `fadump`, `kdump`, `host_dump`; waits
  for `/sys/kernel/fadump/registered` = `1` (`blocked` when absent). After capture, the published
  key must name that Run and a fadump execution.
- `crash_evidence()` reads `Command line:` on x86_64, `Kernel command line:` on ppc64le. On
  each arch, an unsealed local boot moves to the next generation. Remote stays in generation 0.
  Only local ppc64le functional `control.force_crash` installs use `systemd.show_status=false`
  to leave space for crash evidence in the sealed console part.
- `from_vmcore_body` compares `sysinfo.machine` with the cell's guest architecture.
- Each core keeps its VMCOREINFO identity. pseries has no vmcoreinfo device and the product
  reads BUILD-ID from VMCOREINFO before it stores a core, so a ppc64le `host_dump` capture
  can fail there: a product defect for a new issue. The harness has no bypass.
- `unsupported()` and `capability()` assert an x86_64 cell; the runbook states the prerequisites.

### Failure model
1. Actors and deployments
   - An operator's live suite on a native x86_64 or ppc64le KVM host; CI's hermetic tests.
2. Invariants and assets at stake
   - The x86_64 cells compare the same facts as before.
   - A ppc64le cell must not pass on x86_64 evidence or on a silent kdump fallback.
3. Accepted failure classes
   - Only POWER accepts a cut banner after a complete device-tree ELF header reservation.
     The next early banner must show the fixture release followed by ` (`.
   - A command line that printk truncates before `elfcorehdr=`: the x86_64 exposure today.
4. Covered elsewhere
   - Product defects the cells find: a new issue each. Native results: #3848, #3849.

## Success

1. No ppc64le cell of the six capture tools stops in `options()`.
2. Each body compares its cell's architecture facts; the fadump cell proves a real capture.
3. Hermetic tests cover each architecture choice; the x86_64 expectations stay.
4. The runbook lists: KVM-HV host, QEMU >= 10.2 rediscovered, 4 GiB capacity, ppc64le fixture.

## Validation

Focused tests: `tests/integration/live_stack/test_capture_cells.py`; run that file.
- ppc64le options (1). Mode: focused-test — `test_options_follow_each_ppc64le_cell`.
- `fadump` profile valid for `ProvisioningProfile` at the frame size, frame choice, blocked
  admission, arming (2). Mode: focused-test — `test_fadump_profile_*`, `test_frame_*`,
  `test_provision_blocks_*`, `test_fadump_armed_*`, `test_fadump_arming_*`.
- Console record, crash baseline, machine, methods (2, 3). Mode: focused-test —
  `test_crash_evidence_*`, `test_crash_baseline_*`, `test_crash_poll_*`, `test_from_vmcore_*`,
  `test_fadump_body_*`, `test_force_crash_*`, `test_fadump_probe_*`, `test_spine.py::test_poll_*`.
- x86_64-only bodies (3). Mode: focused-test — `test_unsupported_refuses_ppc64le`.
- Runbook text (4). Mode: task-test-not-applicable — prose that no executable reads.
