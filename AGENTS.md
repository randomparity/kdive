# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

## What this is

KDIVE (Kernel Debug, Inspect, Validate, Explore) is an MCP platform that gives agentic
coding environments a full Linux kernel build → boot → debug lifecycle across
heterogeneous resources. Local VMs are the default; remote libvirt is an
operator-configured opt-in provider; cloud, bare-metal, and PowerVM remain future targets.
It is a greenfield rewrite of a single-user stdio PoC into a multi-user HTTP service.
Python 3.14, managed with `uv`.

Read `docs/design/top-level-design.md` first — it is the authoritative architecture. Use
`docs/README.md` for current learning paths. The M0/M1 plans under `docs/archive/plans/`
are historical implementation records, not the current work queue.

## Commands

The `justfile` is the **single source of truth** for build/lint/type/test commands. CI
(`.github/workflows/ci.yml`) and the pre-commit `ty` hook both invoke `just` recipes, so
run the same recipes locally rather than reinventing the underlying command:

| task | runs | Approx. wall time[^test-times] |
|------|------|------|
| `just setup` | install developer dependencies and pinned Ansible collections, sync Python dependencies, stage the capture-bootstrap manifest, install commit/push hooks and run commit hooks | — |
| `just lint` | `ruff check` + `ruff format --check` | — |
| `just format` | `ruff check --fix` + `ruff format` (mutating) | — |
| `just type` | `ty check` — **whole tree (src + tests)**, not `src` alone | — |
| `just test` | unit, service, database, integration, and other ordinary tests; excludes `live_vm`, `live_stack`, and `agent_smoke` | ~5 min 20 s |
| `just test-linux` | the `just test` selection in a native-arch Linux container (Docker or Podman); the unit gate on macOS; tests a commit, not uncommitted edits | — |
| `just test-verbose tests/domain/test_errors.py` | example Docker-free unit-test file, run serially (39 tests) | ~2 s |
| `uv run python -m pytest tests/mcp/lifecycle/test_allocations_tools.py::test_request_under_cap_grants -q` | example single database-backed test, including disposable Postgres startup | ~4 s |
| `just test-changed` | tests mapped from branch and working-tree changes; unmappable changes fall back to the full suite | Selection-dependent |
| `just test-lf` | cached last failures; an empty/stale cache can run the full suite | Selection-dependent |
| `just test-shard mcp-db` / `just test-shard stack-scripts` / `just test-shard other` | CI partitions: `tests/mcp` + `tests/db`, `tests/integration/live_stack` + `tests/scripts`, or the remaining tests; same exclusions and parallelism as `just test` | — |
| `just test-verbose` | same selection as `just test` with full error output (`-vv --tb=long`); optional path arguments scope the run, and passing any argument makes it serial | — |
| `just test-live` | the native `live_vm` suite (needs a KVM/libvirt host + kdump guest image); declares the `throwaway`, `provisioned` and `debug-stepping` env families up front, and fails loud naming the tier rather than exiting 0 when no proof actually ran | — |
| `just test-live-tcg` | the emulated foreign-arch (`live_vm_tcg`) tier: the four ppc64le proofs; needs the foreign qemu emulator + a running stack, and fails loud naming the tier rather than exiting 0 when no proof actually ran | — |
| `just ci` | the local gate: lint, type, coverage ownership, lock/schema/container guards, decision-record shape (`just records`, needs a fetched `origin/main`), shell/workflow/Ansible lint and Ansible role tests, doc checks, then the ordinary suite | — |
| `just stack-backends` | the backends only: Postgres + SeaweedFS + mock OIDC healthy, bucket created, schema migrated | — |
| `just compose-up` | the **containerized** tier — backends *plus* `server`/`reconciler`, then the `worker` created and started through the lifecycle witness (`--profile managed-worker`) | — |
| `just compose-stop` / `compose-down` | stop that tier; `compose-stop` keeps the named volumes, `compose-down` adds `--volumes` and drops the database and object store | — |
| `just test-live-stack` | the `live_stack` suite; skips cleanly when the stack/fixtures are absent | — |
| `just onboard` | fund the demo project (budget/quota) and mint a token against a running stack | — |

[^test-times]: Last measured **2026-09-28**, checkout `9f77c8d3b`, on Linux x86_64
    (8 vCPUs, Intel Core Ultra 9 285HX), with the existing Python environment and
    Docker available. Times are rounded elapsed wall time for one invocation, including
    pytest startup and fixture setup/teardown; they are planning estimates, not timeouts.
    The full suite used 8 xdist workers and took 322 s: 19,891 passed, 30 skipped,
    no failures or errors, after running the capture-bootstrap setup recipe below.
    The focused unit-file run passed all 39 tests in 2.2 s including startup;
    the single database test passed in 3.7 s including startup.
    Host load, caches, image downloads, selected tests,
    and missing prerequisites affect timings. `—` means not measured; live tiers and the
    full `just ci` gate were not timed. Selection-dependent recipes have no fixed duration.

