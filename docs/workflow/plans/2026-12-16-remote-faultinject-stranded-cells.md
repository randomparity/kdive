# Plan: remote faultinject and stranded-activation POWER tool cells (#3846)

Spec: [design](../specs/2026-12-16-remote-faultinject-stranded-cells-design.md).
Branch `feat/remote-faultinject-stranded-cells-3846`, base `main`. Guardrails: `just lint`,
`just type`, `just test-changed`, `just coverage-check`.
Size estimate: about 450 changed lines (about 200 production test-helper lines, 200 unit-test
lines, 50 lines of mapping and docs) against the 250-line design denominator. The overrun is
the unit tests the strand arm needs.

## Task 1 — frame without relocation

Files: `tests/integration/live_stack/authority_lane.py`,
`tests/integration/live_stack/authority_cells.py`,
`tests/integration/live_stack/test_authority_lane.py`.

- Add keyword `relocate: bool = True` to `on_authority_system` and pass it to
  `_create_and_run`; `run_authority_cell` passes it through.
- Split `_create_and_run`: after the System is `ready` and its root provenance is checked,
  `relocate=True` keeps today's move, probes and verification; `relocate=False` calls a new
  `_require_worker_owned(system_id)` that requires the domain on the worker's daemon and
  absent from `authority_inventory(system_id)`, and records the accelerator from the worker
  domain's type. Both build the `NativeAuthorityConfig` and ledger; only `relocate=True` sets
  `frame.fixture`. The record names `STRANDED_PROVENANCE` instead of `FIXTURE_PROVENANCE`.
- `_cleanup`: close Investigations whenever `frame.ledger` is set; in the un-moved branch,
  refuse `systems.teardown` while the latest activation is `preparing` and unsettled, naming
  the runbook.
- Tests: the un-moved branch never runs the fixture script and fails when the domain is on the
  authority's daemon or missing from the worker's; cleanup closes the ledger's Investigations
  with no fixture.

## Task 2 — strand arm

Files: new `tests/integration/live_stack/stranded_activation.py`, new
`tests/integration/live_stack/test_stranded_activation.py`.

- `REMOTE_BLOCKED`, `STRAND_DEADLINE_S`, `TOOL = "ops.recover_stranded_activation"`.
- `await_exhausted(db_url, job_id, *, deadline_s, poll_s, clock, sleep)`: polls an SQL
  predicate with migration 0198's clauses on the database clock; the local clock bounds only
  the deadline.
- `settle(call, activation_id, *, deadline_s, poll_s, clock, sleep)`: one `observe`, then
  `settle` while `observation_pending`.
- `recovered(system, db_url, call, *, kernel_tree)`: the sequence in spec item 4, returning the
  effect observation. Database and daemon reads go through small module functions that tests
  replace.
- Tests: the happy sequence; `observe` not `observation_requested`; a refusal other than
  `observation_pending`; the deadline; a strand that never reaches `preparing`; release not
  denied; a domain left on the worker's daemon after teardown; a disk left; a domain on the
  authority's daemon.

## Task 3 — carriers and selection

Files: `tests/integration/test_breakglass_tool_cells_live.py`,
`tests/integration/test_system_tool_cells_live.py`, `faultinject_proof.py` (`TOOLS`; the
pending correction replaces `remote_bound` with `refused`) and `stranded_activation.py` (`rejection_args`, `require_local`), with their
tests. A collected test module must not be imported by another test, so the selection rules
live in the support modules.

- Break-glass: add the tool to `TOOLS`, its `_ARMS` entry, `_args` case, `relocate` choice,
  the remote functional `blocked` stop, the `activation_id` validation key, `_cells()` remote
  selection, and `skip_foreign_provider` for remote cells in the test function.
- System: collect remote faultinject rejection cells of both architectures;
  `skip_foreign_provider` for remote cells.
- Tests: collection on a faked x86_64 and ppc64le host; stranded rejection arguments per
  boundary; the remote functional stop; the skip call.

## Task 4 — mapping and docs

Files: `scripts/coverage_campaign/obligations.toml`, `tests/scripts/test_coverage_contract.py`,
`docs/operating/runbooks/live-testing.md`, `docs/operating/runbooks/remote-live-stack.md`.

- 12 faultinject rejection rows and 8 stranded rows; contract test counts and node sets.
- Runbook notes for the new cells, the strand arm, its lane prerequisites and its slow path.

## Task 5 — pending contract correction (held for the operator)

Built last, as separate commits, per the campaign lead's DECISION; not handed off until the
operator answers.

Separate final commits: `contract.py` correction and its contract test; the refusal proof in
`test_system_tool_cells_live.py` and its unit test; the three functional mapping rows.
