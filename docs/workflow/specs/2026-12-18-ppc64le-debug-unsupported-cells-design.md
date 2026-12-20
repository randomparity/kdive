# ppc64le KVM watchpoint and single-step debug cells as `unsupported` (#3894)

## Problem

The contract binds 32 `functional` cells of `debug.advance`, `debug.set_watchpoint`,
`debug.list_watchpoints` and `debug.clear_watchpoint` on a ppc64le `kvm-hv` guest, where
ADR-0712 refuses single-step and hardware watchpoints. They cannot record `success`; the #3883
producer holds them `blocked`. Decision: [ADR-0878](../../adr/0878-ppc64le-kvm-debug-cells-are-unsupported.md).

## Scope

1. `contract.py`: `DEBUG_NEEDS` maps the four tools to a `DebugCapability`; `REFUSAL_CODES`
   maps each capability to the product code. `_refused` asks `supports(guest_arch, "kvm",
   need)` for a lane cell (accelerator `kvm` or `kvm-hv`); on no it sets kind `unsupported`
   and an ADR-0712 reason and observation that name the refusing call (`debug.set_watchpoint`
   for the list and clear tools). Ids, owners, inputs and roles do not change.
2. `debug_arch.py`: remove `single_step`, `hw_watchpoint`, `_NEEDS`, `capability_gap` and
   `runnable`; the carrier calls `debug_arch`.
3. `debug_cells.py`: `functional` runs `REFUSALS[tool]` for an `unsupported` cell.
   - `debug.advance`: stop in `vfs_read`; modes `into`, `over`, `instruction` through the
     exposure each answer `not_implemented`, `single_step_unsupported`, `data.mode`; the pc
     does not change; mode `out` then stops `function-finished`.
   - watchpoint tools: `debug.set_watchpoint` through the exposure answers `not_implemented`,
     `watchpoint_unsupported`; `debug.list_watchpoints` (through the exposure for its own
     cell) has count 0; reading `jiffies_64` works.
   `run_tool_cell` records `unsupported` for the kind. The runbook says so.

### Failure model

1. Actors: the campaign lead on native x86_64 and ppc64le hosts; CI (hermetic tests).
2. Invariants: the matrix; no cell records `success` for a refused capability.
3. Accepted: earlier results do not qualify (the hash changes); the contract binds no debug
   cell for a ppc64le System with a NULL or `tcg` accel.
4. Covered elsewhere: `debug.clear_watchpoint` for an absent number (follow-up candidate);
   ppc64le KVM support (no owner).

## Success

1. The contract has 32 `unsupported` cells of the four tools, all ppc64le `kvm-hv`; their
   x86_64 twins stay `functional`; 6,998 cells. No file pins the hash: the PR states the old
   (`64ace067…f111`) and the new one. The pinned counts that move are in `test_debug_arch.py`.
2. For each cell of the four tools with a guest, kind `unsupported` holds exactly when
   `supports` refuses its need; the product requirements of `debug.set_watchpoint` and of
   `debug.advance` modes `into`, `over`, `instruction` name the contract's capability and
   code; `supports("ppc64le", "tcg", c)` holds for both capabilities.
3. `REFUSALS` has a body for exactly the tools of the contract's `unsupported` debug cells,
   and the refusal check rejects a wrong category, a wrong code and a success envelope.
4. Native: the 32 cells record `unsupported` on ppc64le; the x86_64 cells of the four tools
   record `success` (lead's run).

## Validation

- Contract rule (Success 1–2). Mode: focused-test. `tests/scripts/test_coverage_contract.py::
  test_debug_capability_cells_follow_the_policy`; red: the cells are `functional`; green:
  `uv run python -m pytest tests/scripts/test_coverage_contract.py -q`.
- Producer routing and refusal check (Success 3). Mode: focused-test.
  `tests/integration/live_stack/test_debug_arch.py`; red: `REFUSALS` does not exist; green:
  `uv run python -m pytest tests/integration/live_stack/test_debug_arch.py -q`.
- Live refusal bodies (Success 4). Mode: task-test-not-applicable: they need a booted gdbstub
  System; the lead runs `test_debug_tool_cells_live.py` natively. Runbook: prose, no parser.
