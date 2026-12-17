# Plan: remote faultinject and stranded-activation POWER tool cells (#3846)

Spec: [design](../specs/2026-12-16-remote-faultinject-stranded-cells-design.md).

Goal: map the 92 ppc64le remote `faultinject.*` and `ops.recover_stranded_activation` tool cells
to live-stack nodes that prove their assertion, with the approved contract correction of the 24
remote faultinject functional cells.

Architecture: the system and break-glass carriers (collected test modules) select and run the
cells; the selection and proof rules live in support modules under
`tests/integration/live_stack/`, because a collected test module must not be imported by another
test (`tests/test_test_module_dependencies.py`). The coverage contract
(`scripts/coverage_campaign/contract.py`) classes the cells; `obligations.toml` maps them.

Tech stack: Python 3.14, pytest, `uv`; no new dependency.

Branch `feat/remote-faultinject-stranded-cells-3846`, base `main` (fork point
`a447f0aee0ee8f11be0b3d20e2b92372c4149474`).

Expected implementation size: 1150–1200 changed lines (M) — the 1090 lines built at `e235820bf`
plus about 60–110 lines of new tests and doc citations in this pass. The overrun against the
250-line denominator is the unit tests of the strand arm and the frame (about 600 lines).

## Global Constraints

- Guardrails: `just lint`, `just type`, `just coverage-check`, `just docs-check`, focused pytest.
  On macOS put Homebrew bash and GNU tools first on `PATH`.
- No test imports a collected test module (`tests/test_test_module_dependencies.py`).
- `images.publish` (ADR-0759) keeps its server-only admission refusal.
- No product code under `src/` changes. No ADR, no migration.
- Cite #3859 where code or docs name the blocked remote functional stranded cells, and #3860
  where they name the missing ppc64le lane images.
- Focused command prefix: `uv run pytest -q -p no:randomly -p no:cacheprovider`.

## File map

| File | Owns | Change |
|---|---|---|
| `tests/integration/live_stack/authority_lane.py` | the authority System frame | `relocate`, `_worker_owned`, `_require_no_preparing`, Investigations without a fixture |
| `tests/integration/live_stack/authority_cells.py` | authority cell framing | passes `relocate` |
| `tests/integration/live_stack/stranded_activation.py` (new) | the strand arm and stranded cell rules | all |
| `tests/integration/live_stack/faultinject_proof.py` | faultinject proofs | `REMOTE_REFUSAL`, `refused` |
| `tests/integration/test_system_tool_cells_live.py` | system carrier | remote faultinject selection, `_refused` scenario |
| `tests/integration/test_breakglass_tool_cells_live.py` | break-glass carrier | stranded tool, arms, selection |
| `scripts/coverage_campaign/contract.py` | coverage contract | `_PROVIDER_REFUSALS`, `_refused`, `_provider_refusal` |
| `scripts/coverage_campaign/obligations.toml` | mapping | 23 rows |
| `tests/integration/live_stack/test_carrier_provider_skip.py` (new) | carrier call order | all |
| unit tests beside each module; `tests/scripts/test_coverage_contract.py` | proofs | see tasks |
| `docs/operating/runbooks/live-testing.md`, `remote-live-stack.md` | runbooks | cell notes, #3859/#3860 |

No ownership move: each helper stays in its module.

## Task 1 — frame without relocation

Built in `dbd1c8933`; this pass adds two tests. Files:
`tests/integration/live_stack/authority_lane.py`, `authority_cells.py`,
`test_authority_lane.py`, `test_authority_cells.py`.

Interfaces (as built):

- `on_authority_system(run, base_url, issuer, db_url, *, project, body, relocate: bool = True)`
- `run_authority_cell(run, base_url, issuer, db_url, body, *, project, relocate: bool = True)`
- `_worker_owned(system_id: str) -> str` (libvirt domain type); `_relocate(frame, config,
  running) -> str`; `async _require_no_preparing(db_url: str, system_id: str) -> None`;
  constants `STRANDED_PROVENANCE`, `UNSETTLED_TEARDOWN`.
- `_cleanup`: closes Investigations whenever `frame.ledger` is set; with `relocate=False` it
  calls `_require_no_preparing` before `systems.teardown`, which raises `UNSETTLED_TEARDOWN`
  when any activation of the System is `preparing` (not only the latest one).

Verification:

- C1 `run_authority_cell` passes `relocate` through. Mode: focused-test.
  `test_authority_cells.py::test_an_unmoved_cell_frames_its_system_without_relocation` (new).
  Red: drop `relocate=relocate` from the `on_authority_system` call; the fake frame records
  `frame:p` instead of `frame:p:unmoved`. Green:
  `uv run pytest -q -p no:randomly -p no:cacheprovider tests/integration/live_stack/test_authority_cells.py`.
