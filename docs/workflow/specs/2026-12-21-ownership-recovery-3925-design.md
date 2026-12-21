# Testing provider effects across worker replacement

Issue #3925 implements the ordinary CI slice of the
[approved direction](2026-12-20-minimum-architecture-3920-design.md#verification-and-release).
A surviving domain by itself cannot tell a reviewer how many workers created it.
A completed job cannot establish which attempt published a dump.

## Global Constraints

Use Python 3.14, uv, pytest and existing Linux Docker fixtures for Postgres and
versioned SeaweedFS. Use the Linux test container on macOS. No VM, new dependency,
production change or compatibility path. Use absolute imports and 100-column Python.

## Scope

Extend the [disposable exhibit](../../development/ownership-interruption/README.md)
as tests. Keep the exhibit as a historical replay. It shares one process, so losing a
task there cannot prove that evidence survives process death. Replacing the shipped
inventory would change the product before #3921. Instead let the fixture own a shared
domain map and ordered call history independently of each worker. No product caller moves.

Exercise the assembled fault runtime through a Resource, with a real System and the
first attempt. Instrument the actual delegates, preserving their behavior. Test provision,
reprovision, install, boot, opening debug transports, power, diagnostic SysRq, forced
crash and synthetic host_dump capture. A fault-off call reaches the expected delegate
and produces the applicable handle, domain or exact object pair. A 100% fault must use
the right System, attempt and plane, return its seeded category and precede the effect.
Reject unknown requests and silent success. The fake supplies no kdump admission proof.

## Success

For #3925's representative cases use real queue claims, registered workers, production
handlers and reconciliation against the fixture backends. Start the predecessor in a
fresh process. Hold it at a named boundary and observe a blocked renewal on the live
first claim. Verify expiry of that same lease by database time. Run the replacement
in a separate process from the predecessor with a fresh pool, identity and runtime.
Exercise both a killed predecessor and one released only after the successor returns.
Observe termination or return and reject missing barriers, timeouts and lost evidence.

- Case 4. Stop before creation, after creation and before queue acknowledgement.
  Require one creation for this System, one matching surviving domain, ready System
  and successful job. Reject late settlement or an extra call hidden by map replacement.
- Case 7. Stop after conditional writes before publication. Require a unique published
  execution, matching job result, Run, identities, sensitivity, keys, versions and
  bytes. Check the predecessor stays private and the winner survives real retirement
  of abandoned writes. Distinct versioned pairs alone cannot prove quiescence.
  Flag replacement capture or publication while the predecessor still owns an
  unresolved effect, independently of the stale-publication check.
- Case 9. Stop on both sides of provider destruction. Check the one-slot Resource
  with a funded competitor before discharge and after cleanup. Require the protected
  Run artifact and version to survive, mutation duty to remain until cleanup and
  only authorized destruction of the matching domain. Reject repeated or stale
  cleanup even if the domain is gone. Check terminal state before reuse.

Require the explicit successful outcomes above for controls. A designated stop must
identify the retained owner, reason and safe next action and withhold the unsafe
effect or grant. A timeout, refusal for another reason or generic job error fails.
Run passing controls, handoffs and negative oracle tests in ordinary CI. Preserve
known violations as independently selectable failing experiments outside automatic
collection. Record observations and replay commands for #3921. Prove checks fail
under deliberate violations and restore them.

## Failure model

- Actors and deployments
  - Contributors and CI workers using isolated test resources on Linux.
- Invariants and assets at stake
  - Live ownership, complete observations, protected versions and scarce capacity.
  - Bounded child lifetime and cleanup confined to the current test.
- Accepted failure classes
  - A host without Docker may skip under existing local policy. This earns no proof.
  - A killed test controller can strand backend fixtures under the existing test
    infrastructure policy. The experiment kills only its own predecessor.
- Covered elsewhere
  - #3921 owns production changes, latency, parser, kdump and remaining cases 1–9.
  - #3912 owns POWER host_dump repair. #3922 owns native and fresh-install proof.
  - #2803, #2818 and #2819 own qualification, POWER qualification and publication.
  - #3917 excludes migrations, new provider families, architectures and workflows.

## Threat model

- Added boundaries are local worker IPC, shared fixture state and temporary store
  access from a spawned worker. No production boundary widens.
- Trust the test runner and its own children. Treat a competing project as unauthorized
  to take occupied capacity. Other tests may share the same backend.
- Pass fixture settings privately, use generated identities and parameterized SQL,
  validate worker exits and never print credentials. Scope deletion to the generated
  bucket. Reap children before releasing the database and storage fixtures.
- No exposure to remote callers or real tenant data. A compromised runner is outside
  this test model because it already controls test execution and the Docker daemon.
