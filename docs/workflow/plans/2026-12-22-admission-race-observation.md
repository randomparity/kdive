# Admission race observation implementation

Issue #3959; scope q3959-6c366529. Spec: ../specs/2026-12-22-admission-race-observation-design.md.
Branch: feat/admission-race-observation-3959; BASE_BRANCH: main.
Expected implementation size: 70–120 changed lines (S) — local observer and two cleanup scopes.

## Task: observe and clean up the two admission races

Modify and test only `tests/services/external_boot/test_reverse_admission.py`.
Keep the production handlers and `tests/db_waits.py` read-only.

Interfaces: consume `asyncio.Event`, `asyncio.Task[Any]`, `DEFAULT_WAIT_TIMEOUT_S` and existing
DB wait functions. Define
`async def _wait_for_observation(event: asyncio.Event, producer: asyncio.Task[Any], *,
expectation: str) -> None`; only these two tests call it. No downstream public consumers.

Verification:
- Mode: focused-test. Producer exception precedence: isolated producer mutation raises a
  sentinel before signaling; also set the signal and raise without yielding. Bounded Linux
  pytest must fail with the sentinel in both variants, not hang or report a DB probe error.
- Mode: focused-test. Missing observation: isolated early return and pending producer with no
  signal must fail naming the expectation within the parent bound.
- Mode: focused-test. Cleanup: cancellation and forced observer failure must release events,
  System holder and owned tasks before pool exit; bounded Linux proof checks task completion.
- Mode: focused-test. Retained semantics: restored queued-restage plus both parametrized crash
  arms pass original lock/admission assertions in a Linux focused run.

Implementation sequence:

1. Add the local helper with the following complete observation body:

   ```python
   waiter = asyncio.create_task(event.wait())
   try:
       await asyncio.wait(
           (waiter, producer),
           timeout=DEFAULT_WAIT_TIMEOUT_S,
           return_when=asyncio.FIRST_COMPLETED,
       )
       if producer.done():
           await producer
           assert event.is_set(), f"{expectation}: producer returned without signaling"
       assert event.is_set(), (
           f"{expectation}: no signal within {DEFAULT_WAIT_TIMEOUT_S}s; inspect producer"
       )
   finally:
       waiter.cancel()
       await asyncio.gather(waiter, return_exceptions=True)
   ```

2. Queued-restage: initialize `tasks: list[asyncio.Task[ToolResponse]] = []`. Enclose holder
   connection/transaction and result awaits in `try`; immediately append each created task.
   Replace bare precheck wait with the helper naming boot precheck. In outer `finally`, after
   holder context exit, cancel each unfinished task and gather the task list with
   `return_exceptions=True`. Keep DB probes and response/assertion code unchanged.
3. Crash: immediately after producer creation enter `try`; helper names operation admission;
   keep writer probe, set release before the normal response await. In `finally`, set release, cancel unfinished
   producer and gather it with `return_exceptions=True`.
4. Use private independent no-hardlink proof clone with candidate snapshots byte-verified.
   Run supported Linux container script via `just test-linux <proof-commit>` selecting these
   tests, with deliberate exception/return/missing-signal variants, then restore snapshot.
   Expected negatives: sentinel exception or named finite assertion; expected restored result:
   three passing cases. Keep proof-only mutation commits outside the feature history.
5. Run `just format`, `just lint`, `just type`, `just fake-guard`; stage explicit test/spec/plan
   paths, run `prek run`, re-add exactly that set and commit. Run final `just test-linux HEAD`.
   Full native `just ci` belongs to the mandatory managed push hook with dispatcher adapter.
   Do not run a second concurrent full command. Complete independent branch review and
   simplification before publishing the exact reviewed SHA; require green mergeable PR.

Rollback: restore deliberate proof mutations from the retained snapshot and compare bytes.
Keep review artifacts private; leave branch/worktree for author handoff, without merging.
