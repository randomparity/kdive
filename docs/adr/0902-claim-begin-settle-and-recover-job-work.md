# 0902 — Claim, begin, settle and recover job work

## Status

Proposed

Follows the recovery rule in the
[approved 0.6.0 design](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#recovery-rule)
and [ADR-0883](0883-minimum-0-6-0-architecture.md). Until #3932 implements it, current behavior and
ADRs apply.

## Context

A worker takes a job from the Postgres queue and holds it with a lease that it keeps renewing. If
renewal stops, another worker may take the job. That protects the job row, not the virtual machine:

- A provider call runs in a thread that keeps going after the lease is lost (`jobs/worker.py`), and
  the libvirt daemon can finish a request after the program that sent it has died.
- Handlers commit the System or Run first and the job later, so a crash leaves them disagreeing.
- A job is matched by worker and attempt number, but recycling a job resets the attempt to zero, so
  an old pair can become valid again (`jobs/queue.py`).
- Some repairs wait 15 or 30 minutes and then assume that the old handler has stopped.

Words used below: a *change* is one provider call that alters something outside the database. Its
*target* is what it alters: a System with its domain, disks and staged files, or else a Run's
uploads or an image. A *hold* blocks new changes to a target.

## Decision

We will number every claim, record every change before making it, and never let anyone act on a
target while an earlier change to it is unaccounted for. One internal service makes these decisions
for the server, workers and reconciler. Public tools and provider port signatures do not change.

### 1. Number every claim

Each job has a claim number that rises every time a worker takes it and never goes back, even when
the job is recycled. It travels on the `Job` that handlers already receive, and every later write
checks it. Attempt numbers only count retries. A lease that expired but was not taken over may still
be renewed, as today: renewal and takeover both lock the job row, so only one wins.

### 2. Record each change before making it

A new `effects` table holds one row per change per attempt: the target, the operation and its inputs
(never secrets), the claim, and the worker process making it. To *begin* a change, one short
transaction checks that the job is running, the claim number matches, the lease has not expired on
the database clock, the worker process is still registered as active, the target's state allows the
change, and nobody else holds the target. It then saves the row. The worker makes the call right
after the commit, outside any transaction. **No row means nothing was started.** A row means the
call may have been made.

- *Lost reply.* The worker picks the row's ID beforehand. If the reply to the commit is lost, it
  repeats the same begin with the same ID. The repeat makes the same checks and finds or creates the
  row. Without a clear answer, the worker does not make the call. A live worker that knows it never
  made the call may close its row as "not started".
- *Several changes in one job.* Each gets its own row and all the checks. Between them the target
  stays reserved for the job while its current claim has any row there.
- *The same change again.* Within one request, a change is the same if operation, target and inputs
  match. A retry that finds it completed checks that the result is still there and reuses it. The
  same operation and target with different inputs is a conflict, and the job stops. Per-attempt
  values, such as a unique object key, are not inputs. Recycling a job starts a new request, so
  completed rows are not reused, but unfinished rows still hold the target.
- *Target busy.* Begin refuses instead of waiting. A job that has started nothing goes back to the
  queue for a short delay and is not charged an attempt.
- *No external change.* A handler that only writes the database needs no row; its writes and the job
  finish in one transaction. A read-only provider call needs no row either. Both still need a valid
  claim to save anything.

### 3. Finish in one transaction

One transaction closes the effect row and updates the System or Run, the job, billing and audit. It
first checks the claim number, the lease and the target again, so a worker that lost its claim
cannot publish a result. After a lost reply, the worker reads its row to see whether the finish
committed. Earlier rows of the same job are closed as it goes.

| What happened | What the finish does |
| --- | --- |
| Success | Records the result and starts billing where that applies. |
| Definite failure, attempts left | Closes the row and returns the job to the queue. |
| Definite failure, final or no attempts left | Closes the row and fails the job and its System or Run together. |
| Unknown outcome | Leaves the row unfinished. If attempts are used up, the job fails and the hold stays. |

A failure is definite only when the provider adapter recognizes the error and knows the resulting
state. A timeout, a dropped connection or an unfamiliar error is unknown. The worker notes that its
call returned, then recovery looks at the target.

This replaces the separate commits in `_finalize_handler`, `_record_system_failure` and the
provision handlers. A System still records its own failure category
([ADR-0492](0492-system-records-its-own-failure-category.md)), but in this transaction. Run steps
have no owner check today (`db/idempotency.py`); they will carry the claim number, and their
30-minute takeover goes.

### 4. An unfinished row is a hold

The hold lasts until the row is closed, even if the job expired, failed or was canceled. It also
keeps the physical slot occupied, separately from the allocation and billing: a user's lease and
charges can end while the slot stays blocked. No force option skips a hold.

### 5. Recover by looking first

If a job's lease expires while it has an unfinished row, the queue does not give the job to another
worker until the old worker has *finished* or is *proven dead*. Waiting therefore uses no attempts.

- **Finished** means the call and its helpers returned and the worker said so on the row. A canceled
  Python task does not count, because its thread keeps running.
- **Proven dead** means evidence from the existing systemd witness: that exact service run has
  exited and its process group is empty, a later run of the same service exists, or the host has
  rebooted. An expired lease proves nothing.

The provider must also be *proven idle*: either it gave the old worker a definite reply, or the
table below supplies the evidence. Then the shared service looks at the target and does one of
these, checking the evidence again under the target's lock:

1. The change completed: accept it through a normal finish by the current claim. If the job has
   already ended, record what was found and leave the rest to teardown.
2. Nothing happened: close the row and retry within the existing attempt limit.
3. It is half done: only a call known to be safe to repeat, or an authorized teardown, may continue.
4. It cannot tell: keep the hold.

A new `data.recovery` field in existing job and status responses names the affected object, the last
confirmed step, the missing evidence and a safe next action. A host reboot proves that old processes
are gone, not what they left behind, so disks, domains and stored objects are still inspected. If
the witness is down or its evidence is missing, the hold stays.

### 6. Cancel stops new changes, not running ones

Cancel, begin and finish all lock the job row, so one goes first. If cancel comes before begin,
begin is refused. If begin came first, the job becomes canceled, but the call runs on and its row
holds the target. If finish came first, cancel reports that the job already ended, as today.

When the running call returns, its worker may still close its row and record facts that follow from
it: release a build, drop a run step, mark devices lost. It cannot turn the job into a success. The
same applies if the job was failed because its lease ran out. Cleanup that needs another change is
left to teardown. A canceled boot may therefore have no saved console log.

### 7. How existing parts change

- **Teardown.** A retry after failure reuses the same job. Admin requests, scheduled repair and
  on-demand repair all call one decision under the System lock. At most one automatic retry follows
  each request, with the same proof as any other retry
  ([ADR-0843](0843-bound-automatic-ordinary-teardown-replay.md),
  [ADR-0872](0872-ordinary-teardown-lease-expiry-replay.md)). A repeated idempotency key returns the
  stored answer and starts nothing. Keys are deleted after seven days; a later repeat is a new
  request, which still cannot pass a hold. Teardown may start from any leftover state, but only once
  other unfinished rows on the System are resolved.
- **Server and reconciler.** The server runs the debugger and the reconciler removes leaked domains,
  with no job, claim or lease. Their "worker" is the exact run of that service, and we extend the
  systemd witness to both services and their helpers. Each call that changes a guest gets its own
  row, and nobody takes it over until the call finishes or that service run is proven dead. The
  leaked-domain cleanup begins under the System lock, instead of checking, unlocking and then
  destroying. It removes only a domain it can identify exactly; a name match alone is left for
  inspection.
- **Lock order.** Object locks in the existing order (`db/locks.py`) come first, then the worker
  process lock, the job row and effect rows. No database lock is held during a provider call. Power
  control holds one today; its own begin would wait on it forever, so the effect row replaces it.
- **Reprovision.** Today one port call tears down and rebuilds. We use the two existing calls
  instead, each with a row, and check the claim and cleanup between them.
- **Force crash.** The System stays `crashing` until a crash is observed or teardown takes over.
  [ADR-0325](0325-force-crash-crashing-state.md) lets a retry report `crashed` from the marker
  alone; that ends.
- **Console logs.** Two adapters also write the artifact row when saving a log. The adapter gets the
  claim through the existing `ProviderInvocation` ([ADR-0900](0900-explicit-provider-invocation.md))
  and checks it in that write.

### Proof that the provider is idle

libvirt is the largest risk. It queues an accepted request to a pool of threads and runs it without
checking that the client is still connected ([server source][rpc]). Its job query shows only the
operation running now, not requests still waiting ([driver source][driver]). So a dead worker and a
quiet domain are not enough.

Two things help. First, our local provider sends one libvirt request at a time and waits for the
reply, and only one change per target can be unfinished. Seeing the effect of the *last* request a
call can send therefore implies that none is waiting. Second, a libvirt daemon that has exited
cannot run old requests. A host reboot proves that exit. A daemon restart should too, but nothing
collects that evidence today.

*Verified* means read in source or tested; *inferred* means reasoned and still to be tested on a
real host. Every row also needs the old worker finished or proven dead. Missing evidence means
unknown, and **unknown means hold**.

| Operation | Evidence that no request remains | Confidence |
| --- | --- | --- |
| Any libvirt call | The host has rebooted since, or (*inferred*) the daemon that took it has exited | Verified for reboot |
| Create and first boot | None: a running domain may still have a failure cleanup waiting | Unknown |
| Destroy and undefine | The domain is gone; undefine is the last request | Inferred |
| Power on, or boot after install | Running under a new libvirt instance number, same daemon; create is last | Inferred |
| Power off | Off with reason "destroyed". After a clean shutdown a fallback destroy may be waiting | Inferred; otherwise unknown |
| Reset, reboot, crash by NMI | None: libvirt confirms the request, not what the guest did ([API][api]) | Unknown |
| Install: files, disk edits | Writers and the disk-editing appliance run in the worker's process group, which is empty | Verified in configuration |
| Install: new definition | The stored definition changed to exactly the new one; it is the last request | Inferred |
| SysRq | The kernel's SysRq line reached the console after the row was saved | Inferred; otherwise unknown |
| Core capture | Reads: worker process group empty. Forced power-off: as for power off | As in those rows |
| Upload, unique key | None needed: a create-only write plus a marker blocks late data ([ADR-0786](0786-vmcore-retention-write-fence.md)) | Verified |
| Upload, fixed key (console) | None: a late write can replace newer data | Unknown; needs a unique key |

## Consequences

- Two workers can no longer change one target at once, and job, object and billing records agree.
  The cost is a migration, a change to every handler, and a short transaction before each change.
- **Some crashes will block a machine until an operator acts.** If a worker dies during a libvirt
  call and the table gives no proof, today's only accepted remedy is a host reboot. Provider work
  (#3934) and native tests (#3922) should establish whether a daemon restart is enough.
- A stuck call holds its target until its worker service is stopped. A boot holds the System while
  it waits for the guest. Power and crash jobs that can cut in today will wait, and debugger calls
  will be refused.
- **One table, not the earlier step records plus attempt history.** The cost: if an attempt dies
  before starting a change, the database does not show who held it. The attempt still counts.
- **Teardown reuses its job, not a new linked one.** The cost: the old job's error is overwritten.
  Its effect and audit rows remain.
- **Inventory file export (#3982) does not use the table.** It replaces one file atomically and
  never retries by itself, so a lock and an audit entry before the write should be enough. The cost:
  after a crash, someone must compare the file with the audit entry. This is a proposal for #3982 to
  verify. Neither safeguard exists today, and the write runs in a thread that can outlive a canceled
  request, so the lock must last until that thread ends.

## Considered & rejected

- **Fix each handler separately.** judgment: every handler, repair and teardown path would need the
  same rules, and one that differed would break the rest.
- **Use longer leases.** verified: a lease limits who may update the job row; it does not stop a
  provider thread or a queued libvirt request. A longer one only delays recovery.
- **Run provider calls in a separate service.** judgment: ADR-0883 rejected the extra privileged
  service, journal and recovery protocol for a single local provider.
- **Reserve and dispatch in two steps.** judgment: a second write just before the call would show
  that some crashed attempts never called. The gap between that write and the call would remain, so
  recovery would still have to look. We accept some extra inspections for one state fewer.

[rpc]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/rpc/virnetserver.c
[driver]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/qemu/qemu_driver.c
[api]: https://libvirt.org/html/libvirt-libvirt-domain.html
