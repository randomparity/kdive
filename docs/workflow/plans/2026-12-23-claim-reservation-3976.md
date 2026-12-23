# Plan: keep claim history and reserve steps

**Goal:** give #3940 the order, interfaces and proofs for CR-1 and CR-2 in the
[specification](../specs/2026-12-23-claim-reservation-3976-design.md).

**Architecture:** the claim function records each charge. `dequeue` hands that exact record to the
handler. The shared service reserves a step against it.

**Tech stack:** the existing Python 3.14, psycopg and Postgres. No new dependency.

Expected implementation size: 2000–3000 changed lines (M) — sum of the parts below, using the type-check counts in the specification

| Part | Lines | Basis |
|---|---|---|
| Schema, claim edit and lock function | 200–300 | Three tables, grants, two functions |
| Queue, worker and shared service | 200–300 | `ClaimedJob`, handoff, claim check, `reserve` |
| Handler signatures and bodies | 400–600 | 165 flagged source lines, 66 signatures, helpers that gain a claim |
| Existing tests | 500–900 | 419 flagged lines, callers of functions that gain a claim, and claim setup, less shared helpers |
| New tests | 700–900 | 15 trace cases and two refusals for each retained handler |

`M` is this issue's frozen design complexity, not a size label for #3940. The range is well above that
band because one type change reaches every handler and its tests. #3940 re-estimates at its own
base.

This issue changes documents only. The tasks below run under #3940.

## Global Constraints

- Fresh 0.6.0 installations only. Preserve applied migrations. Keep the deployment inactive until
  the last handler reserves through CR-2.
- Keep provider ports, `ProviderInvocation`, `Job`, tool responses and the `jobs` columns unchanged.
- Prove with `fault_inject` first. Provider calls stay outside transactions.
- Follow the #3921 test rules: no compatibility path, optional check or fabricated evidence.
- Each task ends with a clean `just type` and a green `just test`.

## Files

| File | Change |
|---|---|
| New migration, number assigned to #3940 | Attempt, step and link tables; claim-function edit; claim-check and reservation lock function; grants |
| `src/kdive/jobs/queue.py`, `src/kdive/jobs/models.py` | `ClaimedJob` from `dequeue`; `JobHandler` accepts it |
| `src/kdive/jobs/worker.py` | Carry `ClaimedJob` through each stage |
| Shared service module, named by #3931 | Claim check and `reserve`; removes direct dispatch decisions from handlers |
| `src/kdive/jobs/handlers/`, `src/kdive/jobs/assembly.py` | CV-1 signatures; then reserve before the first effect |
| `tests/`, `docs/development/ownership-interruption/exhibit/` | TR-1 to TR-7 |

## Task 1: record the claim and require its type (CR-1, CV-1)

**Interfaces:** produces `ClaimedJob(job: Job, claim: JobClaim)`, both frozen. `JobClaim` has
`job_id`, `generation`, `admitted_at`, `attempt`, `invocation`, `claimed_at` and `lease_deadline`.
`dequeue` returns `ClaimedJob | None`. `JobHandler` is
`Callable[[AsyncConnection, ClaimedJob], Awaitable[JobHandlerResult]]`.

1. Extend the two controls named in the specification with their record assertions. Run them and
   see them fail because no record exists.
2. Add the tables. Edit the installed claim function through `pg_get_functiondef`, as migration
   0150 does, and stop on an unexpected shape. Copying the body from 0112 would drop later fences.
3. Read the record back inside `dequeue`'s transaction and carry it through the worker.
4. Apply the CV-1 signatures to all handler and worker functions in the same task. The worker cannot
   pass a `ClaimedJob` to a handler that expects a `Job`, and no bridge between them is allowed.
5. Add one test helper that enqueues, registers a worker and claims through `dequeue`. It checks
   that it claimed the intended job. Use it to resolve each flagged test under TR-1, TR-2 or TR-3,
   and annotate the helpers that hide a job behind `Any` or no annotation.

**Verification** (`Mode: focused-test` for each contract)

- History and charge: `tests/jobs/test_queue.py`, including two claimers and T14's recycled job.
  Red: no record. Green: `uv run python -m pytest tests/jobs/test_queue.py -q`.
- Rollback and lost reply (T1, T2): `tests/jobs/test_worker.py`. Red: a record survives rollback
  when the insert runs on another connection. Green:
  `uv run python -m pytest tests/jobs/test_worker.py -q`.
