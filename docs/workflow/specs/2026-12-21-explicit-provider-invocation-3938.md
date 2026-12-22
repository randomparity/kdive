# Explicit provider invocation and admitted synthetic kdump (#3938)

## Problem and scope

The queue charges a durable attempt, but Resource binding rebuilds fault wrappers with
attempt one. Existing ownership probes inject a fabricated callback. Synthetic host dump
also avoids the kdump admission boundary. Implement the frozen #3938 charter, including
the operator's explicit-argument decision (`ANSWER: B`), under #3930 and #3921.

The ten-method inventory is provision, reprovision, install, boot, open_transport(gdbstub),
open_transport(drgn-live), power, diagnostic_sysrq, force_crash and capture. Its planes are
provision, install, boot, connect, control and retrieve. Hotplug ordinals remain unchanged.
Fault-plane coverage #3937, post-exit driver #3939, settlement #3940–43, real kdump #3950
and withdrawal #3951 remain separately owned. No real-provider behavior changes.

## Global Constraints

Python 3.14 managed with uv. No new dependencies, migrations or toolchain floors.
Qualification targets remain fresh Fedora 44 x86_64/KVM and ppc64le/KVM-HV with systemd,
Postgres, versioned storage and kdump. Ordinary fake proofs require Linux and Docker;
they do not qualify hardware or real capture. Preserve existing authorization, audit,
redaction, cleanup ownership and artifact evidence protection. Use the canonical just recipes.

## Design

An immutable ProviderInvocation in providers/core/invocation.py carries origin, identity
and attempt. Queued invocations take the exact claimed Job id and positive durable attempt.
Synchronous invocations have their own UUID identity and first attempt, with no local count.
The frozen value carries data only. Existing queue claims and fault_for enforce positive
ordinals; this change adds no generic constructor policy. Production synchronous callers use
the synchronous factory, while queued callers preserve the exact Job value without substitution.
See [ADR-0900](../../adr/0900-explicit-provider-invocation.md).

Require invocation on resolver binding/runtime lookups and ProviderRuntime.for_resource.
Pass it into the existing capabilities-aware binding hook, whose sole implementation is
fault-inject. Real-provider hooks and operation port signatures retain their shape.
The fake build_runtime factory also requires an invocation, preserving supported direct
construction with explicit identity. Production assembly supplies a synchronous construction
identity to its template; execution lookups replace that identity with the actual invocation.
This is an argument migration, with no legacy lookup or implicit first-attempt fallback.

Fault composition captures the immutable invocation in each wrapper. Remove attempt_for and
_FIRST_ATTEMPT from the six-plane wrappers. Draw with the actual method's System UUID (or
inventory-resolved handle) and invocation.attempt. Rebinding with or without capabilities
must replace invocation while retaining shared inventory, hotplug ledger and retriever/store.
The fake hook preserves omitted capabilities as None: its per-assembly closure retains the
current bound engine/behavior while replacing invocation. An explicitly supplied mapping,
including {}, resolves against original factory defaults. Never mutate a shared runtime's attempt.

Job handlers construct queued invocations from the Job they actually receive; helpers carry
that immutable value explicitly. Direct MCP/reconciler callers name a synchronous invocation.
Boot and its connect probe share the claimed boot invocation. Debug attach gets a separate
synchronous invocation. DebugRuntimeResolver caches only engine/attach objects by
Resource identity; it must not cache a six-plane port or an invocation-bound ProviderRuntime.
Keep existing direct resolve behavior, including local image-build dispatch and discovery.
The shared external-boot payload builder performs an enqueue-time metadata lookup for MCP,
service teardown and reconciler consumers; its invocation is explicitly synchronous.

Add kdump to the fake's supported capture methods. Its existing retriever already accepts a
CaptureMethod and creates versioned raw/redacted objects, so no fabricated real capture is
needed. Admit vmcore.fetch on a crashed System through normal handler authorization and
Resource-bound support before dispatching the configured retriever. Record admission refusal
separately from an admitted job's categorized provider failure. Do not relax kdump gates.

After fault-enabled and disabled admitted kdump proofs pass, migrate ownership synthetic
host-dump fixtures and expected keys to kdump. Keep pair publication, exact execution/version
identity, losing-claim protection, retention and the outstanding backend reproductions.
The product continues to support its existing host-dump paths; withdrawal belongs to #3951.

## Success

- The ten-method inventory observes actual System/plane/invocation draw identity, seeded
  category/delay, no delegate effects at 100%, and observable success at 0%.
- Queued paths commit an actual first claim and Resource binding without dispatching an
  operation, observe database-clock expiry, then reclaim through Worker.run_once and the
  actual operation handler. Observe identity, live claim, expiry, durable attempt two, binding
  and dispatch. The abandoned first claim has no provider effects or operation markers.
  Replacing the second draw's attempt with one must fail the oracle for each queued method.
- Synchronous calls use their explicit invocation; queued boot/connect calls retain the boot
  invocation. Rebinding and concurrent calls cannot overwrite another invocation's attempt.
  Observe origin/UUID at the actual wrapper, independently of the engine ordinal. A same-ordinal
  wrong UUID or reused construction identity must fail that oracle.
- Ordinary fake SysRq remains unsupported and ordinary fake boot has no connect probe.
  Controlled real-handler proofs supply test-owned console/support/profile collaborators to
  reach these calls with the configured bound fault ports; preserve production gates.
- Admitted kdump fails categorically before provider effects with faults enabled, and publishes
  a matched pair with faults disabled. Observe the wrapper's error and ordinary retry exhaustion
  to the persisted failure category without changing max_attempts. Admission refusal is a
  distinct assertion/count, separate from per-attempt execution observations.
- The fixture migration retains independent publication/retention mutation controls and
  reproduces outstanding backend cases without fixing or concealing them.

## Failure model

- Actors and deployments: developers and CI run opt-in synthetic runtimes, authenticated
  MCP calls, actual queue workers, Postgres and versioned object storage. Operator Resource
  configuration selects faults. Production fake-provider placement stays opt-in.
- Invariants and assets: exact durable invocation, System identity, failure before effects,
  no cross-invocation state leakage, and execution/version-matched publication and retention.
- Accepted failure classes: wall-clock scheduling variance is excluded by recording the
  existing sleeper's requested duration; retry lease expiry itself uses the database clock.
  A fake kdump pair does not establish a usable real Linux vmcore.
- Covered elsewhere: post-exit effects #3939; settlement #3940–43; real kdump #3950;
  product withdrawal #3951; fault configuration/placement protections #3937.

## Validation

Use focused binding/invocation tests, the ownership ten-method matrix, real retry mutations,
admitted kdump controls and the unchanged explicit backend reproducer selection. Record
failing observations before corrections and mutation failures after correction. The PR table
maps each migrated assertion/fixture to its retained guarantee and replacement proof.
Run lint, whole-tree type checks, staged hooks and exact-commit Linux ordinary proof;
then managed pre-push CI and GitHub CI. No live tier is required for this synthetic change.
