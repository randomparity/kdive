# 0780 — debug.list_breakpoints lists its rows

## Status

Accepted (2026-10-20)

## Context

`debug.list_breakpoints` answers only `count`, so a client cannot see which breakpoint to clear
(#3242). The shared engine's `list_breakpoints` already projects every gdb `-break-list` row,
watchpoints included, to a redacted `GdbBreakpointRef` filling `number`, `type`, `addr`,
`func` and `what`; the MCP op discards everything but the length. `debug.list_watchpoints`
(ADR-0277) already answers `count` plus its rows.

## Decision

`debug.list_breakpoints` answers `count` plus `breakpoints`: one object per engine row, the
ref's JSON dump without null fields, in gdb's order. `type` is the kind; the location is `func`
and `addr` for a breakpoint and `what` (the watched expression) for a watchpoint. `count` keeps
its meaning: the number of rows. The engine, its row set and its projection are unchanged.

## Consequences

- A watchpoint appears in both list tools, distinguished here by `type`; its expression is
  `what` here and `expr` in `debug.set_watchpoint` and `debug.list_watchpoints`.
- A breakpoint gdb resolved to several locations shows `addr` `<MULTIPLE>` and no `func`; its
  per-location detail is not listed.
- The fault-inject fake lists only its breakpoints, without `addr` and with `enabled`; the real
  engine never reports `enabled`.

## Considered & rejected

- **Narrow the list to breakpoints, as `list_watchpoints` narrows to watchpoints.** judgment:
  changes `count` for any session holding a watchpoint and moves the change into the shared
  gdb/MI command layer outside the approved surface, for a split `type` already gives.
- **Add the original location and per-location rows to the port model.** judgment: widens
  the provider port and both engines for a case the cells' single-location targets
  (`vfs_read`, `vfs_write`) do not exercise.
- **Leave the count-only answer.** verified: `list_breakpoints_body` in
  `tests/integration/live_stack/debug_cells.py` at bb5e6c41e asserts `breakpoints` in the answer
  and fails on its absence (#2813).

### Amendment (2026-12-29): a row with several locations lists each location (#4061)

This is an amendment because the decision to list one row per gdb table entry stands. It
overrides three claims: the decision that the engine's projection is unchanged, the consequence
that "per-location detail is not listed", and the rejection of per-location rows on the ground
that `vfs_read` and `vfs_write` have a single location.

gdb 17.1 on a ppc64le host resolved each of those two functions in a 6.18 kernel to two locations.
The answer then had `addr` `<MULTIPLE>` and no `func`, so a client could not see where the
breakpoint was, and both `debug.list_breakpoints` functional cells failed.

A row now also carries `locations` when gdb lists them: one object per location with `number` and
`addr`, and `func` when gdb reports it. `debug.clear_breakpoint` still takes only a row's number.
`addr` stays `<MULTIPLE>` and `func` stays absent on that row. `count` still
counts rows, not locations. A row with one location is unchanged. A `locations` field without
usable rows is a `debug_attach_failure`. The live cell checks the function and address of every
location. The original location expression is still not listed.
