# 0883 — Minimum 0.6.0 architecture

## Status

Accepted (2027-01-02)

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

Features outside that workflow are switched off, not removed. One table keyed by provider
kind and guest architecture says what is off, and the provider resolver applies it. ppc64le
guests, emulated ones included, and remote-libvirt hosts refuse external boot, snapshots,
device operations, host dumps, fadump, live drgn and guest fault injection. Traffic capture
is switched off everywhere and needs a redesign before it returns. On x86_64 the other
features stay available and are not verified in 0.6.0.

## Consequences

A queued attempt may inspect a predecessor's work before it can safely mutate anything.
The service needs durable intent, independent observation and an operator-visible hold
when it cannot prove a safe next action. An idle-looking host can lose sellable capacity
while cleanup is uncertain. The user stops paying when the lease ends.

Two native installations and real failure exercises remain release requirements.
Teams needing a separate hypervisor, a different distribution or guest-independent dumps
lose those paths in the proposed release. Existing installations stay in operator custody.
The current contracts apply until implementation under #3921.

The operator's decision of 30 December 2026 narrows the statement above. For an x86_64 guest
on a local-libvirt host the host dump stays available and is not verified in 0.6.0; a ppc64le
guest and a remote-libvirt host have no guest-independent dump. Other distributions stay
available and are not verified. An unverified feature may fail or leave a hold that needs an
operator. The milestone "ppc64le feature parity" owns turning features back on.

The decision is implemented, and the record is Accepted on 2 January 2027. It differs from the
first decision in one way: features outside the workflow are refused, not removed. The operator
narrowed the release proof the same day. 0.6.0 is proved by about ten runs on each native
architecture, listed in the
[live testing runbook](../operating/runbooks/live-testing.md#060-final-proof), and the full
coverage matrix is not run. Recovery after a host reboot, competing paid capacity, and the loss
of a worker during a capture or a teardown are proved in CI only. The release requirements above
stand as far as those runs exercise them.

## Considered & rejected

- **Erase the code of the switched-off features.** judgment: a larger diff, and ppc64le
  parity would have to build it again.
- **Keep lease-driven replay unchanged.** verified: the provision and teardown results
  in the linked #3924 Linux experiment show repeated calls and premature admission.
- **Repair handlers independently.** judgment: each would have to coordinate the same
  supersession and finalization rules with admission and repair.
- **Replace direct provider access with a local mutation authority.** judgment: another
  privileged service, journal and recovery protocol cost too much for one local provider.