- Exact handoff: stop a holder of g1 after commit, recycle the job, claim g3, then resume. Red: a
  lookup of the newest record hands it g3. Green: it still holds g1. Same file and command.
- Privileges: a new case in `tests/db/test_worker_fence_authority.py`. Red: a worker role inserts a
  record. Green: `uv run python -m pytest tests/db/test_worker_fence_authority.py -q`.
- CV-1: red: after step 4 `just type` reports the unconverted callers. Green: `just type` is clean
  and the diff adds no ignore, `cast` or `Any` that hides a claim. Then `just test`.

## Task 2: reserve a step (CR-2)

**Interfaces:** consumes `ClaimedJob`. Produces
`require_claim(conn, claimed, *, incarnation_credential) -> None`, which raises `ClaimRefused`, and
`reserve(conn, claimed, step, *, incarnation_credential) -> Reservation`, which calls it and returns
reserved, settled, inspection only, conflict or held. `reserve` needs an idle connection.
`require_claim` runs inside the caller's transaction. No handler calls either yet, so existing
behavior and tests do not change in this task.

1. Write the trace tests, then add the lock function on the pattern of `lock_device_job_attempt`
   (migration 0203) and the service calls.
2. Before coding the lock order, search the schema for functions that hold a worker-incarnation or
   job lock and then wait for an object lock. Stop and report any that #3920 retains.

**Verification** (`Mode: focused-test`; new tests under `tests/jobs/`, run with `fault_inject`)

- T3–T15, one case each at the service, asserting ordinal, history, step and link. Red:
  remove one check at a time (generation, clock, state) and see its case fail. Green: restore.
- T8: retry after commit returns the same step and adds no link. Red: a second link or charge.
- T10 and T11: a barrier forces each order. Red: read job state before taking the lock.
- Lock order: run claim, reserve, heartbeat and cancel together under `tests/adversarial/`. Red:
  take the job row before the System lock and observe a deadlock.

Green: `just test-verbose` with the new paths. Then `just type` and `just test`.

## Task 3: refuse before each effect (CV-2)

1. Convert one retained handler at a time. A provider, object-store or file effect calls `reserve`
   first. A database-only handler calls `require_claim` in each transaction before its first write,
   and a handler that only reads from a provider or guest calls it before the read.
2. Convert TR-4 sites that enter a handler. Reach a final attempt by repeated real claims with an
   aged lease. Queue-only setup rows stay.
3. Put one row per affected test in the PR table required by #3921, and name each function that
   tests enter directly and the PR treats as exempt.
4. After the first converted `fault_inject` handler, run T1–T15 through `Worker.run_once`, paused by
   barrier, as the specification's fake observation requires.

**Verification** (`Mode: focused-test`): for each handler, one unclaimed and one superseded claim,
each with zero provider calls and unchanged rows, objects and files. Red: move the first effect
above the check. Green: `just test-verbose` on that handler's test file. For the worker trace,
compare the fixture's provider history with each row. Red: call the provider before `reserve`. After
the last handler, `just type` and `just test`.

**Rollback:** revert the PR on a disposable database. No applied migration is edited.

## Cases that earlier reviews raised

| Site | Rule | Found by |
|---|---|---|
| `tests/integration/test_fault_inject_spine.py:107` | TR-1 | Type |
| `tests/integration/test_m1_allocation_accounting.py:572` | TR-1 | Type |
| `tests/adversarial/test_provider_state_races.py:250,255,332,337` | TR-2 | Type |
| `tests/jobs/handlers/test_runs_install.py:236`, `tests/jobs/handlers/test_runs_boot.py:874` | TR-1 | Type |
| `tests/integration/ownership/retries.py:282,385,401`, reached from `test_invocation.py:16` | TR-3 | Type, at the `dequeue` result in `retries.py:289` |
| `tests/jobs/handlers/test_diagnostic_sysrq_handler.py:730` | TR-1 | Refusal; its `job` argument has no annotation |
| `tests/jobs/test_queue.py:1092,1106` | TR-4 | Refusal, if the test enters a handler or CR-2 |

## This change

`Mode: task-test-not-applicable`: these documents have no executable consumer. Run `just lint`,
`just type`, `just docs-links`, `just docs-paths`, `just adr-status-check`, `just records` and staged
`prek run`. No finding is deferred.
