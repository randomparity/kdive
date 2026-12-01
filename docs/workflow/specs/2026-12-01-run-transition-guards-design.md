# Run transition guards

Issue #3774 aligns the shared Run transition table with the external build and
failure paths. ADR-0871 records the persisted lifecycle decision.

## Outcome

Allow `created → succeeded` for build completion and `created → failed` for terminal
failure. Keep every other edge in the existing graph. Run creation with a reusable build
inserts an already-succeeded row and does not perform a state transition.

## Writers

Build completion already reads the Run with `FOR UPDATE` under the Investigation and Run
advisory locks. Pass that state to the final update, call `ensure_transition`, and use the
same source state in its SQL predicate. Keep references, build step, audit and state in
the existing transaction. A succeeded replay returns the existing result before the update.

Job compensation takes its eligible states from `run_failure_eligible_states` in the worker
and abandoned-job reconciler. Restore created to the common set. Retain the INSTALL-only
succeeded source, failure attribution and the repository's lock and guard.

## Failure model

A completion racing a job failure observes the locked winner's state. If failure wins,
finalization rejects the failed Run. If completion wins, BOOT cannot overwrite its result,
and INSTALL still follows its documented compensation rule. Failed and canceled Runs keep
their state and attribution. A rejected edge or database error before commit
rolls back the publication writes. After commit, the result remains available for replay.

## Validation

Check all Run state pairs and job kinds. Exercise the created source in worker and
reconciler on PostgreSQL, including persisted failure attribution. Use a canceled source
to prove the repository still guards illegal edges. Remove the build-success edge temporarily
in a test, then verify rejection leaves the Run and build step unpublished. Exercise already-failed
and canceled Runs with a later failing job, checking existing attribution. Run build publication,
replay and refusal tests, and authority SQL tests that exercise the failure predicate.
