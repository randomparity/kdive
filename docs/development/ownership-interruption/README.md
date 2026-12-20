# Worker handoff experiment for #3924

The ordinary release path granted a competing allocation while teardown was blocked and an
open mutation obligation remained. Capture publication rejected a stale attempt, but that
fence did not stop a second modeled dump after failed pause restoration. These observations
are inputs to [#3920](https://github.com/randomparity/kdive/issues/3920), which owns the decision.
No production behavior changed.

## Candidate and execution

Product base: `997b055ae354eef1db768851397ff31db78f6c89` (#3926).
Exhibit revision: `454b71dcb5cf4081eb4a14c9db0ce851adfb742a`.
Run: 2026-12-20, Python 3.14.6, Linux arm64 Docker container, Postgres and versioned SeaweedFS,
`PYTHONHASHSEED=0`, serial pytest with two concurrent registered KDIVE Worker objects.
Image tool probe: `Linux aarch64`, Python 3.14.6, uv 0.13.7, just 1.58.0.
Final exhibit run: **11 passed in 11.85 s**, no skips. Existing test fixtures own the disposable
containers, database snapshot reset and bucket cleanup. The worker objects share a provider
double; this does not establish cross-process inventory behavior or native x86/POWER behavior.

[Ordered observations](observations.ndjson) preserve the eleven case records from successful
stdout. Each line is one case, with ordered events or negative-control assertions, attempt/holder rows, object identities and
version histories. UUIDs and backend IDs are disposable correlation handles. NDJSON keeps each
record intact; long evidence lines are intentional. Store metadata is rendered by the store's
mapping representation. Opaque SeaweedFS version IDs are consistently replaced by
`object-version-NN` aliases across this file; repeated aliases mean the same version. This
retains equality and history evidence without publishing high-entropy opaque identifiers.
The [exhibit](exhibit/test_handoff.py) contains the probes and assertions.

The runtime handoff that motivated these cases is described in the
[ownership inventory](../0.6.0-runtime-ownership.md#disposable-experiments-for-3924).
The [spec](../../workflow/specs/2026-12-20-ownership-interruption-design.md) freezes the failure
model; the [plan](../../workflow/plans/2026-12-20-ownership-interruption.md) records the design.

## Replay

Use a private, clean checkout with the documented [developer prerequisites](../../../CONTRIBUTING.md)
and Docker reachable. The recipe tests a commit and clones it into a disposable Linux container;
it does not execute uncommitted edits. The exhibit is opt-in and stays outside ordinary test
collection. `-p tests.conftest` loads the existing root fixture environment for this documentation
path; the local exhibit conftest reexports Postgres and store fixtures. No permanent suite copy
is needed for the direct invocation:

```sh
just test-linux 454b71dcb5cf4081eb4a14c9db0ce851adfb742a \
  docs/development/ownership-interruption/exhibit -p tests.conftest -n 0 -s
```

`-n 0 -s` preserves successful event stdout. It does not serialize the two KDIVE workers within
a case. Redirect stdout/stderr to a log if desired; the recipe's own exit status must survive.
An equivalent disposable-checkout replay copies `exhibit/` into `tests/ownership_exhibit/`,
commits that temporary copy and runs `just test-linux HEAD tests/ownership_exhibit -n 0 -s`.
Do not add that copy to a product PR or ordinary CI; permanent regressions belong to #3925.

A missed effect barrier or synchronization timeout fails the run. Provider barriers allow
30 seconds of monotonic thread waiting per effect; observer waits are 10–20 seconds per
handoff. A timeout means no proof: inspect the failed case and rerun after fixing the cause.
The driver independently requires each provider barrier to have been released successfully
after joining A, because a stale worker can swallow a provider exception. An intentionally
expired barrier is rejected by both the provider and the independent driver.
The queue lease is one second from Postgres's claim/heartbeat clock, renewed every 50 ms until
the explicit injection. This is per attempt, not a job runtime cap. The driver stops A's next
renewal only after observing its effect. At that interception it records A's exact running
attempt, holder, absolute lease deadline, database reference clock and positive remaining seconds;
a missed live window fails independently. It waits on the actual database deadline and verifies
expiry before B starts. It never seeds an expired job or guesses how long a provider took.

Retention is enabled with 30 days in the disposable capture case, a fresh baseline and an open
Investigation. Worker and reconciler calls share that configuration. These observations concern
abandoned attempt retirement, not age-based retirement of a published open Investigation.

## Observed outcomes and owners

The ordinary teardown fixture starts with a directly seeded **granted, unbilled Allocation**;
the authority control uses application admission and an **active Allocation**. The measured
ordinary capacity-release result is bounded to that seeded state. Both states use the same
release branch, but a complete active, billed application lifecycle remains #3922's proof.

| Case | Ordered handoff and independent evidence | Result and next action |
|---|---|---|
| Provision control | A creates domain and modeled overlay; independent rows show provisioning before return, ready and billing started afterward; attempt 1 succeeds. | One create, one surviving identity. Control passes. |
| Provision claim loss | A effect → renewal interrupted → actual deadline → B claims same job at attempt 2 and calls create → B commits → A returns. Final rows show ready, billing started, succeeded attempt 2. Provider counter is 2 while its set contains one domain and one overlay. | Core allows another provider call. Identity overwrite hides a duplicate call. Provider idempotency/absence must be established before retrying a real host. #3920 owns that rule. |
| Capture after both writes | A writes distinct raw/redacted versions; no artifact rows published. Renewal stops; B claims attempt 2, writes separate keys and publishes. A returns after B. Only B's artifact rows exist. | Stale A cannot publish. Reconciler retires A, drains data and retains exactly one tombstone per key. B's exact versions remain readable and contain the expected bytes. Retain fences; do not delete B's versions. |
| Pause acquired by A | Model's System lock spans A pause and writes. After lease loss B is witnessed in `pg_blocking_pids` behind A. A restoration fails and releases its lock with guest still paused. B sees paused, writes another dump and publishes attempt 2. System stays crashed. | Publication fencing does not establish pause ownership. This is a modeled missing-contract demonstration, not native POWER proof. Stop automatic retries when pause provenance is unknown pending #3920's rule. |
| Guest paused before A | Same modeled lock/wait and actual lease loss, but A observes prepaused and returns without restoration failure. B sees paused and publishes its second dump; stale A does not publish. System stays crashed. | Same B-visible pause has a different origin. Pause observation alone cannot distinguish the cases. Preserve user pause until ownership is established. |
| Teardown before destruction | A enters destroy with live domain and open obligation; artifact row and exact object version remain. Actual allocation release succeeds; funded competing request grants the one slot. A then loses renewal; B attempt 2 destroys, discharges obligation and commits torn_down; late A destroys again. | Product admission allows reuse before cleanup evidence. Obligation protects cleanup state but not host admission. Avoid reusing this slot until independent provider cleanup is established; #3920 owns the new contract. |
| Teardown after destruction | A destroys then blocks before terminal transaction; obligation still open and artifact unchanged. Release and competing grant succeed. B repeats destroy of absent modeled domain, commits terminal state and discharges obligation; late A returns. | Destruction alone is not terminal evidence. Duplicate destroy is tolerated by this double, not proven safe for every provider. Retain protected rows until durable completion. |
| Authority-held control | Real application admission creates preactivation authority ownership. Release returns `authority_system_preactivation_mutation_fenced`; funded same-resource competitor is denied. Independent rows remain provisioning/active/provisioning. | Authority ownership retains occupancy. Use the authority lifecycle and its cleanup evidence; this control does not prove a completed authority teardown. |

The teardown cases also observe the obligation and an unrelated run-artifact survival control
after B and after late A.
The obligation changes from open to discharged; the run-scoped artifact row and exact data
version remain. This run-owned key is outside System console/SysRq cleanup, so its survival
does not prove the timing of those System-owned artifact deletions. The orphan reconciler reports zero repairs after completion. The experiment
asserts observed unsafe admission rather than pretending the current product enforces a desired
future safety rule.

## Known violation and controls

The negative control deliberately calls create twice for the same identity. Its assertion
`len(provider.creates) == 1` raises `AssertionError: duplicate creation`; the exhibit checks that
failure explicitly. A separate direct driver was run with the same two calls and the assertion
uncaught: **exit 1**, precisely that assertion. Removing the second call restores the ordinary
provision control, which passes in the final Linux replay. This is a portable counter check;
the direct negative driver ran on the macOS host and is not Linux regression evidence.

To repeat the uncaught negative check in an already prepared checkout:

```sh
uv run python - <<'PY'
import runpy
from uuid import uuid4
exhibit = runpy.run_path('docs/development/ownership-interruption/exhibit/test_handoff.py')
provider = exhibit['Provisioner'](exhibit['Trace']())
provider.barrier.release.set()
system = uuid4()
provider.provision(system, None)
provider.provision(system, None)
assert len(provider.creates) == 1, 'duplicate creation'
PY
```

Earlier executions are not hidden: the initial eight-case exhibit passed in 12.42 s. Adding
the authority comparison exposed an unsuitable migration-level fixture (12 missing application
validation fields), then a helper returning a job ID where the driver expected a System ID.
Those runs each had eight passing cases and one setup failure (12.08 s and 13.95 s). Switching
to application admission and reading System identity from its job payload gave a focused
1-pass control (3.18 s), followed by a nine-case pass (12.17 s). Independent review then
required driver-side timeout propagation, exact admission reasons/counts and a bounded artifact
claim. The first strengthened admission check caught string-encoded counts compared with integers
(9 passed, 1 failed in 11.25 s). The corrected ten-case replay passed in 11.50 s. A subsequent review requested live lease and
holder evidence at interception and an explicit granted-versus-active accounting limitation.
The ten-case witness run passed in 11.91 s; adding a missed-window negative control produced
this final eleven-case pass in 11.85 s. No production workaround was made.

An independent pytest probe deliberately expired `Barrier(timeout=0)`, caught the provider's
exception and then called `require_released()` uncaught. Pytest exited **1**, with one failure
in 1.27 s at that independent assertion. This portable negative probe ran on macOS; the restored
exhibit's expired-barrier control passes in Linux and the driver checks run in each handoff.
Two additional temporary pytest mutations replaced the independent barrier guard and the
renewal-expiry guard with no-ops. Calling the committed negative-control tests then produced
**2 failed in 0.69 s**, each because its expected AssertionError was not raised. The mutations
existed only in the temporary interpreter; the committed implementation was not edited.
A separate missed-live-window control confirms that an intercepted renewal with no positive
lease witness is rejected before the driver proceeds to takeover. The six actual interruptions
in this evidence each record a positive remaining lease and the expected A holder/attempt.

## Interpretation limits

- **Product failure:** ordinary release/admission does not retain capacity for pending ordinary
  teardown cleanup. The actual service paths, database and funded request establish this result;
  the double supplies the held destruction boundary.
- **Missing contract:** another provision invocation is allowed, and capture publication cannot
  establish pause provenance. #3920 must choose retry and recovery authority before #3921 changes it.
- **Fake limits:** domains/overlays are in-memory identities, not libvirt resources or files;
  provisioning overwrites one name, and destroy is an idempotent set discard. No real orphan
  absence, overlay atomicity or destroy safety is claimed. Pause state, failed restoration and
  its System lock lifetime are supplied by the double. The current base handler does not hold
  that lock over provider retrieval. This does not execute the POWER-specific path in
  `aef7f8bdb` or qualify a CPU, VM, guest, deployment or kernel dump.

#3925 owns permanent tests after the architecture decision. #3922 owns deployed proof, #2818
native POWER, #2803 broader qualification and #2819 publication. Startup/collector/POWER fixes
remain with #3906, #3909 and #3912. These cases change none of those support commitments.
