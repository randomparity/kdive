# 0900 Explicit invocation identity at Resource binding

## Status

Accepted (2026-12-21)

The #3938 operator selected explicit arguments (`ANSWER: B`).
Resolves ADR-0074's deferred durable retry wiring; the remaining provider and hotplug
contracts are retained.

## Context

claim_worker_job supplies the durable Job attempt. Resource binding reconstructs fake
wrappers with a constant first attempt; test callbacks currently hide this discontinuity.
The port signatures serve several providers and synchronous calls as well as queued jobs.

## Decision

Require an immutable ProviderInvocation at Resource binding and direct fake construction.
It identifies a synchronous invocation or the exact queued Job id/attempt. Resolver lookups
and for_resource require it; the fake's existing capabilities-aware callback receives it.
Fault wrappers capture that value rather than a callback or mutable counter. Shared inventory
and storage remain shared; invocation-bound wrappers are not cached across invocations.
Job handlers supply the claimed Job's values. Direct callers supply their own synchronous
invocation. Existing operation port signatures and real-provider binding hooks remain intact.
The value carries data only; existing queue claim and fault draw boundaries retain ordinal
enforcement. Synchronous consumers use the first-invocation factory explicitly.

## Consequences

Direct resolver/runtime consumers and tests must migrate together. Missing invocation is a
required-argument error rather than an implicit first attempt. Synchronous calls explicitly
use first invocation semantics; this adds no persisted retry counter or recovery protocol.
Fault selection records identity, not authority to mutate or publish. Existing ownership
fences continue to govern effects and settlement.

## Considered & rejected

- **Keep attempt one.** verified: faulted.py supplies _FIRST_ATTEMPT and ownership/faults.py
  injects 2 + System modulo 13; neither connects to queue.dequeue's claimed Job attempt.
  This does not satisfy #3938's durable second-attempt criterion.
- **Task-local context.** judgment: hidden propagation makes the invocation's source harder
  to inspect at Resource binding; the operator selected explicit arguments.
- **Change every operation port.** judgment: carrying invocation at binding preserves the
  existing provision/install/boot/connect/control/retrieve port contracts with less churn.
- **Separate legacy/direct binding.** judgment: a second lookup path would let a queued
  caller silently use synchronous semantics. One required path makes omissions detectable.
- **Mutable per-System counter or runtime attempt.** judgment: shared mutable identity can
  cross concurrent calls and cannot prove the database's second attempt.
