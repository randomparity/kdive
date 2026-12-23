# Build independent accepted fake execution

Expected implementation size: 900–1350 changed lines (L).

Measured implementation before branch review: 1011 changed lines — 963 new lines across
`execution.py` (310), `delayed.py` (382), `test_execution.py` (221) and `test_delayed.py` (50),
plus 46 additions and 2 deletions in the developer guide. The original estimate omitted
independent capture-journal identity checks and controls for missing replies and external
executor errors. These serve the existing identity, observation and error-path criteria;
the frozen L/1000 design denominator and permitted surface are unchanged.

Measured implementation after the replacement-order correction: 1278 changed lines —
`execution.py` (379), `delayed.py` (412), `test_execution.py` (308), `test_delayed.py` (127),
plus 50 additions and 2 deletions in the developer guide. Review controls and independent
physical-state checks account for the increase from the pre-review measurement. The latest
111 lines add exact-version checkpoints at second acceptance, after its raw release and between
completions, plus six real-worker controls that expose premature writes with delayed
observations. These implement the existing missed-barrier requirement; no interface, ownership,
architecture or scope change is introduced.
[Q-3939-ORDER](https://github.com/randomparity/kdive/issues/3939#issuecomment-7969595004)
approved this estimate-only correction.

Scope: [frozen #3939 charter](https://github.com/randomparity/kdive/issues/3939#issuecomment-7964828092).
Design: [executor specification](../specs/2026-12-22-independent-fake-execution-3939-design.md).
Branch `feat/independent-fake-execution-3939`; base `main`.

## 1. Executor and independent observations

Add `tests/integration/ownership/execution.py` for typed operation/observation data and the
single-process staged executor. Keep inventory and ordered history outside worker submitters.
Add `test_execution.py` for stage ordering, identity/generation, both orders, lost replies,
partial capture and missing evidence. Reuse fake inventory and conditional store operations;
do not add production flags or backend recovery rules.

Verification mode: focused-test. New tests fail before the executor exists; deliberate omitted
completion, duplicate effects and stale identities must fail independently. Restore mutations
and require `just test-linux HEAD tests/integration/ownership/test_execution.py` to pass.
Capture exact versions for raw and redacted partial writes.

## 2. Actual worker death and driver outcomes

Add `tests/integration/ownership/delayed.py` for worker-side fixture adapters and the driver,
plus `test_delayed.py`. Reuse existing case seeding, assembled fake, real queue/Worker and
claim-expiry checks. Keep historical workers/cases/reproduce behavior intact. The executor
accepts before the controller kills and joins the submitting worker; complete effects only
once its death is observed. Inspect job state separately; no production-success assumption.
Check a verified adoption without replay, and a separate owner-retaining actionable hold.
For capture run attempt two of the same job on the same executor after independently observing
the actual attempt-one binding, live claim, death and same-deadline expiry. Parameterize both
completion orders; check distinct capture IDs, exact versions, preserved history prefix and
the actual second binding. Observe physical inventory/store state after death before release.
For destroy require the original generation while held and one matching removal after release.

Verification mode: focused-test. Missing death witness, wrong owner/generation, absent stages,
wrong versions, duplicate effects and generic holds fail. Run the existing ownership harness
with `just test-linux HEAD tests/integration/ownership`. Explicit historical selection is
`just test-linux HEAD tests/integration/ownership/reproduce.py`: unsafe replay (7), unresolved
cleanup (6), stale cleanup (1), preserving intended assertion failures rather than collection
or setup errors. The dated historical missing-fault family has migrated to `test_faults.py`.
Negative fixtures and intentional mutations must fail, then be restored.

## 3. Cleanup, documentation and delivery

Context managers stop/reap owned children before fixture bucket cleanup. Test abandoned work
and executor errors. Update `docs/development/ownership-recovery.md` with exact invocation,
observation limits and fixture adoption/hold versus production-recovery distinction.

Verification mode: focused-test for cleanup and process errors. Documentation uses
`just docs-links`, `just docs-paths` and `just records`; prose judgments are
`task-test-not-applicable` because executable callers do not interpret the explanation.
Run `just format`, `just lint`, `just type`, `just fake-guard`, staged `prek run` and final
`just test-linux <candidate>`. Obtain independent exact-HEAD review before publication.
Root prepares the native environment for the actual pre-push `just ci`; no direct substitute.
Require green GitHub checks and mergeability; record author handoff without merging.

## Retained boundaries

No test is withdrawn. The implementation PR migration table maps each new fixture and any
changed assertion to retained guarantees and red/green evidence. Existing production failures
remain explicitly runnable for #3932. Exclusions and owners remain those in the frozen scope.
No deferrals or follow-up candidates identified at design creation.
