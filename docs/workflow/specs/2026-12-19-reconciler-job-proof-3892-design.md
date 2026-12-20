# Live System job proofs during reconciliation (#3892)

## Scope

A rejected CLI call can overlap a console rotation, as can the functional jobs.list
filter sweep. Both proofs must distinguish the reconciler's independent work from
a mutation by a tool. The server, scheduler, and queue keep their current contracts.

## Global Constraints

Use existing Python 3.14, psycopg and pytest on KDIVE's Linux targets, including ppc64le.
Keep production behavior and the list response unchanged. Keep job contents out of artifacts.

## Design

Use one test predicate matching the authorizing object constructed in
`src/kdive/reconciler/repairs/console_rotation.py`, including explicit null agent session,
the reconciler principal and expected project. Require console_rotate and the exact
fixture System in the payload. Reject any run_id on a rotation since the reconciler
never supplies one. Without a System, protect every job.

Exclude this background stream from the rejection comparison. No rejected tool targets
rotation jobs. Even jobs.cancel targets a provisioning job. Keep every other job's full
row, including jobs naming the Run, in the comparison. Keep the count and digest for
capture and its control and debug callers, including the refused fetch on a crashed guest.

For jobs.list, take ordered durable reads around pagination for each filter. The first
read fixes required rows. A second read establishes which additional IDs became visible
during this window, including transactions already open at the first read. Require every
addition to match the same predicate. Reapply filters independently and compare the
returned sequence to durable order, allowing new rotations beyond the cursor to go unseen.
Keep required IDs even when absent from the second read. Check continuity across filters
so a later snapshot cannot silently adopt an unrelated insertion or forget an earlier job.

## Failure model

- Actors and deployments — operators running live-stack cells against a concurrent
  reconciler and worker on Linux, including the CLI exposure.
- Invariants and assets at stake — catch tool writes, false filter matches, missing rows,
  duplicates and order changes while admitting independently observed rotation work.
- Accepted failure classes — the rejection proof does not audit the reconciler's own
  rows because no rejected request targets them. The existing 100-page fixture bound
  still fails visibly if exceeded.
- Covered elsewhere — fixture upload architecture belongs to #3904 and final hardware
  qualification belongs to #2818 and #3848.

## Verification

Exercise insertion and transition with deterministic database and HTTP doubles, vary
origin, project and System, and inject unrelated changes and pagination faults. Run
the focused tests, lint, types and Linux suite. Keep #3892 open for native evidence.
