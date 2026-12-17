# Remote faultinject and stranded-activation POWER tool cells (#3846)

## Problem

The coverage contract has 92 ppc64le tool cells with no mapped test:

- 60 remote-libvirt `faultinject.{inspect,reset,set}` cells: 48 rejection cells
  (authentication, authorization, project-isolation, validation) and 12 functional cells that
  the contract wrongly classes as server-only admission refusals (see *Contract correction*). The scenario ids
  `tool/remote-libvirt/faultinject.*/default/*` are absent from `implementations` in
  `scripts/coverage_campaign/obligations.toml`, and
  `tests/integration/test_system_tool_cells_live.py` drops every remote faultinject cell
  (`_LOCAL_ONLY`).
- 32 `ops.recover_stranded_activation` cells: local and remote, functional and rejection
  (authentication, authorization, validation). No scenario id of the tool is mapped and no
  file under `tests/integration` calls the tool.

The scenario ids carry no architecture, so a mapping also binds the matching x86_64 cells to
the same node. The x86_64 cells are not run in this change.

## Scope

1. **Remote faultinject rejection cells.** `test_system_tool_cells_live._cells()` collects the
   remote-libvirt faultinject rejection cells of every native architecture. They reuse the
   existing `_rejection` arguments and aim at the stack's remote `lane_target`: every
   faultinject tool checks project membership and role before it reads System state
   (`src/kdive/mcp/tools/debug/faultinject.py` `_resolve_guest`), so a torn-down System is a
   valid target, as it is for the local cells. The remote functional (`unsupported`) cells are
   collected too: `faultinject_proof.refused` proves the provider refusal on a ready lane System
   (see *Contract correction*).
2. **Stranded cells in the break-glass carrier.** `ops.recover_stranded_activation` joins
   `TOOLS` in `tests/integration/test_breakglass_tool_cells_live.py`.
   - Rejection cells: `_args` gives `{"activation_id": <target system id>, "step": "observe",
     "reason": ...}`. The tool requires `platform_admin` before it reads the id
     (`breakglass.recover_stranded_activation`), so the id need not name an activation. The
     cells use the existing ops-tool branch: `platform_operator` for authentication and
     authorization, `platform_admin` with `activation_id: 7` for validation (the validation key
     is `activation_id`, not `system_id`). The id names no activation, so the cells'
     `unchanged-state` assertion proves no more than the boundary observation does: past the
     gate the tool would answer `not_found` and change nothing.
   - Local functional cell: the `_authority` path with a new arm,
     `stranded_activation.recovered`, on an authority frame that does not move the System onto
     the authority daemon (item 3).
   - Remote functional cell: stops `blocked` before any stack mutation with the reason
     `stranded_activation.REMOTE_BLOCKED` (ADR-0816 makes the stranded observation
     local-libvirt only, and a remote strand needs an authority route added to the Resource
     after its System was provisioned, which a test cannot do). Operator decision, option B.
     The contract question for these cells is #3859.
   - `_cells()` collects the stranded remote cells of every native architecture.
