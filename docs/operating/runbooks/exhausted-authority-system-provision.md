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

### Prepare the maintenance window

Stop new worker requests to this authority and quiesce other clients of the database and
provider storage. Keep the guest and its backing storage intact. The shipped authority
runs under Python's `asyncio.run`. Its shutdown closes the listeners and waits for its
shielded operations to finish. The shipped systemd stop signal is SIGTERM, which exits
Python before that drain. A worker stop or an inactive unit alone cannot establish completion.

For the shipped systemd service, arrange **one SIGINT to the main Python process** with no
forced timeout. In the maintenance window, install a dedicated temporary runtime drop-in
for `kdive-external-boot-authority.service` containing:

```ini
[Service]
KillMode=mixed
KillSignal=SIGINT
SendSIGKILL=no
TimeoutStopSec=infinity
WatchdogSec=0
Restart=no
```

Reload the manager with `systemctl daemon-reload`. Check the effective settings with
`systemctl show kdive-external-boot-authority.service -p MainPID -p KillMode -p KillSignal -p
SendSIGKILL -p TimeoutStopUSec -p WatchdogUSec -p Restart`. Verify the PID is the authority
Python process and the values match the drop-in. Record its PID and restart count. Run
`systemctl stop kdive-external-boot-authority.service` once. While a request remains inside
a provider operation the stop can stay pending. Leave it pending and investigate if it exceeds
your window. A second interrupt, a forced kill or a watchdog termination invalidates the drain.

Confirm the main process exited after the single SIGINT, with no timeout, forced termination,
restart or authority error in the unit journal. Check the System's final database phase and
sequence using the query above and preserve the matching authority journal. A partial confirmed
takeover blocks migration. Keep the old code, configuration, and a restorable coordinated backup
of the database, object store, authority journal, private intent and provider storage including
domain metadata and the backing chain. Use the site's privileged backup service and supported
snapshot procedure for an existing guest. Restrict access to the combined backup and restored
copies to principals authorized for every data source it contains. Test the restore before
changing the schema. Verify the restored System journal directories and files belong to the
configured authority account, with exact modes `0700` for directories and `0600` for files.

### Upgrade and finish teardown

1. Apply the release containing migration 0207 through the normal migration runner. It refuses
   a partial confirmed takeover that ended at `watermark-installed` or `takeover-superseded`
   after an unconsumed terminal receipt. If migration reports a System in that state, retain
   its journal and database and investigate the interrupted takeover before retrying.
2. Install matching server, worker, reconciler and provider-authority packages. On a source
   deployment, sync the release's locked dependencies and the configured live group. Refresh the
   fixed worker lifecycle environment, rebuild and verify its capture-bootstrap manifest with
   its installed interpreter, and verify the authority's staged package revision. Preserve the
   provider installation manifest and its original bindings. Remove only the temporary drain
   drop-in, reload the manager, then start the services and confirm authority journal readiness.
   Once teardown is requested and the provision lease has expired, allow the reconciler to run. Rerun the query. The original
   retained provision should now be superseded and consumed. Its receipt and the three
   takeover records remain available. A mismatch in receipt binding or journal ancestry
   leaves the receipt pending. Preserve the evidence for investigation if it stays pending.
3. If the teardown job exhausted its lease, use `systems.teardown` again as project admin.
   Wait with `jobs.wait` and check `systems.get`. Release the Allocation only once the
   authority has verified absence of the domain and storage and the System is `torn_down`.
   The retained provision receipt alone leaves release fenced.