- C2 `on_authority_system` builds the frame with `relocate`. Mode: focused-test.
  `test_authority_lane.py -k unmoved`. Red: `_Frame(..., relocate=True)`.
- C3 the un-moved frame requires the domain on the worker alone, takes the accelerator from the
  worker domain type and records `STRANDED_PROVENANCE`. Mode: focused-test.
  `test_authority_lane.py -k "unmoved_frame_refuses or unmoved_frame_leaves"`. Red: each
  assertion of `_worker_owned` weakened, the type fixed to `"qemu"`, or `FIXTURE_PROVENANCE`.
- C4 cleanup closes Investigations when a ledger exists without a fixture. Mode: focused-test.
  `test_authority_lane.py::test_unmoved_cleanup_closes_the_ledger_investigations` (new).
  Red: restore `if frame.fixture is not None and frame.ledger is not None:` before
  `_close_investigations`; `investigations.close` is not called.
- C5 the un-moved cleanup refuses a teardown while any activation is `preparing`.
  Mode: focused-test. `test_authority_lane.py -k "unmoved or require_no_preparing"`. Red:
  skip the guard, ignore the count, or query another state.

Steps:

1. Add to `tests/integration/live_stack/test_authority_cells.py` after
   `test_a_runnable_cell_frames_its_body_with_the_bound_fixture`:

   ```python
   def test_an_unmoved_cell_frames_its_system_without_relocation(
       tmp_path: Path, monkeypatch: pytest.MonkeyPatch
   ) -> None:
       calls: list[str] = []
       _fake_lanes(monkeypatch, calls)
       run = CellRun(_cell("ops.force_release", "local-libvirt"), EvidenceWriter(tmp_path))

       async def body(_system: AuthoritySystem, _tree: Path, _manifest: object) -> dict[str, object]:
           return {"effect": True}

       asyncio.run(
           authority_cells.run_authority_cell(
               run, "url", cast(Any, None), "db", body, project="p", relocate=False
           )
       )
       assert calls == ["fixture", "frame:p:unmoved", "effect:['effect']"]
   ```

2. Add to `tests/integration/live_stack/test_authority_lane.py` after
   `test_unmoved_frame_leaves_the_system_on_the_worker`:

   ```python
   def test_unmoved_cleanup_closes_the_ledger_investigations(
       monkeypatch: pytest.MonkeyPatch, tmp_path: Path
   ) -> None:
       calls = _unmoved(monkeypatch, tmp_path)

       async def body(system: authority_lane.AuthoritySystem) -> dict[str, object]:
           system.ledger.record(authority_lane.OwnedResource(kind="investigation", identity="inv"))
           return {"observed": True}

       _unmoved_frame(_run(tmp_path), body)
       order = ["investigations.get", "investigations.close", "systems.teardown"]
       assert [c for c in calls if c in set(order)] == order
   ```

3. Run the green command of C1 and `uv run pytest -q -p no:randomly -p no:cacheprovider
   tests/integration/live_stack/test_authority_lane.py`; expect every test passed.
4. Apply each red break above, run the same command, expect one failure, restore the bytes.
5. Commit `test: cover the unmoved frame pass-through and cleanup`.

## Task 2 — strand arm

Built in `32fd018f4`; this pass adds one test. Files:
`tests/integration/live_stack/stranded_activation.py`, `test_stranded_activation.py`.

Interfaces (as built): `TOOL`, `ID_KEY`, `REASON`, `REMOTE_BLOCKED`, `STRAND_DEADLINE_S`
(1800.0), `SETTLE_DEADLINE_S` (900.0), `POLL_S` (15.0);
`await_exhausted(db_url, job_id, *, deadline_s=STRAND_DEADLINE_S, clock=time.monotonic,
pause=_pause)`; `settle(call, activation_id, *, deadline_s=SETTLE_DEADLINE_S, clock, pause)
-> tuple[ToolResponse, dict[str, int]]`, which repeats `settle` while the reason is
`observation_pending` or `job_live` and calls `observe` again after a `job_live`;
`recovered(system, db_url, call, *, kernel_tree) -> dict[str, object]`.

Verification:

- C6 `await_exhausted` keeps migration 0198's attempt clause and stops at its deadline.
  Mode: focused-test. `test_stranded_activation.py -k await_exhausted`. Red: drop
  `attempt >= max_attempts`, or scale the deadline.
