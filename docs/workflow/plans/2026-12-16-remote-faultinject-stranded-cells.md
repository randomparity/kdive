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

Expected implementation size: 1200–1300 changed lines (M) — the 1090 lines built at `e235820bf`
plus about 120–200 lines of new tests and doc edits in this pass. The overrun against the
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
| `tests/integration/live_stack/test_tool_cell_carriers.py` (new) | carrier selection, routing, call order | all |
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
  the new case `settled-another-system`; the post-teardown authority clause uses the new case
  `authority-domain-left`. Red: `assert True or (settled.data or {}).get("system_id") ==
  system_id`, and `assert held["worker"] is False` in place of the post-teardown `held`
  comparison.

Steps:

1. In `tests/integration/live_stack/test_stranded_activation.py`, add the module constant
   `_OTHER = "aaaaaaaa-2222-4333-8444-555555555555"` beside `_SYSTEM`. In `_Lab`, replace
   `authority: bool = False` with

   ```python
       authority: dict[bool, bool] = field(default_factory=lambda: {False: False, True: False})
   ```

   and add after `torn_down: bool = False`:

   ```python
       settled_system: str = _SYSTEM
   ```

   In `_Lab.call`, replace `settled.data["system_id"] = _SYSTEM` with
   `settled.data["system_id"] = self.settled_system`.
2. In `_install`, delete the `inventory = AuthorityInventory(...)` line and set the
   `"authority_inventory"` patch to

   ```python
           "authority_inventory": lambda _id: AuthorityInventory(
               [], {}, cast(Any, object()) if lab.authority[lab.torn_down] else None
           ),
   ```

3. In `test_each_wrong_answer_fails_the_cell`, change the `authority-holds-domain` case to
   `_Lab(authority={False: True, True: True})`, and add, with their ids:
   `(_Lab(settled_system=_OTHER), "settled another System")` as `settled-another-system` after
   `settle-refused`, and `(_Lab(authority={False: False, True: True}), "domain left after
   teardown")` as `authority-domain-left` after `worker-domain-left`.
4. Run `uv run pytest -q -p no:randomly -p no:cacheprovider
   tests/integration/live_stack/test_stranded_activation.py`; expect every test passed.
5. Apply each C8 break of this task; expect its new case to fail; restore.
6. Commit `test: refuse a wrong System and a left authority domain`.

## Task 3 — carriers and selection

Built in `737ed5bd3` and `1cf00cb6d`; this pass adds `test_tool_cell_carriers.py` and the
#3859 citation. Files: `tests/integration/test_breakglass_tool_cells_live.py`,
`tests/integration/test_system_tool_cells_live.py`, `stranded_activation.py`
(`rejection_args`, `require_local`), new `tests/integration/live_stack/test_tool_cell_carriers.py`.
The carriers are collected test modules, so the new test runs their collection in a subprocess
and reads their source with `ast`; it imports neither.

Verification:

- C9 stranded rejection arguments observe the named activation. Mode: focused-test.
  `test_stranded_activation.py -k rejection_args`. Red: `"step": "settle"`.
- C10 `require_local` blocks every remote cell. Mode: focused-test.
  `test_stranded_activation.py -k require_local`. Red: invert the provider test.
- W1 selection: the system carrier collects 120 remote faultinject cells (60 `ppc64le`) and the
  break-glass carrier 32 remote stranded cells (16 `ppc64le`). Mode: focused-test.
  `test_tool_cell_carriers.py -k collects`. Red: drop `c.operation in _FAULTS or` from the
  system carrier's `_cells()`, or `c.operation == _STRANDED or` from the break-glass one.
- W2 routing (order checks, not exact text): the system `_scenario` has its `unsupported`
  branch, which calls `_refused`, before the functional branch; the first statement of the
  break-glass functional branch calls `stranded_activation.require_local`. Mode: focused-test.
  `test_tool_cell_carriers.py -k "routes or blocks"`. Red: delete the `require_local` statement, or move the
  `unsupported` branch below the `functional` branch.
- W3 both carriers call `skip_foreign_provider(cell)` under the remote guard before
  `run_tool_cell`. Mode: focused-test. `test_tool_cell_carriers.py -k skips`. Red: move
  `run_tool_cell(cell, _scenario)` above the guard in one carrier.
- W4 the break-glass `_ARMS` entry, the `_args` case, the `activation_id` validation key and the
  `relocate` choice. Mode: task-test-not-applicable. Surface: code that runs only inside a live
  scenario (`lane_target`, `run_authority_cell`); the tool's answer to these arguments is
  observable only on a live stack, and a source pin would assert code text, not behavior.

Steps:

