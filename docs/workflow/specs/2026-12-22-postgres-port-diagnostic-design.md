# PostgreSQL fixture connection evidence (#3969)

## Problem and authority

Worker database connection failures can outlive the disposable container's mapping.
Authority is issue #3969 and its complete WORK:SCOPE token q3969-80d4ba30.
Operator approval Q-3969-SCOPE permits test diagnostics only, with no causal attribution.

## Scope and approach

Keep the shared container protocol and lifecycle unchanged. Add an optional private
owned-root argument to worker provisioning; both session fixtures supply it only for
fixture-owned containers. Direct calls and external overrides retain no diagnostic authority.
At psycopg connection creation alone, annotate OperationalError before re-raising it.
DDL, connection context entry/exit and database teardown remain outside this catch.
Read the current root's existing pg coordination state and require its maintenance URL
to match the requested server before inspecting precisely its container ID.
No global enumeration, new socket checks, exec commands, retries or timeout changes.
Use the Docker SDK directly, retaining its finite default request timeout, and close it.

The note contains fixed vocabulary: historical startup readiness, external connection
failure, and selected-port comparison (match, mismatch, missing or unavailable).
Host selection is classified as loopback, Docker gateway or other; this classification
and a port match do not prove reachability. No raw URL, host, IP, port, ID, diagnostic
exception detail, credentials or Docker payload enters the new note.
Unknown ownership prevents Docker access and yields unknown historical readiness.
Metadata failures produce unavailable comparison without replacing the original exception.

## Alternatives

A change to shared-container return values expands a protocol unnecessarily.
A catch around the acquisition yield confuses DDL errors with connection failures and
misses setup in dependent fixtures. Packet or socket probing exceeds approved scope.
No ADR: this is a reversible private test-fixture choice with no new shared contract.

## Success

Both fixture provisioning paths annotate failed connection creation before cleanup.
Successful connections, DDL failures, overrides and direct callers avoid metadata collection.
Missing or malformed mapping and collection failure preserve original failure and cleanup.
Regression tests cover these cases with deliberately violated controls and restored passes.

## Failure model

- Actors and deployments: ordinary pytest/xdist on native Linux and the macOS Linux runner.
- Invariants and assets: exception identity, fixture cleanup, container identity and private data.
- Accepted failure classes: unavailable daemon metadata yields fixed unavailable evidence;
  historical readiness and mapping comparisons cannot diagnose the unknown network cause.
- Covered elsewhere: test infrastructure maintainers own runner/root cause; #3828 owns pool
  checkout; operator owns external backends and traffic; backend maintainers own cleanup policy.
