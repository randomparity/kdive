# 0883 — Minimum 0.6.0 architecture

## Status

Proposed

## Context

The [current service](../design/top-level-design.md) can replace a worker while its guest
operation survives. In the [handoff experiment](../development/ownership-interruption/README.md)
two create calls left one visible identity. A competing project obtained a slot before the
previous domain was gone. The published dump belonged to the right attempt even when the
modeled guest pause belonged to another actor. Each fact needs its own evidence.

## Decision

We will support fresh Fedora 44 hosts and matching guests on local native x86_64/KVM and
ppc64le/KVM-HV for the
[approved workflow](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md).
We will consolidate effect ownership and settlement in existing Postgres-backed services,
keeping the HTTP server, fixed systemd workers, lifecycle witness, reconciler, typed local
provider and versioned object storage.

## Consequences

A queued attempt may inspect a predecessor's work before it can safely mutate anything.
The service needs durable intent, independent observation and an operator-visible hold
when it cannot prove a safe next action. An idle-looking host can lose sellable capacity
while cleanup is uncertain. The user stops paying when the lease ends.

Two native installations and real failure exercises remain release requirements.
Teams needing a separate hypervisor, a different distribution or guest-independent dumps
lose those paths in the proposed release. Existing installations stay in operator custody.
The current contracts apply until implementation under #3921.

## Considered & rejected

- **Keep lease-driven replay unchanged.** verified: the provision and teardown results
  in the linked #3924 Linux experiment show repeated calls and premature admission.
- **Repair handlers independently.** judgment: each would have to coordinate the same
  supersession and finalization rules with admission and repair.
- **Replace direct provider access with a local mutation authority.** judgment: another
  privileged service, journal and recovery protocol cost too much for one local provider.
