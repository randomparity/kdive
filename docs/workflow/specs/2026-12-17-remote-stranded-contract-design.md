# The stranded-activation recovery has no remote functional cell (#3859)

## Problem

The qualification contract requires 8 remote-libvirt functional cells of
`ops.recover_stranded_activation`: 4 x86_64 (#3552) and 4 ppc64le (#2818). ADR-0816 gives the
stranded observation to local-libvirt alone. The break-glass carrier stops these cells `blocked`
(#3846), so no release candidate can qualify.

A live test cannot reach the ADR-0816 refusal `stranded_observation_unsupported` on remote-libvirt:

- The refusal comes from the observation job (`jobs/handlers/external_boot/stranded.py`), which
  runs only for a `preparing` activation of a System with no authority binding
  (`services/external_boot/settlement.py`, `request_stranded_observation`).
- A remote-libvirt Resource with an authority route provisions an authority-owned System
  (`providers/system_authority/routing.py`), and only local-libvirt has the
  `relocated_authority_instance` fixture (ADR-0752). A remote System therefore never reaches the
  stranded shape. Without that shape, `observe` answers `not_found`, `authority_owned` or
  `not_preparing`.

`tests/jobs/handlers/external_boot/test_stranded.py::test_the_real_remote_runtime_refuses_by_name`
already proves the refusal by name on the real remote-libvirt runtime.

Operator decision A (2026-12-17): remove the 8 cells. Do not seed database state, and do not build
a remote fixture.

## Design

- `scripts/coverage_campaign/contract.py` gets `_LOCAL_ONLY_FUNCTIONAL =
  frozenset({"ops.recover_stranded_activation"})`. A comment beside it cites ADR-0816 and this
  issue. The new `_carries_functional(cell, *, observes_guest)` replaces the inline guard before
  `cells.append(_refused(cell))`. The function returns false for a guest-observing cell without a
  guest architecture (unchanged behavior). It also returns false for a cell of a
  `_LOCAL_ONLY_FUNCTIONAL` tool whose provider is not `local-libvirt`. The rejection cells come
  from a separate loop, which does not change.
- `obligations.toml` drops the mapping of
  `tool/remote-libvirt/ops.recover_stranded_activation/default/functional`. `build_contract`
  refuses a mapping that names an unknown scenario, so this removal is necessary.
- The carrier (`tests/integration/test_breakglass_tool_cells_live.py`) drops the
  `stranded_activation.require_local` call and its docstring clause. `stranded_activation.py`
  drops `REMOTE_BLOCKED`, `require_local` and their imports. `_cells()` does not change.
- The runbooks `live-testing.md` and `remote-live-stack.md` say that the contract has no remote
  functional cell for this tool (ADR-0816; #3859). The demo-up count paragraph of
  `live-testing.md` ("Break-glass provider tool cells") becomes 82 cells per configuration
  (14 blocked, 14 stranded) and `qualify` 136 of 164 with 28 blocked.

No ADR: the rule applies ADR-0816 and decision A, and it decides nothing new.

## Success

1. The contract has no remote-libvirt functional `ops.recover_stranded_activation` cell.
2. Compared with the same contract built without the rule, the cell set loses exactly the 8 cells
   of (that tool, remote-libvirt, functional), and every other cell is equal field for field.
   This covers the local functional cells and every rejection cell.
3. Totals on the repository inventory: 7,007 → 6,999 cells; #2818 2,634 → 2,630; #3552 32 → 28.
   The matrix hash changes from `2bc8c341…83c2`. The PR states both hashes.
4. The break-glass carrier collects 24 remote stranded cells (12 per architecture).

## Failure model

1. **Actors and deployments:** a release operator who builds the contract and qualifies results
   with `scripts/coverage_campaign`; the campaign lead who runs the live carriers on the local and
   remote lanes.
2. **Invariants and assets at stake:** the published qualification matrix. A rule that drops a
   cell other than the 8 named cells would silently lower the bar for a release.
3. **Accepted failure classes:**
   - Results recorded for the old matrix no longer apply. The matrix hash makes this visible, and
     the issue accepts it.
   - A future product change that gives remote-libvirt a stranded observation is not seen live
     until someone removes the rule. The handler unit test above guards the current refusal.
4. **Covered elsewhere:** release enforcement (#2819); remote stranded recovery support (ADR-0816,
   no owner).

## Validation

- Success 1-2: `tests/scripts/test_coverage_contract.py`, a new test that builds the contract
  with and without `_LOCAL_ONLY_FUNCTIONAL` (monkeypatched to empty, with the mapping restored)
  and compares the cell sets. Red: widen the rule to all providers, or drop it.
- Success 3: computed in the PR body from `build_contract()`. The totals are not pinned, because
  sibling contract changes move them.
- Success 4: `tests/integration/live_stack/test_tool_cell_carriers.py`, the remote stranded count
  changes 32 → 24.
- The removed `require_local` tests (`test_stranded_activation.py`,
  `test_tool_cell_carriers.py`) leave with the code they tested. task-test-not-applicable: no
  behavior remains to observe.
