# Authority-lane activation names the cell's guest architecture (#3902)

## Problem

`activate()` (`authority_faults.py`) and `start_external_boot_activation()`
(`installed_local_authority_support.py`) default `guest_arch` to `"x86_64"`. Four
authority-lane callers omit it, so a ppc64le cell uploads under the x86_64 spine clause
(`CONFIG_FW_CFG_SYSFS`), which a pseries kernel cannot set: 8 local ppc64le cells fail at
`upload-build`.

## Scope

The cell owns the architecture (`run.cell.guest_arch`); helpers receive it explicitly.
`AuthoritySystem` is unchanged (a clean extension; no ownership move).

- `activate`, `start_external_boot_activation` and `drive_normal_operations` take a
  required keyword `guest_arch: str` (no default).
- `held_teardown_release`, `quarantined_orphan` and `recorded_conflict` take a required
  keyword `guest_arch` and forward it to `activate`.
- `released_external_boot` passes `str(run.cell.guest_arch)`.
- `stranded_activation.recovered` takes a required `guest_arch` in place of `lane_image()`.
- In `test_breakglass_tool_cells_live`, a `Protocol` types `_ARMS` with the required
  `guest_arch`; `_authority` passes `str(run.cell.guest_arch)`; `_conflict_arm` forwards it.
- `test_authority_faults_live` arms pass their `arch` parameter.
- The x86_64-only native carriers pass `guest_arch="x86_64"`; hermetic callers name it.

### Failure model

1. Actors and deployments: the campaign lead and CI run these test helpers; the local
   authority lane on x86_64 and ppc64le hosts.
2. Invariants: the Run's build profile and the upload use the cell's architecture.
3. Accepted: the remote-libvirt cells stay unproven here (owner #3849).
4. Covered elsewhere: the spine config rules themselves (`tests/kernel_config`).

## Success

1. Every caller in `tests/` of the helpers named in Scope names the architecture; a call
   without it fails `just type`.
2. A ppc64le cell reaches the upload with `arch="ppc64le"`.
3. The local ppc64le cells named in Validation pass `upload-build` natively.

## Validation

- Contract: `released_external_boot` forwards the cell architecture to `activate`.
  Mode: focused-test — `tests/integration/live_stack/test_authority_cells.py`, a ppc64le
  cell; red: `guest_arch` absent; green: `uv run python -m pytest
  tests/integration/live_stack/test_authority_cells.py -q`.
- Contract: the three fault arms (through `activate`) and `recovered` forward `guest_arch`
  to `start_external_boot_activation`. Mode: focused-test — `"ppc64le"` cases in
  `test_authority_faults.py` and `test_stranded_activation.py` (`tests/integration/live_stack/`);
  red: `x86_64` reaches the start; green: `uv run python -m pytest` on both files.
- Contract: `start_external_boot_activation` uploads with its `guest_arch`. Mode: focused-test
  — existing `test_normal_driver_uploads_a_kernel_for_the_recorded_guest_arch`.
- Contract: no default remains, and `_authority` hands every arm `guest_arch`. Mode:
  focused-test — `just type`; red: drop `guest_arch` from a call (the typed `_ARMS` included).
- Contract: native upload on ppc64le. Mode: task-test-not-applicable — needs the native host.
  The lead runs the local ppc64le `functional` cells of the four tools in
  `test_breakglass_tool_cells_live.py` and `test_run_tool_cells_live.py`; none may fail at
  `upload-build`, and a skip or blocked cell is not proof.
