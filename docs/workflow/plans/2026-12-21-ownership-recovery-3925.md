# Provider ownership experiments for #3925

Goal: detect unsafe replay, cleanup, publication and reuse during worker replacement.
The [design](../specs/2026-12-21-ownership-recovery-3925-design.md) puts observations
outside the worker. A test controller coordinates the same Resource-bound fake used
in the fault matrix with the production queue, worker and reconciler.
Stack: Python, pytest, multiprocessing, psycopg and SeaweedFS.

Expected implementation size: 950–1900 changed lines (L) — 250–450 for the fault matrix and resources plus 700–1450 for handoffs, assertions and replay derived from the 694-line exhibit.

## Global Constraints

Use Python 3.14, uv, pytest and existing Linux Docker fixtures for Postgres and
versioned SeaweedFS. Use the Linux test container on macOS. No VM, new dependency,
production change or compatibility path. Use absolute imports and 100-column Python.

## File map

Create the package `tests/integration/ownership/` with an empty `__init__.py`.

- `conftest.py` and `resources.py` own the versioned bucket and Resource fixture.
- `faults.py` and `test_faults.py` exercise delegates and fault decisions.
- `workers.py` owns process lifetime, history, inventory and scheduling.
- `cases.py` seeds jobs and drives handoff. `evidence.py` checks independent results.
- `test_recovery.py` contains ordinary controls and mutation checks.
- `reproduce.py` contains explicit pytest cases for #3921. Keep it out of automatic
  collection by filename and run it by path.
- Add `ownership-recovery.md` under `docs/development/` with commands and observations.

These are new tests. The existing #3924 replay stays available. No product migration,
deletion, provider extension or new compatibility path is needed.

## 1. Observe fault decisions

**Interfaces.** Create `Bucket.open(self) -> ObjectStore` for a per-process client
and `async def seed_system(pool: AsyncConnectionPool) -> UUID` for the System on
a single-slot fault Resource. Both tasks consume these helpers. Use the existing
migrated_url fixture and the test store's endpoint acquisition and client helpers.

**Verification**

- Mode: focused-test. `test_faults.py` exercises valid calls on six planes, supported
  100% failures and detection of unsupported or silently ignored faults. An omitted
  draw, wrong identity, unobserved effect or wrong category must fail.
  Green on Linux with Docker via `just test-verbose tests/integration/ownership/test_faults.py`.
- Mode: focused-test. In the same file require synthetic capture writes in the
  versioned bucket. A missing redacted object fails. Repeat the same command.

1. Write the matrix first, including both transport kinds, three control methods,
   reprovision and host_dump. Run with delegate and decision records absent and
   verify the missing observations fail.
2. Generate a fresh bucket and enable versioning. Pass endpoint settings privately.
   Empty just that bucket and delete it on exit. Register the System using test seeds,
   set the Resource kind and capabilities and resolve with ProviderResolver and
   the fault composition's build_runtime. Write rates on that row before binding.
3. Record actual delegate calls and seeded decisions while forwarding unmodified
   arguments. Compare System, plane, attempt one and expected category. For normal
   outcomes check effect identity and state. Reject unknown methods before invoking.
4. Exercise the missing wrappers as strict tests in `reproduce.py`. Require the
   unhandled fault check to fail per method. Verify the ordinary selection passes.
   Run `just format`, `just lint`, `just type` and staged `prek run` before commit.

## 2. Observe worker replacement and recovery

**Interfaces.** Consume `Bucket.open(self) -> ObjectStore` and
`async def seed_system(pool: AsyncConnectionPool) -> UUID` from `resources.py`.
The case driver serves both the ordinary selection and explicit reproductions.
Observe real Worker.run_once(lane) results and their persisted attempt identity.

**Verification**

- Mode: focused-test. `test_recovery.py` checks interruption proof, process exit,
  job settlement and inventory. A missing barrier, expired initial claim, duplicate
  creation or stale settlement fails. Green with
  `just test-verbose tests/integration/ownership/test_recovery.py` on Linux with Docker.
- Mode: focused-test. In `test_recovery.py` mutate the published execution, object
  version, protected ownership and competing admission. Require separate assertion
  failures. Green with `just test-verbose tests/integration/ownership/test_recovery.py`.
- Mode: focused-test. Run `just test-verbose tests/integration/ownership/reproduce.py`
  and verify each known violation fails for its own reason. A silent pass or setup
  failure invalidates the reproduction. Restore the ordinary selection and verify
  `just test-verbose tests/integration/ownership` passes.
- Mode: task-test-not-applicable. The explanatory observations in the guide have no
  machine reader. Verify the executable replay separately as above.

1. Start with failing controls for provision, capture and teardown. Use the #3924
   seed and handler patterns. Enqueue against the fault Resource. For teardown
   retain a protected Run object and open module obligation. Fund a competitor.
2. Spawn the original worker with its own pool, registered credential and client.
   Back the inventory and ordered calls with shared fixture state. Record creation
   and destruction even when a domain name repeats. Observe capture execution IDs.
   At the effect, tag each mutation with job, actor, attempt, target and phase.
   Read the current claim and cleanup duty independently at that instant. Compare
   them and test a wrong actor with unchanged count, domain and final state.
3. Hold the selected call on a bounded barrier before or after inventory mutation,
   after capture writes or at queue.complete. Suppress the next heartbeat for that
   attempt. Read back running state, worker, attempt and future deadline. Confirm
   that same deadline expires against the database clock. Fail missing evidence.
   At each destroy barrier while the worker is held, check duty and protected
   version. Request release in a separate experiment and try admission by a funded
   second project on that exact slot. Require denial at capacity. Repeat after
   replacement before releasing a late predecessor, checking duty as well.
4. Kill and join the blocked worker or hold it through replacement. Run the fresh
   successor. For late return release and join, comparing settlement before and
   after. On failure reap the child before dropping fixtures.
5. Check the System, allocation, Run where present, result reference, exact effects
   and terminal job. Inspect both stored versions, contents, sensitivity and journal
   identity against the two catalog rows. Sweep retention and check tombstones and
   surviving published bytes. Run orphan repair. In an independent teardown control
   verify the protected artifact survives, release and require a successful grant
   after verified cleanup. Use the exhibit's preactivation authority comparison
   as the designated stop. Require the specific mutation fence reason, System,
   systems.teardown action, retained ownership and denied same-slot admission.
   Drop the action and change the reason separately to verify both checks.
6. Keep passing paths in ordinary CI. Separate failing assertions by invariant for
   #3921, including unresolved effects while the predecessor is live. Keep strict
   replay executable. Document each observation, its boundary and safe next action.
7. Break and restore the checked invariants. Run the focused commands above and
   `just format`, `just lint`, `just type`, `just docs-links`, `just docs-paths`
   and staged `prek run`. Expect green guards. Commit and verify on macOS via
   `just test-linux HEAD tests/integration/ownership`. Keep the real Linux
   pre-push hook as the full local gate.