- C7 `settle`: waits through `observation_pending` and `job_live`, observes again on
  `job_live`, requires `observation_requested`, refuses another reason, stops at its deadline.
  Mode: focused-test. `test_stranded_activation.py -k "job_live or observe-refused or
  settle-refused or settle_stops"`. Red: each clause removed.
- C8 `recovered`: requires `preparing`, the worker's domain alone, release fenced, a settled
  answer for this System, `abandoned`, `ops.force_teardown`, no domain and no disk after
  teardown. Mode: focused-test. `test_stranded_activation.py`. The settled-System clause uses
  the new case `settled-another-system`. Red: `assert True or (settled.data or {}).get(
  "system_id") == system_id`.

Steps:

1. In `tests/integration/live_stack/test_stranded_activation.py`, add a field to `_Lab` after
   `torn_down: bool = False`:

   ```python
       settled_system: str = _SYSTEM
   ```

   and in `_Lab.call` replace `settled.data["system_id"] = _SYSTEM` with
   `settled.data["system_id"] = self.settled_system`.
2. Add the case `(_Lab(settled_system=_OTHER), "settled another System")` with the id
   `"settled-another-system"` to `test_each_wrong_answer_fails_the_cell`, after
   `settle-refused`, and the module constant `_OTHER = "aaaaaaaa-2222-4333-8444-555555555555"`
   beside `_SYSTEM`.
3. Run `uv run pytest -q -p no:randomly -p no:cacheprovider
   tests/integration/live_stack/test_stranded_activation.py`; expect every test passed.
4. Apply the C8 settled-System break; expect `settled-another-system` to fail; restore.
5. Commit `test: refuse a settled answer for another System`.

## Task 3 — carriers and selection

Built in `737ed5bd3` and `1cf00cb6d`; this pass adds the call-order test and the #3859
citation. Files: `tests/integration/test_breakglass_tool_cells_live.py`,
`tests/integration/test_system_tool_cells_live.py`, `stranded_activation.py`
(`rejection_args`, `require_local`), new `test_carrier_provider_skip.py`.

Interfaces (as built): `rejection_args(activation_id: str) -> dict[str, object]`;
`require_local(cell: Cell) -> None` (raises `ScenarioStop(Outcome.BLOCKED, REMOTE_BLOCKED)`);
each carrier's test function is `if cell.provider == <remote>: skip_foreign_provider(cell)`
then `run_tool_cell(cell, _scenario)`.

Verification:

- C9 stranded rejection arguments observe the named activation. Mode: focused-test.
  `test_stranded_activation.py -k rejection_args`. Red: `"step": "settle"`.
- C10 `require_local` blocks every remote cell. Mode: focused-test.
  `test_stranded_activation.py -k require_local`. Red: invert the provider test.
- W1 break-glass selection: every remote stranded cell of both architectures. Mode:
  focused-test. `uv run pytest --collect-only -q -m live_stack -p no:cacheprovider
  tests/integration/test_breakglass_tool_cells_live.py`; expect 32 ids containing
  `remote-libvirt` and `ops.recover_stranded_activation`, 16 of them `ppc64le`. Red: drop
  `c.operation == _STRANDED or`; the 16 `ppc64le` ids go.
- W2 system selection: every remote faultinject cell of both architectures. Mode:
  focused-test. `uv run pytest --collect-only -q -m live_stack -p no:cacheprovider
  tests/integration/test_system_tool_cells_live.py`; expect 120 ids containing
  `remote-libvirt` and `faultinject`, 60 of them `ppc64le`. Red: drop `c.operation in _FAULTS or`;
  the 60 `ppc64le` ids go.
- W3 both carriers call `skip_foreign_provider(cell)` under the remote guard before
  `run_tool_cell`. Mode: focused-test.
  `test_carrier_provider_skip.py` (new); it reads the carrier source with `ast` and imports
  nothing from it. Red: move `run_tool_cell(cell, _scenario)` above the guard in one carrier.
- W4 the break-glass arms, `_args` case, `relocate=False` choice, the remote functional stop
  and the `activation_id` validation key; the system carrier's routing of an `unsupported` cell
  to `_refused`. Mode: task-test-not-applicable. Surface: private functions of collected test
  modules, which no other test may import; their only executable observation is a live run on
  the fixture-mode authority lane or a provider host, which this change does not have.

Steps:

