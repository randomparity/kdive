# Explicit invocation and synthetic kdump implementation (#3938)

Goal: prove real durable second-attempt draws and admitted synthetic kdump before migrating
ownership capture fixtures. An immutable value crosses Resource binding explicitly, then
each fake wrapper owns it. Inventory and storage remain shared; operation ports stay stable.
Stack: Python dataclasses, existing async psycopg, Worker/queue, pytest, versioned S3 fixtures.

Expected implementation size: 1500–2800 changed lines (L) — required binding caller migration,
ten-method retry/mutation matrix and admitted capture/fixture evidence.

## Global Constraints

Python 3.14 managed with uv. No new dependencies, migrations or toolchain floors.
Qualification targets remain fresh Fedora 44 x86_64/KVM and ppc64le/KVM-HV with systemd,
Postgres, versioned storage and kdump. Ordinary fake proofs require Linux and Docker;
they do not qualify hardware or real capture. Preserve existing authorization, audit,
redaction, cleanup ownership and artifact evidence protection. Use the canonical just recipes.

Frozen charter: #3938 WORK:SCOPE q3938-75b832f5, issuecomment-7928918238.
Spec: docs/workflow/specs/2026-12-21-explicit-provider-invocation-3938.md.
Decision: docs/adr/0900-explicit-provider-invocation.md (assigned 0900).
No migration/version/index. Exclusions remain #3937, #3939, #3940–43, #3950 and #3951.
Additional unrelated log-absence assertion belongs to #3956.

## File map and ownership transition

| Files | Current owner and intended change | Criterion |
|---|---|---|
| src/kdive/providers/core/invocation.py (new) | Immutable invocation value shared by resolver and callers | Actual invocation |
| src/kdive/providers/core/resolver.py | Required invocation on its seven binding/runtime lookup methods | Binding identity |
| src/kdive/providers/core/runtime.py | Required for_resource invocation and capabilities-aware hook argument | Rebinding identity |
| src/kdive/providers/fault_inject/composition.py | Capture explicit invocation in wrappers; advertise kdump | Retry and admission |
| src/kdive/providers/fault_inject/lifecycle/faulted.py | Replace callback/default with immutable invocation | Exact draw |
| src/kdive/providers/assembly/composition.py | Mechanical explicit fake construction identity | Supported construction |
| src/kdive/jobs/context.py | Job-to-invocation adapter using exact Job id/attempt | Durable source |
| src/kdive/jobs/handlers/{systems,devices,system_authority}.py | Pass actual Job invocation through helper calls | Queued paths |
| src/kdive/jobs/handlers/runs/{install,boot}.py | Pass actual Job invocation, retain booter/connector sharing | Queued boot/connect |
| src/kdive/jobs/handlers/control/{control,diagnostic_sysrq,watch_for_crash,capture_traffic}.py | Mechanical required argument propagation | Queued control |
| src/kdive/jobs/handlers/connectivity/{ssh_authorize,ssh_reachable}.py | Mechanical required argument propagation | Complete callers |
| src/kdive/jobs/handlers/external_boot/{orphan,stranded,runner}.py | Mechanical required argument propagation | Complete callers |
| src/kdive/jobs/capture_operations/recovery.py | Explicit recovery invocation, no authority change | Complete callers |
| src/kdive/jobs/handlers/artifacts/vmcore.py | Claimed capture Job invocation into binding | Queued retrieve |
| src/kdive/mcp/tools/lifecycle/support/{_runtime_resolution,_destructive}.py | Explicit direct invocation | Direct calls |
| src/kdive/mcp/tools/lifecycle/{control/registrar,runs/steps,runs/view,systems/view,systems/ssh_access}.py | Mechanical direct arguments | Complete callers |
| src/kdive/mcp/tools/{catalog/resources,debug/faultinject,debug/sessions/lifecycle,debug/operations/runtime,debug/introspection/live,external_boot/recovery_requests}.py | Mechanical direct arguments; debug cache remains engine-only | Direct/cache boundary |
| src/kdive/reconciler/ (direct lookup consumers if present) | Mechanical explicit invocation | Complete callers |
| src/kdive/services/external_boot/payloads.py and corresponding tests | Explicit synchronous enqueue-time lookup shared by MCP, teardown and repair | Complete direct dependencies |
| tests/providers/{test_resolver,test_runtime_binding}.py and tests/providers/fault_inject/ | Required argument migration and rebinding regressions | Binding/direct proof |
| Corresponding existing jobs/MCP/reconciler tests and fixture factories | Explicit invocation values in existing tests | Retained behavior |
| tests/integration/ownership/{faults,test_faults}.py | Remove fabricated attempt callback; retain exact method/effect oracles | Six-plane matrix |
| tests/integration/ownership/{retries,test_invocation}.py (new) | Real queue/reclaim and substitution mutation evidence | Durable retry |
| tests/integration/ownership/{kdump,test_kdump}.py (new) | Admitted/refused capture observations | Kdump admission |
| tests/integration/ownership/{cases,evidence,workers,test_recovery}.py | Migrate capture method and expected keys only after admitted proof | Retained publication/retention |
| tests/integration/ownership/reproduce.py | Preserve original outstanding backend assertions | Honest remaining failures |

