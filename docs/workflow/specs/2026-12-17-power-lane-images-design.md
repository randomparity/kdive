# ppc64le images for the live tool-cell lane (#3860)

## Problem

The lane tables hold x86_64 images only: ppc64le cells stop `blocked` or go uncollected.

## Scope

- `tool_cells.py`: `LANE_IMAGES["ppc64le"] = fedora-kdive-ready-44-ppc64le`; `PUBLISHED_IMAGES`
  ppc64le `direct` → `fedora-kdive-ready-43-cloud-ppc64le`, `gateway` → `rocky-kdive-ready-9-ppc64le`;
  `REMOTE_LANE_FAMILIES["ppc64le"] = "fedora"`. New `remote_lane_image(arch)` returns
  `remote_representative(REMOTE_LANE_FAMILIES[arch], arch)` or stops `blocked`.
  `run_tool_cell` calls `skip_foreign_provider` for a remote non-admission cell, so every carrier
  follows the provider host.
- `remote_lifecycle.py`: `REMOTE_REPRESENTATIVES` keyed `(family, arch)`, with ppc64le Fedora
  (`fedora-kdive-remote-base-43-ppc64le`) and Enterprise (`rocky-10-kdive-remote-base`).
  `remote_representative` reads it. `remote_cells()` returns every remote deep cell;
  `bindings` binds only the cells of the provider's architecture.
- Callers move to the helpers: `tool_cells` bindings and `_remote_lane`, `authority_lane`,
  `test_run_tool_cells_live`, `test_remote_deep_lifecycle_live` (also skips a foreign provider),
  breakglass `_inventory` (import and one line).
- `group_vars/all.yml`: Rocky 10 gets `arches: [x86_64, ppc64le]`; new cloud-image entry
  `fedora-kdive-remote-base-43-ppc64le`, `arches: [ppc64le]`, the pinned Fedora 43 ppc64le cloud
  image and sha256 of `fixtures/local-libvirt/rootfs_catalog.toml`, fadump false. No role change.
- Runbooks list the images. Debian and SUSE stay `blocked` on ppc64le (no such cell; no Leap
  ppc64le image; Debian waits on #3850).

### Failure model

1. Actors: an operator running live tests and `bindings` on a controller of any architecture.
2. Invariant: a cell never boots or binds an image of another architecture; x86_64 selections
   and x86_64 bindings stay byte-identical.
3. Accepted: the ppc64le remote images are defined, not built or booted; the 5 GiB Fedora cloud
   disk is not grown (`storage.py:188` copies the base size). The native build owns both.
4. Covered elsewhere: release enforcement (#2819); live runs (#3848, #3849); Debian AppArmor (#3850).

## Success

1. On ppc64le, local, publish and remote cells select ppc64le images.
2. Every remote selection in `tests/integration` yields an image of the cell's guest arch.
3. `bindings --remote` accepts a ppc64le provider; x86_64 outputs do not change; a remote cell
   of another architecture than the provider host skips with no record.

## Validation

- Lane tables — focused-test `test_tool_cells.py`: x86_64 values equal the old literals; each
  ppc64le name is a ppc64le catalog entry. Red: drop an entry.
- Representative arch — focused-test `test_remote_lifecycle.py`: every key's arch equals its
  image arch; `remote_lane_image(a).arch == a` for each lane arch. Red: map ppc64le to x86 image.
- Every caller — focused-test: an AST scan of `tests/integration` finds `REMOTE_REPRESENTATIVES`
  only in `remote_lifecycle.py` and its unit test. Red: restore a direct lookup.
- Tool bindings — focused-test: a ppc64le remote host binds ppc64le guest contexts; x86_64 output
  equals a recorded baseline. Red: revert the lookup.
- Deep bindings — focused-test: a ppc64le host binds the four ppc64le cells; x86_64 the eight
  old ones. Red: drop the arch filter.
- Provider skip — focused-test: `run_tool_cell` skips a foreign remote cell. Red: remove the call.
- `bindings --remote` CLI — focused-test: exit 0 for a ppc64le host. Red: restore the exit.
- Catalog entries — focused-test `tests/deploy/test_guest_base_image_helpers.py`: arches, URL
  and checksum match the rootfs catalog pin. Red: alter the checksum.
- Runbooks — task-test-not-applicable: prose, no executable consumer.
