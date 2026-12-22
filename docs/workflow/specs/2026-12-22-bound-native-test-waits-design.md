# Bound native test observations (#3958)

## Problem and scope

The 18 observations named by #3958 can leave native waits alive after a coroutine
fails. The approved Q-3938-WAITS test-only scope covers seven test files and their
owned peers. Provider behavior, policy, interfaces and toolchain remain unchanged.

## Design

Keep synchronization local to each test. Pass finite timeouts to native Event
and Barrier waits and assert successful Event observations with the observation's
name. Bound participating barrier waits too; let BrokenBarrierError identify the
missing rendezvous. Preserve existing two-second observation limits. Previously
unbounded observations use two seconds. Release waits use a finite safety bound.

Wrap observations and assertions in try/finally: release gates, abort barriers
when necessary, await owned tasks with exceptions collected, close owned
executors/adapters, and join explicitly created threads with a finite timeout
and an alive assertion. Cleanup must surround the first observation. It must
not cancel work before assertions that require cancellation to drain native IO.
Runner-shutdown tests retain their original ordering and release only after
shutdown begins on the successful path.

No ownership transition is needed: tests own their synchronization and cleanup;
providers continue owning production completion and lifecycle policy. Inline
cleanup is preferred to a shared helper because task and shutdown ordering differ.
Coroutine-only deadlines are rejected because they leave native waits running.

## Success

Every cited observation has a finite underlying wait and useful failure. Failed
observations and cancellation release and drain owned work. Capacity, lifecycle,
caller cancellation counts and ordering assertions remain intact. No production
file changes. Source: #3958 Expected and Proposed approach; approved charter.

## Global Constraints

Python ==3.14.*; existing uv/just/Docker/shared prek hooks; Linux test execution
including native arm64 containers and x86_64/ppc64le project targets. Test-only
scope, no new interfaces/dependencies/floors, no ADR/migration/shared metadata.

## Failure model

- Actors and deployments: developer Linux test runs, Linux CI, native Linux
  containers on macOS. Tests own synchronization; production unchanged.
- Invariants and assets at stake: finite diagnostic observations and peer cleanup
  at the 18 named sites; retained capacity/lifecycle assertions, cancellation
  counts and ordering. Missing events fail by name, including outer deadline
  expiry; broken barriers fail with BrokenBarrierError. Early failures release
  and drain callbacks/tasks/threads. Observe each started identity callback's
  completion independently of cancelled caller tasks. Record peer-release expiry
  outside worker exceptions, which cancellation can consume, and check it from
  the owner. Runner releases follow observed cancellation via a started loop
  peer; failed startup releases immediately. Retain completion-before-scope-exit.
- Accepted failure classes: arbitrarily wedged production coroutines unrelated
  to these waits cannot be forcibly stopped; finite outer process deadlines bound
  proof runs. No claim about observations outside the seven named files.
- Covered elsewhere: production completion/lifecycle policy belongs to provider
  and lifecycle owners; ordinary suite and CI retain broader regression checks.

## Validation

Withhold Event signals and Barrier participants in temporary deliberate mutations;
run affected tests under finite outer process deadlines and require actionable
failures and process exit. Restore mutations and run all affected tests. Run lint,
whole-tree type, Linux commit suite, hooks and GitHub CI. Native macOS suite output
is not regression proof. No ADR: test-local synchronization changes no shared policy.