### Migrating tests when a contract changes

Before changing production code to satisfy a failing test, identify what each assertion
protects. Compare it with the approved design and retained behavior. Investigate unclear
expectations. If a retained guarantee conflicts with the design, stop the affected work
and raise the conflict for a decision.

- Keep checks for retained guarantees and fix regressions in production. A single test
  can mix safety properties with implementation details. For example, preserve checks
  that retrying provisioning leaves the console intact and avoids a duplicate start. Require
  an exact number of XML redefinitions only if the contract depends on it.
- Correct unrealistic fixtures. Rewrite superseded expectations around observable behavior.
  Before retiring a workaround test, identify replacement coverage for each retained
  guarantee. If callers can still request a withdrawn operation, test that the system
  refuses it before any side effects.
- Never add compatibility shims, fallback dispatch, optional ownership checks, fabricated
  evidence, permissive defaults, legacy transitions or test-only production branches just
  to keep old tests passing. Never weaken, skip or mark a retained check as an expected
  failure to make the suite pass.

Include a table in the implementation PR with one row per affected test or fixture.
Record the previous assumption, retained guarantee or approved withdrawal, decision,
rationale and replacement coverage. Show that each new or revised regression test fails
on the old behavior or a deliberate violation, then passes after correction. Restore any
deliberate changes. Independent review must check for both production workarounds and
lost coverage.

### Unit tests and the ordinary suite

`just test` runs in parallel with `-n auto --maxprocesses=16 --dist worksteal` and
`PYTHONHASHSEED=0` by default. Workers share one disposable Postgres and one SeaweedFS
container per run. Docker-dependent tests skip if Docker is unavailable unless
`KDIVE_REQUIRE_DOCKER=1`; `oidc_issuer` tests remain selected and skip without the issuer.
A run with missing prerequisites is not equivalent to a run that exercised those tests.

