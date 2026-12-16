# Native POWER failure, resource and quiescence cells (#3844)

## Problem

The coverage contract expands `failure-resource/{local,remote}-libvirt/<arch>/<failure>` and
`remote-quiescence/<arch>` for both native architectures. Only the x86_64 scenario IDs are in the
`implementations` table of `scripts/coverage_campaign/obligations.toml`, so the 13 ppc64le cells
are always `not-run`. The live helpers also select x86_64 only:

- `resource_limits.cells()` selects by owner issue (3118 or 3117). The ppc64le cells belong to
  #2818, so an owner filter can never select them.
- `resource_limits.fixture()` loads the `x86_64` fixture kernel, `IMAGE` is the x86_64 Rocky
  image, and `provider_accelerator()` asks libvirt for `--arch x86_64`.
- `remote_quiescence.cells()` selects owner 2816 (x86_64 only).
- `scenario.ACCELERATORS` maps the libvirt domain type `kvm` to `kvm`. The contract names native
  ppc64le KVM `kvm-hv` (`scripts/coverage_campaign/contract.py:406`), so a ppc64le cell that
  records `kvm` cannot match its binding.

## Scope

Change the live test helpers so that the architecture comes from the cell, then map the 13 cells.

1. **Cell selection.** `resource_limits.cells(provider, failures, arch)` returns the
   `failure-resource` cells of `provider` whose failure is in `failures` and whose guest is
   `arch`, or every native guest when `arch` is `None`. All three arguments are required, so no
   caller depends on the host it runs on: the live nodes pass `platform.machine()` or `None`, and
   the unit tests pass an explicit architecture. `RESOURCE_FAILURES` and
   `orchestration_faults.FAILURES` name the two failure sets. The owner filter is removed. The
   `bindings --owner` option becomes `bindings --failures {resource,orchestration}`, default
   `resource`.
2. **Host architecture.**
   - A local cell runs on this host, so the local nodes select `arch = platform.machine()` at
     collection.
   - A remote cell runs on the provider host. The controller can be a different architecture
     (#3849), and collection does not reach the provider. The remote nodes therefore collect the
     cells of every native architecture. Before `run_cell`, the new
     `remote_lifecycle.skip_foreign_provider(cell)` probes the provider host and skips a cell whose
     architecture is not the provider's. A skipped cell writes no record, so it stays `not-run`.
     When the destination is unset, malformed or unreachable, the helper does not skip:
     the scenario records `blocked` as it does today.
   - The helper skips only when the probe returns a non-empty architecture that differs from the
     cell's; an empty `host_arch` falls through to the scenario, which records it.
   - Remote parameter IDs become `<arch>/<failure>` because two architectures share a node.
3. **Architecture of the cell.** `fixture(arch)` loads that architecture's longterm fixture.
   `IMAGES = {"x86_64": "rocky-kdive-ready-10", "ppc64le": "rocky-kdive-ready-10-ppc64le"}`
   replaces `IMAGE` in the local image, profile, staging and bindings paths.
   `provider_accelerator(dest, arch)` asks libvirt for `--arch <arch>`.
4. **Remote image.** `remote_lifecycle.remote_representative(family, arch)` returns the family's
   remote image, or stops the cell `blocked` when the image's architecture is not `arch`. No
   ppc64le remote image exists, so the remote ppc64le cells record `blocked` until one is built
   (no owner yet; reported to the campaign as a follow-up candidate).
   `on_remote_system`, `resource_limits.remote_guest` and the quiescence scenario use it.
   The bindings commands run outside `run_cell`, so they refuse instead: `resource_limits main`
   prints `cannot bind ...` and exits 2 when this host's architecture has no `IMAGES` entry or
   the provider's architecture has no remote representative; `remote_quiescence main` does the
   same for the provider.
5. **Accelerator name.** `scenario.accelerator(kind, arch)` maps a libvirt domain type or an
   admission accelerator (`kvm`, `qemu`, `tcg`) to the contract value: `kvm` on ppc64le is
   `kvm-hv`. It replaces every `ACCELERATORS.get(...)` call in `tests/integration/live_stack/`.
6. **Mapping.** Add the 12 `failure-resource/*/ppc64le/*` IDs and `remote-quiescence/ppc64le` to
   `implementations`, with the same node IDs as the x86_64 entries.
7. **Docs.** The live-testing and remote runbook sections that name `x86_64` cells or `--owner`
   change to match.

No transition of ownership is needed: the helpers stay in their modules.

### Failure model

1. Actors and deployments: an operator who runs the `live_stack`/`live_vm` tiers on a native
   x86_64 or ppc64le host, with an optional separate remote-libvirt provider host; the ordinary
   CI suite, which only collects and unit-tests these modules.
2. Invariants and assets: evidence identity — a record must name the cell of the architecture
   that ran and the accelerator the contract expects; x86_64 cells keep their assertions,
   bindings and outcomes; no failed or blocked run is turned into a skip or success.
3. Accepted failure classes:
   - A remote cell whose architecture is not the provider's is skipped, not recorded. This is
     the honest `not-run`; a recorded `blocked` would claim that the run tried it.
   - KVM on a ppc64le host is recorded `kvm-hv`. The cells assume a PowerNV host with `kvm_hv`;
     a KVM-PR host (an LPAR or nested guest) is not a named deployment. The runbook states the
     prerequisite.
   - A remote cell probes the provider host once more before `run_cell`. The cost is one SSH
     command per remote cell.
4. Covered elsewhere: the remote live runs (#3849); a ppc64le remote image (follow-up candidate); release
   enforcement (#2819); TCG upload-and-boot cells (#3845); remote faultinject and
   stranded-activation cells (#3846); product defects the runs find (one issue each).

## Success

- `just coverage-check` passes and the 13 ppc64le cells carry a `node_id`.
- On a ppc64le host the local nodes collect exactly the six `local-libvirt/ppc64le` cells; on an
  x86_64 host exactly the six `local-libvirt/x86_64` cells, with the same parameter IDs as before.
- The remote nodes and the quiescence node collect the cells of both native architectures.
- A ppc64le cell records `kvm-hv` for KVM; an x86_64 cell records `kvm`.
- Each local POWER scenario runs on the POWER host and its outcome is reported as recorded.

## Validation

| Contract | Mode | Evidence |
|---|---|---|
| `cells()` by provider, failures and arch | focused-test | `tests/integration/live_stack/test_resource_limits.py`, `test_orchestration_faults.py` |
| `skip_foreign_provider` skip and fall-through | focused-test | `tests/integration/live_stack/test_remote_lifecycle.py` |
| `remote_representative` arch check | focused-test | same file |
| `accelerator(kind, arch)` | focused-test | `tests/integration/live_stack/test_scenario.py` |
| `fixture(arch)`, `IMAGES`, `provider_accelerator` argv | focused-test | `test_resource_limits.py` |
| bindings per arch and `--failures` | focused-test | `test_resource_limits.py` |
| quiescence `cells()` both arches | focused-test | `tests/integration/live_stack/test_remote_quiescence.py` |
| mapping | focused-test | `just coverage-check`; `tests/scripts/test_coverage_contract.py` |
| live behavior on POWER | task-test-not-applicable | needs the live stack on native POWER; run by hand and reported |
| runbook text | task-test-not-applicable | prose; `just docs-check` covers links only |
