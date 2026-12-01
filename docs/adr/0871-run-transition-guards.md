# 0871 — Guard Run completion and failure from the created state

## Status

Accepted (2026-12-01)

Amends the build path described in
[ADR-0179](0179-run-state-step-progress-semantics.md) for external builds.

## Context

After the server build lane was retired in [ADR-0316](0316-remove-server-build-lane.md),
external uploads complete directly from `created`. Authority SQL can fail a Run from
`created` or `running`. At bbfcd5ab1 the Python transition guard raises
`IllegalTransition` for both `created → succeeded` and `created → failed`.

## Decision

Recognize both edges in the Run transition table. Build finalization checks the locked
source state through the guard before publishing its references and new state together.
Job failure compensation includes created and running Runs. Only INSTALL can also fail a
build-succeeded Run. A failed BOOT preserves the successful build for another attempt
as specified in [ADR-0230](0230-runs-get-failed-boot-evidence.md).

## Consequences

Worker and reconciler can record a created Run's failure attribution in the transaction
that fails its job. The existing Run locks serialize compensation with publication.
Existing running Runs retain their legal transitions.

## Considered & rejected

- Keep the table. Verified at bbfcd5ab1: calling `ensure_transition` with created and
  succeeded raises, although the production build publication SQL writes this edge.
- Retire running. The database CHECK and public list filter admit this value. A migration
  and filter change would affect existing callers without helping either missing edge.
