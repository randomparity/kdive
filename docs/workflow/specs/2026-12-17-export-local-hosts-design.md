# Export declared local-libvirt hosts (#3877)

## Problem

`ops.export_systems_toml` reads only `managed_by='config'` rows. Discovery owns each
local-libvirt row; the reconcile overlay sets `name`, `cost_class`, `pool` and the cap and keeps
`managed_by` (ADR-0199). Thus the export never emits a `[[local_libvirt]]` block.

## Scope

- A new `_read_declared_local` in `src/kdive/inventory/serialize.py` reads local-libvirt rows only
  with `managed_by='discovery'` and a name. It skips a row whose name is the reconcile's auto name
  for its `host_uri` (`discovered-*`, given to a discovered host with no declaration). The
  reconcile module makes that naming rule public, so the two cannot drift.
- The override ledger does not filter local-libvirt rows. ADR-0199 keeps them outside the
  ledger, and the overlay ignores the ledger, so a stray entry must not hide a live host.
- `_emit_local` writes one comment line before each block that names `guest_egress`,
  `authority_instance` and `relocated_authority_instance`. `_HEADER` states the same policy.
  Output stays deterministic: fixed text, rows sorted by name.
- Docs: a bullet in `docs/design/runtime-mutable-inventory.md` beside the remote audit bullet;
  a paragraph in the Kubernetes runbook; the `document` field description of the tool, and the
  regenerated `docs/guide/reference/ops.md`.
- No ownership change, no new tool parameter, no refusal. A bare `persist=true` writes a file
  without the three fields (operator decision, documented).

### Failure model

1. Actors and deployments: a platform operator; a server with local hosts.
2. Invariants: a fresh start from the export keeps each declared local host's name, cost class,
   pool and cap; the export text is byte-stable for one DB state.
3. Accepted failure classes:
   - A declared name equal to the auto name is skipped. Its re-import gives the same name; only
     non-default cost class, pool or cap is lost. Bounded: nobody declares a `discovered-*` name.
   - A block removed from the file keeps its overlay values in the row, so the export emits it.
     The export captures this live state.
   - The three file-only fields are not recovered; the comment names them.
4. Covered elsewhere: `[[remote_libvirt]]` skeleton (no owner); local row ownership (ADR-0199).

## Success

1. The export has one `[[local_libvirt]]` block for each overlaid local-libvirt row.
2. A local-libvirt row with no name, or with its auto name, has no block.
3. Each block's preceding comment names the three file-only fields; `_HEADER` and docs agree.
4. A `removed` ledger entry for a local name does not drop the block.

## Validation

- Criteria 1 and 3, `focused-test`:
  `test_export_round_trips_a_discovered_local_host_with_a_config_overlay` registers the row
  through discovery, reconciles, exports, parses the text back to the declared instance, and
  checks that the raw line before the block and `_HEADER` name the three fields. Red on base: no
  block. Green: `uv run pytest tests/inventory/test_serialize.py`.
- Criterion 2, `focused-test`: an undeclared discovered row is auto-named by reconcile, and a
  second row registered after it has no name; neither is exported.
- Criterion 4, `focused-test`: a `removed` ledger entry on the overlaid name; the block stays.
- Existing tests seed local rows as discovery-owned, as the product does.
- Docs, `task-test-not-applicable`: prose; `just docs-check` checks the generated reference.
