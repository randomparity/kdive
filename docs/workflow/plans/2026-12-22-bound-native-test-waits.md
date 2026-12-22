# Bound native test waits (#3958)

Goal: Make the 18 observations in #3958 fail usefully and release owned work.
Architecture: test-local bounded synchronization; production unchanged.
Expected implementation size: 450–650 changed lines (M) — native observations plus unconditional peer cleanup in seven files.
Estimate correction: the original 200–450 range omitted indentation churn from
wrapping whole assertion/cancellation sequences and separate callback completion
evidence. Current seven-file draft is about 530 changed lines; it serves the same
18 observations and directly owned peers. No new scope or denominator change.

Design denominator: 250 (M), frozen by WORK:SCOPE q3958-87b6e436.
Base: main, 41432134817904e1781bfb69ce68c4e2fe0e90d3.
Dependencies: existing Python 3.14, uv, just, Docker and shared prek hooks.

## Global Constraints

Python ==3.14.*; existing uv/just/Docker/shared prek hooks; Linux test execution
including native arm64 containers and x86_64/ppc64le project targets. Test-only
scope, no new interfaces/dependencies/floors, no ADR/migration/shared metadata.

## Task 1: Bound observations and own cleanup

File map (modify and test each):
- tests/adversarial/test_provider_state_races.py (one observation)
- tests/mcp/lifecycle/test_systems_tools.py (two observations)
- tests/providers/external_boot_authority/test_device_identity.py (one barrier)
- tests/providers/local_libvirt/test_external_boot_authority.py (five observations)
- tests/providers/remote_libvirt/test_external_boot_authority.py (one observation)
- tests/providers/remote_libvirt/test_system_authority.py (one observation)
- tests/providers/remote_libvirt/lifecycle/rootfs/test_remote_module_preparation.py
  (seven observations)

Interfaces: one coupled task; no cross-task or production interfaces change.
Consume threading.Event.wait(timeout), Barrier.wait(timeout), Barrier.abort(),
asyncio task cancellation/gather and existing close/shutdown methods.

Steps:
1. Ordinary observations use `assert await asyncio.to_thread(event.wait, 2),
   "<observation> did not start"`. Retain existing outer two-second wait_for
   deadlines and convert TimeoutError to the same named observation failure.
2. Surround observations and assertions with `try: ... finally: release.set();
   await asyncio.gather(task, return_exceptions=True)`, then close owned resources.
3. Bound each barrier participant with `wait(timeout=2)`; abort before cleanup.
   Record identity callback exit in finally; await callback completion independently
   of cancelled callers. Record release expiry outside swallowed worker exceptions
   and assert its absence from owner after drainage, preserving original failures.
4. Replace runner timer/releaser with a started loop peer that catches cancellation
   before delayed release; failed startup releases immediately. Keep completion
   and scope-exit assertions. Bound/join any retained owned native thread.
5. Queued-worker cleanup releases the gate and shuts down queued work before
   drainage where required; restore threading.settrace in finally.

 Bound native Event and
Barrier observations; check Event results and identify missed observations.
Bound peer release waits, abort barriers on failure, drain tasks and join owned
threads in unconditional cleanup surrounding the first observation. Preserve
existing limits, cancellation ordering, counts, capacity and lifecycle assertions.
No direct caller migration or obsolete production path exists.

Verification inventory:

Use a private scratch clone with independent objects (`git clone --no-hardlinks`)
and no publication remote. Copy exact tracked test bytes; `git stash create` plus
an owned scratch-only ref captures each dirty proof snapshot. Verify materialized
bytes before each proof. Never publish snapshots or treat dirty test-linux runs as
coverage. In commands below snapshot is the verified SHA, node the full file::test
selector for each named case, and paths the exact seven-file map above.

- Mode: focused-test, missing Events and early cleanup. Withhold each started.set()
  in affected cases; `timeout 120s just test-linux "$snapshot" "$node" -n 0`
  must exit 1 with the named observation, never deadline exit 124. Include both
  original two-second teardown cases (test_teardown_terminal_admission_fences_concurrent_provision
  and test_teardown_cancellation_keeps_mutation_obligation_open); withhold start
  and finish separately. In one missing-start scratch case also observe that the
  worker received release before expiry and completed before owner exit. Deliberately
  omit cleanup release to prove this observation detects the regression, then restore.
  Restore: `just test-linux "$snapshot" <paths> -n 0`, exit 0.
- Mode: focused-test, barriers. Withhold a participant in
  test_repeated_cancellation_does_not_consume_default_executor_or_release_slots
  and test_capacity_is_retained_until_underlying_calls_complete; same bounded
  node command must exit 1 with BrokenBarrierError and callbacks drained.
  Restore and run the seven-file command, exit 0.
- Mode: focused-test, hidden release expiry. Withhold release after cancellation
  in test_repeated_cancellation_drains_completion_and_restores_state, shorten only
  proof safety bound; same bounded node command must fail from the owner despite
  expected cancellation. Restore and run the seven-file command, exit 0.

Original acceptance inventory (covered above):
- focused-test: seven named test files; deliberate missing Event signals must
  produce named assertion failures and exit before outer deadline; restore and
  run the affected files on Linux.
- focused-test: device identity and remote-module capacity barriers; withhold a
  participant, require BrokenBarrierError and process exit before outer deadline;
  restore and run affected files.
- focused-test: cancellation/runner shutdown peers in the same files; failed first
  observations must release and drain native work without changing retained
  ordering assertions; exercise deliberate observation failures and normal tests.

Run early lint/type after authorized setup; verify deliberate mutations bite,
restore them, run focused Linux tests, commit after hooks, then run Linux commit
suite. Request native push adapter before managed push; pre-push owns full gate.
Review architecture, code quality, tests and performance on exact final HEAD.

## Review and delivery

Design review and scope audit precede implementation. Branch review is iterating,
two passes maximum absent operator approval; record all dispositions and follow-up
candidates. Security review is not triggered by test-local synchronization alone.
Finish with green CI, mergeability and published author handshake; do not merge.
