# Errors

Use the error category together with the producing tool's contract and the affected
object's current state to choose recovery. `ErrorCategory` and `RETRYABLE_BY_CATEGORY` in
`src/kdive/domain/errors.py` define the implemented category strings and retry classification.
This guide explains recovery decisions; the [tool reference](reference/index.md) owns
operation-specific reasons and preconditions.

## Identify what failed

Read the envelope guide (resource://kdive/docs/guide/response-envelope.md) for failure fields
and nested results. A request error does not necessarily mean the target object failed,
and a failed job does not establish that its Allocation expired.

Use structured context such as `data.reason`, `data.current_status`, or `data.failing_job_id`
when the producing tool documents it. These fields are not universal. A `current_status`
value can describe a terminal state; it does not promise the object will advance if you wait.
Human-readable `detail` is diagnostic text, not a stable field to parse. A lookup miss or
permission denial can deliberately omit information about the target.

## Interpret `retryable`

`retryable: true` means the category describes a potentially transient condition. It does
not prove that the request had no effects, that repeating a mutation is safe, or that the
job will receive another attempt. Check the affected objects and known job before deciding
to retry. `retryable: false` means a bare retry is not the recovery path; input, permissions,
capacity policy, or lifecycle state may need to change first.

Workers use the same category classification on the ordinary job failure path, but a
handler can explicitly mark an otherwise retryable failure terminal. Attempt exhaustion
can also fail a job with `retryable: true`. Continue an existing job with `jobs.wait`;
do not submit extra work to supply its retries. Tenant job envelopes do not expose attempt
counts. The async-jobs guide (resource://kdive/docs/guide/async-jobs.md) owns worker recovery,
transport resets, and retries after an uncertain mutation response.

## Common recovery decisions

These are examples, not a second copy of the taxonomy. For other categories, follow the
producing tool's result description and recovery guidance.

| Category | Recovery decision |
|---|---|
| `configuration_error` or `conflict` | Check input and lifecycle preconditions. Read the relevant object or job to distinguish work still in progress from a terminal state or a conflicting request. Waiting alone may not resolve it. |
| `not_found` | Verify the ID, project, and caller's access. The object may be absent or invisible to this caller; the error does not prove it was deleted. |
| `missing_dependency` | Identify the upstream requirement from the tool's contract and diagnostic context before creating or replacing anything. |
| `stale_handle` | Stop using the handle for the rejected operation and inspect its current state. For example, `allocations.release` can report a terminal allocation as stale and suggest `allocations.wait`; the row need not be gone. |
| `authorization_denied` | Use `session.whoami` to inspect current grants, then follow the safety-and-RBAC guide (resource://kdive/docs/guide/safety-and-rbac.md). Report the unmet requirement to an operator; repeating the denied call does not add a grant or profile opt-in. |
| `allocation_denied`, `quota_exceeded`, `capacity_exhausted`, or `queue_timeout` | Establish whether the blocker is policy, quota, compatible resources, or temporary capacity. Correct the relevant request or resolve the capacity constraint before requesting more work; see the [allocations reference](reference/allocations.md). |
| `lease_expired` | Determine which lease expired. An abandoned job can carry this category because its worker lease expired and its attempts were exhausted. Read the job and allocation state before deciding a replacement allocation is needed. |
| `transport_conflict` | Check the existing debug session and the attach tool's preconditions. Coordinate detachment with its owner before retrying; do not terminate another caller's session to clear contention. |
| `transport_failure`, `infrastructure_failure`, or `provisioning_failure` | Inspect the failed operation and target state. A transient category alone does not authorize replaying a mutation or recovering a terminal System in place. |
| `symbol_not_found` | Check the symbol and the returned hint. An inlined, optimized-away, or addressless symbol will not become resolvable by repeating the same lookup; see the [debug reference](reference/debug.md#debugresolve_symbol). |

## An incomplete snapshot restore

`restore_incomplete` means the reconciler found a System stuck restoring with no restore
job able to finish it and no more specific retained failure category. The System becomes
`failed`; its disk state cannot be assumed to match either the snapshot or the pre-restore
guest. The category is non-retryable. Other failed restores can retain their original job
category, so this is not the only error a restore can report.

Inspect `systems.get`, any cited job, and the allocation with `allocations.wait`.
The current System state machine has no outgoing transition from `failed`: retrying the
restore cannot recover it. `systems.teardown` reclaims the System's provider resources and
leaves it `failed`. Failed-System responses suggest `allocations.release` and `allocations.request`;
follow their [preconditions and returned state](reference/allocations.md) before provisioning
a replacement. A terminal allocation may already be unavailable for release.

After the allocation ends, KDIVE tears the failed System down once, which deletes its disk. The
allocation of a failed System can end within minutes, without a release. Ask an operator at once if
you need the disk. Do not assume that the teardown succeeded either: while it has not, the slot stays
in use. Snapshots belong to the original System and cannot
be restored onto its replacement. Create new snapshots after rebuilding the guest.

## A host at capacity

`allocation_denied` with `data.reason` `at_capacity` means that every slot of the host is in use.
`in_use` counts them across all projects. `in_use_own_projects` and `in_use_other_projects`, and
likewise `in_use_by_state`, count live allocations. `in_use_held_only` counts the other slots, whose
allocation ended but whose guest is not confirmed gone. They return when the cleanup finishes; if they
do not, ask the operator to follow the held-slot runbook. Request with `on_capacity="queue"` to wait
for a slot.

`configuration_error` with `data.reason` `host_unschedulable` means that the host was cordoned or
removed, or became unavailable, during the request, or that a leaked domain closed it. If you asked for a kind or a pool, repeat the
request: it then chooses among the remaining hosts. If you named the host, use
`resources.availability` to choose another. A queued request is not refused; it waits for a matching
host.

## An incomplete reprovision

`reprovision_incomplete` means that a reprovision job ended before the rebuild did, and that no
better reason was recorded. The job was canceled, lost its last attempt, or was interrupted in a
way that left the result unknown. The System becomes `failed`, and its guest and disk may be
missing or only partly rebuilt. The category is non-retryable. Other failed reprovisions keep
their original job category.

The System stays `reprovisioning` until KDIVE has proved that an interrupted provider call has
ended. Until then `data.recovery` on `systems.get` names what is missing.

KDIVE queues a teardown of what the rebuild left, except in these cases:

- No call of the rebuild changed anything, so the old guest should still be there.
- It is unknown whether the old guest was removed. KDIVE never repeats such a call by itself.
- The System already has a teardown job, for example one that was canceled earlier.

When the allocation ends, KDIVE tears down what is left, except in the last two cases. A teardown that
was canceled while the allocation was live still runs once then, unless a removal of the guest that began
after the teardown was requested has an unknown result. In the other cases, if
an automatic teardown fails, or to remove the guest earlier, call `systems.teardown`. It reclaims the
System's provider resources, including its disk, and leaves it `failed`. To rebuild, use `allocations.release` and
`allocations.request`, following their [preconditions and returned
state](reference/allocations.md).
