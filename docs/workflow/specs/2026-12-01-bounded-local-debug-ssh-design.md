# Bounded local debug SSH capture

## Problem

The MCP server invokes the local provider, which collects the full output of three local SSH debug operations before applying
reply limits. Guest-controlled stdout and stderr can therefore exceed the serving process’s capacity.

## Scope

ADR-0873 covers the fixed drgn helper, caller drgn script and fault-injection helper.
Their retry classifier, input encoding, result validation and response assembly retain
their current ownership. Remote caller auditing belongs to remote-provider maintainers.
Unrelated subprocess and systemd refactoring belongs to runtime maintainers.

## Success

Each SSH attempt charges both output pipes to one raw-byte budget. Exactly the budget
succeeds. Seeing a further byte kills and reaps the child and fails before decoding.
The caller receives an infrastructure failure with the byte limit. Fault-injection
mutations direct the operator to read the guest state before deciding whether to retry. For arbitrary drgn scripts, check prior effects before replay.

For a dispatched drgn script that exceeds the capture limit, record a DebugSession
audit transition of `script_outcome_unknown` with the existing argument digest.

Preserve separate output streams for SSH exit classification and downstream redaction.
Script input reaches stdin, including EOF. If SSH closes stdin early, stop writing and collect both streams and its exit status. Normal API truncation still applies within
the larger drgn capture budget. The existing per-attempt timeouts cover I/O and exit.

## Failure model

- Actors and deployments include the MCP server invoking local-libvirt, the authenticated debugger
  and a guest that controls its helper output.
- Assets include server availability, input confidentiality and trustworthy results.
- A disconnected or killed SSH child can leave guest work in progress. Completion
  cannot be inferred from loss of the local channel.
- Existing SSH retry policy owns connection-startup failures. The existing provider
  and MCP redaction and response paths own result handling.

## Threat model

The guest supplies two untrusted byte streams to an existing provider boundary. Limit
their combined bytes before appending, including when input blocks or either pipe
closes early. Consume an overflow detection byte separately and discard partial output.
The server resolves the authorized DebugSession and loads the generated key for its System.
A dispatched script that exceeds the limit records the original principal, resolved project and
argument digest through the server event loop, including after the requesting task is cancelled.
Retain fixed argv, stdin script transport and downstream redaction. This change adds
no ingress and targets the three local calls identified in #3696.

## Validation

Use tiny finite child processes for exact/over-limit stdout, stderr and combined
output, early stdin closure with a connection failure, script delivery and process cleanup.
An over-budget child remains alive until killed or a bounded fallback expires. Check it is reaped. Check caller-specific categorization,
retry and normal truncation. Exercise the production provider against a native x86 guest from the tested commit, and
exercise the normal MCP route when a matching server deployment is available.
