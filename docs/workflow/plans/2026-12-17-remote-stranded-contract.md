# Remove the remote stranded functional cells: plan (#3859)

Goal: the contract has no remote-libvirt functional `ops.recover_stranded_activation` cell
(spec `docs/workflow/specs/2026-12-17-remote-stranded-contract-design.md`).
Architecture: one reviewed rule in the contract generator, the matching mapping removal, and
removal of the carrier code that served only those cells. Stack: Python 3.14, uv, pytest.

Expected implementation size: 60–90 changed lines (S) — the file map below, about half of it
deletions.

Global Constraints: no change under `src/`; no ADR or migration; `just lint`, `just type` and
focused tests only (campaign rule); Conventional Commits.

| File | Change |
|---|---|
| `scripts/coverage_campaign/contract.py` | add `_LOCAL_ONLY_FUNCTIONAL` and `_carries_functional` |
| `scripts/coverage_campaign/obligations.toml` | drop the remote functional stranded mapping |
| `tests/scripts/test_coverage_contract.py` | new rule test; stranded total 64 → 56 |
| `tests/integration/test_breakglass_tool_cells_live.py` | drop the `require_local` call and its docstring clause |
| `tests/integration/live_stack/stranded_activation.py` | drop `REMOTE_BLOCKED`, `require_local` and unused imports |
| `tests/integration/live_stack/test_stranded_activation.py` | drop the `require_local` test and unused imports |
| `tests/integration/live_stack/test_tool_cell_carriers.py` | breakglass remote total 32 → 24; drop the block test |
| `docs/operating/runbooks/live-testing.md`, `remote-live-stack.md` | describe the new contract |

## Task 1: the contract rule and the carrier

Verification:
- Contract rule removes exactly the 8 cells. Mode: focused-test.
  `tests/scripts/test_coverage_contract.py::test_only_the_remote_stranded_functional_cells_leave_the_contract`.
  Red: change `_carries_functional` to drop the tool on every provider (the local functional cells
  also leave), or empty the set (the 8 cells come back). Green:
  `uv run python -m pytest tests/scripts/test_coverage_contract.py -q -n 4`.
- Carrier collection. Mode: focused-test.
  `tests/integration/live_stack/test_tool_cell_carriers.py -k collects`. Red: before the contract
  change, 32 ids. Green: `uv run python -m pytest tests/integration/live_stack/test_tool_cell_carriers.py tests/integration/live_stack/test_stranded_activation.py -q -n 4`.
- Runbook text. Mode: task-test-not-applicable: prose that no executable consumer reads.

Steps:
1. Add the test to `tests/scripts/test_coverage_contract.py`:

```python
def test_only_the_remote_stranded_functional_cells_leave_the_contract(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0816 gives remote-libvirt no stranded shape (#3859): the rule removes exactly the 8
    # remote functional cells, and every other cell is unchanged, rejection cells included.
    ruled = set(build_contract(inventory=inventory).cells)
    monkeypatch.setattr(contract, "_LOCAL_ONLY_FUNCTIONAL", frozenset())
    mapping = load_mapping().model_copy(deep=True)
    scenario = "tool/remote-libvirt/ops.recover_stranded_activation/default/functional"
    mapping.implementations[scenario] = _BREAKGLASS_NODE
    unruled = set(build_contract(mapping=mapping, inventory=inventory).cells)
    removed = unruled - ruled
    assert ruled < unruled
    assert len(removed) == 8
    assert {(c.operation, c.provider, c.kind) for c in removed} == {
        ("ops.recover_stranded_activation", "remote-libvirt", "functional")
    }
```

2. Run it; expect `AttributeError` for the missing `_LOCAL_ONLY_FUNCTIONAL`.
3. In `contract.py`, after `_PROVIDER_REFUSALS`, add:

```python
# Tools whose functional cell exists on local-libvirt alone: ADR-0816 gives no other provider the
# stranded observation, and a remote System never reaches the stranded shape (#3859).
_LOCAL_ONLY_FUNCTIONAL = frozenset({"ops.recover_stranded_activation"})
```

   Add, after `_refused`:

```python
def _carries_functional(cell: Cell, *, observes_guest: bool) -> bool:
    """Whether the contract requires ``cell``, the functional cell of its lane."""
    if observes_guest and cell.guest_arch is None:
        return False
    return cell.operation not in _LOCAL_ONLY_FUNCTIONAL or cell.provider == "local-libvirt"
```

   In `_tool_cells`, replace `if not (observes_guest and arch is None):` with
   `if _carries_functional(cell, observes_guest=observes_guest):`.
4. Delete the `tool/remote-libvirt/ops.recover_stranded_activation/default/functional` line from
   `obligations.toml`.
5. In `test_coverage_contract.py`, change the stranded total `64` to `56` and its comment to
   "Both providers and arches (#3846); remote-libvirt has rejection cells only (ADR-0816, #3859)."
6. Remove `stranded_activation.require_local` and its `if` from `_scenario`. Replace the docstring
   clause "its remote functional cell stops ``blocked``, as the recovery is local-libvirt only"
   with "the contract has no remote functional cell for it, as the recovery is local-libvirt only".
7. Delete `REMOTE_BLOCKED`, its comment, `require_local`, and the now unused `Cell` and
   `Outcome` imports from `stranded_activation.py`. Keep `ScenarioStop` only if still used.
8. Delete `test_require_local_blocks_every_remote_functional_cell` and its unused imports from
   `test_stranded_activation.py`. In `test_tool_cell_carriers.py`, change `32` to `24` and delete
   `test_the_breakglass_carrier_blocks_a_remote_stranded_cell_first`.
9. Update the two runbook sentences that name #3859, and the demo-up count paragraph of
   `live-testing.md`: 84 → 82 cells per configuration, 16 → 14 blocked, 16 → 14 x86_64 stranded
   cells, 168 → 164 x86_64 cells and 32 → 28 blocked. Recompute each number from
   `build_contract()` before writing it. Leave the historical "Last run" records unchanged.
10. Run the green commands, `just lint` and `just type`; commit.

Acceptance: the steps' green commands pass; `build_contract()` gives 6,999 cells, #2818 2,630,
#3552 28; the PR states the old and new matrix hash.
