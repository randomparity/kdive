# Force-unplug contract cells (#3879)

## Problem

The contract requires 20 `systems.force_unplug_device` cells: {default, recovery} x {direct,
gateway} x {functional, authentication, authorization, validation, project-isolation}, provider
`service`, no guest. No node binds them, so `qualify` reports `pending-implementation`. The
existing fault-inject test proves the tool but writes no evidence record.

## Scope

Replace `tests/integration/test_force_unplug_tool_cell_live.py` with
`test_force_unplug_tool_cells_live.py::test_force_unplug_tool_cell`, one parameter per cell,
framed by `run_tool_cell`; the old proof becomes the functional body. `obligations.toml` binds
the 5 scenario ids to that node; the group owner is #3879, the issue that delivers the cells, like
the other groups. `test_coverage_contract.py` asserts that no cell lacks a node.

- Fixture, per cell: a fresh `cov-<hex>` project, a `fault-inject` Resource, an opted-in and a
  plain System. `resources.register` answering `configuration_error` with `data.kind ==
  "fault-inject"` raises `ScenarioStop(BLOCKED)` naming `KDIVE_FAULT_INJECT=1`. Teardown runs
  in `finally`; `cleanup` then proves each System `torn_down`, each Allocation `released`, the
  Resource gone.
- Functional: the old body, calling the tool in the cell's exposure. Authorization: a
  contributor on the opted-in System. Project-isolation: an admin of another project,
  `not_found`, with an absent-System twin. Authentication (forged token) and validation
  (`system_id: 7`) use a fresh empty project and no provider. Rejections use `prove_rejection`.
- Configuration: Compose serves `recovery` (server `KDIVE_WORKER_DEATH_VERIFIER=docker`);
  `default` sets it to `disabled`. `run_tool_cell` skips the other configuration.
- Runbook, both configurations: one portable override (`mktemp -d`) adds `KDIVE_FAULT_INJECT`,
  the host issuer and the server aux port `127.0.0.1:9464:9464`; the image is built with
  `KDIVE_COMMIT=$(git rev-parse HEAD)`, so `run_identity` records the server as the candidate.
- The test body reads no host arch; the profile arch is synthetic (fault-inject advertises no
  `guest_arches`). The harness records the controller's Linux identity.

### Failure model

1. Actors and deployments: an operator on an x86_64 or ppc64le Linux controller with a Compose
   stack; on a Mac, pytest runs in a Linux container. The host lane has no fault-inject.
2. Invariants: records match the contract; a cell leaves no live System, Allocation or
   Resource; the cell count and matrix inputs other than the owner stay unchanged.
3. Accepted: a blocked cell fails pytest (harness rule); torn-down rows stay in the project, as
   for the lane target. Each cell provisions its own Systems; fault-inject takes seconds.
4. Covered elsewhere: tool behaviour (ADR-0828); native results (#3848); worker allowlist.

## Success

- `build_contract()` returns 6,999 cells, each with a `node_id`; 20 name the new node.
- On a Compose stack with fault-inject, the stack's configuration runs 10 cells that pass with
  `deployed_roles.server` equal to the candidate; the other 10 skip.
- Without fault-inject, that configuration's 6 provider cells record `blocked`; 4 pass.

## Validation

- Binding: focused-test; `test_coverage_contract.py` asserts the 20 cells, `host_arch` None,
  and no unbound cell; red before the `obligations.toml` edit; `uv run pytest` on that file.
- Live cells and runbook: focused-test; the runbook procedure per configuration is the run; red
  by breaking an assertion; green as Success states.
- Blocked path: focused-test; the same run on a stack without `KDIVE_FAULT_INJECT`.
- Arch neutrality: focused-test via Binding (`host_arch` None: no arch skip); native run #3848.