No compatibility path is retained. Existing direct resolve/discovery remains valid,
including the unbound local rootfs image-build dispatch;
the direct fake construction API migrates to a required explicit invocation rather than
refusing a previously supported operation. Shared inventory remains the effect owner.

## Task 1 — Explicit invocation through complete binding callers

Interfaces:

```python
@dataclass(frozen=True, slots=True)
class ProviderInvocation:
    identity: UUID
    attempt: int
    origin: Literal["queued", "synchronous"]

    @classmethod
    def synchronous(cls) -> ProviderInvocation:
        return cls(identity=uuid4(), attempt=1, origin="synchronous")


def invocation_from_job(job: Job) -> ProviderInvocation:
    return ProviderInvocation(identity=job.id, attempt=job.attempt, origin="queued")
```

The adapter lives in jobs/context.py; providers/core does not import jobs. `origin` is
descriptive identity, never permission or proof of live claim. Internal callers supply it.
Job models and queue authority continue validating actual durable state. The value is data-only;
the existing claim/draw boundaries own ordinal enforcement. Production synchronous consumers
use ProviderInvocation.synchronous(), not a manually assembled synchronous record. Required
arguments and exact queued values remain independent of any validation policy.

Resolver methods binding_for_system/binding_for_run/binding_for_session and
runtime_for_system/runtime_for_run/runtime_for_allocation/runtime_for_session each gain the
required keyword-only `invocation: ProviderInvocation`. The runtime forwarding methods pass
the exact same value to the binding method. Binding construction remains unchanged except:

```python
runtime = self.resolve(kind).for_resource(name, caps, invocation=invocation)
```

ProviderRuntime.for_resource gains the same required keyword. The existing
rebind_with_capabilities callback becomes
`Callable[[str, Mapping[str, object] | None, ProviderInvocation], ProviderRuntime] | None`.
Its core dispatch becomes:

```python
if self.binding is None:
    return self
if self.binding.rebind_with_capabilities is not None:
    return self.binding.rebind_with_capabilities(resource_name, capabilities, invocation)
return self.binding.rebind_for_resource(resource_name)
```

Real-provider rebind_for_resource callbacks retain their exact signature and implementation.
The fake build_runtime gains required `invocation: ProviderInvocation`; assemble captures it,
and the per-assembly hook receives/replaces it on rebinding. None reassembles that closure's
current bound engine/behavior with the new invocation; a supplied mapping invokes capability
validation and resolves against original factory defaults. Preserve shared underlying ports
and test configured-row→None versus configured-row→{} for faults and hotplug behavior.
All six-plane Faulted wrappers gain a required
invocation constructor keyword, store it, and use `self._invocation.attempt` in decide.
Remove `_FIRST_ATTEMPT`, `_AttemptFor`, callback constructor arguments and lookups entirely.
Hotplug keeps its distinct existing inventory ordinal contract.

Job consumer migration uses `invocation_from_job(job)`. When a helper lacks Job, pass the
value through its signature explicitly to the lookup; do not construct a synchronous value
inside queued helpers. Each direct MCP metadata/operation lookup uses an explicit
`ProviderInvocation.synchronous()` per invocation. Direct fake construction in tests and
production assembly supplies explicit synchronous identity; production queued execution
always replaces it at binding. Preserve direct resolve users, including unbound local rootfs
image-build dispatch. Shared services/external_boot/payloads.py binds synchronously while
building an enqueue payload; this does not represent execution of the future job.
Move existing ownership/faults.py latency-oracle migration into this task: remove the fabricated
callback ordinal and lookup assertions; use explicit synchronous invocation and independently
observe the actual wrapper identity. Existing standalone real-provider test doubles retain their
input values: do not add bulk positive-ordinal fixture rewrites to satisfy a generic binding
validator. Durable retry evidence uses genuine claims; its exact values are never substituted.

Verification:

- Mode: focused-test. `tests/providers/test_runtime_binding.py` adds
  test_rebinding_preserves_shared_state_and_replaces_invocation, covering capability-present
  and absent bindings, attempt2 then attempt3 without mutation; expected red is unsupported
  required keyword or wrong first-attempt draw. Green: `just test-verbose
  tests/providers/test_runtime_binding.py`.
