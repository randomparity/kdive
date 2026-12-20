# Trace runtime ownership for KDIVE 0.6.0 (#3919)

## Problem

When a worker loses its claim, its VM or stored objects may survive. Contributors need
to know which evidence a successor can trust before retrying or publishing a result.

## Scope

Link one dated contributor guide from the documentation index. Follow transitions through
the server, worker, reconciler, lifecycle witness, provider authority, Postgres and object
store. Group by operation so readers can follow an interrupted attempt across processes.
A component catalogue alone would split that evidence between owners.

Use the architecture, implementation, deployment files and tests at the named base revision.
Keep branch review reports distinct from that baseline. This assessment leaves runtime
ownership, callers, interfaces and release commitments unchanged.

### Failure model

- Actors and deployments — contributors examining tenant requests, workers, providers and
  operator recovery under Compose, Helm and systemd.
- Invariants and assets at stake — accurate attribution of permissions, stored results,
  cleanup, capacity and test coverage. A queue transition alone cannot prove a VM stopped.
- Accepted failure classes — later drift because the assessment identifies its revision.
- Covered elsewhere — #3906, #3909 and #3912 own fixes and hardware checks. #3924 runs
  experiments. #3920 decides architecture and scope. #3925 owns permanent tests, #3921
  production and contract changes, #3922 deployed proof, #2803 and #2818 qualification,
  and #2819 publication.

## Success

1. Trace admission and accounting, uploaded build, raw artifact authorization, provision,
   capture and teardown. Give each consequential transition its prior and next states,
   authorized actor, trust boundary, durable evidence, retry and publication conditions,
   recovery owner or ownership gap, and relevant test or gap. Identify seeded states.
2. Identify who establishes worker termination and what happens on failure for the
   distinct mechanisms across the three deployments, including systemd boot changes.
3. Use the three case reports to distinguish local defects, proof gaps and missing ownership.
   Separate installed daemon startup, reachable endpoint checks and recovery after probe
   failure in #3906. Include lease loss during a pause and interrupted cleanup. Give #3924
   interruption points and small disposable checks for provision, capture and teardown.

## Validation

- Guide judgments (1–3) — Mode: task-test-not-applicable. No executable consumer can
  establish whether a cited test actually crosses a handoff or what a review report proves.
  Check claims against handlers, repositories, recovery code, deployments, test setup and
  assertions, and attributed reports. Check paths with `just docs-paths`.
- Index navigation (1–3) — Mode: focused-test. Stage the guide link in `docs/README.md`.
  Expect `just docs-links` to report the missing guide, then pass once the guide exists.
