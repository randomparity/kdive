# 0874 — Recognize normal Compose teardown progress

## Status

Accepted (2026-12-01)

## Context

Both reference Compose teardown modes run through the worker lifecycle command.
Compose 5.6.0 exits zero after a successful removal and when another container
still uses the project network. Both outcomes produce progress on stderr.

## Decision

Request JSON progress for Compose teardown. On a zero exit accept empty output
and the known container, volume and network stop/removal progress events.
Reject warnings, errors and unrecognized diagnostics, including output alongside
routine events. Preserve the bounded command's exit code and captured streams.

## Consequences

The result is independent of Compose's choice of diagnostic stream. A new
progress format requires explicit recognition before the wrapper treats it as
success. Post-teardown volume cleanup runs only after the command succeeds.

## Considered & rejected

- **Verified.** With an external container attached, Compose 5.6.0
  `docker compose --progress json down` emits a Warning event and exits zero.
  Using exit status alone loses the network refusal recorded in #1916.
- **Judgment.** Matching the plain terminal rendering discards the event's
  explicit status and couples recognition to presentation.
