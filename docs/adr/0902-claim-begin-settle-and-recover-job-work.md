# 0902 — Claim, begin, settle and recover job work

## Status

Proposed

Follows the recovery rule in the
[approved 0.6.0 design](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#recovery-rule)
and [ADR-0883](0883-minimum-0-6-0-architecture.md). Until #3932 implements it, current behavior and
ADRs apply.

## Context

A worker takes a job from the Postgres queue and holds it with a *lease*, a time limit that it keeps
extending. If that stops, another worker may take the job. That protects the job row, not the
virtual machine:

- A provider call runs in a thread that keeps going after the lease is lost (`jobs/worker.py`), and
  the libvirt daemon can finish a request after the program that sent it has died.
- Handlers commit the System or Run first and the job later, so a crash leaves them disagreeing.
- A job is matched by worker and attempt number, but recycling a job resets the attempt to zero, so
  an old pair can become valid again (`jobs/queue.py`).
- Some repairs and step takeovers wait 15 or 30 minutes and assume that the old handler has stopped.

Words used below: a worker's *claim* is one turn at holding a job. A *change* is one provider call
that alters something outside the database. Its *target* is what it alters: a System with its
domain, disks and staged files, or else a Run's uploads or an image. A *hold* blocks new changes to
a target.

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
  row. Without a clear answer, the worker does not make the call. A live worker that never made the
  call closes its row as "not started".
- *Several changes in one job.* Each gets its own row and all the checks. Between them the target
  stays reserved while the job is running and its current claim has a row there.
- *The same change again.* Within one request, a change is the same if operation, target and inputs
  match. A retry that finds it completed checks that the result is still there and reuses it. The
  same operation and target with different inputs is a conflict, and the job stops. Per-attempt
  values, such as a unique object key, are not inputs. Recycling a job starts a new request, so
  completed rows are not reused, but unfinished rows still hold the target.
- *Target busy.* Begin refuses instead of waiting. A job that has started nothing goes back to the
  queue for a short delay and is not charged an attempt. A job that has already made a change ends
  its attempt as a retryable failure, which frees what it had reserved.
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
| Unknown outcome | Leaves the row unfinished. The job waits for recovery, or fails if no attempts are left. The hold stays. |

A failure is definite only when the provider adapter recognizes the error and knows the resulting
state. A timeout, a dropped connection or an unfamiliar error is unknown. The worker keeps trying to
record on the row that its call returned, and recovery then looks at the target.

This replaces the separate commits for a job, its System or Run, and a System's failure category
([ADR-0492](0492-system-records-its-own-failure-category.md)). Run steps have no owner check today
(`db/idempotency.py`); they will carry the claim number, and their 30-minute takeover goes.

### 4. An unfinished row is a hold

The hold lasts until the row is closed, even if the job expired, failed or was canceled. It also
keeps the physical slot occupied, separately from the allocation and billing: a user's allocation
and charges can end while the slot stays blocked. Closing the row does not free the slot; removing
the domain and disks does. No force option skips a hold.

### 5. Recover by looking first

The reconciler checks every unfinished row whose worker may be gone or whose call ended without a
clear result, including rows of jobs that have ended. The queue does not offer a job again until
recovery has settled its unfinished rows, so waiting uses no attempts. Recovery first needs the old
worker to be *finished* or *proven dead*:

- **Finished** means that the call and its helpers returned and the worker said so on the row. A
  canceled Python task does not count, because its thread keeps running.
- **Proven dead** means evidence from the systemd witness, our existing service that watches the
  workers: that exact service run has exited and its *control group* (every process systemd started
  for it) is empty, a later run of the same service exists, or the host has rebooted. An expired
  lease proves nothing.

The provider must also be *proven idle*: either it gave the old worker a definite reply, or the
table below supplies the evidence. Then recovery looks at the target and does one of these, checking
the evidence again under the target's lock:

1. The change completed: close the row as completed. The job's next claim reuses the result (section
   2) and finishes normally. If the job has ended, teardown removes what is left.
2. Nothing happened: close the row. The job may retry within its existing attempt limit.
3. It is half done: close the row as half done. From then on, only a call known to be safe to
   repeat, or an authorized teardown, may change the target.
4. It cannot tell: keep the hold.

A new `data.recovery` field in existing job and status responses names the affected object, the last
confirmed step, the missing evidence and a safe next action. A host reboot proves that old processes
are gone, not what they left behind, so disks, domains and stored objects are still inspected. If
the witness is down, the hold stays.

### 6. Cancel stops new changes, not running ones

Cancel, begin and finish all lock the job row, so one goes first. If cancel comes before begin,
begin is refused. If begin came first, the job becomes canceled, but the call runs on and its row
holds the target. If finish came first, cancel reports that the job already ended, as today.

When the running call returns, its worker may still close its row and record facts that follow from
it: release a build, drop a run step, mark devices lost. It cannot turn the job into a success. The
same applies if the job was failed because its lease ran out. Cleanup that needs another change is
left to teardown. A canceled boot may therefore have no saved console log.

### 7. How existing parts change

