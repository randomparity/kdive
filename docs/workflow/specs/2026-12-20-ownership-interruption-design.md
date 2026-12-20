# Disposable ownership interruption evidence

## Problem

#3924 needs observations of external effects across claim loss before #3920 chooses recovery
rules. A database fence alone cannot establish ownership of a domain, pause or stored object.
The approved charter is [WORK:SCOPE](https://github.com/randomparity/kdive/issues/3924#issuecomment-7895358707).

## Scope

Use the current provider ports, two registered workers, real Postgres queue and reconciler,
and disposable versioned object storage. Put the opt-in exhibit and its replay instructions
under `docs/development/`; reuse repository fixtures in a disposable checkout. Production code,
permanent tests, native qualification and architecture selection retain their charter owners.

Retain ownership: workers dispatch; queue fences attempts; handlers guard domain transitions;
provider doubles expose effects; reconciler owns cleanup. No caller migration or obsolete path
removal is selected. A new permanent harness would preempt #3925; a static audit cannot observe
competing workers. The disposable exhibit is the smallest approach that measures this handoff.

## Success

1. Provision: hold A after domain/overlay effect before acknowledgement; interrupt renewal,
   observe B reclaim or justified refusal, resume A; count calls and surviving identities,
   System/billing/job rows. Count detection must fail on an injected duplicate.
2. Capture: hold A after raw/redacted writes before publication; inspect attempts, publication
   owner and cleanup independently. Observe A retired with drained data and retained fences,
   B readable, or record a refused sweep and why. Seed fresh retention baseline, positive
   retention days and open Investigation consistently in the disposable fixture.
3. Pause model: lose A's lease while paused, observe B waiting on the System lock, fail A's
   restoration, count second dump/publication; compare a guest paused before A. The double holds
   the matching System advisory lock through restoration; observe B blocked by that backend using
   `pg_blocking_pids` before releasing A. This lock lifetime is modeled. Keep System
   crashed. This models the #3912 concern; it does not execute POWER commit aef7f8bdb.
4. Teardown: interrupt A with an open obligation while destruction is blocked, then separately
   interrupt after destruction before terminal commit. At each boundary drive actual release
   while cleanup is outstanding, record its response and Allocation state, then make an otherwise
   funded eligible request on the one-slot host and record grant or denial reason. Observe B
   reclaim or refusal and late A. Compare authority-held cleanup and record evidence for reuse,
   repeated destruction or unresolved ownership. The protected witness is the open mutation
   obligation. A Run artifact is an unrelated survival control; System artifact deletion timing
   remains unmeasured and explicit for #3920.
5. Record exact source revision, replay, ordered events, owner, provider state/calls, rows,
   storage versions, result and safe action/question per case. Include normal control and
   deliberately failing known-violation check. Distinguish product failure, missing contract
   and fake limitation. Do not interpret an unavailable arm as passing evidence.

## Failure model

- Actors and deployments: trusted local operator, disposable Linux checkout, isolated Postgres
  and versioned store; shared provider double, two registered worker objects, reconciler repairs.
- Invariants and assets: truthful event order, attempt identity, protected rows/capacity and
  publication/retirement ownership; disposable resources only; no host/tenant artifacts.
- Accepted failure classes: the double cannot prove libvirt, guest pause or POWER execution;
  those limits must appear beside results. Bounded synchronization timeout is a failed experiment.
- Covered elsewhere: #3920 decisions; #3921 production changes; #3925 permanent regressions;
  #3922 deployed proof; #2818 native POWER; #2803 qualification; #2819 publication;
  #3906 startup; #3909 collector; #3912 POWER fix.

## Threat context

- Boundary inventory: fixture-generated worker credential objects enter the existing Worker
  and heartbeat seam; parameterized queries and synthetic store output reach disposable
  backends; selected observations become public evidence. No production boundary is added.
- Actor model: the trusted local operator from the Failure model controls the checkout and
  disposable fixtures. The exhibit uses no tenant artifacts or operator credentials.
- Controls: existing worker-registration fixtures supply credentials; the trace selects holder
  identity and lease facts rather than credential values. Existing Postgres/store fixtures
  own resource cleanup. Parameter binding preserves SQL values; public evidence is sanitized.
- Out of scope: deployment and real-provider threats remain with the existing Failure model
  owners. This experiment does not establish protections in a deployment or qualify native code.

## Global Constraints

Python 3.14 with uv; existing dependencies only. Repository production targets Linux x86_64
and ppc64le; Linux arm64 experiment is a modeled observation, not native qualification.
No production changes or permanent test infrastructure. Use explicit barriers and database
clock observations rather than pre-expired jobs or timing guesses. Keep evidence sanitized.

## Validation

Run exhibit in Linux using existing disposable fixtures. First perturb duplicate detection,
observe assertion failure, restore and run controls plus interruptions. Run lint, whole-tree
type checks and doc guards. Final full local verification belongs to the actual pre-push hook
running `just ci` in supported Linux placement; CI is separate evidence.
