# Exhausted authority System provision

This runbook covers an authority-owned System that never reached its first activation and whose
`provision` job lost its worker on the final attempt before the provider authority wrote a
terminal receipt. No retry or repair path exists for that job: only the authority may
terminalize it, and the job has no attempts left. The supported exit is an explicit teardown
whose absence receipt discharges the job
([ADR-0754](../../adr/0754-receipt-bound-authority-system-discharge.md), #3143).

## Symptom

- `allocations.release` answers `conflict` with reason
  `authority_system_preactivation_mutation_fenced` and next actions `systems.get` and
  `systems.teardown`.
- `systems.get` shows the System in `provisioning`.
- The System's `provision` job stays `running` with `attempt` equal to `max_attempts` and a
  `lease_expires_at` in the past.

## Confirm the state

With authorized read-only database access:

```sql
SELECT id, state, attempt, max_attempts, lease_expires_at, created_at
FROM jobs
WHERE kind = 'provision'
  AND payload #>> '{authority_system_v1,system_id}' = '<system-id>';
```

## Recover

1. Run `systems.teardown <system-id>`, which needs the project `admin` role. It queues the
   authority-owned preactivation teardown. That teardown supersedes the lost provision attempt
   and asks the provider authority to prove the System's domain and storage absent.
2. Wait for the teardown job with `jobs.wait`, then confirm with `systems.get` that the System
   is `torn_down`. The System reaches `torn_down` only when the authority's
   preactivation-absence receipt is consumed.
3. Release the Allocation with `allocations.release`. A consumed absence receipt admits release
   even though the System never activated; no other operation is admitted by it. The
   reconciler's lease-expiry sweep and orphaned-allocation reaper use the same admission, so
   the Allocation may already be `expired` or `released` when you get here.

The reconciler then cancels the exhausted `provision` job. The canceled job's `result_ref`
holds the absence receipt digest. The job keeps its attempt count and receives no new attempt.

## Limits

- **Authority unavailable.** The teardown job retries each time its lease lapses, about every
  five minutes, until `attempt` equals `max_attempts` (three for a new job). It then stays
  `running` and nothing retries it. Restore the authority service, then run `systems.teardown`
  again. It restarts the same job and adds the job's current `max_attempts` to its budget, so
  each restart grants as many attempts as the job already had: three, then six, then twelve.
  `ops.force_teardown` does not restart it; it replays the stuck job unchanged. Fix the cause
  first. If the authority already proved absence and the worker died before finalizing,
  `systems.teardown` returns the same job without restarting it and the job stays `running`; the
  reconciler's teardown repair finishes it, so the reconciler must be running. If the job stays
  `running` across reconciler passes, check the reconciler log for
  `authority System teardown attempt <id> still has core cleanup (System <system-id>)` or
  `authority System teardown repair failed for attempt <id> (System <system-id>)` and fix that
  cleanup; a `authority System teardown attempt <id> was superseded (System <system-id>)` line
  means the repair will not finish it. The `<id>` is an authority attempt; match the line to this
  System by its `<system-id>`. See
  [Recovering an allocation stranded by a failed authority-owned provision](live-testing.md#recovering-an-allocation-stranded-by-a-failed-authority-owned-provision).
  Do not edit job or System rows by hand.
- **Retained quarantine.** If the authority cannot prove absence, it retains the System in
  quarantine and the teardown retries. Release stays refused until absence is proven.
- **Another System on the Allocation.** Release checks every System the Allocation ever held.
  An absence receipt for one System does not excuse another that is still restricted.
- **No manual state writes.** Writing `systems.state` or the job row directly skips the
  authority's absence proof and can let `allocations.release` free a host whose domain still
  runs.

## Retained provision receipt followed by a takeover

A different failure can leave the provision receipt at sequence 7 and the ownership head
at sequence 10. A replacement provision worker allocated its attempt before the original
task finished. The authority then journaled that replacement's takeover before the
reconciler consumed the original retained quarantine. Teardown can exhaust all its attempts
with the guest and storage still present.

With authorized read-only database access, inspect the System and both attempts.

```sql
SELECT o.state, o.journal_sequence, o.journal_phase,
       a.id = o.current_attempt_id AS current_owner, a.generation, a.operation,
       a.state AS attempt_state, a.terminal_head_sequence, a.receipt_disposition, a.consumed_at
FROM authority_system_ownership AS o
JOIN authority_system_attempts AS a ON a.system_id = o.system_id
WHERE o.system_id = '<system-id>'
ORDER BY a.generation;
```

1. Before upgrading, stop admission of new authority work. Gracefully stop the provider
   authority and allow its own requests to drain. A worker lease can expire while the authority
   continues running its provision task. Check for a clean service exit. Keep the original
   database and authority journal together throughout recovery.
2. Apply the release containing migration 0207 through the normal migration runner. It refuses
   a partial confirmed takeover that ended at `watermark-installed` or `takeover-superseded`
   after an unconsumed terminal receipt. If migration reports a System in that state, retain
   its journal and database and investigate the interrupted takeover before retrying.
3. Restart the authority and application services. Once teardown is requested and the
   provision lease has expired, allow the reconciler to run. Rerun the query. The original
   retained provision should now be superseded and consumed. Its receipt and the three
   takeover records remain available. A mismatch in receipt binding or journal ancestry
   leaves the receipt pending. Preserve the evidence for investigation if it stays pending.
4. If the teardown job exhausted its lease, use `systems.teardown` again as project admin.
   Wait with `jobs.wait` and check `systems.get`. Release the Allocation only once the
   authority has verified absence of the domain and storage and the System is `torn_down`.
   The retained provision receipt alone leaves release fenced.