- Mode: focused-test. `tests/providers/fault_inject/test_faulted.py` migrates callback cases
  to explicit invocation and adds concurrent distinct invocation checks. An actual fault draw
  with ordinal0/-1 still raises through existing fault_for before delegation or inventory
  effects, including fault_rate0. Preserve test_engine.py's existing rejection coverage and
  add a bound-wrapper pre-effect control. Expected red: missing new type
  or constant first attempt. Green: `just test-verbose tests/providers/fault_inject/test_faulted.py`.
- Mode: focused-test. Existing resolver, jobs, MCP and debug runtime suites exercise actual
  direct consumers with required arguments and retain their responses/effects. Add a
  DebugRuntimeResolver.runtime_for_binding check showing only engine/attach cached, then bind attempt2/3
  fake operation ports and observe their separate draws. Green: `just test-verbose
  tests/providers/test_resolver.py tests/providers/test_runtime_binding.py
  tests/mcp/debug/test_runtime_lifetime.py`. Include shared payload/admission/repair tests in
  focused changed selection, preserving existing response contracts.
- Mode: focused-test. Migrate `tests/integration/ownership/test_faults.py::test_latency`
  in Task1 with callback removal. Green: `just test-verbose
  tests/integration/ownership/test_faults.py`.
- Mode: task-test-not-applicable. ADR/spec/plan prose has no executable consumer validating
  its wording; review and document guards validate the design rather than snapshotting prose.

Steps: write focused binding/type tests and observe their missing-interface failures; implement
the value and binding changes; migrate direct callers and their mocks together; run lint/type
and focused provider/job/MCP selections; deliberately replace bound invocation attempt with one
and require the new regression to fail; restore the violation, rerun and commit after green.
Required arguments give whole-tree type checking structural coverage of missed call sites.

## Task 2 — Actual queue retry across the method inventory

Interfaces: retries.py consumes queue.enqueue/dequeue, Worker.run_once, existing ownership
Actor, Bucket and seed_system, worker registration credentials and Task1's invocation seam.
It returns observations carrying job id, worker/attempt, actual DB lease timestamps,
System/plane/seed/draw, delegate calls and independently observed effects.

Use actual production operation handlers wherever the inventory has a queued path:
systems.provision_handler/reprovision_handler, runs.install/boot handlers, control power/
diagnostic_sysrq/force_crash handlers and artifacts.vmcore.capture_handler. Direct gdbstub and
drgn-live attach remain synchronous. Seed valid starting System/Run/profile/state prerequisites;
no reset to recover a failed state. The reachability matrix is explicit:

| Route | Real-handler proof and external collaborators |
|---|---|
| provision/reprovision/install/boot/power/force_crash/capture | Configured Resource runtime, real handlers and valid DB prerequisites |
| diagnostic_sysrq | Controlled handler proof: test-owned support/console reader and pumped console delta; retain configured fault controller |
| boot→gdbstub probe | Controlled handler proof: provisioned-stub profile policy, panic console evidence and readiness-failure external boundary; retain configured connector and actual boot invocation |
| direct gdbstub/drgn-live and diagnostic_sysrq | Explicit synchronous ten-method matrix through configured bound wrappers |
| ordinary fake SysRq/boot | Assert unchanged unsupported/no-probe behavior; never count refusal as execution |

Controlled collaborators live only in tests over the bound runtime, with no fake product
capability beyond kdump. Observe the configured wrapper identity before invoking it.

Register a first worker, call real queue.dequeue with the short lease, commit and observe
its exact Job id/worker/attempt1 and live database lease. Resolve its Resource binding with
invocation_from_job(claimed) but leave the operation undispatched. Close its session/pool,
observe database-clock expiry, then Worker.run_once reclaims the same Job at durable attempt2
and dispatches its actual operation handler. Do not edit leases, step rows, markers or attempts.
Require no first-claim provider effects or operation markers. Configure a positive seeded
delay and record the existing sleeper's requested duration on replacement. Independently
observe UUID/origin/attempt on the actual wrapper and compare with the stored claim; observe
engine draw and independent inventory/versioned-store effects. Fail loud on missing evidence
or expiry deadline. Close owned pools/worker tasks and retain no temporary state.

Verification:

- Mode: focused-test. `tests/integration/ownership/test_invocation.py::test_queued_retry`
  parameterizes the queued method set and fault0/fault1, checking exact draw attempt2 and
  retained successful/failing method effects. Expected red on old behavior: second draw1.
  Green: `just test-verbose tests/integration/ownership/test_invocation.py`.
- Mode: focused-test. `test_attempt_one_substitution_is_rejected` in that file replaces
  second-call attempt at the actual engine boundary with one and requires the exact draw/
  seeded latency oracle to fail for each queued method. It is a sensitivity control, not
  evidence that a fabricated attempt is a real retry. Same green command.
