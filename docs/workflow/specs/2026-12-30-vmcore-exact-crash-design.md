# Bind a vmcore to its Run and its crash (#3950)

## Problem

`vmcore.fetch` publishes the newest complete core on the guest disk for any Run of the crashed
System. The core can be of another kernel build, or of an earlier crash if the new dump failed.

## Scope

The capture handler checks the core before publication (ADR 0902, amendment "which core a capture
publishes"). `CaptureOutput.core_written_at` is new: the file time of a core that was read from
the guest disk, or `None`. The local kdump harvest fills it. The fault-inject retrieve fills it
for kdump. Host dump and remote libvirt set `None`. Remote kdump returns no build ID. No ownership moves and no migration is added.

Not changed: the 120-second forced power-off, installs and boot (#3948), ownership checks
(#3949), withdrawn ppc64le features (#3951), native ppc64le runs (#3922).

### Failure model

1. Actors and deployments:
   - A project contributor who calls `vmcore.fetch`.
   - Local libvirt where guest, worker and database use the clock of one host.
2. Invariants and assets:
   - Published evidence belongs to the Run and its forced crash.
   - The core on the guest disk is the user's only copy and is not removed.
3. Accepted failure classes:
   - A guest root user forges a core or its time: the checks protect against mistakes.
   - A changed guest clock, or a database clock on another host, can refuse a right core or
     accept an old one: no other cheap evidence exists.
   - A Run without a recorded build ID: refusing would withhold the only core.
   - Remote-libvirt kdump cores are not checked: the guest helper reads neither time nor build
     ID from the core.
4. Covered elsewhere:
   - Temporary directory of a killed worker: #4083.
   - Holding the System during a capture: ADR 0902.

## Success

- A known build ID that differs from the Run's known build ID publishes nothing and fails the job
  for good with `vmcore_other_kernel`; the right Run can still fetch.
- A core with a time before the seen forced crash, or with a time and no such crash record, fails
  for good with `vmcore_older_than_crash`; no other method is tried.
- Neither refusal changes the guest disk.

## Validation

- Other kernel build. Mode: focused-test. `tests/integration/ownership/test_converted_capture.py`;
  red: the job succeeds; green: `just test-verbose` on that file. It also shows that the right Run
  fetches after a refusal, and that a newer core and a Run without a build ID are published.
- Older core and missing crash record. Mode: focused-test. Same file, same red and green.
- File time from the guest disk. Mode: focused-test.
  `tests/providers/local_libvirt/retrieve/`: red: no `core_written_at`; green: `just test-verbose`
  on the retrieve tests.
- Guide and runbook text. Mode: task-test-not-applicable: prose that no executable reads; the
  packaged guide copy is compared by its existing check.
- File time against the database clock. Mode: task-test-not-applicable: only a real guest shows
  it; the live check on a Fedora 44 guest does.