If capture-bootstrap tests report `fingerprint_ancestor_replaceable`, run
`just build-capture-bootstrap-manifest` (also part of `just setup`), then rerun the
affected tests. It removes group write from current-user-owned bootstrap inputs and their
ancestors, including the checkout and staging directory, and builds/verifies the manifest.
See [the installation permission contract](docs/operating/install.md#from-source);
intentionally shared, group-writable trees need a private checkout/interpreter.

For the timed unit-test file without Docker, use
`just test-verbose tests/domain/test_errors.py`; direct
`uv run python -m pytest tests/domain/test_errors.py -q` is also suitable.

For a single database-backed test (requires Docker):
`uv run python -m pytest tests/mcp/lifecycle/test_allocations_tools.py::test_request_under_cap_grants -q`.

CI partitions the ordinary suite into `mcp-db`, `stack-scripts` and `other` with `just test-shard`;
local `just test` and `just ci` run the whole selection. The required CI check also
includes a separate Compose volume-persistence proof that `just ci` does not run.
See [the contributor gate guide](CONTRIBUTING.md#pull-request-gate).

Smaller-than-suite selections, all direct pytest against a path:

- **One block** — any node-ID prefix: a parametrized family
  (`tests/domain/test_errors.py::test_each_category_round_trips_to_and_from_its_string`
  runs every parameter), a class
  (`.../test_mod.py::TestClass`), one file, or one directory.
- **Keyword expression** across files — `-k "taxonomy and not round_trips"`.

Use `just test-verbose <path>::<block>` for full error output on a named block.
For a `-k` expression containing spaces, use direct pytest: `test-verbose` shell-splits
its arguments, so quoting an expression such as `"a or b"` does not survive the recipe.

**Choosing how to run the suite (agent guidance):** iterate on changed code with
`just test-changed`, rerun failures with `just test-lf`, and use the full `just ci`
pre-push gate described below. `test-changed` maps filenames, not the import graph; it
compares against the merge base with local `origin/main` (or `main`) and includes untracked
files. Documentation/configuration changes, an unmapped source file, or selector failure
can trigger a full run. A focused pass does not cover every caller of a changed module.
`test-lf` uses pytest's local failure cache; it is not necessarily a small run.
Default recipes run quietly (`-q` plus `-ra` from `addopts`),
but that only drops the per-test progress line and the header — it bounds nothing on the failure path.
What bounds it is `--tb=short`, carried by `just test`, `just test-lf`, and
`just test-changed` alike (ADR-0577): a `file:line: in func` entry and its source line for
every frame, in place of the full source context and argument values pytest's default
`--tb=auto` prints for the first and last frame, plus the failing expression and the
assertion message — so every failure stays individually diagnosable at roughly half the
bytes. When a failure needs a full frame or an assertion diff, escalate only the affected
paths (`just test-verbose tests/<dir>` or a single file) instead of re-running everything;
passing `test-verbose` any argument drops xdist, so its output is serial and readable top to
bottom. Name paths when you can: any argument drops xdist, so one that does not narrow the
run (`-x`, `--pdb`, a broad `-k`) runs the whole suite single-process. Serial is also a
different topology from the gate's, so a failure caused by xdist itself can vanish under
escalation — reproduce those with direct pytest carrying the gate's marker exclusion and
parallelism flags (`_TEST_MARKERS` / `_TEST_XDIST` in the justfile, where it is described)
and the same `PYTHONHASHSEED` (default `0`).
For one known test, direct pytest stays fine (see above). Never pipe a gate recipe through
`tail`/`head`: a pipeline reports the *last* command's exit code, so the gate's own status is
lost. Redirection does not have that problem — `just ci > <file> 2>&1` reports the recipe's own
exit code faithfully — so capture output that way when you need to read it.

**Do not append `; echo $?`.** It is the same defect as the pipeline, one step later: the
trailing command becomes the last one to run, so the *command's* status is `echo`'s, which is
always 0. The truthful number is printed to stdout, but anything reading the exit status — a
CI step, a shell `&&`, an agent harness reporting the result — sees success. A `just ci` that
failed on a ruff-format error has already been reported as green this way. Run the recipe as
the last command and let its status stand.

Agents should capture rather than inherit the harness's streams. `just ci` runs `lint-ansible`,
and ansible-core aborts with `ERROR: Ansible requires blocking IO on stdin/stdout/stderr` when
any of the three is non-blocking, which is how an agent harness commonly supplies them. Run it
as `just ci > <file> 2>&1 < /dev/null`: the redirects give blocking regular files for stdout and
stderr, `< /dev/null` gives a blocking stdin, and the recipe's exit code reaches the caller
unaltered. If you also want the status recorded inside the log, capture it without displacing
it — `rc=$?` on the following line, then write `$rc` into the file — never as a trailing
command whose own status replaces the one you care about.

Reserve `just ci` for pre-push parity; while iterating, invoke the specific recipe you
need (`just lint`, `just type`, `prek run`).

**Automatic local pre-push gate:** `just setup` installs both hook types; existing clones
must rerun `just install-hooks`. Eligible non-bypassed pushes run `just ci`, including the
full suite, lock validation, workflow lint and container-architecture check. This takes
minutes and needs the existing gate tools/services; Docker-dependent tests still skip when
Docker is unavailable. Commit-time hooks and the fast-loop recipes keep their current work.

The gate checks the current local checkout under prek's working-tree semantics, so push
a clean checked-out branch and avoid concurrent edits. It does not attest every pushed
SHA or ref in a multi-ref push. Deletion-only/no-op pushes may run no checks. `--no-verify`,
`SKIP=pre-push-ci`, removed hooks and unconfigured clones bypass it; remote enforcement
remains CI/operator policy. A prior manual run does not suppress the automatic run, and a
green local gate is not live-tier proof. See [ADR-0670](docs/adr/0670-local-pre-push-gate.md).

**Before `git commit` (agent guidance):** let the mutating hooks rewrite the tree *before* the
commit attempt rather than during it. Four hooks in `.pre-commit-config.yaml` rewrite files in
place — `ruff-check` (which runs with `--fix`) and `ruff-format` (Python only),
`end-of-file-fixer` and `trailing-whitespace` (any text file). When one of them changes
something, `git commit` aborts with the tree modified and the same commit has to be re-staged
and retried, so that round trip is guaranteed rather than occasional for any commit touching a
file a hook rewrites.
`just format` settles the ruff pair, which is all a Python-only change needs. For anything
else (Markdown, YAML, shell), stage first and run `prek run`: it builds its file list from
the staged paths, stashes everything unstaged while it works, rewrites the staged files in
the working tree, and exits non-zero when it changed one — a rewrite, not a gate failure.
Record the staged set first (`git diff --cached --name-only`), then re-add exactly those
paths — `git add -- <the paths you staged>` — and commit, which now has nothing left to
rewrite. Not `git add -A` or `git add -u`: `prek run` restored every unrelated unstaged
file when it finished, and both would sweep those into this commit.

**Running the live tiers** — before re-deriving how to run a live test, read
[`docs/operating/runbooks/live-testing.md`](docs/operating/runbooks/live-testing.md).
It is the canonical map of the three live test tiers (`live_stack`, `live_vm`,
`live_vm_tcg`) and the `live_vm` families: each tier's `just` recipe, its
environment contract, and the hard-won quirks (`qemu:///session` vs system, a
short session-mode socket path via `XDG_CONFIG_HOME`, modular daemons, per-mode
confinement).

**Starting a stack (and which "stack" you mean).** Three bring-up paths exist and they are
not interchangeable. Pick by what you need to run:

| You want | Run | What you get |
|----------|-----|--------------|
| `just test-live-stack` / `just test-live-tcg` on a host that provisions real VMs | `scripts/live-stack/stack-services.sh`, then `just onboard` | backends + schema, then libvirt and the host processes, then a funded `demo` project + token |
| a no-VM API loop against the host processes | `scripts/live-stack/stack-services.sh --skip-libvirt` | same, minus VM provisioning; still needs the installed worker units |
| the app tier in containers, for in-network clients | `just compose-up` | `server`/`worker`/`reconciler` as Compose services |
| a developer workstation driving KDIVE from an MCP client | `examples/local-libvirt/demo-up.sh` | the same `scripts/live-stack/stack-services.sh` bring-up, wrapped with host preflight, `onboard.sh`, and an `.mcp.json` merge into the kernel tree |

`scripts/live-stack/stack-services.sh` runs the backends itself, so there is no separate
backends step ahead of it. `just stack-backends` is that same script stopped early
(`--stage backends`): Postgres, SeaweedFS, and the mock OIDC issuer up, the one-shot
`seaweedfs-init` run to completion (bucket + versioning), and migrations applied. It is **not**
a running stack. `scripts/live-stack/stack-services.sh` is what starts libvirt and the app tier — `server`
and `reconciler` as the operator in `kdive-live-server.service` and `kdive-live-reconciler.service`,
workers in the fixed `kdive-live-worker@1..8.service` units through the installed lifecycle socket,
with no direct-process fallback (ADR-0574). That host contract is installed by the `live_vm_host` Ansible
role or `deploy/systemd/install-live-worker-lifecycle.sh`, not by the recipes above.

`just compose-up` is a different deployment, not a shortcut to the one the live suites need:
its containers get a different OIDC issuer identity than a host-minted token carries (401), and
they have no `/dev/kvm` or libvirt socket. Don't reach for it to satisfy a live tier.

The local-libvirt `just` recipes are host preparation and onboarding, not stack bring-up:
`just check-local-libvirt` (report-only preflight), `just prepare-local-libvirt-host` (the Ansible
host play; needs `KDIVE_LIFECYCLE_WITNESS_DATABASE_URL` in the environment), and
`just setup-local-libvirt` (seed the demo project's budget/quota). The remote-libvirt pair is
`just check-remote-libvirt HOST` / `just setup-remote-libvirt HOST`, with
`just test-live-remote` (the `live_vm_remote` provider-op family) and `just test-live-stack-remote`
(only the remote arm of `live_stack`) as its test recipes — see
[`docs/operating/runbooks/remote-live-stack.md`](docs/operating/runbooks/remote-live-stack.md).

The bring-up details, failure diagnosis, and teardown live in
[`docs/operating/runbooks/live-stack.md`](docs/operating/runbooks/live-stack.md) and
[`scripts/live-stack/README.md`](scripts/live-stack/README.md); the app tier does not hot-reload,
so re-run `scripts/live-stack/stack-services.sh` after editing source.

`just type` is whole-tree on purpose: scoping `ty` to `src` once let a test-tree type
error merge green, so `tests/` is type-checked only here. Don't narrow it back.

## Host prerequisites

Follow the [installation prerequisites](docs/operating/install.md) and
[cross-platform guide](docs/development/cross-platform.md) before installing `just`/`prek`
or syncing dependencies. Developer scripts need Bash >= 4.4 and GNU coreutils/findutils/grep
first on `PATH`; on macOS that means Homebrew ([macOS steps](docs/operating/install.md#bash-and-gnu-tools-all-hosts-homebrew-on-macos),
ADR-0673). Normal development and the optional `live` group have different
native requirements; POWER also needs Rust and the documented source-build prerequisites.
`just check-deps` checks the host; it cannot install the runner that invokes it.
On macOS, a host `just test` is not regression evidence: the suite needs Linux behavior.
Run `just test-linux` instead ([cross-platform guide](docs/development/cross-platform.md#macos-run-the-suite-in-a-linux-container)).

- The db/integration tests need a reachable Docker daemon (disposable Postgres via
  testcontainers). They **skip** when Docker is absent — unless `KDIVE_REQUIRE_DOCKER=1`
  (set in CI), which turns the skip into a hard failure so a broken runner can't mask the
  schema tests. The daemon is probed **once per process** and that verdict is latched
  (ADR-0580): a run where Docker answered keeps every gated test, so a daemon that dies
  mid-run reddens the suite instead of quietly shrinking it, and a run where Docker never
  answered skips them as a set. Ryuk is disabled (ADR-0401), so a run killed outright
  cannot reap its own shared backend container. A later run reaps it when the labelled
  witness UUID matches an unlocked file (ADR-0551, #3797). Missing witnesses and
  containers with historical path-only or absent labels require operator cleanup. Clear that backlog once, with no test run in flight on the host:

  ```sh
  docker ps -aq --filter "label=org.testcontainers=true" | xargs -r docker rm -fv
  ```

  This is **host-wide and not scoped to kdive** — it removes every testcontainers
  container from every project on the daemon, including any a concurrent run owns. The
  `-r` keeps it a no-op once the backlog is clear rather than an error.

  The real-daemon sweep tests in `tests/support/test_xdist_backend.py` start their
  containers directly rather than through testcontainers, so the command above cannot see
  them, and most of them carry a label key unique to the test invocation so that
  concurrent suites cannot reap each other's fixtures (#2219) — which puts those out of
  the ADR-0551 sweep's reach too. (One container in that module deliberately carries the
  repo-wide `kdive.test-backend` key, because a sibling suite's enumeration has to be able
  to see it for the test to mean anything. It has no witness labels, so the sweep preserves it.)
  All of them carry `kdive.test-scratch`, which is the only handle on one a killed run
  orphaned:

  ```sh
  docker ps -aq --filter "label=kdive.test-scratch" | xargs -r docker rm -v
  ```

  Unlike the command above, this one is safe to run **with suites in flight**, and the
  guard is the daemon's rather than the filter's: **no `-f`**. `docker rm` removes an
  `exited` or `created` container and *refuses* a running or paused one with
  `container is running: stop the container before removing or force remove`. So a
  concurrent test's container cannot be taken out from under it — the errors printed for
  those, and the non-zero exit they produce, are the guard working, not a failure. `-v`
  takes the anonymous volume with the container, which is the part `docker volume prune`
  cannot reclaim while the container exists. Never add `-f` here.

  Two limits worth knowing rather than rediscovering. An orphan sleeps for five minutes
  before exiting, so a cleanup run immediately after a killed run reports nothing for the
  container still counting down — it is removable as soon as it exits, and the command
  above will take it then. And this is the *only* thing that collects these: there is
  deliberately no automatic reap, because a fixture would fire while sibling workers of
  its own run held live containers, and would still miss the orphan it was there for.

## Architecture

### Four runtime roles, one codebase

`python -m kdive {server|worker|reconciler|lifecycle-witness}` (`src/kdive/__main__.py`):
- **server** — the FastMCP streamable-HTTP app; owns state machines, authz, admission
  control. Thin and fast; never blocks on a long provision.
- **worker** — pulls durable jobs from the Postgres-backed queue and runs provider
  operations. Long ops (provision/install/boot/capture-vmcore) are jobs; the tool returns
  `{job_id, status: running}` and the agent polls `jobs.*`.
- **reconciler** — periodic drift-repair loop (ADR-0021): tears down orphaned Systems,
  fails Runs on torn-down Systems, reclaims expired leases, detaches dead DebugSessions.
- **lifecycle-witness** — deployment-specific worker-termination witness. Kubernetes runs it
  as a fourth long-running workload; the portable Compose and systemd core uses only the first
  three roles and handles lifecycle evidence through operator-side gates.

State of record is **Postgres**; bulk artifacts (vmcores, transcripts) live in an
**S3-compatible object store**, referenced by row. Postgres advisory locks replace the
PoC's flock.

### Six durable objects

Use the [domain concepts](docs/guide/concepts.md) for Resource, Allocation, System,
Investigation, Run, and DebugSession relationships. Runs can be unbound; durable experiment
records, leased capacity, and provider cleanup have separate lifetimes. Allocation expiry
or release does not prove that provider cleanup has finished. The
[current architecture](docs/design/top-level-design.md) maps these concepts to code.

### The provider runtime seam

The active provider seam is `ProviderRuntime` typed ports (ADR-0063). Production
assembly happens in `providers/assembly/composition.py`, which builds a `ProviderResolver` over the
registered runtimes. The default production resolver registers local-libvirt; fault-inject is
a concrete test/failure-path opt-in provider; remote-libvirt is an operator-configured
opt-in provider wired through the same resolver/runtime seam. A provider still implements
narrow port protocols for the planes it supports (Discovery, Provisioning, Install,
Connect, Debug, Control, Retrieve; Allocation is core, not a provider plane), but runtime
code calls those typed ports directly. `ProviderRuntime` (`providers/core/runtime.py`) carries
the required ports as fields and the optional capability ports — console, snapshot, traffic
capture, external boot, authority — as `None`-able ones. `support: ProviderSupport` defaults
fail closed (an unwired provider advertises nothing), and `__post_init__` enforces
capability/port parity, so advertising a capability without wiring its port raises at assembly
rather than at call time. Kernel compilation runs in the caller's environment;
KDIVE consumes uploaded builds through `runs.complete_build` (ADR-0316).

The old `CapabilityRegistry` / `OpContract` dispatch design now exists only in historical
ADRs and planning records (ADR-0066 removed the in-tree prototype). It is not the current
production assembly path. Production defaults to `providers/local_libvirt/`; fault-injection
deployments also register `providers/fault_inject/`, and remote deployments register
`providers/remote_libvirt/` when the operator supplies remote-libvirt configuration.

The falsifiable design hypothesis held for remote-libvirt: adding that provider was mostly
a provider implementation plus `ProviderRuntime` wiring. Future provider families such as
cloud, bare-metal, or PowerVM should follow that path unless a new ADR justifies broader
registry-based dispatch.

### Backend contracts and the reference fake

Agents working here use these declarations (adept reads them as `CONTRACT_SEAMS` and
`REFERENCE_IMPLEMENTATIONS`):

- **Contract seams:** `providers/core/runtime.py` (`ProviderRuntime`, `ProviderSupport`),
  `providers/ports/`, and their shared callers in `jobs/`, `reconciler/` and
  `domain/capacity/state.py`. `ProviderRuntime.check_work` asks whether earlier provider work has
  ended. Only a finished answer proves it; a provider without the port answers unknown.
- **Reference implementation:** `providers/fault_inject/`, the assembled fake. Its guards are
  `tests/providers/test_capability_parity.py` and the provider-neutral suites under
  `tests/providers/contract/`; `scripts/check_fake_moves_with_contract.py` runs in `just ci`.
  The fake reports on provision, teardown, install, boot, power (not resume), forced crash,
  diagnostic SysRq and vmcore capture, including work that outlives its worker (`FaultInjectWork`).
  It answers unknown for operations that it does not record. Its cores name their System,
  boot and crash. A test reads the kernels, the power and the boot generation of a fake guest, and
  scripts its boots, through `FaultInjectInventory`.

Rules, in priority order. They outrank finishing the current issue's surface.

1. **Fix backend gaps in the backend.** Retry, recovery, cleanup, ownership, idempotency and
   state rules belong in the worker, reconciler, state table or authority service, not in one
   provider. The test is one question: would remote-libvirt need the same code? If yes, the
   work found a backend gap. Stop before writing the provider-local version, and either widen
   the scope to the seam with the operator's approval or file the gap as an issue and record
   it as an exclusion. A provider-only retry loop, tolerance, fallback or private state file
   that closes a backend gap is a defect even when its test passes (#3917).
2. **Fake first.** A change to a contract seam changes `fault_inject` and the contract suite in
   the same PR, and its first failing test runs against `fault_inject`. Real providers follow,
   in the same PR or a later one. #3921 is the model: prove ownership and recovery with the fake
   before editing real providers. A commit that changes the code that claims, finishes, recovers
   or repairs job work (`OWNERSHIP` in `scripts/check_fake_moves_with_contract.py`) also changes
   the fake, the contract suite or `tests/integration/ownership/`. Add new code of that kind to
   `OWNERSHIP`.
3. **No silent capability gaps.** Every port and capability local-libvirt or remote-libvirt
   advertises is advertised by `fault_inject` or listed in `_FAKE_WAIVERS` with a reason and
   an owning issue. Removing a real capability to quiet the guard is the wrong fix.
4. **No silent faults.** A fault plane the engine declares must fail the port call it names
   when its rate is 1.0. A configured fault that cannot fire is a fake defect, not a test
   inconvenience.
5. **A fake that cannot reproduce a failure is a finding.** When a defect on a real provider
   (#3909, #3912) cannot be reproduced on the fake, record whether the fake lacks the behavior
   or the contract does not model it, and file it before fixing the real provider.
6. **Provider-specific is allowed and said out loud.** A change that is genuinely about one
   provider (libvirt XML, a host tool, a POWER firmware quirk) carries the commit trailer
   `Fake-impact: none -- <reason>` when it touches the contract paths, and says why in the PR
   body. The same trailer covers a job ownership commit that changes no behavior the fake could
   show.

### Two registrar seams keep the entrypoint stable

`mcp/assembly/app.py` is the assembly facade. Tool/resource/prompt registrars live in
`mcp/assembly/tool_registration.py`; worker job-handler registration lives in
`jobs/assembly.py` as `register_all_handlers`. A new plane adds its direct registration there,
so `build_app` and `build_handler_registry` stay stable. MCP tools
(`mcp/tools/*.py`) are thin FastMCP wrappers over plain async handlers that take an injected
pool + `RequestContext`, so they are tested directly without a transport.

**The wrapper docstring is the agent-facing contract.** FastMCP serializes only the
`@app.tool`-decorated wrapper's docstring and its `Field(description=...)` text into the
tool schema — the inner handler's docstring, module docstrings, and `docs/` are invisible
to the agent at call time. When a tool's contract changes (parameters, returned `data`
fields, poll/retry/timeout semantics), update the **wrapper** docstring and `Field` text,
not only the handler. Guidance that lives only on the inner handler or in an ADR is a
discoverability defect even when the behavior is correct: the agent acts on the schema it
sees, so a contract it can't read it won't follow. When reviewing an MCP tool change,
verify the agent-facing text (wrapper docstring + `Field` descriptions) names every field
and constraint an agent must know, and does not invite a pattern the behavior discourages.

### Cross-cutting invariants (apply on every plane)

- **Uniform response envelope** — every tool returns a `ToolResponse` (`mcp/responses.py`):
  object id, status, `suggested_next_actions` (literal next tool names), artifact `refs`,
  and an `error_category` **iff** the status is a failure (enforced at construction).
  References, never log dumps.
- **State a limit's full contract** — For any limit you hand an agent, state all five:
  unit, reference clock, scope (per-request vs per-flow), consequence of violation, and
  recovery action. An agent has no wall clock and fills unspecified space with worst-case
  assumptions, so a bare relative limit (`expires_in: 3600`) reads as a hard wall it must
  route around — it will invent workarounds a fully-specified contract would have prevented.
  Prefer absolute deadlines plus a `server_time` reference clock over relative durations,
  surface the real (enforced) deadline rather than an incidental one, and name the recovery
  tool in `suggested_next_actions`. Every workaround an agent improvises marks a missing
  sentence in a contract (#1336).
- **State transitions are guarded data** — `domain/capacity/state.py` is a nested adjacency table;
  the repository layer (`db/repositories.py`) calls `ensure_transition` (which checks
  `can_transition`) before persisting guarded state changes. An illegal edge raises
  `IllegalTransition` (a programming error, distinct from operational `ErrorCategory` failures).
- **Stable error taxonomy** — `domain/errors.py` `ErrorCategory`. Pick the most specific
  existing value; never invent strings.
- **Secrets by reference + mandatory redaction** — secrets resolve at the worker boundary
  and register into the redaction registry for the op's lifetime; only `(present,
  source-ref)` persists. All guest/console/gdb output passes the redactor before
  persistence or any response snippet (`security/`).
- **Destructive-op gate** — `security/authz/gate.py`: `force_crash` requires both the
  allocation project's required RBAC role and an explicit profile opt-in. The former
  `capability_scope` factor was removed by ADR-0130; power, teardown, and reprovision now
  use their own lifecycle/RBAC paths.
- **Concurrency** — serialize per-Allocation and per-System via advisory locks; admission
  control's check-then-debit is atomic under a per-project lock. Idempotent steps keyed by
  `run_id` + step. The `tests/adversarial/` suite stress-tests these races.

## Conventions

- **Architecture decisions are ADRs** (`docs/adr/`, `NNNN-kebab-title.md`, monotonic
  numbers never reused). Don't change an accepted decision in place — write a new ADR that
  supersedes it. Most source modules cite the ADR(s) they implement in their docstring;
  follow the citation when changing behavior. Current spec → plan → implementation cycles land
  in `docs/workflow/specs/` and `docs/workflow/plans/` (dated `YYYY-MM-DD-<slug>[-design].md`);
  `docs/design/`, `docs/specs/`, and `docs/superpowers/` hold earlier generations of the same
  artifacts and `docs/archive/` the retired ones. A merged plan is a point-in-time record — do
  not treat one as current guidance.
- **Deferred work is a numbered record** (`docs/debt/`, same `NNNN-kebab-title.md` shape as an
  ADR). `just records` is the gate (`just ci` runs it too); it compares against `origin/main`,
  so `git fetch origin main` first.
- **Releasing** — see [`docs/development/releasing.md`](docs/development/releasing.md) and
  [ADR-0041](docs/adr/0041-versioning-release-process.md) (SemVer, milestone→minor,
  tag-driven release).
- **`verification:<arch>` labels are a completion gate.** An issue labelled
  `verification:ppc64le` is not complete until its change has been exercised on a real ppc64le
  CPU (POWER/PowerVM) and that run is recorded on the issue; `verification:x86` means the same
  for a real x86_64 CPU. Merged code, green CI and TCG emulation do not satisfy the label: a PR
  that lands the code without the hardware run must not close the issue, and the issue stays
  open until the run is recorded. An issue carrying both labels needs both runs. Schedule a
  labelled issue in the Milestone of the architecture arm whose hardware it waits on — a
  `verification:ppc64le` issue belongs to the ppc64le release Milestone, not an x86-only one,
  even when its code is architecture-neutral.
- **Doc-style guard** (no check enforces it, but the prose rule is project-wide): use
  **Milestone**, never "Sprint"; keep prose plain and factual —
  avoid "critical", "robust", "comprehensive", "elegant". This applies to ADRs, specs,
  commit messages, and code comments.
- **Never pass a PR or issue body as a shell string.** Write the body to a file and use
  `gh pr create --body-file FILE` (same for `gh pr edit`, `gh issue create/comment`,
  `gh pr comment`). A body inside double quotes is shell source, not text: every
  `` `…` `` span in it runs as a command substitution. PR #2037 was written that way, so
  its markdown code spans executed — one of them was `env`, and five live API keys landed
  in a public pull-request body. Editing the body afterwards does **not** unpublish it;
  GitHub keeps every prior revision in `userContentEdits`, and a public repository mirrors
  the original to third parties. Never build a body with `--body "$(…)"` or a heredoc
  spliced into an outer quoted string. Scan the file before you publish it:
  `just check-pr-body FILE`. The `pr-body-scan` workflow runs the same checker against the
  live body, but it runs *after* GitHub has the text — it shortens exposure, it does not
  prevent it. The `detect-secrets` hook does not cover this at all: it scans repository
  files, and a body never becomes one.
- **`live_vm` tests** are excluded by the ordinary `just` test recipes (markers are
  declared in `pyproject.toml`, whose `addopts` does not exclude them); they need an
  operator-provided KVM/nested-virt host with libvirt and a kdump-enabled guest image, and
  run in scheduled or manually dispatched live CI jobs. Ordinary database/store/auth
  tests use disposable Postgres + SeaweedFS or the mock OIDC issuer; pure unit tests
  need none of those services. (SeaweedFS replaced MinIO as the S3-compatible
  backend; some fixture and symbol names — `minio_store`, `tests/store/test_minio_store_fixture.py`
  — still carry the old name and are not evidence of a second backend.)
- **`live_stack` tests** drive the spine over the real MCP HTTP transport against the portable
  three-role host stack (`server`/`worker`/`reconciler`) + the compose backends; they do not run
  the Kubernetes-only `lifecycle-witness`. Operator bring-up is in
  [`docs/operating/runbooks/live-stack.md`](docs/operating/runbooks/live-stack.md) (ADR-0042). `just
  test-live-stack` skips cleanly when the stack/fixtures (or the marked suite) are absent.
- **Three live tiers** (ADR-0353): `live_vm` (native direct-provider ops, including
  throwaway guests and pre-provisioned Systems); `live_vm_tcg` (the emulated foreign-arch
  spine — the four ppc64le proofs, run over the `live_stack` vehicle, selected by `just test-live-tcg`); `live_stack`
  (full HTTP transport). `just test-live` is native-only (`-m "live_vm and not live_vm_tcg"`);
  the TCG tier's proofs skip on a host without the foreign qemu emulator (`require_guest_arch`),
  and `just test-live-tcg` reports that as a failure rather than a pass (#2517). `just test-live`
  reports a native tier that proved nothing the same way (#2540).
  The self-hosted native-KVM runner host is codified in `deploy/ansible/playbooks/runner.yml`
  (+ the `self-hosted-kvm-runner.md` runbook under `docs/operating/runbooks/`), built to the
  `live_vm` environment contract in `tests/live_vm/__init__.py` (ADR-0387, #1291).
- **Provisioning parity is the extender's job.** The runner is a cattle host, reprovisioned
  from these Ansible roles — nothing is hand-installed. So when you extend the live stack with
  a new host tool or system package (a `subprocess`-invoked binary, a build-fs/libguestfs
  dependency, an introspection tool), you MUST declare it in the role that owns that layer in
  the same change: general build-host FS/virt tools in `libvirt_stack`, the `live_vm` debug
  toolchain and store-script deps in `live_vm_host`. An undeclared host dep passes on your
  already-warmed dev box and silently breaks the next clean runner reprovision. If a live proof
  makes you `apt install` something by hand, that package is a role edit you still owe.
- Tests mirror the package tree under `tests/`; `tests/adversarial/` holds concurrency /
  property-based (hypothesis) race tests, `tests/integration/` holds the end-to-end
  milestone exercises.
- Ruff line length 100, lint set `E,F,I,UP,B,SIM`. `ty` runs with strict defaults (no
  project-wide relaxations); the operator-provided C extensions (`drgn`, `libguestfs`) suppress
  `unresolved-import` with a scoped per-site ignore, and the files importing them are the only
  `[[tool.ty.overrides]]` entry (`unused-ignore-comment` off, because those directives are used
  where an extension is absent and unused where it is present). CI's type check links the
  libguestfs binding's Python wrapper into its venv, so a type error that needs the binding fails
  there; drgn stays absent from CI.
- Runtime env vars are `KDIVE_*` (`KDIVE_DATABASE_URL`, `KDIVE_OIDC_*`, `KDIVE_S3_*`,
  `KDIVE_HTTP_HOST/PORT`, `KDIVE_LOG_LEVEL`). The generated
  [config reference](docs/guide/reference/config.md) is the full list (`just config-docs` to
  regenerate, `just config-docs-check` and `just env-docs-check` gate it); `docker-compose.yml`
  shows a working set. A `KDIVE_*` env read outside `kdive.config` fails `just config-guard`
  (ADR-0087) — test-only vars live under `tests/` for that reason.
