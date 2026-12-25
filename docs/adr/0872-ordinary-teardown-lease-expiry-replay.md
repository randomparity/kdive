# 0872 — Record exhausted lease evidence for ordinary teardown replay

## Status

Accepted (2026-12-01)

Amends [ADR-0843](0843-bound-automatic-ordinary-teardown-replay.md).

## Context

When three claims expire, the abandoned-job reaper fails the job with `lease_expired`.
A PostgreSQL reproduction at 0c9ddfbd1 found empty failure context and zero admissions
from stalled-System repair. The ordinary teardown handler already supports repeated
provider cleanup for the same System. Lease expiry alone cannot prove a worker stopped.

## Decision

The reaper records `teardown_recovery_reason` with its existing conditional dead-letter
update for a valid ordinary teardown whose deduplication key identifies its payload System.
Use `teardown_automatic_replay_available` for an unused request and
`teardown_automatic_replay_exhausted` for a consumed request.

The stalled-System repair accepts `lease_expired` with positive available evidence under
its existing same-System, state, attempt, authority and activation checks. The System lock
and atomic consumed payload enforce the existing single automatic admission. Each admission
uses the normal job attempt limit. The global error taxonomy keeps lease expiry nonretryable.

## Consequences

Old rows without evidence require operator inspection. Persistent failures still emit the
existing warning. An admin can correct the cause and submit a new explicit teardown key.

### Amendment (2026-12-24): An expired lease is not enough on its own (#3940)

"Lease expiry alone cannot prove a worker stopped" was a stated limit of this record. Under
[ADR-0902](0902-claim-begin-settle-and-recover-job-work.md), a teardown whose worker disappeared
during the provider call now holds its System. The reaper still records the evidence described
above, but the replay is admitted only after that hold is closed with both proofs.

## Considered & rejected

- Leave the reaper unchanged. Verified by the three-claim PostgreSQL reproduction above.
- Admit lease expiry by category alone. Verified in ADR-0843 that old failures lack
  finalizer evidence. The category cannot distinguish those rows from a new reaper decision.
- Add an allowance column. Judgment: the existing consumed payload survives requeue and restart.
