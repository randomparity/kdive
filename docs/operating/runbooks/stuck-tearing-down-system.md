# Stuck `tearing_down` System

## External-boot history

This runbook covers a System that sits in `tearing_down` and has at least one external-boot
activation row. Such a System is residue from an ordinary teardown that ran before the worker
began refusing ordinary teardowns for any external-boot history
([ADR-0620](../../adr/0620-authority-owned-system-teardown.md), #2966). No new System reaches this
state. Only the authority teardown may finish it, because the provider-host authority owns the
host domain.

### Symptom

The reconciler logs one WARNING per System and cause:

```text
reconciler: system <system-id> is stuck in tearing_down with external-boot activation
<activation-id>; the ordinary teardown is refused (external_boot_teardown_not_supported), so no
job is requeued; run systems.teardown (<runbook>)

reconciler: system <system-id> is stuck in tearing_down behind authority-marked teardown job
<job-id> (<state>); this lane never replaces it, so re-run systems.teardown (<runbook>)

reconciler: system <system-id> is stuck in tearing_down behind authority-marked teardown job
<job-id> (<state>); no supported exit exists for it (<runbook>)
```

The reconciler does not log a System whose teardown job is `queued`, `running`, or `canceled`.
Use the queries below to find one.

### Confirm the state

With authorized read-only database access, list each such System with its Allocation,
Investigation, and newest activation:

```sql
SELECT s.id AS system_id, s.state, s.investigation_id,
       a.id AS allocation_id, a.state AS allocation_state, a.lease_expiry,
       e.id AS activation_id, e.state AS activation_state, e.cleanup_complete
FROM systems s
JOIN allocations a ON a.id = s.allocation_id
JOIN LATERAL (
    SELECT id, state, cleanup_complete FROM external_boot_activations
    WHERE system_id = s.id
    ORDER BY created_at DESC, id DESC
    LIMIT 1
) e ON true
WHERE s.state = 'tearing_down';
```

Then read its teardown job:

```sql
SELECT id, state, attempt, max_attempts, lease_expires_at, error_category,
       payload ? 'external_boot_authority_v1' AS authority_marked,
       payload ? 'authority_system_v1' AS authority_system_marked
FROM jobs
WHERE dedup_key = '<system-id>:teardown';
```

Read the job row as follows:

- **Unmarked and `failed`, with error category `conflict`.** This is the ordinary teardown that
  the worker refused.
- **Authority-marked and `running`, with `attempt` below `max_attempts`.** It is waiting for its
  lease to lapse. The next claim retries it with no action from you.
- **Authority-marked and `running`, with `attempt` at `max_attempts` and a past
  `lease_expires_at`.** It is exhausted. Re-run the teardown as described below.

### Recover

The authority teardown runs whatever the Allocation state, including after the lease expired.

1. Run `systems.teardown <system-id>`, which needs the project `admin` role. A platform operator
   outside the project can use `kdivectl ops force-teardown` instead. It calls `ops.force_teardown`
   and needs `platform_admin`, `--force`, and a reason. Both tools take the same route:
   - a failed unmarked job is replaced by an authority-marked teardown on the same job row;
   - a failed or exhausted authority-marked job is requeued on the same row.
2. Wait for the job with `jobs.wait`, then confirm with `systems.get` that the System is
   `torn_down`. The authority teardown records the `tearing_down->torn_down` transition in the
   audit log, in the same transaction as the teardown receipt.
3. If the Allocation is still `active`, release it with `allocations.release`. Close any bound
   Investigation with `investigations.close`.

### Limits

- **No route.** `external_boot_teardown_authority_unresolved` means the System has no
  unambiguous authority route. `systems.teardown` refuses it, as it does for a System in any
  other state.
- **Authority-System marker.** A teardown job carrying `authority_system_v1` belongs to a System
  with an authority-System binding. If that System also has no activation, it has no supported
  exit from `tearing_down`.
- **No manual state writes.** Do not write `systems.state` directly in either direction. A
  direct write to `torn_down` skips the authority teardown that destroys the host domain and lets
  `allocations.release` succeed while that domain still runs. A direct write to any other state
  uses a transition the System state machine does not have.

### Teardown after interrupted external-boot preparation

If materialization committed and preparation stopped before publishing its result, teardown
can install a higher-generation watermark over the original preparation. The authority uses
the original job's plan and checks its System, Run and activation against the suspended
operation. Local cleanup compares the materialization receipt and pre-stop intent with the
authenticated preparation history before it removes the owned projection. If another attempt of
the same boot job adopted the materialization, the authority checks the committed receipt and
each adoption against its own journal observation. The job may have advanced to a later attempt.

An activation retry can report `provider_conflict` with reason `predecessor_not_target`
when its predecessor has no completed preparation receipt. Keep the System and Allocation
fenced. A project admin can submit `systems.teardown` for that System. When the latest
watermark and the suspended PREPARE match the same boot job and activation, the worker
can attempt the existing authority cleanup. Check the teardown job before releasing capacity.

After the final unacknowledged teardown lease expires, submit a fresh `systems.teardown`
for the same System. A matching local teardown job, installed watermark and suspended prepare
allow the admin request to recycle that job. The next worker takes a new charged attempt.
Use a fresh idempotency key for that request. If its response is lost, repeat that same key
as the same project admin while the recycled job is queued or leased. It returns the original
job envelope while its ownership and newest activation still match.
If routing returns `external_boot_teardown_authority_unresolved`, keep the journal, System and
allocation fenced and check the job, activation and watermark with the authority operator.
A repeated `journal_conflict` with reason `preparation_plan_missing` or
`suspended_state_mismatch` means the authority could not confirm that history. Preserve
the journal, the original boot job and its plan, and the provider's private preparation
records. Check the deployed migration and authority versions and compare the approved
evidence with the named System, Run, activation and authority generation before retrying.
If the evidence conflicts, retain the allocation and escalate to the authority operator.
A later claim can return `pending_predecessor_missing` when the previous claimant stopped
between supersession and installation of its watermark. Preserve that journal for the
authority operator as well.

Two other local recovery states require operator inspection. Preserve the private files,
journal and database records, keep the allocation fenced and escalate to the authority
operator in each case.

- If complete recovery metadata or its temporary publication exists, the partial preparation
  receipt does not establish ownership of that published point. Preserve both for
  reconciliation with the original preparation authority. Completed-point cleanup follows
  its own operation and evidence requirements ([ADR-0620](../../adr/0620-authority-owned-system-teardown.md)).
- A prior teardown can remove the partial directory and stop before unlinking its private
  abort receipt. The receipt belongs to that teardown authority. Preserve it for the owning
  authority's retry or operator investigation if that authority has been superseded.

## Ordinary teardown after automatic recovery stops

For an ordinary teardown without an authority marker or unsettled activation, automatic repair
has one recovery admission per current teardown request. Each admission uses that job's existing
attempt budget. The allowance is durable across restarts and has no timed retry promise.
A missing teardown job consumes its admission when repair creates it. A prior failed job needs
positive evidence from the worker for retryable exhaustion or from the abandoned-job reaper
for exhausted leases. A succeeded or canceled job keeps its recorded outcome.

First read `systems.get`. If it has `data.recovery`, an interrupted teardown still holds the System
and no repair or restart can begin. `missing_evidence` names what is not proved and `next_step` says
what to do. When both proofs exist, the reconciler closes the change: a completed teardown moves the
System to `torn_down`, a partial one can be repeated, and an unknown one fails its job
(`change_result_unknown`). An unknown teardown is never repeated automatically: restart it with
`systems.teardown`. If that request is canceled while the Allocation is live, the reconciler runs it
once after the Allocation ended (#4017).

Read the failed job with `jobs.get`. Its `teardown_recovery_reason` is
`teardown_automatic_replay_exhausted` after consumed recovery fails,
`teardown_terminal_failure` for a permanent failure, or `teardown_result_unknown` when an
interrupted teardown was closed with an unknown result. Lease-expired rows without positive
reaper evidence require operator inspection. The reconciler warning names the stable
reason and this runbook. Original provider diagnostics remain on the failed job. With
`teardown_result_unknown`, recovery adds its own advice after the provider's `failure_message` and
sets `failure_detail_reason` to `change_result_unknown`, in place of any the provider left.

After correcting the cause, an admin invokes `systems.teardown` with a new or omitted
`idempotency_key`, then polls `jobs.wait` and confirms `systems.get` reports `torn_down` before
releasing the Allocation. Reusing the original key replays its recorded response. Replaying a
live job preserves the allowance; only an explicit restart of a failed or canceled job resets it.
The reconciler restarts a canceled teardown only if it was canceled while the Allocation was live,
once, after the Allocation ended (#4017). Otherwise an admin has to.
A platform admin can use the existing audited `ops.force_teardown` path across projects.
The external-boot authority recovery and safety limits above remain separate.