1. Create `tests/integration/live_stack/test_tool_cell_carriers.py`:

   ```python
   """The live tool-cell carriers select, route and skip their remote cells (#3846).

   The carriers are collected test modules, which no test may import
   (``tests/test_test_module_dependencies.py``), so this collects them in a subprocess and reads
   their source.
   """

   from __future__ import annotations

   import ast
   import os
   import subprocess
   import sys
   from pathlib import Path

   import pytest

   _ROOT = Path(__file__).resolve().parents[3]
   _INTEGRATION = _ROOT / "tests" / "integration"
   _SYSTEM = "test_system_tool_cells_live.py"
   _BREAKGLASS = "test_breakglass_tool_cells_live.py"
   # No live stack: tests/conftest.py probes KDIVE_STACK_BASE_URL at session start.
   _ENV = {k: v for k, v in os.environ.items() if k != "KDIVE_STACK_BASE_URL"} | {"PYTEST_ADDOPTS": ""}


   def _remote_ids(carrier: str) -> list[str]:
       result = subprocess.run(
           [
               sys.executable,
               "-m",
               "pytest",
               "--collect-only",
               "-q",
               "-m",
               "live_stack",
               "-p",
               "no:cacheprovider",
               str(_INTEGRATION / carrier),
           ],
           cwd=_ROOT,
           env=_ENV,
           capture_output=True,
           text=True,
           check=True,
       )
       return [line for line in result.stdout.splitlines() if "/remote-libvirt/" in line]


   def _function(carrier: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
       path = _INTEGRATION / carrier
       tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
       return next(
           node
           for node in tree.body
           if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
       )


   def _branch(body: list[ast.stmt], test: str) -> tuple[int, ast.If]:
       return next(
           (index, node)
           for index, node in enumerate(body)
           if isinstance(node, ast.If) and ast.unparse(node.test) == test
       )


   @pytest.mark.parametrize(
       ("carrier", "tool", "total"),
       [(_SYSTEM, "faultinject.", 120), (_BREAKGLASS, "ops.recover_stranded_activation", 32)],
   )
   def test_a_carrier_collects_the_remote_cells_of_both_architectures(
       carrier: str, tool: str, total: int
   ) -> None:
       ids = [i for i in _remote_ids(carrier) if f"[tool/{tool}" in i]
       assert len(ids) == total
       assert len([i for i in ids if "/ppc64le/" in i]) == total // 2


   @pytest.mark.parametrize(
       ("carrier", "test", "remote"),
       [
           (_BREAKGLASS, "test_breakglass_tool_cell", "_REMOTE"),
           (_SYSTEM, "test_system_tool_cell", "'remote-libvirt'"),
       ],
   )
   def test_a_remote_cell_skips_a_foreign_provider_before_it_runs(
       carrier: str, test: str, remote: str
   ) -> None:
       _docstring, guard, run = _function(carrier, test).body
       assert isinstance(guard, ast.If) and not guard.orelse
       assert ast.unparse(guard.test) == f"cell.provider == {remote}"
       assert [ast.unparse(node) for node in guard.body] == ["skip_foreign_provider(cell)"]
       assert ast.unparse(run) == "run_tool_cell(cell, _scenario)"


   def _calls(node: ast.AST) -> set[str]:
       return {ast.unparse(call.func) for call in ast.walk(node) if isinstance(call, ast.Call)}


   def test_the_system_carrier_routes_an_unsupported_cell_to_its_refusal() -> None:
       body = _function(_SYSTEM, "_scenario").body
       unsupported, refusal = _branch(body, "run.cell.kind == 'unsupported'")
       functional, _node = _branch(body, "run.cell.kind == 'functional'")
       assert unsupported < functional
       assert "_refused" in _calls(refusal)


   def test_the_breakglass_carrier_blocks_a_remote_stranded_cell_first() -> None:
       _index, functional = _branch(
           _function(_BREAKGLASS, "_scenario").body, "run.cell.kind == 'functional'"
       )
       stranded = functional.body[0]
       assert "stranded_activation.require_local" in _calls(stranded)
   ```

   Run `just format` before the commit; ruff reflows the long lines.
2. In `stranded_activation.py`, extend the comment above `REMOTE_BLOCKED` to name #3859 as the
   owner of the remote functional cells' contract question.
3. Run `uv run pytest -q -p no:randomly -p no:cacheprovider
   tests/integration/live_stack/test_tool_cell_carriers.py tests/test_test_module_dependencies.py`;
   expect every test passed.
4. Apply each W1-W3 break; expect its test to fail; restore.
5. Commit `test: pin the selection, routing and skip of the remote cells`.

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
- Matrix hash. Mode: focused-test. `uv run python -m scripts.coverage_campaign check` prints
  `Matrix: <sha256>`; record the head's value in the build evidence. Red: restore
  `scripts/coverage_campaign/contract.py` from `1ab50b0d4` (before the correction) in the working
  tree; the hash changes to that commit's value; restore the file.
- Runbook text. Mode: task-test-not-applicable. Surface: prose in two runbooks; no executable
  consumer reads it, and `just docs-check` covers only its links.

Steps:

1. In `live-testing.md`, append `(#3859)` to the sentence that says the remote functional
   stranded cell stops `blocked`, and `(#3860)` to the sentence that says a ppc64le remote cell
   stops `blocked` while the lane has no ppc64le remote image. Do the same in
   `remote-live-stack.md` §8. In the `faultinject.inspect` note of `live-testing.md`, delete
   "with no remote counterpart", which the next sentence contradicts.
2. Run `just docs-check`; expect exit 0.
3. Commit `docs: name the owners of the blocked POWER cells`.

## Task 5 — contract correction (approved 2026-12-17)

Built in `273d9d345`, `1cf00cb6d`, `29aa2e617`. Files: `scripts/coverage_campaign/contract.py`,
`tests/integration/live_stack/faultinject_proof.py`, `test_faultinject_proof.py`,
`test_tool_cells.py`, `tests/scripts/test_coverage_contract.py`.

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