- **Teardown.** A new admin request after failure or cancellation reuses the same job. Today a
  canceled teardown cannot be restarted. Admin requests, scheduled repair and on-demand repair all
  call one decision under the System lock. At most one automatic retry follows each request, with
  the same proof as any other retry ([ADR-0843](0843-bound-automatic-ordinary-teardown-replay.md),
  [ADR-0872](0872-ordinary-teardown-lease-expiry-replay.md)). A repeated idempotency key returns the
  stored answer and starts nothing. Keys expire after seven days; then a repeat is a new request,
  which still cannot pass a hold. Teardown may start from any leftover state, but only once recovery
  has settled the other rows on the System.
- **Server and reconciler.** The server runs the debugger and the reconciler removes leaked domains,
  with no job, claim or lease. Their "worker" is the exact run of that service, and we extend the
  systemd witness to both services and their helpers. Each call that changes a guest gets its own
  row, and nobody takes it over until the call finishes or that service run is proven dead. The
  leaked-domain cleanup begins under the System lock, instead of checking, unlocking and then
  destroying. It removes only a domain it can identify exactly.
  [ADR-0111](0111-orphaned-domain-name-fallback-reaping.md) also removes a domain on its name alone;
  that ends, and an operator inspects it.
- **Lock order.** Object locks in the existing order (`db/locks.py`) come first, then the worker
  process lock, the job row and effect rows. No database lock is held during a provider call. Power
  control holds one today; the effect row replaces it.
- **Reprovision.** Today one port call tears down and rebuilds. We use the two existing calls
  instead, each with a row, and check the claim and cleanup between them.
- **Force crash.** The System stays `crashing` until a crash is observed or teardown takes over.
  [ADR-0325](0325-force-crash-crashing-state.md) lets a retry report `crashed` from the marker
  alone; that ends.
- **Console logs.** Today an upload can overwrite an earlier one. Each attempt will write to its own
  key, and the finish records which key is current. Two adapters also write the artifact row
  themselves. We add the claim number to the `ProviderInvocation` they receive.
  [ADR-0900](0900-explicit-provider-invocation.md) says that value is identity, not permission, so
  the write still checks the claim in the database.

### Proof that the provider is idle

libvirt is the largest risk. It queues an accepted request to a pool of threads and runs it without
checking that the client is still connected ([server source][rpc]). Its job query shows only the
operation running now, not requests still waiting ([driver source][driver]). So a dead worker and a
quiet domain are not enough.

Two things help. First, our local provider waits for each libvirt reply before sending the next
request, and a target has only one unfinished change. So if we see the effect of the *last* request
that a call can send, none is waiting. Second, a libvirt daemon that has exited cannot run old
requests. A host reboot proves that exit. A daemon restart should too, but nothing collects that
evidence today.

*Verified* means read in source or tested; *inferred* means reasoned and still to be tested on a
real host. Every line of the table also needs the old worker finished or proven dead, and a call
needs the evidence of every line that applies to it. Missing evidence means unknown, and **unknown
means hold**.

| Operation | Evidence that no request remains | Confidence |
| --- | --- | --- |
| Any libvirt call | The host has rebooted since, or (*inferred*) the daemon that took it has exited | Verified for reboot |
| Create and first boot | None: a running domain may still have a failure cleanup waiting | Unknown |
| Destroy and undefine | The domain is gone; undefine is the last request | Inferred |
| Power on, or boot after install | Running with a new libvirt domain ID from the same daemon; create is last | Inferred |
| Power off | Off with reason "destroyed". After a clean shutdown a fallback destroy may be waiting | Inferred; otherwise unknown |
| Reset, reboot, crash by NMI | None: nothing lasting shows whether the request has run | Unknown |
| Install: files, disk edits | Writers and the disk-editing appliance run in the worker's control group, which is empty | Verified in configuration |
| Install: new definition | The stored definition changed to exactly the new one. It is the last request, so an earlier power-off is done too; without it, see power off | Inferred |
| SysRq | The kernel's SysRq line reached the console after the row was saved. On ppc64le the request gets no reply, so a missing line is unknown, not a failure | Inferred; otherwise unknown |
| Core capture | Reads: worker control group empty. Forced power-off: as for power off | As in those rows |
| Upload, unique key | None needed: a create-only write, plus a placeholder object after cleanup, blocks late data ([ADR-0786](0786-vmcore-retention-write-fence.md)) | Verified |
| Upload, reused key (console today) | None: a late write can replace newer data | Unknown; not allowed under this design |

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
  verify. Neither safeguard exists today, and the lock must outlast a canceled request, because the
  write runs in a thread.

## Considered & rejected

- **Fix each handler separately.** judgment: every handler, repair and teardown path would need the
  same rules, and one that differed would break the rest.
- **Use longer leases.** verified: a lease limits who may update the job row; it does not stop a
  provider thread or a queued libvirt request. A longer one only delays recovery.
- **Run provider calls in a separate service.** judgment: ADR-0883 rejected the extra privileged
  service, journal and recovery protocol for a single local provider.
- **Reserve and dispatch in two steps.** judgment: a second write just before the call would show
  that some crashed attempts never called. A gap between that write and the call would remain, so
  recovery would still have to look. The cost of one step is that some crashes before the call are
  treated as if it was made, and may need a host reboot.

[rpc]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/rpc/virnetserver.c
[driver]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/qemu/qemu_driver.c