- Mode: focused-test. `test_wrong_invocation_identity_is_rejected` substitutes a wrong UUID
  at unchanged attempt2 and requires the independent wrapper-identity assertion to fail.
  A synchronous reused-construction-identity control must fail too. Same green command.
- Mode: focused-test. Existing `test_faults.py` retains ten-method category/latency/effect
  controls and checks explicit synchronous invocation (callback migration landed in Task1).
  Green: `just test-verbose tests/integration/ownership/test_faults.py`.

Run the new real retry test first, record failure, implement only invocation-test harness
integration, run again. Deliberately restore constant1 in production wrappers, observe exact
failure, restore and rerun. Keep existing lifecycle failure handling unchanged. A post-fault
provision System may become failed and skip later work; leaving the first claim undispatched
avoids changing that retained behavior merely to exercise retry. Boot/install retain run-step
semantics and force_crash retains finalize-only recovery. Commit green focused evidence.

## Task 3 — Admitted kdump before fixture migration

Interfaces: kdump.py consumes VmcoreHandlers(resolver, SecretRegistry()).fetch_vmcore(pool,
request_context, run_id=..., method=CaptureMethod.KDUMP), actual Worker capture dispatch,
seed_system/seed_run_on_system and existing versioned Bucket. Returned evidence distinguishes
refused admission, admitted job, draw, effects, capture execution and published artifact pair.

Seed an authorized crashed System, open Investigation and valid Run. Use configured fake
Resource fault maps; do not supply a hand-built runtime to admission. Advertise KDUMP in
fault-inject ProviderSupport alongside existing capture methods. The synthetic retriever's
existing method-keyed writes remain intact; no real-provider retrieval changes.

Verification:

- Mode: focused-test. `tests/integration/ownership/test_kdump.py::test_admitted_kdump`
  covers fault0/fault1. Require queued admission before dispatch; on fault1 observe exact
  categorized error, no retriever effects or store objects; on fault0 independently inspect
  raw/redacted keys, execution metadata, sensitivities, nonempty versions and publication.
  On fault1 observe the wrapper's exact categorized exception before Worker maps errors;
  drive the same admitted Job through its existing ordinary retry budget to durable failure,
  checking each stored attempt and withholding delegate calls/versions across attempts.
  Count one admission separately from execution attempts; never change max_attempts.
  Expected red: capability_unsupported admission rather than admitted execution. Green:
  `just test-verbose tests/integration/ownership/test_kdump.py`.
- Mode: focused-test. `test_admission_refusals_are_not_execution` records a non-crashed
  target and unauthorized project as refused with no job, draw or effects; do not count these
  as admitted proofs. Same green command. Preserve all existing kdump gate/refusal tests.
- Mode: focused-test. Once both admitted cases pass, replace HOST_DUMP/host_dump with
  KDUMP/kdump only in the ownership synthetic fixture/expected-key sites. Existing
  `test_recovery.py` publication/retention and losing-claim mutations must still bite.
  Green: `just test-verbose tests/integration/ownership/test_recovery.py`.
- Mode: focused-test. Explicit `tests/integration/ownership/reproduce.py` remains red for
  its outstanding backend assertions. Run once before and once after the fixture migration
  with direct pytest and record the exact failures rather than suppress/xfail them.

Add admission proof first and observe the unsupported-method failure. Add fake KDUMP support;
run both admitted execution paths, then migrate fixtures/keys and preserve sibling assertions.
Retain host-dump product paths and unrelated explicit-only backend reproducers. Update the PR
migration table per affected test/fixture, old assumption, retained guarantee, rationale and
replacement failing/passing proof. Commit each logical green correction separately.

## Integration and handoff

These tasks share a binding contract and serial fixture migration; use one implementation
worker. Baseline and exact-commit ordinary proof run in Linux; macOS targeted results are
diagnostic only. Run just lint, just type and focused changed selections during iteration.
Stage exact paths, run prek run, restage only those paths and commit with green hooks.
Run just test-linux at the completed committed candidate; record skips and scope honestly.
Independent branch/security review and simplification precede delivery. Supply exact reviewed
head and base to the campaign dispatcher for its managed native pre-push adapter before push.
Do not bypass hooks, push before adapter input, merge or remove the feature worktree.

Convergence clarification under the unchanged B scope: keep the invocation data-only, with
ordinal enforcement at the existing claim/fault draw owners. Restore only redundant fixture
conversions. Retain independent actual claim evidence and explicit invocation forwarding.
After this cut, rerun the bounded failing selection and negative draw control before expanding
fixtures. A new unmapped dependency stops implementation for dispatcher review. Independent
native-thread observer cleanup is flagged separately rather than folded into this change.
