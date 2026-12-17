# Force-unplug contract cells (#3879)

## Problem

The contract requires 20 `systems.force_unplug_device` cells: {default, recovery} x {direct,
gateway} x {functional, authentication, authorization, validation, project-isolation}, provider
`service`, no guest. No node binds them, so `qualify` reports `pending-implementation` and #2818
cannot close. The existing fault-inject test proves the tool but writes no evidence record.

## Scope

Rewrite `tests/integration/test_force_unplug_tool_cell_live.py` as
`test_force_unplug_tool_cells_live.py::test_force_unplug_tool_cell`, one parameter per contract
cell, framed by `run_tool_cell`. The old standalone test goes; its proof becomes the functional
body. `obligations.toml` binds the 5 scenario ids to that node and sets the group owner to #3879.
`test_coverage_contract.py` replaces "unbound cells have no node" with "no cell lacks a node".
The runbook force-unplug section gives both configurations.

- Fixture, per cell: a fresh `cov-<hex>` project, a registered `fault-inject` Resource, an
  opted-in and a plain System. `resources.register` answering `configuration_error` with
  `data.kind == "fault-inject"` raises `ScenarioStop(BLOCKED)` naming `KDIVE_FAULT_INJECT=1`.
  Teardown runs in `finally`; then `cleanup` is re-proven: every System `torn_down`, every
  Allocation `released`, the Resource deregistered.
- Functional: the existing body; the tool under test is called in the cell's exposure.
- Authorization: a contributor on the opted-in System (gate precedes device checks).
- Project-isolation: an admin of another project, `not_found`, with an absent-System twin.
- Authentication and validation need no provider: forged token, or `system_id: 7`, on a fresh
  empty project. Rejections use `prove_rejection`; the project snapshot brackets the call.
- Configuration: Compose serves `recovery` (server `KDIVE_WORKER_DEATH_VERIFIER=docker`);
  `default` overrides it to `disabled`. `run_tool_cell` skips the other configuration.
- The profile arch is synthetic: fault-inject advertises no `guest_arches`. No host arch is read.

### Failure model

1. Actors and deployments: a live-stack operator on a Compose stack (x86_64 or ppc64le Linux,
   or a Mac Docker VM); the host lane without fault-inject.
2. Invariants: evidence records match the contract; a cell leaves no live System, Allocation or
   Resource behind; the 6,999 cell count and matrix inputs other than the owner stay unchanged.
3. Accepted: a blocked cell fails pytest (harness rule); torn-down rows stay in the project
   (the harness's lane target has the same rows). Each cell provisions its own Systems:
   fault-inject needs no guest, so the cost is seconds.
4. Covered elsewhere: tool behaviour (ADR-0828); native results (#3848); host worker
   allowlist (no owner).

## Success

- `build_contract()` returns 6,999 cells, each with a `node_id`; 20 name the new node.
- On a Compose stack with fault-inject, each configuration runs 10 cells and they pass; the
  other configuration's 10 skip.
- Without fault-inject, the 6 provider cells of the configuration record `blocked`; the other
  4 pass.

## Validation

- Binding: focused-test; `tests/scripts/test_coverage_contract.py` asserts the 20 cells and no
  unbound cell; red before the `obligations.toml` edit; `uv run pytest
  tests/scripts/test_coverage_contract.py`.
- Live cells: focused-test; the runbook Compose run per configuration; red by breaking an
  assertion; green as above.
- Blocked path: focused-test; the same run on a stack without `KDIVE_FAULT_INJECT`.
- Runbook: task-test-not-applicable; prose with no executable consumer.
