# ppc64le images for the live tool-cell lane (#3860)

## Problem

Lane tables hold x86_64 images only, so ppc64le cells stop `blocked` or go uncollected.

## Scope

- `tool_cells.py`: ppc64le `LANE_IMAGES` (`fedora-kdive-ready-44-ppc64le`), `PUBLISHED_IMAGES`
  (`direct` `fedora-kdive-ready-43-cloud-ppc64le`, `gateway` `rocky-kdive-ready-9-ppc64le`),
  `REMOTE_LANE_FAMILIES` (`fedora`). `remote_lane_image(arch)` returns the lane family's
  representative or stops `blocked`. Seven carriers collect remote cells by that table, so
  `run_tool_cell` calls `skip_foreign_provider`, then `require_kernel_controller`, on a remote
  non-admission cell. `bindings` binds remote kernel inputs for the provider arch (null when
  the controller arch differs from the provider arch).
- `remote_lifecycle.py`: `REMOTE_REPRESENTATIVES` keyed `(family, arch)` with ppc64le Fedora
  (`fedora-kdive-remote-base-43-ppc64le`) and Enterprise (`rocky-10-kdive-remote-base`), read by
  `remote_representative`. `require_kernel_controller(cell)` stops `blocked` naming the needed
  controller arch when a cell with kernel inputs has another guest arch than the controller.
  The provider arch probe is cached per destination. `remote_cells()` returns every remote deep
  cell; `bindings` binds the provider arch's cells.
- Readers move to the helpers: `tool_cells`, `authority_lane`, `guest_boot_kernel`,
  `test_run_tool_cells_live`, `test_authority_lane`, breakglass `_inventory` (two lines).
  `test_remote_deep_lifecycle_live` skips a foreign provider, guards before the fixture load,
  and its ids gain the arch (`x86_64-fedora-longterm`; nothing names the old ids).
- `group_vars/all.yml`: Rocky 10 `arches: [x86_64, ppc64le]`; new cloud-image entry
  `fedora-kdive-remote-base-43-ppc64le`, `arches: [ppc64le]`, URL and sha256 of the pin in
  `fixtures/local-libvirt/rootfs_catalog.toml`, fadump false; no role change. Runbooks list them;
  Debian and SUSE have no ppc64le cell.

### Failure model

1. Actors: an operator running live tests and `bindings` on a controller of any architecture.
2. Invariant: no cell boots, binds or uploads an image or kernel of another arch; x86_64 values
   and x86_64 bindings stay identical.
3. Accepted: remote images are defined, not built or booted; the 5 GiB Fedora disk is not grown
   (`storage.py:188` copies the base size); on a cross-arch controller the 208 kernel-input
   cells stop `blocked`; without a provider, ppc64le remote cells record `blocked` as x86_64 do.
4. Covered elsewhere: release (#2819); live runs (#3848, #3849); Debian AppArmor (#3850).

## Success

1. On ppc64le, local, publish and remote cells select ppc64le images; each remote selection in
   `tests/integration` yields the cell's guest arch.
2. `bindings --remote` accepts a ppc64le provider; x86_64 outputs do not change.
3. A foreign-provider remote cell skips with no record; a cross-arch kernel cell stops first.

## Validation

- Tables — focused-test `test_tool_cells.py`: x86_64 values equal the old literals; ppc64le names
  are ppc64le catalog entries.
- Representatives — focused-test `test_remote_lifecycle.py`: key arch equals image arch,
  `remote_lane_image(a).arch == a`. Each entry's red: break the named behavior.
- Every reader — focused-test: an AST scan finds `REMOTE_REPRESENTATIVES` in no harness or carrier but its own.
- Bindings — focused-test: ppc64le host binds ppc64le contexts (CLI exits 0); cross-arch kernel
  is null; x86_64 output and deep cell set unchanged.
- Skips and guard — focused-test: tool and deep paths skip a foreign provider; guard blocks both
  directions before `scenario`, passes same-arch and kernel-free cells.
- Catalog — focused-test `tests/deploy/`: arches, URL and checksum match the pin.
- Runbooks — task-test-not-applicable: prose, no executable consumer.
