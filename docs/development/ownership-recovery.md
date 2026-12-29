# Replaying provider ownership failures

Issue #3925 covers representative parts of cases 4, 7 and 9 of the
[0.6.0 decision](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#verification-and-release).
Use these experiments before each #3921 production change. The earlier
[decision exhibit](ownership-interruption/README.md) remains a separately runnable record.

## Run the checks

Use the [developer setup](../operating/install.md#development-and-ci-toolchain)
and a disposable Docker daemon on Linux. These commands need Postgres and a
versioned S3 backend. The fixtures supply both through Docker. Use only disposable
test backend overrides. Keep short tracebacks to avoid printing function arguments.
A skipped case provides no evidence.

```sh
export KDIVE_REQUIRE_DOCKER=1
just test-verbose --tb=short tests/integration/ownership
```

A setup error, absent worker, missed live claim, unexpected failure or timeout
invalidates an observation. On macOS use the
[Linux container](cross-platform.md#macos-run-the-suite-in-a-linux-container)
with committed inputs, for example
`just test-linux HEAD tests/integration/ownership`.
For one failure select its function by path, for example

```sh
just test-verbose --tb=short tests/integration/ownership/test_converted_capture.py::test_an_undisturbed_capture
```

## What the controller observes

A fresh database snapshot and versioned bucket isolate each case. The controller
owns the domain map and ordered history through a separate manager process.
The workers start in separate processes with distinct identities, database pools,
store clients and bindings to the fault Resource. The first attempt waits at a
named effect or acknowledgement. The next renewal stops. The controller observes
the same running job, worker, attempt and deadline first live and then expired
on the Postgres clock. It verifies process death or keeps the first worker blocked
through replacement, then releases it and checks settlement again.

The ordinary cases require a single authorized creation or destruction, or a
published capture from the current worker. They compare stored versions with the
journal, artifact rows, content and result reference. Retention retires abandoned
writes and preserves the published pair. The authority control checks a release
refusal, retained owner, admin teardown action and same-slot denial. A separate
teardown control checks admission after cleanup. This is a seeded one-slot fixture
with a funded second project. It supplies no native or billing qualification.

## Recorded changes: provision, reprovision, teardown and install

Provision, reprovision, teardown and kernel install record each provider call before they make it
([ADR-0902](../adr/0902-claim-begin-settle-and-recover-job-work.md)). `test_converted.py` runs them
on the fake with real workers, database roles and reconciler passes. In a call that the test ends
when it chooses, the worker is killed, loses its lease, is canceled, loses its database sessions, or
leaves no usable result. A real provider refuses an operation unless `PROVED_ON_FAKE` in
`jobs/handlers/change_guard.py` lists all four required cases for it, and each listed case runs in
one of these modules. To convert another operation, add its cases there first.

A reprovision makes two calls, a teardown and then a provision. `test_converted_reprovision.py` runs
each case during each call, and also ends the job between the calls.

`test_converted_install.py` runs the cases for an install. It also cuts the call after each of the
fake's steps, repeats it, and checks that exactly the requested kernel is staged and installed, and
that the build is kept for as long as the hold.

`test_converted_capture.py` runs the cases for a vmcore capture, and cuts the call before its first
object, between the two, and after both. It checks that only the attempt that wrote a pair publishes it.

Two modules run their tests over the recorded operations that keep the guest, except `debug_detach`.
`test_teardown_after_changes.py` requests a teardown during an interrupted change. It checks that
nothing destroys the guest before both proofs, whichever comes first; an SSH key change needs only
the end of its worker. It also requests a teardown or a reprovision after a change with an unknown
result, which an SSH key change never has. The guest is destroyed once, and the artifact of its Run
remains. `test_current_install.py` has the reprovision after an install and a boot, and a System that
crashed for a capture cannot be reprovisioned.

`test_lost_sessions_and_witness.py` ends every database session during the call, and restarts the
host while the witness is out. It also covers both calls of a reprovision. If a server is lost while
its gdb is attached, the state of the guest is unknown, so an install that waited for the debugger is
refused. The loss of all sessions during `debug.continue`, or another recorded call of the debugger
after the attach, is not covered yet and waits for #4082.

## Metered capacity

`test_slot_return.py` checks the slot of a seeded Allocation. `test_metered_cleanup.py`,
`test_metered_provision.py` and `test_metered_hosts.py` check one that came through normal admission
and is billed (#3944). The lease ends with one final charge, and the project's quota with it. The slot
does not while a guest may be left: another project asks before the destroy and after it, and gets
nothing until the save is committed. Unless the worker is lost or late, it also asks while the end is
being saved. If no provider call was ever made for the System, there is nothing to wait for, and the
slot is free without a teardown.

`test_metered_hosts.py` changes something else during the cleanup: a queued request is canceled, the
host's cap changes, or the machine moves or is replaced. A slot that a higher cap adds is granted
during the cleanup.

`metered.py` computes the expected charge from the saved interval and the saved rate, without the
product's pricing code. A stop that the product never reaches fails the test after 30 seconds.

An unknown result, a host reboot and an outage of the witness are tested without a bill, in
`test_slot_return.py`, `tests/reconciler/test_effect_recovery.py` and `test_converted.py`.

## Observations for #3921

The table below records historical failures at the named revision. All are fixed, so `reproduce.py`
is gone. The missing-fault family moved to `test_faults.py`, the create, destroy, duty and
stale-cleanup cases to `test_converted.py`, the slot released during a teardown to
`test_slot_return.py`, and the capture cases to `test_converted_capture.py`.

On production revision `fd8173b37` with Linux arm64, Python 3.14 and Docker,
the explicit selection exposed the following gaps. In the parameterized replay
cases `True` means the controller killed the first worker and verified exit.
`False` means the predecessor returned late.

| Former selection in reproduce.py | Observation | Required check with the repair |
|---|---|---|
| `test_missing_fault` | Both transport opens, power, diagnostic SysRq, forced crash and core capture returned normally at 100%. | Verify the matching seeded category and zero effects for each method. |
| `test_unsafe_replay` before or after create | A late return on either side of creation or death after creation produced two creates under one name. | Count calls, prove quiescence and adopt a verified domain or stop. |
| `test_unsafe_replay` after write | Attempt two published its pair while the predecessor was still held after both writes. The stale attempt stayed private. | Block conflicting publication until writer authority and source identity are resolved. |
| `test_unsafe_replay` before or after destroy | A late return on either side of destruction or death after destruction produced two destroy calls. | Resume only a remaining owned step. |
| `test_stale_cleanup` | The predecessor entered teardown with a live claim. It resumed inside `forget` after replacement and attempted to remove an already absent domain. | Check the acting attempt against its live owner and duty at the effect. |
| `test_unresolved_cleanup` early and late | Release let a second project acquire the same Resource on both sides of destruction, including after replacement while the predecessor waited. | Retain occupancy while a prior actor can still act. |
| `test_unresolved_cleanup` duty | The successor discharged the protected mutation obligation before the predecessor returned. | Require quiescence before discharge and preserve the unrelated Run artifact. |

If the new behavior stops, verify the retained
owner, reason, safe action and withheld effect at the stop before proceeding.
Keep unresolved slots drained. Adapt the success-specific observations when the
approved recovery path changes. The tests witness process death externally.
They cannot establish deployment-specific termination or provider quiescence on a
real host. The historical synthetic `host_dump` path gave retrieval/publication evidence
only. `test_kdump.py` now checks admitted fake kdump with faults on/off and counts
admission refusals separately (#3938). #3932 owns the remaining backend recovery
regressions; #3922 owns native proof.

## Accepted work after actual worker death

`test_execution.py` and `test_delayed.py` extend the fixture with one controller-owned
spawned executor per case. Its inventory and ordered history survive the submitting worker.
Actual assembled-fake calls submit the job invocation, attempt, worker, System, operation,
target generation and capture execution identity. Acceptance, physical effects, individual
object versions, completion and reply receipt are distinct observations. The generation
is fixture data; it adds no production database or provider interface.

The controller observes the live claim after renewal stops, kills and joins the worker,
verifies SIGKILL and non-liveness, then observes the unchanged expired deadline on the
database clock. Before releasing effects it checks actual inventory or exact stored
versions. A raw-only capture has one raw object and no redacted object. A held destroy
retains its original target and generation until one matching removal is released.

A second capture no longer begins while the first can still write, so the cases for that are gone.
A completed effect can remain observable with no reply to the dead worker. Driver
adoption checks exact completion and physical evidence without replay. A separate hold
retains the original owner, names missing completion evidence, offers `inspect-executor`,
and withholds replay, publication and cleanup. These driver assertions provide no production
recovery or deployment-witness qualification; #3931/#3932 retain that work.

On macOS, a focused committed run is:

```sh
just test-linux HEAD tests/integration/ownership/test_execution.py \
  tests/integration/ownership/test_delayed.py
```

Stage/acceptance waits use a 35-second monotonic wall-clock limit per observation. A missed
observation fails the experiment; inspect the named operation and rerun after correcting the
fixture. A worker waits at most 90 seconds on its monotonic clock per reply; expiry fails
the experiment and requires inspection and correction before rerunning. Cleanup stops and reaps
owned workers and executor before manager shutdown and versioned bucket deletion. Failed
cleanup fails the test. No shared container or host cleanup is performed.
