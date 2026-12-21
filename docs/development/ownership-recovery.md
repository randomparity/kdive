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
just test-verbose --tb=short tests/integration/ownership/reproduce.py
```

The first command runs the ordinary controls. The second explicitly selects the
failure cases outside pytest's default filename pattern. Expect assertion failures
on the original implementation. A setup error, absent worker, missed live claim,
unexpected failure or timeout invalidates that observation. On macOS use the
[Linux container](cross-platform.md#macos-run-the-suite-in-a-linux-container)
with committed inputs, for example
`just test-linux HEAD tests/integration/ownership`.
For one failure select its function by path, for example

```sh
just test-verbose --tb=short tests/integration/ownership/reproduce.py::test_stale_cleanup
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

## Observations for #3921

On production revision `fd8173b37` with Linux arm64, Python 3.14 and Docker,
the explicit selection exposed the following gaps. In the parameterized replay
cases `True` means the controller killed the first worker and verified exit.
`False` means the predecessor returned late.

| Selection in reproduce.py | Observation | Required check with the repair |
|---|---|---|
| `test_missing_fault` | Both transport opens, power, diagnostic SysRq, forced crash and core capture returned normally at 100%. | Verify the matching seeded category and zero effects for each method. |
| `test_unsafe_replay` before or after create | A late return on either side of creation or death after creation produced two creates under one name. | Count calls, prove quiescence and adopt a verified domain or stop. |
| `test_unsafe_replay` after write | Attempt two published its pair while the predecessor was still held after both writes. The stale attempt stayed private. | Block conflicting publication until writer authority and source identity are resolved. |
| `test_unsafe_replay` before or after destroy | A late return on either side of destruction or death after destruction produced two destroy calls. | Resume only a remaining owned step. |
| `test_stale_cleanup` | The predecessor entered teardown with a live claim. It resumed inside `forget` after replacement and attempted to remove an already absent domain. | Check the acting attempt against its live owner and duty at the effect. |
| `test_unresolved_cleanup` early and late | Release let a second project acquire the same Resource on both sides of destruction, including after replacement while the predecessor waited. | Retain occupancy while a prior actor can still act. |
| `test_unresolved_cleanup` duty | The successor discharged the protected mutation obligation before the predecessor returned. | Require quiescence before discharge and preserve the unrelated Run artifact. |

Run each affected reproducer before its fix. Promote the corrected invariant into
ordinary collection with the fix. If the new behavior stops, verify the retained
owner, reason, safe action and withheld effect at the stop before proceeding.
Keep unresolved slots drained. Adapt the success-specific observations when the
approved recovery path changes. The tests witness process death externally.
They cannot establish deployment-specific termination or provider quiescence on a
real host. Synthetic `host_dump` tests retrieval and publication only. #3921 owns
the remaining regressions and kdump admission. #3922 owns native proof.
