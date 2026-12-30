# 0785 Report on-demand reconciliation authority failures

## Status

Accepted (2026-10-16)

Implements the operator-approved reporting choice for issue #3239.

## Context

On-demand reconciliation executes the periodic plan through the server pool. An actual
server LOGIN against disposable Postgres reproduces all nine reported permission failures;
an actual reconciler LOGIN has none on the same empty-state plan. The tool previously
returned success even when repair kinds raised. Issue #3239 permits accurate reporting.

## Decision

Keep repair execution and database authority unchanged. Preserve failure names and partial
counts, add bounded per-kind reason/recovery metadata, and return `infrastructure_failure`
when any isolated repair raises. Permission denial names the periodic reconciler as recovery;
unknown failure requires operator inspection. Expose no raw exception data in that metadata.

## Consequences

A server-role pass can report an error even though sibling repairs succeeded. Counts can
undercount work committed before a repair raised. Callers must inspect failures rather than
blindly retry. A recovery code identifies the authority owner, not a guarantee of repair.
Existing whole-pass handling and periodic scheduling remain unchanged.

## Considered & rejected

- **Keep success with failure names.** judgment: a success envelope hides incomplete repairs
  and gives no actionable explanation.
- **Expand server grants or inject reconciler credentials.** judgment: broadens request-path
  authority to solve a reporting requirement and crosses the approved authority boundary.
- **Queue a dedicated reconciliation request.** judgment: adds persistence, dispatch and
  recovery contracts beyond this bounded reporting fix.

## Amendment (2026-12-29): the reconciler runs the requested pass (#4090)

The operator approved this change. It replaces the decision to keep repair execution in the server.

### Context

A pass in the server cannot complete: ten repairs need rights that only the reconciler account has.
Accurate reporting did not give an operator a complete pass on demand.

### Decision

- `ops.reconcile_now` adds a row to `reconcile_requests` and waits for the reconciler's report. The
  server runs no repair, and its account gets no repair rights. Its grant on the table is to insert
  the ID of a request and to read. It cannot write a report, and a request has no parameter.
- The reconciler looks for an open request every second while it waits for its next pass, and starts
  that pass at once. Every pass takes the open rows immediately before it starts and writes its
  report to those rows, so a report is always of a pass that started after the request. There is one
  pass at a time in a process. A request during a pass gets the next one.
- The requested pass is a periodic pass: the reconciler's account, configuration, locks and provider
  ports. With several reconcilers each one that sees the request may run a pass, and only the first
  report is kept: the counts and failures of the other passes are in the reconciler logs, so success does not
  exclude a failure in one of them.
- The call waits at most 120 seconds on the server's monotonic clock. Then it returns
  `infrastructure_failure` with `reconcile_pass_not_answered`, never success. The pass may still run.
- The server holds no database connection between two looks at the row.
- A report holds counts and names from closed sets. The server checks its shape and answers
  `reconcile_report_unreadable` for any other.
- The server writes the audit entry with the request, so it records the request, not a completed pass.
- The reconciler deletes requests older than one day.
- A permission failure now comes from the reconciler itself, so its `recovery` is
  `operator_inspection`; `periodic_reconciler` is no longer used.

The time limit: the two budgeted reaping lanes take 10 seconds each by default (ADR-0565), and a call
waits for the rest of a running pass and then for its own. 120 seconds leaves two such passes a
minute each. A pass has no upper bound: a fleet with unreachable hosts and the leaked-domain lane
have no budget, so no limit covers every pass. `kdivectl`, the gateway and the live test client wait
longer than 120 seconds, and the response stream sends a keepalive that an idle timeout of a proxy
sees. A client with a shorter request timeout, such as the 60-second default of the MCP TypeScript
SDK, can give up first; the pass runs all the same.

This also changes what [ADR-0903](0903-physical-host-id.md) says of `ops.reconcile_now`: the pass
runs in the reconciler and stores the KDIVE host IDs that it reads. ADR-0062, ADR-0095, ADR-0455
and ADR-0565 also speak of a pass in the server; no repair runs there now.

Upgrade the reconciler together with the server.

### Considered & rejected

- **Grant the server account the repair rights.** As above: it widens the authority of the request path.
- **`LISTEN`/`NOTIFY`.** judgment: it needs a dedicated connection and saves at most a second.
- **A separate pass for each request.** judgment: a second scheduler, and two passes at once in one
  process.
