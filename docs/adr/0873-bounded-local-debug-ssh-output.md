# 0873 — Bound local debug SSH output during capture

## Status

Accepted (2026-12-01)

## Context

Local live drgn and fault-injection helpers return guest-controlled bytes to the MCP server through its local provider.
Their response assembly limits apply after SSH has already buffered the output.

## Decision

Use one provider-side capture operation for these three local SSH callers. Count bytes
across stdout and stderr for each attempt. The drgn allowance is four times the 1 MiB
serialized report limit, leaving encoding and diagnostic headroom. Fault injection uses
its existing 4096-byte reply limit. Stop and reap SSH when another byte would exceed the
budget or the attempt expires. Capture stdout and stderr separately within the budget
so existing retry classification and response assembly can consume their usual inputs.

## Consequences

Successful drgn output still passes through redaction and API truncation. Transport
overflow returns an infrastructure failure with the combined byte limit and no
guest output. Closing SSH leaves a dispatched guest mutation's outcome uncertain.
The caller should read its state before retrying. When a dispatched drgn script exceeds
the capture budget, record a DebugSession audit transition of `script_outcome_unknown`
with the existing script argument digest, including when the caller cancels its request
after dispatch. Successful executions retain `script`.

## Considered & rejected

- Truncating during capture would present an incomplete reply as successful.
- A temporary output file would move unbounded growth to worker storage.
