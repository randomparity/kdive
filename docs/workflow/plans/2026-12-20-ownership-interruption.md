# Ownership interruption experiment plan

Goal: give #3920 repeatable, bounded #3924 evidence without changing recovery behavior.
Architecture: current queue and worker objects dispatch real handlers through provider ports;
explicit barriers expose effects independently of rows. Existing disposable fixtures isolate
Postgres and storage; the opt-in exhibit stays outside the permanent suite.
Tech stack: Python 3.14, uv, pytest, psycopg and existing store fixtures.
Expected implementation size: 550–950 changed lines (M) — three shared-barrier cases, replay and evidence.

The original 550–850 estimate omitted independent timeout and live-lease witnesses needed to
keep worker exception handling and slow observations from invalidating the handoff. Their
negative controls and explicit admission reasons implement the existing criteria; scope and
M denominator 250 remain unchanged. The updated full branch review covers this estimate.

## Global Constraints

Python 3.14 with uv; existing dependencies only. Repository production targets Linux x86_64
and ppc64le; Linux arm64 experiment is a modeled observation, not native qualification.
No production changes or permanent test infrastructure. Use explicit barriers and database
clock observations rather than pre-expired jobs or timing guesses. Keep evidence sanitized.

## File map

- `docs/development/ownership-interruption/`: new opt-in exhibit and replay/evidence; owns the
  three interruption observations and controls (spec Success 1–5).
- `docs/README.md`: optional navigation link to the resulting evidence.
- This plan and its sibling spec: transient design record, retained as point-in-time history.

Current production owners and callers remain; no migrations, removals or compatibility paths.

## Task 1: Run and document the bounded experiment

Interfaces: consume existing queue/Worker/handler/provider-port functions and existing
`migrated_url`/`minio_store` fixtures. Emit sanitized ordered observations and assertions.
No later production caller consumes the exhibit; #3920 reads the evidence.

Verification:

- Mode: focused-test — duplicate/effect counters and handoff observations in the opt-in exhibit.
  Red: deliberate duplicate violates exact create count; green: restore provider and replay the
  entire exhibit with `just test-linux HEAD tests/ownership_exhibit -n 0 -s` after copying the exhibit
  into that path in a disposable committed checkout (document exact replay command).
  Also name `exhibit/test_handoff.py::test_expired_barrier_bites`: removing the independent
  release guard must fail its expected AssertionError check; and
  `exhibit/test_handoff.py::test_missed_live_window_bites`: removing the live-window rejection
  must fail its expected AssertionError check. Green replay requires zero skipped cases.
  The committed files live under `docs/development/ownership-interruption/exhibit/`; follow
  the [cross-platform prerequisites](../../development/cross-platform.md) before replay.
- Mode: task-test-not-applicable — human-readable evidence and interpretation have no executable
  consumer; review against captured events and independent database/store/provider observations.

Steps:

1. Reuse fixtures and handlers; introduce effect-entered/release/renewal-stop barriers, count
   calls separately from final identities. Ensure tasks and disposable resources close on failure.
2. Run normal provision control and duplicate perturbation. Observe expected red assertion then
   restore. Run claim-loss provision and inspect durable System/billing/job evidence.
3. Run capture writes/publication/retirement and modeled pause comparisons. Assert event ordering,
   inspect raw/redacted versions separately and disclose disabled/refused cleanup.
4. Run teardown barriers and one-slot admission plus authority-held comparison. Inspect protected
   mutation-obligation rows before and after cleanup evidence. The Run-owned artifact is an
   unrelated survival control; it does not establish System console/SysRq deletion timing.
   Leave that unmeasured timing explicit for #3920. Drive actual allocation release while
   destruction is blocked with an open obligation; record release status, durable Allocation
   state and the funded competing request. Repeat after destruction before terminal commit.
   Model the pause lock in the provider double and witness B with `pg_blocking_pids`.
5. Write replay and results with exact source revision and safe actions/questions. Run `just lint`,
   `just type`, `just docs-links`, `just docs-paths`; review and commit after green checks.

Acceptance: spec Success 1–5 has observed evidence or an explicitly justified refusal at its
required handoff. Missing prerequisites fail rather than silently skip. Cleanup is scoped to the
new disposable checkout and fixture resources; no shared temporary directory pruning.
