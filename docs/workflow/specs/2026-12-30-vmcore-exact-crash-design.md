# Bind a vmcore to its Run and its crash (#3950)

## Problem

`vmcore.fetch` publishes the newest complete core on the guest disk for any Run of the crashed
System. The core can be of another kernel build, or of an earlier crash. A capture can also turn
off a guest that is still writing its dump.

## Scope

The capture handler checks the core before publication, and a local capture never turns a guest
off (ADR 0902, amendment "which core a capture publishes"). `CaptureOutput.core_written_at` is
new: the file time of a core read from the guest disk, or `None`. Local kdump fills it and fails
without it; the fault-inject retrieve does the same. Host dump and remote libvirt set `None`, and
remote kdump returns no build ID. No ownership moves and no migration is added.

Not changed: installs and boot (#3948), ownership checks (#3949), withdrawn ppc64le features
(#3951), native ppc64le runs (#3922).

### Failure model

1. Actors and deployments:
   - A project contributor who calls `vmcore.fetch`.
   - Local libvirt where guest, worker and database use the clock of one host.
2. Invariants and assets:
   - Published evidence belongs to the Run and its forced crash.
   - The core on the guest disk, or the crash kernel's memory, is the only copy.
3. Accepted failure classes:
   - A guest root user forges a core or its time: the checks protect against mistakes.
   - A changed guest clock, or a database on another host, can refuse a right core or accept an
     old one: no other cheap evidence exists.
   - A Run without a recorded build ID: refusing would withhold the only core.
   - Remote-libvirt kdump cores are not checked: the guest helper reads neither value.
   - A guest that never turns itself off gives no core: turning it off can lose the dump.
4. Covered elsewhere:
   - Temporary directory of a killed worker: #4083.

## Success

- Known and different build IDs publish nothing (`vmcore_other_kernel`); the right Run can fetch.
- A core dated before the seen forced crash, or with no such crash record, publishes nothing
  (`vmcore_older_than_crash`); no other method is tried.
- Neither refusal changes the guest disk.
- A guest that still runs is not turned off, and `vmcore.fetch` can be asked again.

## Validation

- Refusals, a kept running guest and an unknown time. Mode: focused-test.
  `tests/integration/ownership/test_converted_capture.py`; red before the change; green:
  `just test-verbose` on it.
- File time, unknown time and no power-off in the local adapter. Mode: focused-test.
  `tests/providers/local_libvirt/test_retrieve.py` and `test_retrieve_kdump_wait.py`.
- Guide and runbook text. Mode: task-test-not-applicable: prose that no executable reads.
- File time against the database clock. Mode: task-test-not-applicable: only a real guest shows
  it; the live check on a Fedora 44 guest does.
