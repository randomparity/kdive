# Admission race observation failures

Scope: #3959, q3959-6c366529; operator-approved Q-3938-ASYNC.

## Problem and outcome

Queued-restage and crash admission tests wait for events before inspecting their producers.
An early producer exception strands observation; queued-restage also owns a needed System lock.
Report the original error, or a finite actionable missing-observation assertion.

## Design

Keep observation and task ownership in `tests/services/external_boot/test_reverse_admission.py`.
A local `_wait_for_observation(event, producer, *, expectation)` races an owned event waiter
against producer completion with `asyncio.wait(FIRST_COMPLETED)` and a five-second deadline,
using `DEFAULT_WAIT_TIMEOUT_S`. Inspect completed producer before accepting a simultaneous
signal so its original exception wins. A normal early return without an event raises an
assertion naming the expectation; timeout names the deadline and producer observation.
Cancel and drain the event waiter in `finally`; leave producer lifetime with its caller.

Queued-restage records both owned tasks before observations. An outer `finally` drains them
after exiting the holder transaction, so the System lock is released first. Crash admission
sets its release event in `finally`, then cancels and drains its producer. Task creation and
observation failures pass through those cleanup paths. Preserve normal task results and the
existing DB wait helpers, lock order, admission assertions and both crash operations.

Event-only timeout was rejected because it delays original exceptions. TaskGroup was rejected
as a local complexity judgment: grouping would wrap the exception being diagnosed.
No production responsibility or caller changes; no compatibility path or ADR is needed.

## Failure model

- Actors and deployments: developers and CI running these three Linux database test cases.
- Invariants and assets at stake: producer error visibility, owned-task drainage, released
  System lock/events, retained lock-order and admission assertions.
- Accepted failure classes: process termination cannot run Python cleanup; outside async
  failure/cancellation coverage. Repeated external cancellation during cleanup is outside this
  test's single-cancellation model. Database outage remains an actionable test failure.
- Covered elsewhere: production external-boot/lifecycle owners retain policy; #3938 owns the
  wrapper correction; #3958 owns native thread waits. DB wait helpers retain their budgets.

## Success and validation

The queued-restage case and both crash operations pass unchanged assertions on Linux.
Isolated bounded mutations at these observation producers demonstrate exception propagation,
normal return without signal and never-signaling deadline; parent process bounds detect hangs.
Cancellation and observation failure checks verify cleanup before pool exit. Restore and
byte-verify candidate test content before the restored focused run. Run lint, whole-tree type,
fake guard, staged hooks, final Linux suite and managed push full hook; GitHub CI separately.
