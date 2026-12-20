# Prove live System jobs during rotation (#3892)

Keep rejection and list assertions reliable during reconciliation. Share the origin
predicate across snapshot producers and functional pagination. Keep durable selection
independent of the HTTP client.

Expected implementation size: 260–310 changed lines (M) — two producers, paging and tests

The initial estimate omitted part of the caller migration and the separate durable
read tests for missing and changed jobs. The scope and risk assessment are unchanged.

## Global Constraints

Use existing Python 3.14, psycopg and pytest on KDIVE's Linux targets, including ppc64le.
Keep production behavior and the list response unchanged. Keep job contents out of artifacts.

## Files and interfaces

All files are in `tests/integration/live_stack/`. Add the shared test predicate to
`tool_cells.py`. Change `run_system_job_cells.py` for both proofs and `capture_cells.py`
for the named-job digest. Pass the project from all named-job callers including
`control_cells.py` and `debug_cells.py`. Update corresponding test modules.

## 1. Rejection snapshots

### Verification (focused-test)

- Add deterministic before/after tests for both producers. Insert a matching rotation,
  advance it from queued to succeeded and separately insert, update or remove a caller
  job. Vary principal, session, project and System, including no System or an extra run_id.
- Run `just test-verbose tests/integration/live_stack/test_run_system_job_cells.py`
  and observe the race failure.
- Implement `is_lane_rotation(row: Mapping[str, Any], project: str, system_id: str | None) -> bool`.
  Pass the System to the protected snapshot and use that predicate in both producers.
  Keep named-job row text ordered for hashing and pass project explicitly after db_url.
- Run the four affected producer test modules via `just test-verbose`, expect all green,
  inspect the diff and commit the rejection fix.

## 2. Functional pagination

### Verification (focused-test)

- In `test_run_system_job_cells.py` simulate additional returned and unseen rotations,
  unrelated or unverified rows, missed filters, duplicates, omissions and inversions.
  Rerun the focused command above and expect valid arrival to fail.
- In `run_system_job_cells.py` reuse the ordered project query and `_selected`. Check
  required membership and verify additions with `is_lane_rotation` before applying
  `_assert_page` to the exact sequence. Preserve the other list proofs.
- Rerun focused tests, `just lint` and `just type`, expect success and commit.
  Verify the committed tree with the Linux gate. Record native evidence separately.
