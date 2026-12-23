# 0902 — Claim, begin, settle and recover job work

## Status

Proposed

Follows the recovery rule in the
[approved 0.6.0 design](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#recovery-rule),
with one stated exception, and [ADR-0883](0883-minimum-0-6-0-architecture.md).

## Context

A worker takes a job from the Postgres queue and holds it with a *lease*, a time limit that it keeps
extending. If that stops, another worker may take the job. That protects the job row, not the guest:

- A provider call runs in a thread that keeps going after the lease is lost (`jobs/worker.py`), and
  the libvirt daemon can finish a request after the program that sent it has died.
- Handlers commit the System or Run first and the job later, so a crash leaves them disagreeing.
- A job is matched by worker and attempt number, but recycling a job resets the attempt to zero, so
  an old pair can become valid again (`jobs/queue.py`).
- Some repairs and step takeovers wait 15 or 30 minutes and assume the old handler has stopped.

A worker's *claim* is one turn at holding a job. A *change* is one provider call that alters
something outside the database. Its *target* is what it alters: a System with its domain, disks and
staged files, or a Run's uploads or an image. A *hold* blocks new changes to it.

## Decision

We will number every claim, record every change before making it, and allow no new change to a
target while an earlier one is unaccounted for. One internal service decides this for the server,
workers and reconciler. Public tools and existing provider ports stay the same.

### 1. Number every claim

Each job has a claim number that rises every time a worker takes it and never goes back, even when
the job is recycled. It travels on the `Job` that handlers already receive. Attempt numbers only
count retries. A lease that expired but was not taken over may still be renewed, as today: renewal
and takeover both lock the job row, so only one wins.

### 2. Record each change before making it

A new `effects` table holds one row per change per attempt: the target, the operation and its inputs
(never secrets), the claim, and the worker process making it. To *begin* a change, one short
transaction checks that the job is running, the claim number matches, the lease has not expired on
the database clock, the worker process is still registered as active, the target's state allows the
change, and nobody else holds the target. It then saves the row. The call follows the commit,
outside any transaction. **No row means nothing was started;** a row means it may have been.

- *Lost reply.* The worker picks the row's ID beforehand. If the reply to the commit is lost, it
  repeats the same begin with the same ID, which makes the same checks and finds or creates the row.
  Without a clear answer, it does not make the call. If it never makes the call, it closes the row.
- *Several changes in one job.* Each gets its own row and checks. The target stays reserved between
  them, while the job is running and its current claim has a row there.
- *The same change again.* Within one request, a change is the same if operation, target and inputs
  match. A retry checks that a completed result is still there and reuses it. Different inputs for
  the same operation and target are a conflict, and the job stops. Recycling a job starts a new
  request, which reuses no completed rows but still respects unfinished ones.
- *Target busy.* Begin refuses instead of waiting. A job that has started nothing goes back to the
  queue for a short delay, uncharged. One that has already made a change ends its attempt as a
  retryable failure, which frees its reservation.
- *No external change.* Database-only handlers and read-only provider calls need no row. They still
  need a valid claim to save anything, and save it in one transaction with the job.

### 3. Finish in one transaction

One transaction closes the effect row and updates the System or Run, the job, billing and audit. It
first checks the claim number, the lease and the target again, so a worker that lost its claim
cannot publish a result. After a lost reply, the worker reads its row to see whether it committed.

| What happened | What the finish does |
| --- | --- |
| Success | Records the result and starts billing where that applies. |
| Definite failure, attempts left | Closes the row and returns the job to the queue. |
| Definite failure, final or no attempts left | Closes the row and fails the job and its System or Run together. |
| Unknown outcome | Leaves the row unfinished. The job waits for recovery, or fails if no attempts are left. |

A failure is definite only when the provider adapter recognizes the error and knows the resulting
state. A timeout, a dropped connection or an unfamiliar error is unknown. The worker keeps trying to
record that its call returned, and recovery then looks at the target. The finish also covers a
System's failure category, which [ADR-0492](0492-system-records-its-own-failure-category.md) commits
separately, and Run steps, which have no owner check today.

### 4. An unfinished row is a hold

The hold lasts until the row is closed, even if the job expired, failed or was canceled. No force
option skips it. It also keeps the physical slot occupied, although the user's allocation and
charges may have ended. Closing the row does not free the slot; removing the domain and disks does.

### 5. Recover by looking first

The reconciler checks every unfinished row whose worker may be gone or whose call ended without a
clear result, including rows of jobs that have ended. The queue does not offer a job again until
recovery has settled its unfinished rows, so waiting uses no attempts. Recovery needs two proofs.
First, the old worker is *finished* or *proven dead*:

- **Finished:** the call and its helpers returned and the worker said so on the row. A canceled
  Python task does not count, because its thread keeps running.
- **Proven dead:** the systemd witness, our existing service that watches the workers, shows that
  this exact service run has exited and its *control group* (every process systemd started for it)
  is empty, that a later run exists, or that the host has rebooted. An expired lease proves nothing.

Second, the provider is *proven idle*: it gave the old worker a definite reply, the new port
(section 9) says so, or the witness shows that the provider's host has rebooted. Recovery then looks
at the target, checks the evidence again under the target's lock, and does one of these:

1. The change completed: close the row as completed. The job's next claim reuses the result and
   finishes normally. If the job has ended, a later request or teardown continues from there.
2. Nothing happened: close the row. The job may retry within its existing attempt limit.
3. It is half done: close the row as half done. From then on, only a call that is safe to repeat, or
   an authorized teardown, may change the target.
4. The result cannot be observed, as with a reset or a provider without the port: close the row as
   unknown and fail the job. It is never repeated automatically. An authorized teardown may
   continue.

Without both proofs, or if inspection fails or finds the wrong target, the hold stays. A new
`data.recovery` field in existing job and status responses names the object, the last confirmed
step, the missing evidence and the remedy: stop the worker's service or restore the witness; reboot
the provider's host; or restore access to the target or correct the conflict by hand. Then ask for
reconciliation. Even after a reboot, recovery inspects what old requests left behind.

### 6. Cancel stops new changes, not running ones

Cancel, begin and finish all lock the job row, so one goes first. If cancel comes before begin,
begin is refused. If begin came first, the job becomes canceled, but the call runs on and its row
holds the target. If finish came first, cancel reports that the job already ended, as today.

**Exception to the recovery rule.** That rule says a stale worker cannot clear a hold. We let a
worker whose job was canceled, expired or failed close its *own* row, but only after a definite
provider reply, with the same claim number, and while the row is open and nobody has taken over.
Only that worker saw the reply, and discarding it could force a needless host reboot. It may release
a build or drop a run step with it, but cannot turn the job into a success. Cleanup that needs
another change is left to teardown, so a canceled boot may have no saved console log.

### 7. How existing parts change

- **Teardown.** A new admin request after failure or cancellation reuses the same job; today a
  canceled one cannot restart. Admin requests and both kinds of repair, scheduled and on demand,
  call one decision under the System lock. At most one automatic retry follows each request, with
  the same proof as any other ([ADR-0843](0843-bound-automatic-ordinary-teardown-replay.md),
  [ADR-0872](0872-ordinary-teardown-lease-expiry-replay.md)). A repeated idempotency key only
  returns the stored answer. Once keys expire, after seven days, a repeat is a new request, which
  still cannot pass a hold. Teardown may start from any leftover state once no unfinished row
  remains.
- **Server and reconciler.** The server runs the debugger and the reconciler removes leaked domains,
  with no job, claim or lease. Their "worker" is the exact run of that service, and we extend the
  witness to both services and their helpers. Each call that changes a guest gets its own row.
  Leaked-domain cleanup begins under the System lock and removes only a domain it can identify
  exactly. [ADR-0111](0111-orphaned-domain-name-fallback-reaping.md) also removes one on its name
  alone; an operator will inspect it instead.
- **Lock order.** Object locks in the existing order (`db/locks.py`) come first, then the worker
  process lock, the job row and effect rows. No database lock is held during a provider call. Power
  control and device changes hold one today; the effect row replaces it.
- **Reprovision** becomes the existing teardown and provision calls, each with its own row.
- **Force crash** stays `crashing` until a crash is observed or teardown takes over.
  [ADR-0325](0325-force-crash-crashing-state.md) lets a retry skip that observation; that ends.
- **Console logs.** Each attempt writes to its own create-only key, and the finish records which is
  current. The two adapters that save the artifact row get the claim number through
  `ProviderInvocation` and check it in the database; that value is identity, not permission
  ([ADR-0900](0900-explicit-provider-invocation.md)).

### 8. Move one operation at a time, on the fake first

An operation is *converted* in one PR, which moves it to these rules, deletes its old code and
passes four cases on the `fault_inject` provider: worker killed during the call, late completion,
cancel, and unknown result. Provision and teardown go first, together: they are a System's first and
last changes, so they overlap least with the rest.

- **Converted operations** are listed per provider in `ProviderSupport`. The list starts empty,
  allows no waivers, and a test ties each entry to its four cases. The backend refuses a converted
  operation on a provider that does not list it. A provider on another host must also supply the new
  port first, because our witness cannot see that host reboot.
- **Operations not yet converted** work as today, but always respect holds and reservations. Shared
  code makes the check: in the worker before any handler that changes a target, in the debugger's
  common call path, and in leaked-domain cleanup. If it is held, a job is requeued uncharged and a
  direct call refused.
- **The reverse check.** Begin also refuses while an unconverted job that changes the target is
  running. Both checks take the target's lock, so one job always sees the other.

### 9. Where proof of idle comes from

No general provider port reports today whether earlier accepted work has ended. We add one. Given a
recorded change and its target, it answers *finished*, with what it found, or *still running*,
*unknown* or *wrong target*. `fault_inject` and the contract tests implement all four before any
real provider does. Until a real provider supplies the port, its answer is unknown. **Anything but
finished means hold**, unless the witness shows that the provider's host has rebooted.

libvirt makes this hard. It queues an accepted request to a pool of threads and runs it without
checking that the client is still connected ([source][rpc]), and its job query does not show waiting
requests ([source][driver]). But our local provider waits for each reply before sending the next
request (except ppc64le console data), and converted changes to a target never overlap. So if we see
the effect of the *last* request that a call can send, none is waiting.

The table lists what the local provider must see before it may answer "finished", once the old
worker is gone. *Inferred* means reasoned from source and still to be tested on a real host.

| Operation | What it must see | Confidence |
| --- | --- | --- |
| Destroy and undefine | The domain is gone; undefine is the last request | Inferred |
| Power on, or boot after install | Running with a new libvirt domain ID from the same daemon; create is last | Inferred |
| Power off | Off with reason "destroyed". After a clean shutdown, a fallback destroy may still be waiting | Inferred; otherwise unknown |
| Install | No process left in the worker's control group, which ends file and disk edits, and the stored definition changed to exactly the new one; that request is last | Inferred |
| SysRq | The kernel's SysRq line, written to the console after the row was saved | Inferred; otherwise unknown |
| Core capture from a stopped guest's disk | Worker's control group empty; for its forced power-off, as for power off | Inferred |
| Upload to a create-only key | Nothing: late data cannot replace an object or its cleanup marker ([ADR-0786](0786-vmcore-retention-write-fence.md)) | Verified for vmcore |
| Create and first boot, reset, guest reboot, crash by NMI, anything else | Nothing it can see proves this | Unknown |

For the unknown lines only a host reboot counts today. The intended gentler remedy is a libvirt
daemon restart, with the witness recording the daemon's exact service run. It counts only after a
native test shows that old requests cannot run afterwards and that running guests survive.

## Consequences

- Converted changes to one target cannot overlap, and records agree. The cost is a migration, a
  change to every handler, and a short transaction before each change.
- **Until an operation is converted, it keeps today's crash-recovery gaps.** It leaves no row. After
  a cancel, a lost lease or a dead worker, and for direct calls at any time, its requests can still
  reach the target beside a converted change. The 15- and 30-minute waits stay until then.
- **Some crashes will block a System until an operator reboots the host**, when a worker dies during
  a call and the table gives no proof. A stuck call holds its target until its worker stops.
- A boot holds the System until the guest is up; power and crash jobs wait and debugger calls fail.
- **One table, not step records plus attempt history.** The cost: if an attempt dies before starting
  a change, the database does not show who held it. The attempt still counts.
- **Teardown reuses its job, not a new linked one.** The cost: the old error is overwritten.
- **Inventory file export (#3982) does not use the table.** It replaces one file atomically and
  never retries by itself, so a lock and an audit entry before the write should be enough. Neither
  exists today, and #3982 must verify this. The cost: after a crash, someone must check the file.

## Considered & rejected

- **Fix each handler separately.** judgment: every handler, repair and teardown path would need the
  same rules, and one that differed would break the rest.
- **Use longer leases.** verified: a lease limits who may update the job row; it does not stop a
  thread or a libvirt request.
- **Run provider calls in a separate service.** judgment: ADR-0883 rejected the extra privileged
  service, journal and recovery protocol for a single local provider.
- **Reserve and dispatch in two steps.** judgment: a gap between a second write and the call would
  remain, so recovery would still have to look. The cost: a crash just before the call looks like
  one during it, and may need a reboot.

[rpc]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/rpc/virnetserver.c
[driver]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/qemu/qemu_driver.c