1. Create `tests/integration/live_stack/test_carrier_provider_skip.py`:

   ```python
   """The live tool-cell carriers skip a foreign provider before they run a cell (#3846).

   The carriers are collected test modules, which no test may import
   (``tests/test_test_module_dependencies.py``), so this reads their source.
   """

   from __future__ import annotations

   import ast
   from pathlib import Path

   import pytest

   _INTEGRATION = Path(__file__).resolve().parents[1]
   _CARRIERS = {
       "test_breakglass_tool_cells_live.py": ("test_breakglass_tool_cell", "_REMOTE"),
       "test_system_tool_cells_live.py": ("test_system_tool_cell", "'remote-libvirt'"),
   }


   def _body(carrier: str, name: str) -> list[ast.stmt]:
       path = _INTEGRATION / carrier
       tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
       function = next(
           node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name
       )
       return function.body


   @pytest.mark.parametrize("carrier", sorted(_CARRIERS))
   def test_a_remote_cell_skips_a_foreign_provider_before_it_runs(carrier: str) -> None:
       name, remote = _CARRIERS[carrier]
       _docstring, guard, run = _body(carrier, name)
       assert isinstance(guard, ast.If) and not guard.orelse
       assert ast.unparse(guard.test) == f"cell.provider == {remote}"
       assert [ast.unparse(statement) for statement in guard.body] == [
           "skip_foreign_provider(cell)"
       ]
       assert ast.unparse(run) == "run_tool_cell(cell, _scenario)"
   ```

2. In `stranded_activation.py`, extend the comment above `REMOTE_BLOCKED` to name #3859 as the
   owner of the remote functional cells' contract question.
3. Run `uv run pytest -q -p no:randomly -p no:cacheprovider
   tests/integration/live_stack/test_carrier_provider_skip.py
   tests/test_test_module_dependencies.py`; expect 3 passed.
4. Apply the W3 break; expect one failure; restore.
5. Commit `test: pin the provider skip before each remote cell`.

## Task 4 — mapping and docs

Built in `280adb39d`, `8959e52f9`, `1ab50b0d4`, `0f8ab505c`, `feeedee64`; this pass adds the
#3859 and #3860 citations. Files: `scripts/coverage_campaign/obligations.toml`,
`tests/scripts/test_coverage_contract.py`, `docs/operating/runbooks/live-testing.md`,
`docs/operating/runbooks/remote-live-stack.md`.

Verification:

- C12 the 8 stranded rows, the 12 remote faultinject rejection rows and the 3 remote
  faultinject functional rows map to their nodes. Mode: focused-test.
  `uv run pytest -q -p no:randomly -p no:cacheprovider tests/scripts/test_coverage_contract.py`
  and `just coverage-check`. Red: remove one row of each kind.
- Runbook text. Mode: task-test-not-applicable. Surface: prose in two runbooks; no executable
  consumer reads it, and `just docs-check` covers only its links.

Steps:

1. In `live-testing.md`, append `(#3859)` to the sentence that says the remote functional
   stranded cell stops `blocked`, and `(#3860)` to the sentence that says a ppc64le remote cell
   stops `blocked` while the lane has no ppc64le remote image. Do the same in
   `remote-live-stack.md` §8.
2. Run `just docs-check`; expect exit 0.
3. Commit `docs: name the owners of the blocked POWER cells`.

## Task 5 — contract correction (approved 2026-12-17)

Built in `273d9d345`, `1cf00cb6d`, `29aa2e617`. Files: `scripts/coverage_campaign/contract.py`,
`tests/integration/live_stack/faultinject_proof.py`, `test_faultinject_proof.py`,
`test_tool_cells.py`, `tests/scripts/test_coverage_contract.py`.

Interfaces (as built): `_PROVIDER_REFUSALS: dict[tuple[str, str], str]`;
`_refused(cell: Cell) -> Cell`; `_provider_refusal(cell: Cell, rule: str) -> Cell`;
`faultinject_proof.REMOTE_REFUSAL`; `async faultinject_proof.refused(caller, token, tool,
snapshot, guest) -> dict[str, object]`.

Verification:

- P1 the 24 remote faultinject functional cells are provider refusals that observe a guest.
  Mode: focused-test. `test_coverage_contract.py -k provider_refusals`. Red: map the
  faultinject keys back through `_admission_refusal`.
- P2 `images.publish` keeps its server-only admission refusal. Mode: focused-test.
  `test_coverage_contract.py -k admission_refusals`. Red: move its key into
  `_PROVIDER_REFUSALS`.
- P3 the refusal cell binds the provider host and the remote representative. Mode:
  focused-test. `test_tool_cells.py -k refusals_bind_the_provider_guest`. Red: classify the
  cell through `_admission_refusal`.
- P4 `refused` requires `configuration_error`, `retryable` false, the four `REMOTE_REFUSAL`
  keys, the inert `faultinject.set` arguments and an unchanged project. Mode: focused-test.
  `test_faultinject_proof.py -k refused`. Red: each assertion weakened.

Steps: none in this pass beyond the verification above.
