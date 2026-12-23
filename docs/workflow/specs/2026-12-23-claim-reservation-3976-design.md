# How a job claim survives loss before reservation

Design for [#3976](https://github.com/randomparity/kdive/issues/3976) under #3972, #3931 and
the [approved 0.6.0 architecture](2026-12-20-minimum-architecture-3920-design.md). #3940
implements it. [ADR 0018](../../adr/0018-job-queue-worker-execution.md) still counts claims and
[ADR 0900](../../adr/0900-explicit-provider-invocation.md) still defines the provider binding.
Scope: [frozen charter](https://github.com/randomparity/kdive/issues/3976#issuecomment-8005928942).

## Problem

`Worker.run_once` commits its claim before it dispatches (`src/kdive/jobs/worker.py:303`).
The claim charges an attempt and names the holder, but both live only in the `jobs` row. The
next claim overwrites the holder. Recycling a finished job resets its attempt to zero under the
same job ID (`src/kdive/jobs/queue.py:187`), so job, holder and ordinal can all recur. Afterwards
nothing shows who spent an attempt or whether that holder was ever allowed to act.

## Shared identities

| Identity | Meaning | Source |
|---|---|---|
| Job | Queue row, possibly recycled | `jobs.id` |
| Admission | One enqueue or recycle of a job | `jobs.created_at`, which recycling renews |
| Invocation | One run of the worker service, proved by its credential | `worker_incarnations.incarnation` |
| Claim generation | Position of a claim in the job's whole history. Starts at 1, rises by one per committed claim and never resets | New attempt record |
| Attempt | The charge for one claim: ordinal within the job's budget | `jobs.attempt`, copied to the attempt record |
| Step | One effect that can be recovered on its own, stable across attempts | New step record |

The **attempt record** holds job, generation, admission, ordinal, invocation, claim time and initial
lease deadline. It is unique on (job, generation) and is never updated or deleted. It references the
job by ID without a foreign key because rootfs reclaim deletes finished jobs
(`src/kdive/reconciler/cleanup/artifacts/investigation_rootfs.py:292`) and history must outlive
them. A **step record** is keyed by job, admission, operation, target and target generation. It
stores the digest of normalized inputs, the expected outputs and the authorizing principal. This key
is for queued work; #3982 defines the key for a synchronous request. An append-only **step-attempt
link** joins a step to the attempt that reserved it. One attempt may reserve several steps. These
are the step and attempt records approved in D10 and D15.

`ProviderInvocation` stays (job ID, ordinal). It selects faults and labels calls. It is not
authority, so it does not carry the generation.

## CR-1: claim

One transaction, committed when `run_once` leaves its connection block. Lock order is unchanged:

1. Worker-incarnation advisory lock, then that `worker_incarnations` row. Require the matching
   credential, active state and current fence protocol.
2. One eligible `jobs` row with `FOR UPDATE SKIP LOCKED`. The existing eligibility rules,
   including `attempt < max_attempts`, stay as installed by the latest migration. Migration 0150's
   one extra attempt serves external boot, which #3920 withdraws.
3. Write together: job running, holder, attempt plus one, lease and heartbeat; and one attempt
   record whose generation is the job's highest plus one. The job lock serializes generations.

Only the claim function writes attempt records. No trigger or backfill creates them, so a running
row made any other way has no record and no authority.

**Handoff.** Before that transaction ends, `queue.dequeue` reads the record it just wrote while
still holding the job lock, so no other generation can appear. It returns an immutable
`ClaimedJob` containing the `Job` and its attempt record. It wraps `Job` and is not a subclass, so
neither can be passed where the other is required. The worker passes that value to the
handler, and the handler passes it to CR-2. No later step looks up "the current generation" to
fill in a missing one. The claim function keeps returning `jobs` rows and `jobs` gains no column:
`Job` forbids unknown fields and is read with `SELECT *`, so either change would break its readers.
Tool responses are still built from `Job` and do not show the generation.

A committed claim is a charge. It is not permission to act and does not prove dispatch.

## CR-2: reserve

One transaction in the shared internal service (D11, D16), opened after CR-1 commits and before any
provider, object-store or file effect. Lock order:

1. Object locks needed by the operation, in the `LockScope` order (`src/kdive/db/locks.py:38`).
2. Worker-incarnation advisory lock and row, as in CR-1.
3. The `jobs` row, `FOR UPDATE`. Read the database clock only after this lock is held.
4. Step rows for the target.

CR-1 takes no object lock and never waits for a job row, so it cannot form a cycle with CR-2.
Under the locks require all of the following, or refuse and write nothing. The first three are the
**claim check**, one shared function that performs lock steps 2 and 3:

- the invocation is active and the job is running with that holder and ordinal;
- the supplied generation is the job's highest and its record names this invocation;
- the lease deadline is later than the database clock;
- the operation's existing policy, admission and target checks still pass.

Then act on the step key:

| Existing step | Result |
|---|---|
| None, target clear | Insert the step as reserved and its link to this attempt |
| Same key and digest, unresolved, linked to this attempt | Return the stored reservation. Write nothing |
| Same key, different digest | Conflict. Write nothing |
| Same key, unresolved, linked to an earlier attempt | Inspection only. #3977 decides transfer |
| Same key, settled with a final outcome | Return the stored outcome. #3978 owns its content |
| Same key, settled as a proved-absent, retryable effect | Return that result. It is not final: #3977 decides how this attempt is linked and may act |
| Another unresolved step on the target | Hold. Write nothing. #3977 decides how that step is resolved |

CR-2 never changes `jobs.attempt` or `max_attempts` and never creates an attempt record. A retry
therefore cannot charge again. A reserved step permits a later dispatch check. It is not dispatch. A
handler that only writes to the database reserves no step (D15). It runs the claim check inside each
transaction that writes, after any object lock and before the first write. A provider or guest read
has nothing to recover, so it reserves no step; the claim check runs and commits first. Cleanup is
the exception, defined next.

A reserved step holds its target until it is settled. An operation therefore starts to call CR-2
only in the change under #3932 that also gives it #3977's dispatch check and #3978's settlement.
Until then its handler runs and commits the claim check before its first effect.

## Results and cleanup

The claim check guards starting an effect and publishing its result, whether success, failure or
evidence. **Cleanup** is not guarded by it. A write is cleanup only if all three hold:

- it acts on something this claim started or still holds, or on a row that this claim's own write
  made wrong;
- it only releases, removes or corrects that thing and may record that it did so. It publishes no
  result of the operation;
- leaving it out would leave behind a hold, process, object or mismatch that this claim caused.

Every other write needs the claim check. Cleanup runs after cancellation. After lease expiry or
supersession it runs only as far as its current fence allows. That holds until #3978 and #3979
replace it. A refused result must still reach the cleanup that follows it.

| Cleanup today | Current fence |
|---|---|
| `release_build_use` after an install settles | Exact holder and attempt, job running or canceled ([ADR 0784](../../adr/0784-settled-install-build-use-release.md), migration 0172) |
| `abandon_run_step` after a failed or canceled install, or a failed boot | Run, step and running state only. It checks no holder, so a stale caller can delete a successor's row. #3978 closes this gap |
| Traffic capture: stop the process and record its exit | Active worker that owns the operation |
| Traffic capture: discard an unfinished publication and its spool | Exact holder and attempt, job running or canceled |
| `discard_unregistered_objects` in console rotation and SysRq | Same ETag and version as written, and no row for the key |
| `reconcile_row_etag` in the same handlers, when their upload replaced an object that a peer registered | Row ID only. It writes the ETag it reads from the store |
| Domain teardown after a provision that System teardown overtook | System state |

Releases that belong to a result are not cleanup: `finalize_capture` drops its vmcore leases inside
its guarded publication. Nor is removal that is the job's own purpose, such as System teardown.

## Trace of one job

Job J has a budget of two. W1 and W2 are separate invocations. Provider calls stay at zero in each
row, because no row passes the dispatch check owned by #3977.

| # | Boundary | Ordinal and history | Who may act | Next |
|---|---|---|---|---|
| T1 | CR-1 rolls back | 0, none | Nobody | J is still queued |
| T2 | CR-1 commits, reply lost | 1, g1 W1 | Nobody: no process received `ClaimedJob` | Lease expires, then T5 |
| T3 | CR-1 commits, W1 dies before CR-2 | 1, g1 W1, no step | Nobody | Lease expires, then T5 |
| T4 | CR-2 rolls back | 1, g1 W1, no step | W1 while its lease is live | W1 retries CR-2 at no charge |
| T5 | W2 claims after expiry | 2, g1 W1, g2 W2 | W2 may reserve | No step exists, so nothing W1 did was authorized |
| T6 | W1 reserves late | Unchanged | W2 | Refused: g1 is not the highest |
| T7 | W1 reserves after expiry, before any reclaim | 1, g1 W1 | Nobody | Refused on the database clock |
| T8 | CR-2 commits, reply lost | Step linked to that attempt | Same holder | Retry returns the same step |
| T9 | CR-2 commits, holder dies, budget remains | Step reserved, link kept | Successor inspects only | #3977 |
| T10 | Cancel commits before CR-2 | Charge and record kept | Nobody | Refused: J is not running |
| T11 | CR-2 commits before cancel | Step reserved, link kept | Nobody dispatches | #3979 resolves the step |
| T12 | Cancel a queued J | No new record | Nobody | A claim cannot select it |
| T13 | W2 dies on ordinal 2 before CR-2 | 2, g1, g2, no step | Reconciler ends J | `lease_expired`. If a `FAILED_OR_LAPSED_EXHAUSTED` enqueue wins before that sweep, J gains budget under a new admission and the next claim is g3 with ordinal 3 |
| T14 | J is recycled and W1 claims it | 1, g1, g2, g3 W1 | W1 with g3 | W1's old g1 value is refused although job, holder and ordinal match |
| T15 | W2 reserves on ordinal 2, then dies | 2, g1, g2, step reserved, link kept | Nobody; the reconciler ends J | The step stays reserved and holds the target, even if J is recycled, because a new admission has a new step key. #3977 resolves it |

T10 and T11 are decided by the job row lock. In T9, T11 and any later state, missing evidence means
inspection only. In T5 the missing step is itself the evidence, provided that each effect goes
through CR-2. Until every retained operation reserves through CR-2, the deployment stays inactive.

## Compared with today's controls

- **Rollback:** `tests/jobs/test_worker.py:314` keeps its queued state and missing journal line.
  It adds that no attempt record exists.
- **Charge:** `tests/jobs/test_queue.py:1272` keeps first-in order, holder and ordinal 1. It adds
  exactly one matching record with generation 1.

## Test rules

Each affected test falls under one rule. #3940 supplies the per-test table.

| Rule and sites | Previous assumption | Guarantee | Decision and reason | Replacement proof |
|---|---|---|---|---|
| **TR-1** Handler or worker stage entered directly | A queued or built `Job` may cause effects | Kept: routing, readiness, billing, refusal and cleanup results | Correct the fixture: enqueue, claim through `dequeue`, pass the `ClaimedJob`. The old input cannot occur | Same assertions, plus one record and, once the operation reserves, one link per effect. For each handler, separate tests refuse an unclaimed and a superseded claim with zero provider calls and unchanged objects |
| **TR-2** The same in a race | Contenders need no claim | Kept: exclusion, final state, no leaked domain | Claim each job under its own invocation before the barrier, so the race stays between effects | Same interleavings and assertions; the loser's attempt stays charged |
| **TR-3** Real claim or worker | The `jobs` row is the only history | Kept: order, lanes, rollback, charging, retry and exhaustion | Keep and extend; the claim path is still the contract | One record per committed claim, none after rollback, and exact history through replacement |
| **TR-4** Direct write of holder, ordinal or running state | A forged row equals a claim | Kept: the behavior under test. Withdrawn: authority from a forged row (#3921 bans fabricated evidence) | If the test enters a handler or CR-2, use real claims and age only the lease. Otherwise keep the row as setup without authority | Real history up to the final attempt; one control shows CR-2 refuses a forged running row |
| **TR-5** Other `jobs` write, such as lease age or payload | Setup may alter unrelated fields | Kept | No change; it creates no claim | Existing assertions |
| **TR-6** Handler that #3920 withdraws | The operation is available | Withdrawn by #3920 | Applies in the change that removes the handler (#3934): retire it with refusal. Until then the handler is registered and its tests follow TR-1 to TR-4 | Refusal before effects. #3977 first moves heartbeat guarantees off traffic capture |
| **TR-7** `Job` or `ProviderInvocation` built in memory | Models are plain data | Kept: public projection and provider binding | No change; neither gains a field | Existing assertions; TR-1 governs any handler that receives one |

Unsupported SysRq and boot without a probe (`tests/integration/ownership/retries.py:508`) fall under
TR-1 and TR-3. Both keep a real second claim. The refused SysRq is charged but reserves nothing.
If #3921 withdraws another operation, its sites move from TR-1 to TR-6 in that change.

## How coverage is proved

No list of call sites proves coverage. The proof is two checks, with the limits stated below.
#3940 must meet both.

**CV-1: required claim type.** Each function in `src/kdive/jobs/handlers/` or
`src/kdive/jobs/worker.py` that can cause or commit an effect, itself or through a callee, takes
the claim as a required parameter typed `ClaimedJob`. It takes no separate job ID, attempt or
generation, no optional claim and no default. Callable aliases and protocols for these functions
name the same type; one that mirrors a provider or store port keeps the port's shape. A nested
function may use its enclosing function's claim. An effect is a provider or guest call, including
one that only reads, or a write to the database, the object store or a file that outlives the call.
Logs and metrics are not effects. A function is exempt only if it computes, reads kdive's own state
or builds a callable without running it. The worker loop up to and including `dequeue` runs before a
claim exists and is outside the rule.

Examples that change shape, not only annotation:

| Today | Cases |
|---|---|
| Separate job ID or attempt | `_execute_install_plan`, `_run_install_step`, `_provider_lifecycle_call`, `Worker._heartbeat_loop` |
| Unclaimed `Job` | Registered handlers, `Worker._finalize_handler`, `Worker._commit_external_result` |
| No claim at all | `_run_boot_and_capture_outcome`, `record_expected_crash`, `capture_run_console`, `_seal_pending`, `_persist_local_resolved_cpu` |
| Optional job | `diagnostics_worker_check_handler` |

Only the parameter is decided here. What heartbeat and completion do with it is #3977 and #3978.

**CV-2: refusal at run time.** A `ClaimedJob` is data, and any code can build one. The claim check
compares it with the attempt record under lock before an effect starts and before its result is
published, inside CR-2 when the operation reserves a step and alone otherwise. Cleanup is outside
it. An unclaimed, forged, superseded, expired or canceled claim is refused at handler entry with
zero provider calls and unchanged rows, objects and files. A claim lost later has its result refused
and its cleanup still runs. A stage entered after CR-2 is refused by the dispatch check of #3977,
which takes the same claim.

| Bypass | CV-1 | CV-2 |
|---|---|---|
| `Job` or separate IDs passed directly, or through a typed registry or fixture | Caught | Caught |
| `cast`, `Any`, an unannotated argument, a string patch or dynamic lookup | Not caught | Caught if the real function runs against a real database |
| `ClaimedJob` built by hand | Not caught | Caught, as above |
| Fake connection or fake shared service that approves the claim | Not caught | Not caught. #3921 bans fabricated evidence; review enforces it |
| New effect in a function that takes no claim and skips the shared service | Not caught | Not caught. Review enforces it against the exemption above |

The second gap is real today: seven direct handler calls in `test_diagnostic_sysrq_handler.py`,
`test_capture_traffic_handler.py` and `external_boot/test_stranded.py` pass an unannotated or `Any`
job, so the checker is silent about them. An eighth, in `tests/integration/ownership/kdump.py`, is
also unannotated but receives a real claim.

**Acceptance for #3940.**

- `just type` is clean over the whole tree. The change adds no type-ignore comment, `cast` or `Any`
  that hides a missing claim, and a test helper that forwards a claim declares `ClaimedJob`.
- Each registered handler has tests that refuse an unclaimed and a superseded claim before any
  effect.
- `test_cancelled_install_releases_only_after_provider_settles` and
  `test_canceled_release_preserves_other_fences` keep their assertions. For each cleanup row above, a
  test reaches that row's case with the job canceled after its effect starts, and shows the result
  refused and the cleanup done.
- The PR table names each function that tests enter directly and that #3940 treats as exempt.
- No compatibility overload, optional check or test-only production branch is added.

**Estimate, not proof.** At `a767312a8`, applying these types in a scratch copy, including
`dequeue` and `JobHandler`, made `ty` flag 419 lines in 73 files under `tests/` and 165 lines in 26
source files, plus two in the interruption exhibit under `docs/development/`. A call can flag
several lines, and some lines only read the new `dequeue` result. The scratch copy changed the
functions that take a job today plus `_run_boot_and_capture_outcome`, so callers of others that gain
a claim add to it. No existing ignore comment hid a further site.

## Independent observations

- **Fake, ordinary CI (#3940, #3933).** Pause a real worker at T1–T15 boundaries by barrier. Read
  jobs, attempts, steps and links over a separate database connection. Read provider calls from the
  fixture-owned mutation history, which outlives the worker. Compare both with the trace.
- **Native (#3922).** Kill the worker service after its claim commits and before CR-2. Check the
  witness's termination record, the attempt history as a database operator, and that the libvirt
  domain list, disks and host journal show no change until the successor reserves.

## Ownership

CR-1, CR-2, T1 to T15, TR-1 to TR-7, CV-1 and CV-2 are the stable references. Charging stays with
the claim function; holder history moves from `jobs.worker_id` to attempt records; the reservation
decision moves from handlers to the shared service, one operation at a time under #3932. Dispatch,
heartbeat and transfer: #3977. Settlement: #3978. Cancellation: #3979. Heartbeat and completion now
compare only holder and ordinal, which T14 shows can recur, so #3977 and #3978 must take the
generation from `ClaimedJob`. Teardown requests and repair callers: #3980, #3981. Synchronous
export: #3982. Shared ADR: #3931.

## Failure model

**Actors and deployments**

- Fixed worker and reconciler services, project members who cancel, and operators, on the two
  native 0.6.0 installations and disposable CI. Fresh databases only.

**Invariants and assets at stake**

- One charge and one record per committed claim. No reservation by a stale, expired or canceled
  holder. History that later claims, recycling and job deletion cannot change.

**Accepted failure classes**

- A lost claim reply (T2) wastes one attempt and one lease period. The budget bounds it.
- Without independent evidence a replacement may stay inspection-only until an operator acts.
- A refused result leaves the object in its in-between state. The reconciler settles some of these,
  but a System left `provisioning` by a canceled job waits for a teardown or the end of its
  allocation until #3979 decides that case.
- Attempt records grow by one small row per claim and are not pruned.
- Neither coverage check sees a fake that approves a claim, or a new effect that takes no claim and
  skips the shared service. Review is the only control for both.

**Covered elsewhere**

- Effects after dispatch: #3977 and #3978. Provider quiescence proof: #3933 and #3934.

## Threat model

No boundary is added. The existing worker-to-database boundary carries one more value.

- **Actor:** a worker process that is stale or faulty but holds its own valid credential.
- **Control:** the database derives the invocation from the credential and compares the supplied
  generation under lock. Worker roles can read attempt records but cannot write them directly.
  Refusals name the job and the failed check, never the credential or another holder's identity.
- **Out of scope:** a compromised database owner or witness, which #3920 already trusts.
