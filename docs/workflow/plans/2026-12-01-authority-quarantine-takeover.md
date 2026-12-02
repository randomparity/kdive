# Implement quarantine takeover recovery

1. Use the existing authority-role database fixtures, canonical journal builder, and migration
   runner to reproduce the preallocated provision successor and terminal receipt ordering.
   Record the pre-fix outcome. Exercise the same calls on the upgraded schema, including the
   resolution check and a direct post-resolution compare-and-swap attempt.
2. In migration 0207 extend the existing resolve, journal and reconciler functions. Validate
   migration refusal at each partial confirmed prefix and interoperability with escaped UTF-8.
   Check
   each definition replacement against a unique anchor. Keep the canonical suffix check private.
   Verify rejection of mismatched evidence and the existing retained receipt, teardown and
   absence gates. Confirm retries preserve the original journal evidence and consumption time.
3. Add the recovery procedure to the exhausted authority System provision runbook. Check
   lint, type, affected database tests on Linux and documentation. Review the migration's role
   privileges and each state transition before the local handoff.

## Verification

Run `just test-verbose tests/db/test_migration_0207_authority_quarantine_takeover.py`
against a reachable Linux Postgres container. Before implementation, successor resolution and
watermark append succeed on the terminal predecessor and the legacy reconciler consumes zero.
After upgrading, repeat the calls, verify mismatch refusals and finish the supported teardown.
Pure operator prose has no independent executable gate. Verify the documented procedure through
the database-backed behavior checks and the repository's documentation checks.

Estimated source and test diff is 220–420 lines across the migration, database fixture and
tests, and operator runbook. The fixed design denominator is 250 changed lines from #3796.