3. **Frame without relocation.** `on_authority_system` and `run_authority_cell` take a keyword
   `relocate: bool = True`. With `relocate=False` the local branch provisions through the fixed
   worker as today, then skips the fixture move, the confinement probes and the fixture
   verification. It instead requires the System's domain to be defined on the worker's daemon
   and absent from the authority's, and it records the accelerator from the worker's domain
   type. The effect names `STRANDED_PROVENANCE` ("fixture-mode System provisioned through the
   fixed worker and left on the worker's daemon; the Resource's relocated_authority_instance
   declaration admits its Runs to the authority, which cannot find its domain") instead of
   `FIXTURE_PROVENANCE`, as operator decision D1 (#3186) requires a record to say how its System
   was made. Before `systems.teardown`, the un-moved branch of `_cleanup` counts the System's
   activations in `preparing`: when any activation of the System is `preparing`, cleanup raises
   an error that names the stranded-activation runbook, instead of tearing down, because a teardown before settlement
   puts the System past recovery (`system_ended`). `_cleanup` closes the ledger's Investigations whenever a ledger exists, not only when
   a fixture was made. The fixture-mode lane inventory (`relocated_authority_instance`) admits
   `runs.install` and `runs.boot` of that System to the authority (ADR-0752), which cannot find
   its domain: the activation strands in `preparing` (#3138, ADR-0816).
4. **Stranded arm** (`tests/integration/live_stack/stranded_activation.py`). On the frame's
   System:
   1. Read the worker domain's disks. Start one external boot with
      `start_external_boot_activation` (the frame's fixture tree, the lane image's
      architecture), without draining its `boot` job.
   2. `await_exhausted` waits, bounded by `STRAND_DEADLINE_S` (1800 s: three 300 s leases plus retry backoff and
      claim latency), until that job has spent its attempts. The predicate is evaluated in SQL
      on the database clock: a terminal state, or the migration 0198 clauses `running`,
      `attempt >= max_attempts` and `lease_expires_at < clock_timestamp()`. The harness role
      cannot call the revoked `has_acknowledged_external_boot_retry_proof`, so the predicate
      omits that clause; settlement then answers `job_live`, and the cell observes again. Each poll
      waits `POLL_S` (15 s) through an injectable `pause`; the local clock bounds only the
      deadline. Then require the
      activation `preparing`, the domain still on the worker's daemon and absent from the
      authority's, and `allocations.release` denied with `external_boot_restricted`.
   3. Through the cell's exposure as an outside `platform_admin`: `observe` must answer
      `observation_requested`. `settle` repeats, bounded by `SETTLE_DEADLINE_S` (900 s), while it
      answers `observation_pending` or `job_live`; a `job_live` answer calls `observe` again first.
      Any other refusal fails the cell. It must end `settled` with `data.system_id` equal to the
      System; a settled answer that names another System fails the cell. The activation row must
      then read `abandoned`.
   4. `ops.force_teardown` by the same caller; drain the job; wait for `torn_down`. Require the
      domain absent from the worker's daemon, every recorded disk absent, and no domain for the
      System on the authority's daemon.
   The frame then releases the allocation and compares both daemons' listings with the
   listing taken before the cell.
5. **Remote selection by provider architecture.** Each of the two live nodes calls
   `remote_lifecycle.skip_foreign_provider(cell)` before `run_tool_cell` for every remote-libvirt
   cell, so a cell whose architecture is not the provider host's is skipped and writes no record
   (#3855). This includes the remote functional stranded cell: it records `blocked` only on a
   provider of its architecture or with no provider. A foreign-architecture skip is the cell of
   another host, not a blocked run. With no remote image for ppc64le, a remote ppc64le
   rejection cell on a ppc64le provider records `blocked` from `lane_target`.
6. **Mapping.** `implementations` gains the 12 remote faultinject rejection scenario ids and the
   3 remote faultinject `functional` scenario ids (`test_system_tool_cell`), and the 8 stranded
   scenario ids (`test_breakglass_tool_cell`). `tests/scripts/test_coverage_contract.py` asserts
   the new bindings.
7. **Docs.** The live-testing and remote runbook sections for these two files name the new
   cells, the strand arm and the blocked remote functional cells.

No ownership move: each helper stays in its module.

### Contract correction (operator approval 2026-12-17)

`_admission_refusal` (`scripts/coverage_campaign/contract.py`) classed the 24 remote faultinject
functional cells (12 ppc64le, 12 x86_64 of closed #3080) as server-only refusals with the text
"refuses remote-libvirt with not_implemented before enqueue". The tool answers
`configuration_error` with `data.reason` `capability_unsupported`, and only for a `ready` remote
System: `_resolve_guest` (`src/kdive/mcp/tools/debug/faultinject.py`) authorizes, requires
`ready` and runs the external-boot admission before it reads the binding's `fault_injection`
port (ADR-0825, ADR-0826). The correction:

- `contract.py`: a `_PROVIDER_REFUSALS` table holds the three faultinject tools;
  `_ADMISSION_REFUSALS` keeps only `images.publish` (ADR-0759, unchanged). `_refused` applies
  either table. `_provider_refusal` keeps the cell's guest, accelerator and roles
  (server/worker/reconciler), sets `kind="unsupported"`, empty `inputs`, and an observation that
  names `capability_unsupported` and the unchanged project. The matrix hash changes.
- `faultinject_proof.refused` calls the cell's tool on the ready lane System (with the inert
  arguments for `faultinject.set`) and requires `configuration_error`, `retryable` false and `data` equal to
  `REMOTE_REFUSAL` on its four keys, with the project state unchanged.
- The system carrier's `_refused` scenario provisions the provider-lane representative in a fresh
  project through `on_lane_system` and runs `refused` as the body.
- Three `functional` mapping rows.

### Failure model

1. Actors and deployments: an operator who runs the `live_stack` tier on a native x86_64 or
   ppc64le host, with the installed local authority lane in fixture mode for the stranded cell
   and an optional separate remote-libvirt provider host; the ordinary CI suite, which only
   collects these nodes and runs their unit tests.
2. Invariants and assets: evidence identity (a record names the cell of the architecture that
   ran); no failed or blocked run becomes a skip or a success; the lane's daemons end as they
   began; existing x86_64 cells keep their assertions and outcomes, except the 12 x86_64 remote
   faultinject functional cells (*Contract correction*) and the foreign-architecture skip of
   Scope 5, under which a remote cell on a provider of another architecture writes no record;
   the x86_64 stranded and remote faultinject cells become mapped through the shared scenario
   ids.
3. Accepted failure classes:
   - A strand cell that fails before `settled` leaves a stranded System on the lane. The frame's
     cleanup then fails, either because its job drain times out on a `running` exhausted boot
     job or because the activation guard refuses the teardown, and the cell fails with both
     errors. The operator recovers the lane with the stranded-activation runbook.
   - The strand takes up to the boot job's three lease periods (5 minutes each), so the cell is
     slow; `STRAND_DEADLINE_S` bounds it.
   - If the authority refuses the un-moved System in a way that never strands the activation,
     the cell fails at step 4.2: that is a product or lane finding, reported, not hidden.
   - Local cells on a ppc64le host stop `blocked` while `LANE_IMAGES` names no ppc64le image,
     and remote ppc64le cells stop `blocked` while no ppc64le remote representative exists
     (owner #3860).
   - The strand premise (an un-moved System on a `relocated_authority_instance` Resource
     strands; ADR-0752 Consequences) has not run live in this change: no fixture-mode lane is
     available to it. The PR reports the cell as not run.
4. Covered elsewhere: the remote live runs (#3849); the local POWER runs (#3848); release
   enforcement (#2819); product defects found by the runs (one issue each); the contract of the
   remote functional stranded cells (#3859); ppc64le lane images (#3860).

## Success

- `just coverage-check` passes; the 48 remote faultinject rejection cells, the 12 remote
  faultinject refusal cells and the 32 stranded cells of ppc64le carry a `node_id`.
- The 24 remote faultinject functional cells (both architectures) are provider refusals in the
  contract; `images.publish` keeps its admission refusal.
- On either host architecture the system node collects the 120 remote faultinject cells of both
  architectures; the break-glass node collects the stranded local cells of the host
  architecture and the 32 stranded remote cells of both architectures. A unit test pins both
  counts.
- The remote functional stranded cell records `blocked` with the ADR-0816 reason on a provider
  of its architecture or with no provider.
- The strand arm passes its unit tests with faked HTTP and lane reads, and refuses each
  wrong answer named in item 4, except a teardown that never reaches `torn_down`, which
  `await_system_state` reports on its own.

## Validation

| Contract | Mode | Evidence |
|---|---|---|
| remote faultinject provider refusal in the contract | focused-test | `tests/scripts/test_coverage_contract.py` (`test_remote_faultinject_functional_cells_are_provider_refusals`, publish admission refusal); `tests/integration/live_stack/test_tool_cells.py` (provider-guest binding) |
| remote faultinject refusal proof | focused-test | `tests/integration/live_stack/test_faultinject_proof.py` (`refused`) |
| stranded rejection arguments | focused-test | `tests/integration/live_stack/test_stranded_activation.py` (`rejection_args`) |
| remote functional stranded blocked | focused-test | same file (`require_local`) |
| carrier selection | focused-test | `tests/integration/live_stack/test_tool_cell_carriers.py`: `pytest --collect-only` of both carriers in a subprocess; the remote-libvirt ids only, so the counts do not depend on the host |
| carrier routing and `skip_foreign_provider` call order | focused-test | same file: reads the carrier source with `ast` (no import, so `tests/test_test_module_dependencies.py` holds); pins the remote guard before `run_tool_cell`, the `unsupported` route to `_refused`, and `require_local` before a stranded functional cell runs |
| carrier arguments, arms and `relocate` choice | task-test-not-applicable | they run only inside a live scenario (`lane_target`, `run_authority_cell`); the tool's answer to them is observable only on a live stack, and a source pin would assert code text, not behavior |
| `run_authority_cell` passes `relocate` | focused-test | `tests/integration/live_stack/test_authority_cells.py` |
| frame without relocation, guard, Investigations without a fixture | focused-test | `tests/integration/live_stack/test_authority_lane.py` |
| strand arm sequence and refusals, settled answer for another System | focused-test | `tests/integration/live_stack/test_stranded_activation.py` |
| mapping | focused-test | `just coverage-check`; `tests/scripts/test_coverage_contract.py` |
| live behavior | task-test-not-applicable | needs the fixture-mode authority lane and a provider host; not run in this change |
| runbook text | task-test-not-applicable | prose; `just docs-check` covers links |
