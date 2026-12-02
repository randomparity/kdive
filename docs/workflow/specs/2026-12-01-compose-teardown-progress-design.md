# Compose teardown progress

Issue #3784 covers the result returned by both lifecycle teardown recipes.
[ADR-0874](../../adr/0874-compose-teardown-progress.md) records the Compose
output contract. Both recipes already converge on the same bounded command.

## Command result

Request JSON progress explicitly for down, overriding ambient progress style.
Inspect both captured streams so an unexpected message on either is visible. Accept blank lines and complete JSON event objects with
the observed id, status and text fields. Container stop emits Working/Stopping
and Done/Stopped. Container, network and volume removal emits Working/Removing
and Done/Removed. Require a typed resource and name. Reject unexpected fields
and values. Preserve nonzero exit status and both captured streams on failure.
Show the first rejected diagnostic in the CLI error, with control characters
escaped and its displayed length bounded.

## Failure model

An in-use network may produce a warning interleaved with successful volume or
container events. One unrecognized line fails the command before fallback
volume cleanup. A malformed diagnostic or future event fails under the same
rule. Existing byte and time limits apply before decoding, and unrelated
commands retain their stdout and stderr conventions.

## Validation

Exercise ordinary, malformed, mixed, redirected and nonzero output at the
command boundary. Run preserving, destructive and retained-endpoint teardown
against an isolated Docker project using the production command and inspect
its named volume and network independently. Keep the worker gate before down
and the volume fallback after successful destructive down.
