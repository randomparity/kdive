# 0875 — Readmit an exhausted teardown with its own installed watermark

## Status

Accepted (2026-12-02)

This decision extends ADR-0620 for an interrupted external-boot prepare.

## Context

A local boot attempt can adopt a committed materialization and stop during preparation. A
later teardown can install a watermark before it acknowledges its own authority. After the
last charged attempt expires, the worker queue cannot retry that unacknowledged claim.
The existing dispatch resolver requires a current or retired authority, or a preparing
activation with no authorities. The operator can therefore lose the route to the original
teardown while its domain, recovery files and allocation remain owned.

## Decision

Allow a fresh authorized teardown to recycle the same exhausted job for the newest unsettled
preparing activation. The existing resolver authenticates the exact local teardown marker,
job, charged attempt and expired lease against the latest allocating authority. It checks the
installed watermark and original suspended prepare on that System and activation. Hold the
authority allocation and journal writer locks and the job row through the recycle transaction. A conflicting
owner, live claim, changed head or settlement keeps this re-entry closed.

Only the project-admin handler consults the separate server-only lookup after ordinary dispatch
returns no rows. A key already used for an earlier enqueue or recycle returns a conflict if its
live replay witness no longer matches. The transaction rolls back that attempted recycle.

The new worker claim must prove the initial materialization from its committed audit, canonical
receipt and journal record. Verify every adoption through the suspended prepare using the
committed materialization and each exact authority, generation and operation attempt. Recheck
the evidence under the acknowledged teardown before local cleanup. The provider verifies
the private receipt and pre-stop intent before removing owned files. Retain the existing
release boundary based on observed terminal absence.

If an admin loses the recycle response, store the job incarnation, allocation and exact
teardown marker privately beside its existing idempotency envelope. A read-only replay
requires the same principal and key, current project admin authorization, the same live job,
and its newest unsettled activation. Return the original response. Older unwitnessed keys
cannot recover an envelope through this path.

## Consequences

The route reuses the existing job and preserves its charged attempts. The next worker must
acquire a new lease. The activation marker fallback for a boot that never obtained an
authority and the settlement fence in ADR-0816 keep their existing semantics. Deployment
requires migration 0208 and matching server and authority code. A receipt-chain mismatch remains
an operator-visible refusal while capacity stays fenced.

## Considered & rejected

- Routing by the last allocating authority alone cannot establish that the exhausted job
  owns the installed watermark or that the named preparation is its predecessor.
- Restoring an earlier job row or deleting a stopped domain would bypass the durable history
  and the provider's proof of ownership and absence.
