# Lease exhaustion during ordinary teardown

Issue #3775 extends the ordinary teardown recovery decision in ADR-0843. ADR-0872 records
the additional writer of positive evidence.

## Behavior

Decode the teardown payload at the reaper and match the System UUID to its canonical
teardown deduplication key. Fence that key with the candidate's existing kind, payload,
attempt, creation time, worker, expired lease and running state on the final write.
Preserve unrelated diagnostic fields. An invalid candidate still dead-letters under
the ordinary reaper rules without positive recovery evidence.

A valid failed, attempt-exhausted job with positive available evidence can replay when
its worker reported retryable exhaustion or its reaper reported lease expiry. The existing
System repair admits at most one consumed payload per current request when the locked System
is still tearing down. The replay keeps
its ordinary claim budget. On exhaustion, the warning names the reason and operator remedy.
Correcting the cause and calling systems.teardown with a new key permits explicit recovery.

## Failure model

- Actors and deployments include workers, competing reconciler ticks and authenticated
  administrators in deployments running ordinary teardown.
- The assets are the System's provider resources, job authorization and the durable replay
  allowance. The job-row compare-and-update and System-locked admission fence different races.
- Accepted failures include a delayed heartbeat or an unavailable provider. The idempotent
  same-System provider teardown may run again. Expiry does not certify worker death.
- ADR-0843 owns cancellation, settled-activation guards and explicit request semantics.
  Authority maintainers own authority recovery. Operators own old rows without evidence.

## Trust boundaries

The reaper accepts persisted queue data from the database. Validate the typed payload and
same-System key and exclude authority marker keys even when their values are null. Callers
cannot mint reaper evidence via the teardown tool. Admission checks persisted reason and
category together. Existing RBAC and the first enqueue's attribution govern explicit calls.
The error taxonomy maintainers own global retry decisions.

## Validation

Claim and expire each of three ordinary attempts through PostgreSQL. Sweep after every
expiry, then repeat for the single replay. Check both durable reasons, the normal replay
attempt count and a subsequent refusal. Exercise malformed payloads, a changed deduplication key during the reaper write and legacy
failures.
On a dedicated x86 Compose stack, configure the worker with a libvirt test driver URI
pointing at a node XML file in a read-only mount of the test directory. Confirm the worker
uses that URI. An absent file causes a provider connection failure. Observe its infrastructure
failure category and keep the fixture absent until both budgets exhaust. Check the actual reconciler warning for that
System, restore the endpoint and complete an explicit teardown over MCP with a new key.
