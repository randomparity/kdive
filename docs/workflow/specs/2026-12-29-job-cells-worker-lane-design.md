# Job cells on the ordinary worker lane (#4067)

## Problem

The functional cells of `jobs.cancel` and `jobs.list` need the installed provider authority: they
frame an authority-owned System and observe it as the authority's account. 0.6.0 removes that
authority and keeps both tools, so without it these cells record `blocked`.

## Scope

- Both cells use `on_lane_system`, like the other cells of their group.
- The domain and storage observation runs in the test process, as the operator, through a
  read-only connection to the worker's libvirt. It asks no KDIVE process. It records the running
  and the saved domain XML, whether the domain runs, the device and inode of each file that either
  XML names (disks, their backing files, the kernel and initrd), and whether the System's install
  staging directory exists. An install changes the saved XML, the boot
  files it names and the staging directory.
- The database observation adds the System's `effects` rows, the record of provider work (#3940).
  It keeps the authority rows until their tables are removed.
- The idle check before the pause ignores the reconciler's `console_rotate` job of this System.
  Every other queued or running job still stops the cell.
- `jobs.cancel` no longer names `authority` as a required role in the coverage contract.
- `KDIVE_3097_EXCLUSIVE_QUEUE=approved` stays required before the cell changes anything.
- `ops.set_queue_paused` still pauses the queue. It sets a database flag that each worker reads
  before it claims a job, on every lane.

Not in scope: removal of the authority lane (#3921) and the native ppc64le run (the operator).

### Failure model

- Actors and deployments: an operator runs the cells on an idle stack with fixed workers, next to
  a running reconciler.
- Invariants: a canceled queued install changes no domain, storage or System state, no worker
  claims it, and the queue runs again after the cell. If the outcome is unknown, the queue stays
  paused for the operator.
- Accepted: the guest writes to its own overlay while it runs, so the content of that file is not
  compared. The authority's private journal file is no longer hashed; an ordinary System has none.
- Covered elsewhere: the claim, hold and retry rules of jobs (#3940 to #3943).

## Success

The 6 cells pass on an x86_64 host without an installed authority, and `qualify` accepts them.

## Validation

- Frame choice, for both tools — focused-test: `test_frame_evidence_survives_without_changing_service_context`.
- Domain and storage observation — focused-test: a fake libvirt connection and real files; each
  single change of the domain, a file or the staging directory must be reported.
- Idle check — focused-test: only a rotation of this System is ignored.
- Required roles — focused-test: `test_complete_owner_binding_set`.
- Runbook — task-test-not-applicable: prose; the documented commands are the ones of the live run.
- Whole path — the 6 cells on a disposable Ubuntu 26.04 x86_64 lab guest.
