# Temporary Go bootstrap implementation

Goal: Build the existing developer tools on fresh Debian 12 without replacing system Go.
Architecture: Extend scripts/lib/setup-developer.sh with lazy compiler preparation and one
subshell lifetime around its existing Go build group. Preserve existing destinations/probes.
Stack: Bash >=4.4; Python3.14/pytest; official native Go archives.
Expected implementation size: 300–600 changed lines (M) — installer helpers, subprocess cases and Debian instructions.

## Global Constraints

Keep system Go, profiles, tool destinations and pins, hook policy and declared platform policy.
Go1.21+ automatic toolchain selection is a reuse capability, not a new project toolchain floor.

## File map and one coupled task

- scripts/lib/setup-developer.sh: retain installer ownership; add lazy temporary compiler
  preparation, digest verification, error messages and group cleanup. Existing shfmt and
  actionlint/Helm/gitleaks callers share compiler state; remove their direct install dispatch
  in favor of the scoped selected compiler. Installed-tool probes and destinations stay; force local probes, recheck unreadable metadata
  after compiler preparation, and retain existing missing-Go packages and postflight.
- tests/scripts/test_setup_developer.py: retain installer and formatter guarantees; add
  executable selection, ordering and cleanup evidence at fake external boundaries.
- docs/operating/install.md: document the implemented Debian path and failure remedies.

### Verification inventory and sequence

1. focused-test: missing/old/malformed/compatible Go selection and lazy matching-tool reuse;
   cover inherited nondefault GOTOOLCHAIN, initially absent distro Go and failed metadata;
   add subprocess tests, observe current behavior failing, implement private selection,
   run `just test-verbose tests/scripts/test_setup_developer.py`.
2. focused-test: native archive mappings, verification before extraction, unavailable transport,
   extraction and build failure, group cleanup and sibling reuse; add cases and observe red,
   implement temporary lifetime and contextual failures, run the same focused command.
3. focused-test: retained system Go and host/checkout formatter; retain existing isolation
   tests and verify a deliberate violation fails, restore and run the focused command.
4. task-test-not-applicable: prose installation guidance has no machine-consumed structure;
   review it against implemented behavior, then run doc links/path guards.
5. Run fresh isolated Debian12 native container with distro Go and real compiler/module
   downloads; record versions, formatter, sibling tools, system-Go retention and cleanup.
6. Run `just lint`, `just type`, `just lint-shell`, scoped documentation and decision-record checks and commit
   after green checks. Run `just test-linux <commit>` as the Mac regression gate.

No deferrals. BASE_BRANCH main. Final push uses the mandatory Linux pre-push `just ci`
adapter supplied by the campaign dispatcher; request it at exact reviewed head/base.
