# 0902 — Claim, begin, settle and recover job work

## Status

Accepted (2026-12-24)

Follows the [recovery rule](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#recovery-rule)
in the approved 0.6.0 design, with one exception stated below, and
[ADR-0883](0883-minimum-0-6-0-architecture.md).

## Context

A worker takes a job from the Postgres queue and holds it with a lease, a time limit that it keeps
extending. If that stops, another worker may take the job. That protects the job row, not the guest:
the first worker's provider call keeps running, and libvirt can finish a request after its sender
has died. Two workers can then act on one guest. Handlers also save a System or Run before the job,
so a crash in between leaves them disagreeing.

A *change* is one provider call that alters something outside the database. Its *target* is what it
alters, such as a System with its domain, disks and files. A *claim* is one turn at holding a job.

## Decision

One internal service, used by the server, workers and reconciler, will decide who may change a
target. Public tools and existing provider ports keep their signatures.

**Number every claim.** Each job has a claim number that rises whenever a worker takes it and never
goes back, even when the job is recycled. Today a recycled job usually restarts its attempt count,
so an old worker can look current again.

**Record each change before making it.** One transaction checks that the claim is current and the
target is free, then saves a row in a new `effects` table. Only then does the worker make the call;
if the reply to the save is lost, it checks first. No row means nothing was started. A row means the
call may have been made. A job with several changes keeps the target between them.

**Finish in one transaction.** The effect, its System or Run, the job, billing and audit are saved
together, after the claim is checked again. A worker that lost its claim cannot publish a result.
Object locks come first, and no database lock is held during a provider call.

**An unfinished row is a hold.** It blocks other changes to the target and keeps its physical slot
occupied, even if the job expired, failed or was canceled and billing has ended. No force option
skips it. The invariant is: *every* path that changes a target either begins a change this way or,
until it is converted (see below), first checks for a hold. Closing the row does not free the slot:
it stays occupied until teardown is confirmed or inspection shows nothing was left behind.

**Recover by looking first.** An expired lease proves nothing. Before anyone acts on an unfinished
row, recovery needs two proofs:

- *The old worker is finished or dead.* Either it recorded that its call returned, or the systemd
  witness, our service that watches workers, proves that its service run ended. The witness will
  also cover the server and reconciler services, which change guests too.
- *The provider is idle*, so no earlier request can still run. A definite reply to the call proves
  this. Otherwise the new port below must say so, or proof must show that its host rebooted.

Recovery then looks at the target and closes the row with one of these results:

- *Completed:* the job, or a later request if the job has ended, continues from there.
- *Nothing happened:* the job may retry within its attempt limit.
- *Partly done:* only a call that is safe to repeat, or an authorized teardown, may follow.
- *Unknown*, when both proofs exist but the change left no trace or the provider cannot report it:
  the job fails and the change is never repeated automatically. An authorized teardown may follow.

If a proof is missing, or the target cannot be reached or is not the recorded one, the hold stays.
A reboot of the recorded host is proof whatever address the target has now.
Job and status responses gain a `data.recovery` field that names the missing evidence and the next
step: stop the old service, restore the witness or the target, or reboot the host. If that gives no
proof, the host operator takes over, as the recovery rule says.

**Ask the provider whether earlier work has ended.** No general port reports this today, so we add
one read-only port. Given a recorded change and its target, it answers finished (and what it found),
still running, unknown or wrong target. Only "finished" is proof. Until a real provider supplies the
port, its answer is unknown. libvirt makes this hard: it queues an accepted request and runs it
[without checking that the sender is still there][rpc]. So a quiet guest is not proof, but a host
reboot is. A libvirt daemon restart would be gentler, but it counts only after a native test shows
that old requests cannot run afterwards and running guests survive.

**Cancel stops new changes, not running ones.** A running call continues and still holds its target.

**One exception to the recovery rule.** That rule says a stale worker cannot clear a hold. We let a
worker whose job was canceled, expired or failed close its *own* row with the result it received, if
the provider gave a definite reply, the claim number is unchanged and nobody has taken over.
Discarding that reply could force a needless reboot. The worker changes nothing else. The next claim
reads that result first. Recovery releases a build or drops a Run step afterwards.

**Convert one operation at a time, on the fake first.** A single PR moves an operation to these
rules, deletes its old code and passes four cases on `fault_inject`: worker killed during the call,
late completion, cancel, and unknown result. A converted operation without those cases is refused on
real providers, with no waivers. Provision and teardown go first, together. Other operations work as
today but respect holds.

Earlier decisions that change:

- [ADR-0069](0069-reservation-pending-queue-scheduler.md): a host slot can stay occupied after its
  allocation ends.
- [ADR-0111](0111-orphaned-domain-name-fallback-reaping.md): cleanup no longer removes a leaked
  domain by name alone. An operator inspects it.
- [ADR-0325](0325-force-crash-crashing-state.md): a System stays `crashing` until a crash is
  observed or teardown takes over.
- [ADR-0492](0492-system-records-its-own-failure-category.md): a System's failure is saved with its
  job's, not in a separate transaction.
- [ADR-0784](0784-settled-install-build-use-release.md): after a cancel, recovery releases the
  build, not the worker.
- [ADR-0843](0843-bound-automatic-ordinary-teardown-replay.md) and
  [ADR-0872](0872-ordinary-teardown-lease-expiry-replay.md): the single automatic teardown retry
  also needs both proofs.
- [ADR-0435](0435-reclaim-failed-provision-artifacts.md): an admin can restart a canceled teardown.

## Consequences

- **Cost of the change.** It needs a migration and changes to every handler. Some crashes and lost
  replies will need a host reboot before the target can be used again.
- **Waiting during boot.** A boot holds its System until the guest is up. Power and crash jobs wait,
  and debugger calls are refused.
- **Gaps during the rollout.** Until it is converted, an operation keeps today's crash-recovery
  gaps. Its late requests can also mislead the proof that a provider is idle, so #3940 must set a
  stricter rule for then.
- **One table instead of step records plus attempt history.** If an attempt dies before starting a
  change, we lose who held it.
- **A teardown retry reuses its job.** The old error is overwritten; effects and audit remain.
- **Inventory file export stays out.** It replaces one file atomically and never retries by itself,
  so a lock and an audit entry before the write should be enough. #3982 must verify this.

## Considered & rejected

- **Fix each handler separately.** judgment: every path would need the same rules, and one that
  differed would break the rest.
- **Use longer leases.** verified: a lease limits who may update the job row. It cannot stop a
  provider call.
- **Run provider calls in a separate service.** judgment: ADR-0883 rejected another privileged
  service, journal and recovery protocol for one local provider.
- **Record "reserved" and "called" separately.** judgment: a crash between the second record and the
  call would still need inspection. The cost: a crash just before the call counts as one during it.

[rpc]: https://github.com/libvirt/libvirt/blob/6c0a57fc43f4d42e9866adc6466baf69fdbb1368/src/rpc/virnetserver.c

### Amendment (2026-12-26): one exception, for SSH key changes (#3941)

Adding an SSH key to a guest (`authorize_ssh_key`) is a recorded change like the others, with one
difference in its recovery. Its hold ends as soon as it is proved that its worker is finished or
dead. Recovery closes it as *partly done* without asking the provider, and the next attempt adds the
key again. The proof that the provider is idle is not needed.

The reason is where the call runs. It does not go to a provider that could queue it. It is a script
in the guest, started over one SSH connection:

- **Before the connection,** only a process of the worker's service can still make it, and the proof
  that this service run ended covers those processes too.
- **After it,** the script runs in the guest that accepted it and ends with that guest. It cannot
  reach the guest that replaces it, even at the same address, because a new guest does not know the
  old connection.
- **In the old guest,** a late script does no harm. A lock lets one script run at a time, a key that
  is already there is not added again, and the new file replaces the old one in one step. So a script
  that is cut off leaves all other keys and a usable file.
- **The result is known.** Every attempt ends by reading the key back, so a repeat also settles what
  an interrupted attempt did.

While the worker may still be alive, the hold stays, so no reprovision can put a new guest of the
System behind the address of a call that has not connected yet. A guest of another System that gets
this address does not accept this System's login key, so the call ends there without effect. A guest
that its owner has changed to accept every key can take the call. It learns only the public key that
was to be added, and the job then reports a success that is not true. That also covers a System that belongs to a
provider-host authority: its teardown does not wait for holds, and it cannot be reprovisioned.

A key change is refused as soon as a teardown of its System is waiting, or its Allocation has given
up its slot. This holds for the request and for a job that is already queued. So a queue of key
changes delays the teardown by one call at most.

`ENDS_WITH_ITS_WORKER` in `kdive.services.effects` names this one operation, and a test fails if
recovery treats any other in this way. The reasons above do not hold for a change that a provider
makes. Another operation needs its own decision and its own tests here.

These changes also differ from provision and teardown in two ways:

- They happen inside a guest, so they never say whether a System still has one. Every reader of the
  last change to a guest skips them.
- They need no provider that can report on earlier work, so a remote provider without that is not
  refused.

A key change belongs to one guest: the one that the System's last recorded provision created. The
job is refused if the guest was replaced after the request, both before the call and in the
transaction that records it. The same request returns the earlier job while that job is waiting,
running or succeeded for this guest. For a new guest, or after a failed or canceled job, it starts a
new attempt. Restoring a snapshot can also remove a key, because it puts back the guest's old disk.
That is not covered here.

Upgrade the workers and the reconciler before the server, or together with it. An older worker
refuses a job that names its guest, and an older reconciler takes a key change for a change to the
guest. A job that was queued before the upgrade names no guest, so only the state of the System is
checked for it.

### Amendment (2026-12-26): installing a kernel (#3942)

An install is a recorded change of the System of its Run. It follows the rules above. This is what
they mean for it:

- **Its hold keeps the build.** A reusable build is not removed while an install job of its Run is
  waiting or running, or has an open change. So nothing has to be released after a cancel or a
  crash: the protection ends when the change closes. The separate build-use rows are no longer
  written.
- **The open change is the running step.** The step row is written only when the install succeeded,
  in the transaction that closes the change. Nothing has to be dropped afterwards.
- **A repeat is safe.** Every step of the local installer replaces what an earlier attempt left and
  the domain's kernel is set last. A failed repeat keeps the files that the domain boots. So a call
  that returned an error may be repeated with the same inputs. A timeout or a lost connection to
  libvirt is not such an error: the hold stays.
- **An attempt that finds its last call completed installs again.** The step was not saved then, and
  another Run may have installed its kernel in the same System since.
- **After an unknown result** the job and its Run fail. If the job was canceled, both keep their
  state. In both cases the guest may hold parts of the kernel, so `systems.reprovision` or
  `systems.teardown` should follow. The reprovision is allowed because it begins with an authorized
  teardown.

The server, the workers and the reconciler are stopped before the upgrade to this version. A running
install has no recorded change in the older versions, so nothing could tell afterwards whether such
a call still runs.

### Amendment (2026-12-26): an install belongs to its guest (#3942)

A saved install step says that an install succeeded, not that the guest still holds that kernel. A
reprovision creates another guest, and Runs that share a System replace each other's kernel. So the
recorded changes of the System decide whether the saved steps of a Run count, in the order in which
they began:

- **Boot** needs the last install of the System to be a completed one of this Run, with no
  reprovision or teardown requested or recorded since.
- **A debug session** needs the same, and a saved boot. So a later install by another Run ends new
  sessions of this one, although the guest may still run the older kernel: a boot is not a recorded
  change yet, so nothing says reliably when that ends. A session that is already open goes on.
- **After an unknown result** no Run may boot or install. Only a reprovision or a teardown may
  follow. After a failed install a new one may, because a repeat is safe.
- **A change that did nothing** is left out.

`kdive.services.runs.guest_kernel` is the only place that decides this. The rule is not saved, so
nothing has to be updated when a guest is replaced, and no failure in between can leave it wrong.
The steps stay as the history of the Run, and `runs.get` adds `data.steps_outdated` with the reason
and the next call. When the Run is installed again, its old install and boot steps are deleted in the
transaction that queues the new install. A boot claim that a dead worker left goes with them once it
is 30 minutes old by the clock of the database and no job of the Run is queued or running. So a saved
boot always follows the last install of its Run. Console logs and other evidence of the old boot
stay.

The rule is checked when a boot is requested, when its job starts, and when its result is saved, each
time under the locks of the System and the Run. A refused job fails at once, because a retry would
not help. It also removes the claim of an earlier attempt, so that its Run, which stays `succeeded`,
can be installed again. Any open change delays the start of a boot. Only an open install or a
replaced guest also keeps its result from being saved; a key change, for example, does not.

A Run is not installed while its System has no guest, for example during a reprovision. The request
is refused and the saved steps stay, because a job would fail and end the Run.

**Limits.** A boot is not a recorded change yet. So another change can begin while the provider call
of a boot runs. If that change is an install, a reprovision or a teardown, the result of the boot is
not saved. A worker that lost its lease can also still be in its call when a later attempt of the
job is refused. That attempt then removes the claim, and a new install can begin beside the old
call. The same holds for the call of a canceled boot that still runs after 30 minutes. No recorded
hold covers a boot, so this ends only when boots are recorded. Restoring a snapshot puts back the
old disk of the guest without a record, so it is not seen either.

**Older installs.** An install that finished before migration 0220 has no record, so nobody can tell
in which guest it was made. It does not count, and the Run must be installed again.

**Systems of a provider-host authority** keep their rule. The authority applies the kernel later, so
such an install records no change, and these Systems cannot be reprovisioned. The saved step counts.

### Amendment (2026-12-26): changes that a service makes (#3989)

The server and the reconciler change guests too, without a job. Such a change is recorded in
`effects` like the others, but its owner is a *service run*: one start of one of the two services.

- **A run has a row in `service_runs`.** It names the service, the host and the boot, and stores the
  hash of a credential. Only the lifecycle witness records the start and the end of a run. An ended
  run is final: its ID cannot start again. A service in a container gets no row, because its host
  name is not the name of the host.
- **A run is not a worker.** Its credential is checked against `service_runs` alone, so it cannot
  claim a job or start a job's change. A worker's credential cannot start a change of a service. The
  database role must also be that of the service that the run belongs to.
- **Each operation has one kind of owner.** `debug_detach`, the only one of a service so far, needs a
  service run. All others need a job, its claim number and its worker. The table enforces this.
- **Recovery needs the same two proofs.** The first is that the call returned or that the witness
  recorded the end of the run. The second does not change. A service change holds its System for
  everybody else. A credential finishes only the changes of its own run.
- **After an unknown result** the hold ends, the change is not repeated, and an audit entry says so.
  There is no job to fail.
- **A run that ends and a change that it is saving cannot pass each other.** The change is saved
  before the end is, or it is refused.

One rule now decides for both kinds of owner whether a host has rebooted: a run that was recorded
later, on a host with the same name, has another boot ID. An empty host name or boot ID proves
nothing. A run's boot ID must have the form that workers store, so that one boot never has two. The
rule compares only names, as before. Hosts that share a database therefore need different host
names. If two had the same name, a start on one would count as a reboot of the other, and a hold
could end while the other host may still act.

No deployment records a service run yet. The systemd units do not hand out credentials or report an
end, and no debugger call is recorded. #3989 adds both later.

**Considered and rejected**

- **A role column in `worker_incarnations`.** judgment: every function that checks a worker would
  need to check the role as well, and one that did not would let a service act as a worker.
- **Let each service record its own start.** judgment: a service could then name a run that is not
  its own.

### Amendment (2026-12-27): the console text of a boot (#3942)

The console text of a boot was stored under one key per Run, and a later attempt replaced it. So a
worker that had lost its job could replace the evidence of the attempt that followed. That part of
[ADR-0235](0235-per-run-console-evidence.md) no longer applies:

- **Each boot attempt has its own key**, `console-<run>-<random id>`. It is only created, never
  overwritten, and its row is never changed. `runs.get` points to the text of the saved boot step.
  After a failed boot it points to the newest console artifact of the Run.
- **A provider only reads the text.** The boot handler saves it, in the same way for every provider.
  The provider ports have no store and no database for this.
- **The row needs the claim.** It is saved in one transaction, under the lock of the System, that
  finds the job still running under this worker's claim and the System not gone. Otherwise the
  attempt saves nothing and tries to delete the object that it created. It knows no other key.
- **An object without a row** remains if the worker dies in between, or if the upload or the delete
  fails halfway. The reconciler removes it once the System is gone. No row can be saved then, so it
  never removes evidence.

A failure to save is logged and does not change the result of a boot that was ready. A crash that
the user expected is reported only with saved evidence. If its text cannot be saved, the attempt
fails, also when the crash came after the guest was ready. One case differs: if the guest was not
ready and its debugger stub answers, the boot is still recorded as `crashed_halted_live`, and the
text is saved again. An attempt that fails after it saved its text may also save a second one.

Rows and objects from older versions stay as they are and stay readable. A Run that is booted more
often now keeps more than one text. They are kept as long as the single one was.

### Amendment (2026-12-27): booting a guest (#3942)

A boot is a recorded change of the System of its Run. It follows the rules above. This amendment
replaces what the amendment "an install belongs to its guest" says under **Limits** about boots that
are not recorded, about the claim of a boot and its 30 minutes, and about the check when the result
of a boot is saved. For a boot the rules mean:

- **The hold covers the call and the evidence.** The change begins before the provider call. It ends
  when the console is read, the debugger stub is probed and the result is saved. So no other recorded
  change can begin in between, and the kernel of the guest needs no second check at the save.
- **The open change is the running step.** The step row is written only when the boot succeeded, in
  the transaction that closes the change, with the audit entry and the end of the job. The mark of a
  running boot, which another attempt could take over after 30 minutes, is gone. So is the code that
  removed it: a refused job has nothing to remove, and cannot touch an attempt that is still in its
  call. A boot whose job ended first, for example by a cancel, has only the audit entry of its
  request, as an install does.
- **A known failure may be repeated.** A boot starts by powering the guest off, so it does not depend
  on what an earlier attempt left. A guest that is not ready in time is a known failure. So is any
  other error that the provider reports, except a lost connection or a call that may still run.
- **After an unknown result** the job fails and the boot is not repeated, although a repeat would
  power the guest off first: the old call may have been cut off at any point, and the user decides.
  No Run of the System may boot or install until `systems.reprovision` or `systems.teardown`. The Run
  keeps its state, as after any failed boot. With local libvirt the result is unknown whenever the
  worker or the connection was lost during the call, and only a reboot of the host ends that hold.
- **A job that waited** for a change with an unknown result fails, but its Run does not. This now
  holds for an install too. The Run had no part in that change, and it can be installed once the
  guest has been replaced.

**Which kernel runs.** A provider may have a read-only port that says whether the guest runs the
kernel that a Run installed. The handler asks it before it saves a boot. If another kernel runs, the
boot fails with `unexpected_kernel` and is not retried, also if the guest was ready or crashed as
expected. If the provider has no such port or cannot tell, the boot is judged as before. If the port
reports an error, the boot fails with that error. The fake provider has the port. The real providers
get it with #3948.

**An install for a provider-host authority** makes no provider call, so it begins no change. Its step
is saved under the claim, and only while no change of the System is open.

**Console parts** that rotation saves belong to the Run of the latest recorded boot, whatever its
result, because that boot started the guest again.

**A change requested during a boot** waits for it or is refused, as during an install. So
`systems.reprovision` is refused with `system_held`, where it was queued before, and a teardown
or a packet capture waits. Nothing interrupts the wait for the guest before its own time limit.

**Limits.** A power action or a crash request does not start during a boot, but it is not recorded
itself yet, so a boot can begin while one runs. Debug sessions are not recorded either (#3989).
Restoring a snapshot still puts back the old disk without a record. A
shorter hold after a lost boot would need proof from libvirt that the old call has ended. #3934 may
add that for local libvirt.

The server, the workers and the reconciler are stopped before the upgrade to this version, for the
same reason as for installs. Migration 0223 removes the marks of boots that were running.

### Amendment (2026-12-27): requests around a boot (#3942)

This amendment adds to the two before it. The rules about holds and unknown results stay.

- **A teardown goes before another attempt.** A failed boot may be repeated, and each attempt holds
  its System. So the worker does not begin an attempt while a teardown of the System waits, or after
  its allocation has ended. The job fails with `system_not_ready` and is not retried. The attempt that
  is running is not interrupted. The request itself is not refused, and an install is not covered,
  because a failed install job ends its Run.
- **A canceled install or boot can be requested again.** A new request starts the same job from the
  beginning. Before, it returned the canceled job for ever, and the user needed a new Run. An open
  change still refuses the request. A boot through a provider-host authority keeps the old rule,
  because its activation outlives the job. The job keeps the name of whoever requested it first, as
  after a failure; the audit entry of each request names who made it.
- **Console parts.** The Run of a part is looked up before the log is read, so a boot that begins
  during the read does not get the older text. A boot is recorded a moment before it empties the log,
  so a part that is read at just that moment can still name the wrong one of the two Runs.
- **A debug session belongs to the boot that was checked.** Opening the transport takes time, and the
  System is not locked meanwhile. When the session is saved under the lock, the saved boot must still
  be the one whose outcome allowed the session. Otherwise it is refused with `booted_again`.
- **An expected crash without evidence is an error in both cases.** If the guest crashed as expected
  before it was ready and the text cannot be saved, the boot fails with `crash_evidence_not_saved`, as
  it already did for a crash after readiness.

### Amendment (2026-12-27): download links (#3942)

This is an amendment because it applies the rule of this decision, record first and act afterwards,
to a promise that KDIVE makes to a user: a signed link. It changes nothing in the parts above.

**A link names one version, is audited and keeps its object.** This holds for `artifacts.get`,
`artifacts.fetch_raw`, `images.kernel_config` and `reports.generate`. The server signs the link
first. Then one transaction locks the row that owns the object, checks the caller's rights again,
saves until when the object is protected, and writes the audit entry. The link is returned only after
the commit. If anything fails, no link is given out. `reports.generate` writes its objects itself, so
it saves the protection of each file, and then one audit entry for the report in the platform log; it
does not read the rights again. A new link extends the protection and never
shortens it. The store must keep versions, as it had to before: the server is not ready with a bucket
without versioning, and nothing is signed for an object without a version.

**The time is taken from the signed link itself.** Three clocks take part: the server signs, the
store checks the expiry, and the database ends the protection. So the protection lasts 15 minutes
longer than the link, and the clocks may differ by that much. Whether a link expired while it was
being saved is decided by the clock that signed it.

**A removal is recorded before it starts.** It marks the object, which is possible only if no link is
valid. From then on no link is given. If the removal is cut off, the mark stays, the next pass
finishes it, and `artifacts.get` says `being_removed` in place of the link. A removal that finds a
valid link does nothing, logs the object and the time, and is tried again. This holds for artifact
retention, teardown, reusable kernel builds and images. The two sides meet at the row of the
protection, and only one of them can change it. A grant locks the owning row before that, so it does
not protect an object whose removal has just finished. `images.extend` refuses an expired image whose
removal has begun, because one of its objects may be gone.

The protections are in a table of their own, because a link can outlive the row of its image. The
reconciler deletes a protection that has ended and a mark whose object has no row any more, in every
pass. So the table is no larger than the number of objects with a valid link or a running removal.

**`artifacts.get` gives a link only when it is asked to**, or when the artifact is too large to
return. Before, every read signed one, and now each would keep an object and write an audit entry.

**Limits.**

- An expired private image is removed in one transaction that holds its row, and the mark is part of
  it. If the database connection is lost while an object is being deleted, the mark is lost too. A
  link that is given before the next pass can then lead to an object that is gone.
- A project member who may read an object of the project can ask for a new link before the old one
  expires, and so keep the object past its retention without a limit. Each link is audited, and the
  cleanup logs each object that waits. This is not possible for a deleted image, because its row is
  gone, nor needed for a public image, which does not expire.
- The links that a remote-libvirt install hands to its guest name a version, but they are neither
  protected here nor audited. Only links that a tool returns are.
- Vmcore links keep the protection of [ADR 0786](0786-vmcore-retention-write-fence.md), which ends with
  the link and has no allowance for clocks. Links to the redacted copy are now audited as well.
- Who may read a packet capture is not changed here (#3951).

### Amendment (2026-12-27): interrupted uploads (#3942)

`runs.complete_build` publishes files that a client uploaded through links. Links of an earlier
upload window stay valid until they expire, replies get lost and servers stop. None of this may
change what a Run publishes. The upload rules of
[ADR-0104](0104-chunked-external-upload-reassembly.md) and
[ADR-0448](0448-enforce-upload-deadline-at-run-finalize.md) stay as they are, except for the first point.

**The start time of a window is its identity.** Only `artifacts.create_run_upload` sets it, also when
the same files are declared again. An extension moves the deadline but not the start. A chunked
`runs.complete_build` read the manifest before it took the locks of the investigation and the Run.
If the window was replaced in between, it extended the new window and published the old manifest. It
now compares the start under those locks, before it extends or assembles anything, and refuses with
`upload_window_replaced`, as an upload in one piece already did. The new window and its chunks stay
as they are. If the Run already has a recorded result, that result is returned.

**The kernel config is read in the version that was checked.** The finalize records the version of
the uploaded `effective_config` in the build step of the Run, also if the Run reuses a build that
already exists. Every check of the config reads that version: crash capture at install, `vmcore.fetch`,
and the warnings of `runs.complete_build` and of the debug tools. If that version is gone from the
store, a newer one never takes its place. The two crash checks then refuse with
`effective_config_version_gone` and the advice to upload the build to a new Run, and the warnings are
left out. A Run that was finalized before this has no recorded version, so its newest config is read,
as before. Every other failure to read the config still fails open, as in
[ADR-0318](0318-debug-feature-config-gate.md).

**What holds when an upload is interrupted:**

- *A late object* becomes another version under the same key. The published version is the one that
  was checked.
- *A lost reply* of the store while the file is assembled publishes nothing. The retry assembles the
  file again and checks digests, symbols and modules again. After a lost reply of the database
  commit, the retry returns the recorded result.
- *A lost server* before the commit leaves the Run `created`, and another server can finish it once
  the database has ended the session of the lost one. After the commit, only files that nobody needs
  are left: the chunks, or the copy of a build that already existed. The reconciler deletes them.
- *A cancel* during a chunked finalize waits, because the finalize holds the lock of the Run from the
  assembly to its commit. If the checks pass, the Run succeeds and the cancel is refused with a
  conflict. If they fail, the Run is canceled. An upload in one piece holds no lock while it is
  checked, so there the cancel wins.

**Limits.**

- The role and the project of the caller are checked at the start of the call. The publication checks
  the Run, the investigation and the window again, but not the role.
- A chunked finalize also holds the lock of the investigation until its commit, and a server checks
  one build at a time. Other requests for the investigation wait that long. A waiting cancel holds
  the lock of the System of its Run.
- If a server stops while it assembles a file, the store keeps an unfinished multipart upload that
  KDIVE does not see. The lifecycle rule that the
  [runbook](../operating/runbooks/live-stack.md#required-abort-incomplete-multipart-upload-lifecycle-rule)
  requires removes it.
- Other versions of a published file, from a late object or a lost reply, stay in the store until the
  published file is removed.
- The config of a Run is removed by its age, as before, even if the build is kept longer. After that
  the Run counts as one without an uploaded config. A check that runs while the config is being
  removed can answer `effective_config_version_gone`.

### Amendment (2026-12-27): power actions (#3989)

`on`, `off`, `cycle` and `reset` of `control.power` are recorded changes of their System. They follow
the rules above. This replaces the limit of the amendment "booting a guest" that a power action is not
recorded. `resume` is not recorded yet; it belongs to #3951.

**Whether a failed action is repeated** depends on what a second one would do:

| Action | After a known failure | Why |
|---|---|---|
| `on`, `off` | Repeated, up to the attempts of the job | A second one leads to the same state |
| `cycle`, `reset` | The job fails with `power_not_repeated` | A second one could restart a guest that has restarted already |

An attempt that is proved to have changed nothing may always be repeated. An attempt that is known to
have succeeded is not: the next attempt of the job only saves its result. As for a boot, no attempt
begins while a teardown of the System waits or after its allocation has ended.

**After an unknown result** no action is repeated. No power action is accepted either while the result
of the last install, boot or power action of the guest is unknown. Before, a user could reset a guest
whose boot was lost. That is refused now, because a power action does not make the kernel known. The
refusal is `change_result_unknown` and names both ways out, `systems.reprovision` and
`systems.teardown`. `runs.install`, `runs.boot` and `debug.start_session` are refused after an unknown
power action as well, except for a Run that already has a saved install by a provider-host
authority.

**What a finished action says.** It says that the provider reported success, no more. With libvirt,
`cycle` asks the guest to reboot, and success means that libvirt accepted the request. A guest that
ignores it goes on running. The proof on real guests belongs to #3949.

**Hot-plugged devices** are marked lost after an `off` or a `cycle`, as before. This now happens in the
transaction that closes the change, also if recovery closes it. Recovery marks them after a partial
result too, because the provider then said that the guest was changed. A call that failed does not say
that, so the devices stay attached: a device that is gone can still be unplugged, but one that counts
as lost cannot. After an unknown result they stay as they are until the guest is replaced. After a
`cycle` that the guest ignored, the marks are wrong: the devices are still there.
A boot also powers the guest off, but does not mark them (#3951).

**While the change is open**, no other recorded change of the System begins. A crash watch and the
rotation of the console only read, so they go on. A crash watch that sees the guest start again ends
with `boot_ended`, as before.

**The request is audited too**, not only the end, as for a boot. So a canceled or failed action also
has an entry that names who asked for it. An action whose job was canceled during the call has only
the entries of the request and of the cancel, also if it was carried out.

**Remote libvirt** refuses these actions with `provider_change_not_recoverable`, as it refuses other
recorded changes, because nothing proves yet that a lost request on another host has ended (#3934).
A local worker without a recorded boot ID is refused with `worker_boot_id_missing`.

**Limits.** A forced crash, a diagnostic SysRq command and debug sessions are not recorded yet (#3989),
so a power action can begin while one of them runs. Restoring a snapshot is not recorded either
(#3951).

The server, the workers and the reconciler are stopped before the upgrade to this version. Migration
0225 fails the `cycle` and `reset` jobs that were running or waited for another attempt, with
`power_not_repeated`. An `on` or `off` is tried again.

### Amendment (2026-12-27): the systemd witness of the server and reconciler (#3989)

Under systemd, each start of the server and the reconciler now has a service run:

- **A root witness gives the secret.** The service asks for it over a Unix socket when it starts. The
  kernel names the caller, and systemd must name it as the main process of one of the two system
  units. The start is recorded before the answer, and each start gets one answer. The secret is in no
  file, environment or log. The ID of the run is systemd's ID of that start. The process turns
  off core dumps before it asks.
- **The unit reports its own end**, in `ExecStopPost`. The witness records it only if no other
  process of the unit is left.
- **A missed end is made up for.** The witness keeps a list of open runs that only root can read. The
  next start of the unit ends the runs on it, for example after a power loss or when the database
  was down. A run stays open while one of its processes is left.
- **A start that cannot be recorded fails**, and systemd tries again without a limit.
- **A lost client cannot block the end for good.** A service limits its own transactions that lock its
  run: the database drops them after ten idle seconds.
- **A running call is not shown as stalled** in its first five minutes. A service has no lease that
  would tell a slow call from a stuck one.

The records show what the services did. They are not evidence against code that already runs as the
service account.

Services in Compose and Helm, user units, and hosts without the witness work as before and have no
service run. They may not change a guest without a job once such changes must be recorded.

**Considered and rejected**

- **A root command in `ExecStartPre` that writes the secret to a file.** judgment: it would need
  root for something the socket already does.
- **The worker lifecycle socket.** judgment: it serves one operator and changes workers, while this
  one serves the two services and only records.

### Amendment (2026-12-28): forced crash (#3989)

A forced crash is a recorded change of its System and follows the rules above. This replaces the limit
of the amendment "power actions" that it is not recorded.

**A call that returned does not prove a crash.** The guest can ignore the request. Before, KDIVE called
the System `crashed` when the provider call returned, and also when the job failed, was canceled or ran
out of attempts. Now a System becomes `crashed` only when its provider has seen the crash.

**How the crash is seen.** The optional port `guest_crash` reads and never changes the guest. Before
the call it returns a mark, which names where the guest is. Afterwards it answers whether the guest
crashed after that mark: `crashed`, `not_seen` or `unknown`. A provider without the port cannot crash a
guest: the tool and the worker refuse with `crash_not_observable`. A guest that is off or has already
stopped is refused with `guest_not_running`, because it could not crash again. A local guest that has
crashed by itself and that libvirt still calls running is not refused. Its job then finds no crash after
the mark, and the System stays `crashing`.

**Two parts.** The recorded change covers only the provider call. One transaction saves the change, the
mark in `guest_crashes`, and the step from `ready` to `crashing`. When the call has returned, the change
is closed, also after a failure. Then the job asks once a second, for 60 seconds, without holding the
System. When the crash is seen, one transaction saves `seen_at`, moves the System to `crashed`, detaches
the debug sessions, writes the audit entries and ends the job.

| What the job saw | How it ends |
|---|---|
| The crash | It succeeds, also if the call itself failed |
| No crash in time | It fails with `crash_not_observed` |
| The provider cannot tell | It fails with `crash_unknown` |
| The question itself failed | It fails with `crash_check_failed` |
| The System was torn down or failed meanwhile | It fails with `system_not_ready` |

**Not repeated.** A second request could damage a dump that is being written. The call is made again only
if the earlier one is proved to have changed nothing, and only if the provider then answers `not_seen`
for the first mark, which stays. Otherwise the guest may have crashed by itself, so the job does not call
again. It looks for the crash and, if it sees none, fails with `crash_not_repeated`. A new request after an
ended job is a new job, so the audit entries name its own requester.

**After the job** the reconciler goes on asking for each System that is `crashing`, has no open change
and no waiting or running crash job. So a crash that comes late, or after the job was canceled, still
counts. A crash between the mark and the call counts too: the guest is crashed, whoever caused it. One
before the mark does not. One pass asks for five Systems at most, because an answer can take some
seconds.

**The way out of `crashing`** without a seen crash is `systems.reprovision` or `systems.teardown`. Both
lose the evidence in the guest. Reprovision is refused with `crash_in_progress` while a crash job waits
or runs, also for a System that is still `ready`: the job would crash the new guest. So the state change `crashing` to `reprovisioning` is new. This replaces the recovery to
`crashed` of [ADR-0325](0325-force-crash-crashing-state.md).

**Installs and boots** are refused with `system_crashed` while the System is `crashing` or `crashed`. An
install by a provider-host authority has its own rules and is not refused here.

**After an unknown result** the call may still reach the guest, so a crash is asked for as above. No
forced crash is accepted while the result of the last install, boot or power action is unknown.

**Local libvirt** counts a guest as crashed only if two signs agree. The first is in the console text
after the mark: the panic of the kernel, or the start of the kernel that saves the dump. This text alone
never counts, because a program in the guest can write it. A second sign, read from outside, must agree.
This protects against mistakes, not against a hostile root user in the guest, who can forge both signs:

| Second sign | When it is used |
|---|---|
| libvirt says that the guest shut down, or stopped or ended by a panic | Always |
| The SSH server of the guest does not answer any more, twice in a row | If it answered at the mark |
| One virtual CPU spins and all others stand still for 3 seconds, as after a panic without a dump | If SSH did not answer at the mark, and only with the panic text. Never for a guest with one virtual CPU |

The last sign is the weakest: one busy program in an otherwise idle guest looks the same. So a guest
that still runs is called `crashed` if SSH did not answer at the mark, a root user in the guest wrote a
panic line to the kernel log after the mark, and one program keeps one CPU busy. The sign stays, because
without it a guest without SSH and without a dump would never be seen to crash. In a guest with
one CPU it would mean only that the guest is busy. If such a guest shows crash text, runs on and had no SSH
at the mark, the answer is `unknown`. It stays `crashing` until libvirt says that it stopped.

A guest whose SSH server does not answer and that saves a dump is seen when it has shut down. That can
take longer than the job waits. A guest that restarts after its dump is seen only if KDIVE asks while the
dump is saved. The console must have a kernel message with a time from the current boot, because only
such messages count. Otherwise the guest is refused with `crash_not_observable`. The server and the
reconciler read the console log too, so they need the console directory of the worker. If the host
rotates the log between the mark and the crash, the crash may not be seen. The `pvpanic` device of `debug.preserve_on_crash` is not enough: the Fedora
44 image did not report its panic through it, because libvirt kept the state "running".

**Remote libvirt** has no port yet, so it refuses a forced crash (#3934). A new vmcore capture there needs
a `crashed` System, so it is not possible for now either.

**Limits.** A diagnostic SysRq command and debug sessions are not recorded yet (#3989), nor is the
capture of a dump (#3943). A System that was `crashed` before the upgrade has no row in `guest_crashes`.

The server, the workers and the reconciler are stopped before the upgrade to this version. Migration
0226 fails the crash jobs that were running or waited for another attempt, with `crash_not_repeated`. A
System that is `crashing` at that time has no mark. It is never called `crashed` and needs one of the
ways out.

### Amendment (2026-12-28): diagnostic SysRq commands (#3989)

A diagnostic SysRq command is a recorded change of its System and follows the rules above. This replaces
the limits of the amendments "power actions" and "forced crash" that it is not recorded. The command
only asks the kernel for a report, but it is input for the guest, and a lost request may still arrive
later.

**Two parts.** The recorded change covers only the provider call. The console is read before the call,
while the System is held, and its length is the mark. When the call has returned, the change is closed.
The output is then read without holding the System, so a teardown does not wait for it. One transaction
saves the artifact, its audit entry and the end of the job, and only if the job still has its claim, the
System is `ready` and no other recorded change of it began after the command. A new SSH key does not
count. Otherwise the stored object is deleted, and the job fails with `system_changed_state`.

**Whose output it is.** Before, any new console text counted as the output. Now it begins at the line
with which the kernel names the command, and only after the mark. Without such a line the job fails with
`no_console_output`. So output from before a request is never saved for it. For the same reason a
command waits while the output of another command of the System is being read, for a minute at most, and
then fails with `sysrq_in_progress`. If the console names the command more than once after the mark, or
redaction changed one of these lines, it is not certain where the output begins. Nothing is saved then,
and the job fails with `sysrq_not_repeated`. The text before that line is redacted together with the output, so
that a secret across the mark is found, and is then dropped. Other text that the guest prints during
the report stays in it. The locks and the backtraces of all CPUs can be missing in a kernel. It
then prints its SysRq help instead, which counts as the output, as before.

**Not repeated.** The command is sent again only if the earlier attempt is proved to have changed
nothing. Otherwise the job fails with `sysrq_not_repeated`. This includes a worker that is lost while it
reads the output: the command succeeded, but its output is not saved. The user calls the tool again.

**After an unknown result** the guest may still receive the command, so its state counts as unknown, as
after a power action. Installs, boots, power actions, forced crashes, debug sessions and further SysRq
commands are refused with `change_result_unknown`, and `systems.reprovision` or `systems.teardown` is
the way out. No command is sent while a teardown waits or after the allocation has ended.

**The request is audited too**, as for a power action.

**Remote libvirt** refuses the command with `provider_change_not_recoverable` until a lost request on
another host can be proved to have ended (#3934). So the remote part of
[ADR-0433](0433-remote-libvirt-sysrq-and-crash-watch.md) for this tool is not usable for now. The
crash watch only reads and is not affected.

**Limits.** Debug sessions are not recorded yet (#3989). A guest can answer after the job of a command has
ended, for example a job that was canceled or that failed with `no_console_output`. If a second request for the
same command follows, or for the other one of the two that a kernel can lack, and only the late answer comes in time, it is saved for the second request. Nothing
in the text of the kernel tells the two apart. If a worker is lost after it stored the object, the object
has no row and stays until the reconciler removes it after the System is gone. A root user in the guest can print the line
that names a command. If the host rotates the console log while the output is read, the job can fail with
`no_console_output`, or the output can be incomplete.

The server, the workers and the reconciler are stopped before the upgrade to this version. Migration
0227 fails the SysRq jobs that were running or waited for another attempt, with `sysrq_not_repeated`.

### Amendment (2026-12-28): capturing a vmcore (#3943)

`capture_vmcore` records its change before the provider call, by the rules above. This replaces "nor is
the capture of a dump (#3943)" in the limits of the forced crash. While the change is open, no other
recorded change of the System begins, so none starts or removes the guest while its dump is read.
`systems.teardown` is still accepted and waits. Work by a provider-host authority has its own rules.

A capture can now wait long for that proof. So a waiting capture job keeps the allocation of its
`crashed` System, which is otherwise released after 30 minutes without activity. The lease of the
allocation still ends as usual, and the capture is then not tried again.

**Before the call** the job takes the locks of the System and the Run and looks again. If a core of the
Run was published meanwhile, the job returns that one. If the System is no longer `crashed`, or a
teardown waits, the job fails and nothing was captured. Otherwise one transaction saves the change and
the row in `vmcore_capture_executions` that names the two objects. The row names its change.

**After the call** the job checks both objects in the store without holding a lock. Then one transaction
closes the change, publishes the pair, writes the audit entry and ends the job. So a core is published
only by the attempt that wrote it, and only while that attempt still owns its job.

**Which crash.** The core always belongs to the crash that the user asked about, because a System
crashes at most once: no state leads from `crashed` back to a running guest, and only a seen crash makes a
System `crashed`. A unique index allows one seen crash for each System. A System that was `crashed`
before migration 0226 has no row in `guest_crashes` and can be captured too.

**Repeated, up to three attempts in all.** An attempt that failed is tried again, as before. After a lost
call the next attempt waits until the earlier call is proved to have ended. That is safe, although a
capture is more than a read:

| Method on local libvirt | What the call does to the guest | A second call |
|---|---|---|
| `kdump`, `fadump` | Waits up to 120 seconds for the guest to shut down after its dump, then powers it off. Reads the dump from the disk of the stopped guest | Finds the guest off and reads the same disk |
| `host_dump` | libvirt writes the memory of the guest to a file on the host | Writes the memory again. If the host was restarted, the memory is gone and the job fails |

Each attempt writes two new objects and never over those of an earlier one. The power-off can cut a dump
that needs more than 120 seconds. That was so before, and a second call does not make it worse, because
the guest is already off.

**After an unknown result** the job is therefore not failed, unlike an install or a power action. The
System is free again, stays `crashed`, and the job runs again if it has attempts left.

**Cancel** does not stop a call that has begun. The System stays held until the call has ended, and the
core is not published.

**What an unfinished attempt leaves.** Its row stays `capturing`. The retention sweep takes such a pair
for a leftover as soon as its change is closed. Before, the lease of the job decided, and a call can
outlast that. The sweep still needs a verified baseline and a retention time.

**Recorded cores are protected against wrong writes by a worker.** A trigger lets a worker add only the
pair of an open capture whose job runs, under the names that belong to it. The worker can publish that
pair once, when the capture has completed and before its job ends. The trigger allows no other change.
The handler checks in the same transaction that the attempt still owns its job. The server and the
reconciler retire cores as before, and the owner of the database imports old ones.

**Providers.** Local libvirt needs workers that run as host services, as for the other recorded changes.
Remote libvirt has no recovery port yet, so a new capture there is refused until #3934.

**Limits.** The content of a core is not compared with a digest when it is published (#3943). A capture
whose job has ended without a core is not started again by a new `vmcore.fetch` (#3943).

The server, the workers and the reconciler are stopped before the upgrade to this version. Migration
0228 fails the capture jobs that were running or waited for another attempt, with
`capture_not_repeated`, because nothing recorded whether their call has ended. A job that had not begun
runs as usual.

### Amendment (2026-12-28): the live stack has the witness too (#3989)

The server and reconciler of the live stack now run in two system units of their own
([ADR-0574](0574-systemd-supervises-host-worker-incarnations.md)), and the witness knows these as well.

The installer binds the generic units to the witness only after the witness has proved that it can
record: that the kernel can name a caller, that the login works, and that it may record a start. On a
host without that proof the services stay as they are.

### Amendment (2026-12-28): asking for a vmcore again (#3943)

This replaces the limit above that a capture whose job has ended without a core is not started again.

A new `vmcore.fetch` for the same Run and method restarts a job that failed or was canceled. This also
covers the jobs that migration 0228 failed. The job keeps its ID and gets its full number of attempts
again. A job that succeeded, waits or runs is returned as it is.

- **Not while the earlier call may still run.** The System is held until that call is proved to have
  ended, and the request is refused with `system_held`.
- **Only the same crash.** The System must still be `crashed`. The worker checks this again under the
  System lock before it calls the provider. No state leads from `crashed` back to a running guest.
- **Never a second core.** The core is published in the transaction that completes its job. A failed or
  canceled job therefore has none. Before migration 0228 a core could be published shortly before its
  job ended; a restart then returns that core and calls no provider. Otherwise the new attempt writes
  two new objects, and those of a lost attempt remain leftovers for the retention sweep.
- **Two callers** who ask at the same time restart the job once and get the same job.
- **A repeated idempotency key** returns its old answer and restarts nothing.
- **Each request that queues the job is audited** with its user, the Run and the method, in the
  transaction that queues the job. A restarted job, as every job that is queued again, keeps its
  first requester, and the audit entry of the published core names that one.

A different method is a different job, as before.

### Amendment (2026-12-28): debugger calls (#3989)

A debugger call that changes a guest is a recorded change of its System, owned by the service run of
the server. This replaces the statement of the amendment "changes that a service makes" that
`debug_detach` is the only operation of a service. **Only the fake provider records these calls so
far.** On local-libvirt and remote-libvirt the debugger works as before, without a record. One detail
is new on every provider: a call waits for an earlier call of its session before it looks whether the
System is held, because on a provider that records, the earlier call is itself what holds it.

**What is recorded.** Attaching, continuing, interrupting, stepping, and setting or clearing a
breakpoint or watchpoint. The first call of a session attaches gdb, so even a read can record an
attach. Reads, the selected CPU and module symbols change only gdb, or nothing, and are not recorded.

**How long it holds.** The change is saved before the call and closed when the call returns. It does
not hold the System for the whole session, nor while the guest runs after `debug.continue` with
`wait=false`. A caller that goes away does not end the call or the change.

**What is checked** under the System lock, when the change is saved: the session is live, the System is
`ready` or `paused`, no teardown waits, no earlier change has an unknown result, and the guest is
still the one that the session was started for. A boot, a power action, a forced crash or a new guest
makes the session outdated if it ended after the session had started, unless it is known to have done
nothing. The call then fails with
`session_outdated`, and the user starts a new session. Both times are those of the database. A
session counts from the moment at which it began to wait for the System lock, so a restart that ends
during that wait makes it outdated too.

**Errors.** No call is repeated. If gdb reports an error, the call may have done a part of its work, but
it has ended. The change is closed as `partial`, which does not count as an unknown result. The fake has
no gdb that stops answering. A provider with a real one must not record its calls until this is solved,
because such a gdb could still deliver the command after the change was closed. The server must first
end gdb and its connection, and close the change only when both are gone (#3989).

**Lost database replies.** If the database does not confirm that a change was saved, the call is not
made. The server closes the change by its ID, which it chose itself. If the end of a change cannot be
saved, the server keeps it in memory and tries again every 30 seconds and when it shuts down. Until
then the System stays held.

**After an unknown result** the guest may be halted, or may run on with breakpoints that nobody knows.
Whatever the call left there is part of the process that runs the guest, and ends with it. So the way
out is wider than after a power action: besides `systems.reprovision` and `systems.teardown`,
`control.power` with `off` and `runs.boot` are allowed. Refused with `debugger_result_unknown` are an
install, a new SSH key, a forced crash, a SysRq command, a new debug session, further debugger calls,
and the power actions `cycle`, `reset` and `on`: on libvirt the first two keep the process, and the third
does nothing to a guest that is on. Resuming a paused guest, restoring a snapshot, devices and traffic
capture are not checked yet (#3951). Once a power-off or a boot has
completed, the call no longer counts. A failed one changes nothing about it. If another change of the
guest has an unknown result too, only the stricter rule of that change applies. For a Run that is
already booted, `runs.boot` needs `force=true`, because it would otherwise only return the old job.

**Refusals.** A provider that records its debugger calls refuses them with `service_run_missing` if
nobody recorded the start of the server, because nobody could then prove its end.

**Limits.** Detaching, ending a session and the cleanup of ended sessions are not recorded yet
(#3989), and neither is opening the transport. Restoring a snapshot leaves no record (#3951), so it
does not make a session outdated.

### Amendment (2026-12-28): vmcore links and leftovers (#3943)

This is an amendment because it removes one limit of the amendment on download links and changes
nothing else in it. The limit said that the protection of a vmcore link "ends with the link and has
no allowance for clocks". It now lasts 15 minutes longer than the link, like that of every other
artifact. The protection is still the one of
[ADR 0786](0786-vmcore-retention-write-fence.md), which records the change.

The amendment on capturing a vmcore says that the sweep of unfinished pairs needs a retention time. That
no longer holds: it needs only the verified baseline.

### Amendment (2026-12-28): digests of a vmcore (#3943)

This replaces the limit of the amendment on capturing a vmcore that the content of a core is not
compared with a digest when it is published.

- **When a capture writes an object,** it sends the SHA-256 of the bytes that it has in hand. The store
  refuses the object if other bytes arrive.
- **Before it publishes the pair,** the handler compares that digest with the one that the store
  reports for the object, next to the version, the etag, the mark of the attempt and the sensitivity. If
  one differs, the pair is not published. A store that reports no digest is refused, as it is for
  uploads, and the capture is not tried again.
- **The digests are saved** with the versions, in the transaction that publishes the pair. The trigger
  on the table lets a worker save them only then, and refuses a pair without them.

Every conditional write of bytes that are in memory now sends their SHA-256, for example a saved boot
console or a tombstone. For a file, the caller gives it.

**Providers.** A provider that uploads an object from its host or guest through a signed link must
return the digest that it signed. Without it no core is published. The kdump upload of remote libvirt
does so. #3934 must keep this.

**Limits.** A digest proves that the object is what KDIVE sent. It does not prove that the dump is
complete or correct. Cores that were published before migration 0231, and imported ones, have no saved
digest. A reader opens the recorded version and does not compute the digest again.

### Amendment (2026-12-28): the debugger on local-libvirt (#3989)

Local-libvirt now records its debugger calls by the rules of the amendment "debugger calls". This
replaces its statements that only the fake provider does so, that the debugger of the other two works
without a record, and that a provider with a real gdb must not record yet.

**The end of gdb is not enough.** A command that gdb has sent lies in a socket of the host. A QEMU that
is stopped, hangs or serves another debugger first reads it later, also after gdb is gone. This was
measured with QEMU 11: a `continue` that waited in the socket started the guest, and an interrupt
paused it. A QEMU that works read the last command within milliseconds. So a call that was cut off has
ended only when both of these are proved, in this order:

1. gdb is gone. The server ends it, or the service witness has recorded the end of the server and with
   it that of all its processes.
2. QEMU is done with the connection of gdb:
   - No connection to the debugger port of the domain is open. The IPv4 and IPv6 tables of the network
     namespace in which QEMU runs are read. The kernel lists a connection until QEMU closes it.
   - QEMU then answers `query-status` twice, one question after the other, within five seconds. A
     connection that was reset leaves the table before QEMU has noticed. The main loop of QEMU serves
     the monitor and the debugger, so between the two answers it has also served the debugger. The
     question changes nothing in the guest. libvirt passes it on and marks the domain as one whose
     monitor was used by others.
   - No connection was opened meanwhile, and the process is still the same one, by its PID and start.

If the host has no QEMU process for the domain, the call has ended too, because nobody is left to carry
it out. The state of the domain in libvirt is not used for this. What cannot be read proves nothing: a
table, the processes of the host, or a server or reconciler that runs in a container and does not see
them. A kernel without IPv6 has no table for it, which is no error.

The result is then `unknown`, because nobody can tell what the call did. Such an answer counts only on
the host, and in the boot, in which the call was made.

**When gdb does not answer a command,** because it hangs or has died, its command may still lie in the
socket, and a late answer could be taken for the answer to the next command. So the server kills gdb and
does not try again, not even an attach. It does not ask gdb to end, because gdb then detaches, and that
resumes the guest. A guest that was halted therefore stays halted until a new session takes it over. If
gdb had not yet tried to connect, the change is closed as `partial`. Otherwise it stays open until the
second proof, which the server repeats every 30 seconds; when the server has ended, the reconciler goes
on. The session takes no more calls. They fail with `debugger_lost`, and the user starts a new session.

A read that is not answered ends gdb and the session in the same way. It is not a change, so it holds
nothing, and its result is not `unknown`: what is left in the socket only reads.

**When QEMU does not finish,** the System stays held. Guessing would be worse, because the command could
still reach the guest after other work has begun. A foreign debugger on the same port has this effect
too, since its connection looks the same; the message names the port. The way out needs no reboot of
the host: `virsh destroy` ends the QEMU process without its monitor. The hold then ends, and
`runs.boot` with `force=true` starts the guest again.

**Remote-libvirt** cannot give the second proof before #3934. `debug.start_session` with `gdbstub` and
every debugger call are refused there with `provider_change_not_recoverable`, also reads, because the
first call of a session attaches gdb. Sessions with `drgn-live` are not affected, and ending a session
stays possible.

**Limits.** Local-libvirt needs a server that runs as a systemd service, as the amendment "the systemd
witness of the server and reconciler" describes. The limits about detaching and snapshots stay. With
`wait=false`, `debug.continue` returns when gdb has answered, and its change is closed then. A
QEMU that hangs at that moment starts the guest later, or not at all. The session stays connected
meanwhile. A later command of it either arrives after this one, or gets no answer and then ends the
session; if it changes the guest, it holds the System too.

### Amendment (2026-12-28): the end of a debug session (#3989)

Until now a session was ended two minutes after its start, even while it was in use, because its
heartbeat was written only once. At its end gdb was asked to exit, which resumed the guest without a
record. This replaces the statements of the two amendments above that detaching, ending a session and
the cleanup of ended sessions are not recorded.

**A gdb session belongs to one start of the server.** The gdb process is a child of that start and ends
with it. `debug_sessions.service_run` names the start. The reconciler ends a gdb session when that start
has ended, when the guest was restarted, replaced or removed, or when it names no start, because it is from before
the upgrade. Its age does not matter. A `drgn-live` session has no process on the server between calls and
keeps the two-minute rule.

**How gdb leaves.** Only `-target-detach` is used: it removes breakpoints and watchpoints and resumes the
guest. A running guest is interrupted first. This is the recorded change `debug_detach`, with the same
checks, holds and proofs as any debugger call. Then gdb is killed. It is never asked to exit, because it
would detach on its own, and nobody would know whether it had. What happens depends on the System, which
is read under its lock:

| The System | What gdb does |
|---|---|
| In use, or crashed | It detaches, and the guest runs |
| Paused | It interrupts a running guest and is killed. The guest stays halted, as a paused one must |
| Being restored, replaced or torn down, without a lease, powered off, installed or booted since, or with an unknown result | It is killed and sends nothing, and nothing is recorded |

An install counts because it powers the guest off to write modules into its disk. After one that writes none,
or that failed before it, the guest stays halted if gdb had halted it. If it ran, it runs on and can keep
its breakpoints, and it halts when it reaches one. The boot that has to follow an install ends that. If the
server stops or restarts before that boot, also normally, such a gdb counts as lost, as described below. After an
install that failed no boot is possible, so `control.power` with `off` is the way out. After one with an
unknown result only a reprovision and a teardown are, as after every such install.

If gdb does not answer, it is killed and the result is `unknown`, as for every debugger call. A held System
or a change that could not be saved leaves gdb attached; the server tries again every 30 seconds.

**When the server gets the stop signal,** it refuses new debugger calls and lets every gdb leave its guest,
all at the same time. It has 60 seconds for that, counted from the signal; a session with a running call
waits for this call within them, and a `debug.continue` with a long wait can use them up. Many such calls
at once can also delay the other sessions, because all share the worker threads of the server. The server
handles the signal itself: uvicorn would raise it again when it has served, and that would end the process. The server units use `KillMode=mixed`, because systemd would
otherwise end every gdb at once, and `TimeoutStopSec=90`. On a held System, or if the change cannot be
saved, gdb is killed and the guest stays as it is. What is not done in time is ended by systemd, and an open
change holds the System until its end is proved. The reconciler ends the sessions once it is recorded that
the start has ended.

**When the server is lost while gdb is attached,** the guest counts as after a debugger call with an unknown
result: only a boot, a power-off, a reprovision and a teardown are allowed. Nobody records how such a gdb
leaves. On a real host a halted guest ran on, and a running one kept a breakpoint and halted when it
reached it. The rule follows from the records: a completed `debug_attach` counts as `unknown` when the start of the server
that made it has ended without a later `debug_detach`. A later install does not settle it. So it also holds for a gdb that a stop had to kill,
for one that was killed earlier because it did not answer a read, and for a session of the version before
this one, which recorded no `debug_detach`.

**Limits.** If the virtual machine has ended without KDIVE, for example because the guest powered itself off,
gdb cannot detach, and the result is `unknown`. It counts also for a guest that was powered on since;
`control.power` with `off` settles that. Opening the transport is not recorded: it only looks up the address
of the port. `drgn-live` sessions leave no process and no record.

### Amendment (2026-12-29): the audit entry of a debugger call (#4082)

The audit entry of a debugger call was written after its change was closed, in a transaction of its own. A
server that lost its database connections in between never wrote it, and the caller got a raw database error.

**A call that changes the guest** has its entry saved in the transaction that closes its change. The entry
names the user who made the call. If the transaction fails, both are saved later, as described under
"debugger calls" above, and the System stays held until then. The caller gets the answer of gdb. If only the
reply of the database was lost, the change is found closed, and no second entry is written. A caller that
leaves during the call does not lose the entry either.

**An audited call that changes no guest** has no recorded change: reading memory, selecting a thread and
loading the symbols of a module. If its entry cannot be saved, the answer of gdb is withheld and the call fails
with `audit_not_saved`. The user calls again, and that call gets its own entry. This is safe, because these
calls only read from the guest. If the call was the first of its session, gdb is attached now and the guest is
halted, which is a recorded change of its own. A repeated load of symbols does not say again whether they were
verified.

**An entry that can never be saved** keeps the change open and its System held. Each try, every 30 seconds,
leaves a warning in the log. The hold ends when the entry can be saved, or when the server has ended: the
reconciler then closes the change, once the provider has proved that it is done with the call. On
local-libvirt the result is then `unknown`, although the call had completed.

**Limits.** As before, a call that ends with an error has no entry, also if its result is partial or unknown and
it may have changed the guest. The record of the change does not name the user either. The table
`tool_invocation` usually has the user, the tool and the time of such a call, but not its session or System, and
its rows can be missing. If the server ends before it could save the end of a call, the entry is lost with it.
The reconciler then closes the change and writes its own entry, which does not name the user. An
entry that is saved late has the time at which it was saved, not that of the call.

### Amendment (2026-12-29): dump files of lost captures (#4074)

This adds to the amendment on capturing a vmcore what happens to the file that `host_dump` writes on
the host. Before, a capture that lost its worker left that file there forever.

- **When.** The file is removed once the recorded change of its capture is closed. So it stays while
  the provider may still write it, by the two proofs above. A worker closes the change of its own
  capture only after its provider call has returned, and then it no longer reads the file. That also
  holds after a cancel or a lost claim.
- **Which.** The directory is named after the ID in `vmcore_capture_executions`, which is saved with
  the change before the call. A directory without such a row is left alone, and so is a link or
  anything that a capture did not create.
- **Who.** The worker, when it starts and then every minute, because it created the file. A failure is
  logged and tried again. It holds up neither the jobs nor the end of the worker.
- **A lost reply.** If a worker loses its connection to libvirt during the dump, it no longer removes
  the file at once, because libvirt may still write it. The same cleanup removes it later.

The rule is the same for every provider. A provider only lists and removes its files, through an
optional port. Remote libvirt keeps its dumps in volumes and gets this with #3934.

**Limits.** Files from before this version, files that the database does not name, and files of a slot
without a worker stay. The
[retention runbook](../operating/runbooks/vmcore-retention.md#dump-files-on-the-host) says how to
remove them.

**Considered and rejected**

- **Remove them in the reconciler.** judgment: it may run on another host, and it did not create them.
- **Queue a job.** verified: a job can be given to a dispatch lane, not to one worker slot.

### Amendment (2026-12-29): the caller of a debugger call (#4088)

This replaces the limits of the amendment for #4082 about calls without an entry and without a caller.

**The caller is saved before the call.** The row of the change in `effects` has the principal and the agent
session whose tool call causes it, and the debug session. They come from the verified login, never from the
arguments of a tool. An attach is caused by the first call that needs gdb, also if that call only reads. A
detach is caused by the user who ended the session, whose audit entry names them, also if the sweep detaches
gdb first. If no user ended it, it is caused by the call that needs gdb to leave: a `debug.end_session` that
comes later, or a call for a new session on the same port. These users need not be the one who started the
session. If the caller cannot be saved, the call is not made.

**A gdb that the server ends by itself has no caller**: at a normal stop or in the sweep, if no user has ended
its session with `debug.end_session`. The debug session is saved, and the server writes no audit entry. A detach also has no caller
if only a user of another project needs the port.

**Each closed change that has a caller has one audit entry**, saved in the transaction that closes the
change. Only one transaction can close it, so repeated saves and passes of the reconciler add none. The
entry comes at the close and not at the end of the call, because the result is not final before. It names the
caller, the change (`change_id`) and the result: a success has the same `transition` as before, and
otherwise `:failed` (gdb carried out the call and the tool answered with an error), `:partial`, `:unknown` or
`:nothing` (recorded, but not made) is added. An attach has the tool `debug.attach`, and a detach
`debug.end_session` with `detach`. The end of the session itself keeps its own entry, which has no `change_id`.

**The reconciler stays the principal** of an entry about a debugger change that it closes. The entry has the
`change_id`, and `on_behalf_of` names the caller, so that it does not depend on another row. It has the entry of
every change of a service that it closes, also without a caller.

**Who may read this.** No tool shows the new columns. `audit.query` keeps its rules: admins of the project and
platform auditors now also see the callers of failed calls, attaches and detaches. For an entry of the
reconciler it does not show the caller. An operator asks the database; the runbook "System held by a debugger
call" says how.

**Upgrade.** Migration 0233 adds columns that may be empty, and earlier rows stay without a caller. The server,
the workers and the reconciler are stopped first. The database refuses the change of an older server, which
then does not call gdb. The new IDs are no foreign keys, so that a record neither keeps a session from being
removed nor loses its ID. Changes of jobs have none of this: the job names who asked for it.

**Limits.** An entry has the time at which the change was closed, not that of the call; `begun_at` of the
change has that.

### Amendment (2026-12-30): the domain of a local System (#3949)

A local domain is found by its name, which anyone who may define domains can give to another guest.

**Decision.** Before the calls named here use a domain that they found by name, they prove that the domain
is the System's, by the check of #3947: name, KDIVE metadata and root disk. These are power, the forced
crash and the reads around it, diagnostic SysRq, the lookup of the gdb and SSH ports, snapshots, device
changes and the host dump. Install and boot (#3948) are not covered by this. A refusal is a
`conflict` with reason `domain_ownership_unproved`; it ends the job, also for a power action or a SysRq that is otherwise "not repeated". So the server and the reconciler need the same
`KDIVE_LIBVIRT_ROOTFS_ROOT` as the worker.

The refused call touched nothing, so on the job's first delivery the handlers that otherwise assume a
half-made change do not: a refused restore leaves the System `ready`, a refused plug keeps no device row,
and a refused un-plug keeps the row's state. A later delivery may follow a change that an earlier one
began, so there a refused restore or plug fails as any other error does.

**Provisioning refuses at its start**, before it prepares a file or picks a port: another domain of the
name, and also the System's own domain, overlay or baseline directory (`provision_leftovers`). A job never
repeats a provision that may have changed something, so an ordinary provision has no reason to find one.
The System then fails; `systems.teardown` removes what it owns, and a new System is created. The
provider-host authority resumes with retained files and keeps doing so.

**Accepted limits.**

- If a worker is lost during a power action, a forced crash or a SysRq, the System stays held until its
  host is restarted.
- A successful `cycle` means that libvirt accepted the restart request. The guest can ignore it.
- If the host replaces a large console log, some console text can be missing. Missing text does not prove
  that nothing was printed.
- KDIVE does not notice a guest that another tool paused, and ending a GDB session can resume it.
- gdb connects to the port that the attach saved. A guest that replaces the System's by hand during a
  session, on the same port, is not noticed.

The checks protect against mistakes. Someone who can edit libvirt definitions can also copy the metadata.

### Amendment (2026-12-30): which core a capture publishes (#3950)

A capture took the newest complete core on the guest disk for whichever Run of the crashed System
asked. Two Runs can share a System, and a disk can still hold the core of an earlier crash when the
new dump failed.

**Before publication** the worker checks the core. A refusal publishes nothing, fails the job for good
and leaves the System `crashed`. It does not change the guest disk. The provider has stored the core
before the check, as before, so each refused attempt uploads it once.

- **Age.** A provider that reads a core from the guest disk reports the time of the file. A core from
  before the forced crash that was seen is refused with `vmcore_older_than_crash`. The start of that
  crash is `begun_at` of the recorded change of the request that was seen, which is saved before the guest
  is asked to crash. A dated core of a System without such a record is refused too; this replaces what the
  amendment on capturing a vmcore allows for a System that crashed before migration 0226. No other method
  is tried.
- **Kernel.** If the core and the Run both have a build ID and they differ, the job fails with
  `vmcore_other_kernel`. The Run whose kernel crashed can still ask. A Run without a recorded build ID
  gets the core as before.

**Why the times can be compared.** Both are instants in UTC. The file time is written by the capture
kernel, which takes its clock from the emulated clock of the host when it starts, and `begun_at` by the
database. The assumption is that guest, worker and database use the clock of one host, as on a local
installation. The dump ends at least some seconds after the request. The refusal gives both times, so that a
difference between the clocks can be seen. On ppc64le the guest reads whole seconds from the RTAS clock of
the pseries machine; that was read in the code only and is to be checked in the native run (#3922).

**An unknown time.** A local kdump core always has a file time. If it cannot be read, the capture fails with
`vmcore_time_unknown` and publishes nothing.

**The guest is never turned off by a capture.** Before, a local capture that had waited 120 seconds turned a
running guest off, and lost the crash kernel's memory if the dump was not finished. Now it fails with
`kdump_guest_still_running`, a failure that is tried again, and does not open the disk. This replaces the
forced power-off of [ADR 0217](0217-local-kdump-wait-for-completion.md). A guest that never turns itself off
gives no core until someone else turns it off.

**A guest that stays on.** KDIVE gives no new way into a `crashed` System, because SSH access, power
actions and SysRq need a `ready` one; a key authorized before the crash still works after the guest
has started again, and the host operator can turn the guest off. The postmortem guide gives the steps.

**Debian and Ubuntu images** (kdump-tools) give no local kdump core, before this change and after it: the
dump is saved as `dump.<time>` and the capture reads only `vmcore`. They also restart after the dump. The
image fix is #4121. This rests on the source of kdump-tools 1.8.1 and 1.10.7 and was not run on a guest.

**Limits.** A guest whose clock was changed, or a database on a host with another clock, can cause a right
core to be refused or an old one to be accepted. A root user in the guest can forge a core or its time.
Remote libvirt reports neither the time nor the build ID of a kdump core (its guest helper reports the
kernel that runs after the dump), so neither is checked. A host dump reads the
guest during the capture and needs no time. A host dump of a guest that has restarted since the crash holds
the memory of the new start, and nothing checks that.

**Considered and rejected**

- **Compare the kernel log beside the core with the console.** judgment: stronger, but it depends on a file
  layout that is not proved and on the console log.
- **Compare in each provider.** judgment: the provider knows neither the Run's build nor the recorded crash.
- **Refuse a Run without a build ID.** judgment: it would withhold the only core from the user.

### Amendment (2026-12-30): the running kernel on local-libvirt (#3948)

This replaces the statement of the amendment "booting a guest" that the real providers get the port
with #3948. Local-libvirt has it now, and remote-libvirt does not.

It reads the live definition of a running guest and compares the end of its kernel path,
`<System>/<Run>/kernel`, with the Run. So it sees which kernel file this VM was started with. A
running guest whose kernel path does not end so fails the boot, for example one with a definition
that a snapshot restore brought back. Other changes of the definition are not seen. A guest that is
off counts as cannot tell.

**Limit.** The identity of the kernel is not read from inside the guest, which would need SSH for
every boot.

### Amendment (2026-12-30): safe installs on local-libvirt (#3948)

**A refusal that changed nothing.** A provider may refuse an install before it changes anything of
the guest. The change is then recorded as having done nothing and only the job fails, so the kernel
that was installed before stays bootable and the Run keeps its state. The fake provider refuses a
domain of another System and a moved root disk in this way.

**What local-libvirt checks.** An install downloads first. Before it powers the guest off, and again
before it changes the definition, it requires that the domain can be looked up, is the System's, and
writes to the System's root disk file, which a disk-only snapshot moves. The definition that it
changes is the stored one, not that of the running guest. A boot requires ownership before it power
cycles. A failed shutdown of the disk helper after a write fails the install, and a staged file is
flushed with its directory before the install can be saved.

**Limits**, accepted without an owner. An interrupted install or boot holds its System until the host
reboots. A boot that times out is repeated without a look at the guest. Modules, SSH and the
checksums of installed files are not verified. A killed worker leaves temporary files. Snapshot jobs
are not recorded changes, and a restore does not mark the installed Run as outdated. For a running
guest, the ownership check before a boot reads the running definition, not the stored one that the
power cycle starts.
