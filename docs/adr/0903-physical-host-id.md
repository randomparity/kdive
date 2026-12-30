# 0903 — One ID for each physical host

## Status

Accepted (2026-12-25)

Part of #3941. Follows [ADR-0902](0902-claim-begin-settle-and-recover-job-work.md) and
[ADR-0883](0883-minimum-0-6-0-architecture.md).

It comes in two parts. **Part 1** creates, reads and shows the ID. It closes no host. **Part 2**
uses it for placement and slot counting. Each section says to which part it belongs.

## Context

A `resources` row names a host by a kind and a URI. Nothing tells KDIVE that two rows are one
machine, so a second registration adds slots that do not exist. Nothing tells it either that a URI
now leads to another machine, on which none of the recorded guests run. The synthetic
`fault_inject` hosts all share one URI.

The operator decided that every physical host gets its own KDIVE ID at installation, that the
existing host service checks it, and that a missing or conflicting ID stops new placement until
somebody has inspected the host.

## Decision

### The ID and where it is kept (part 1)

**The existing host service is libvirt**, by the operator's decision. It runs on every host that
KDIVE uses, local or remote, and KDIVE already has an authenticated connection to it. No new daemon,
port or credential is needed. KDIVE's own lifecycle service runs only on the worker's machine.

The ID is the UUID of a libvirt storage pool named `kdive-host-id`. The pool is a label. It is
never started, holds no volume, and its directory need not exist. libvirt keeps the definition on
disk, refuses a second pool with that name, and returns the UUID to a connection that may only read.

The UUID is computed from the host's `/etc/machine-id` and a fixed KDIVE application ID:
HMAC-SHA256 with the machine ID as the key, cut to 128 bits. It is the calculation of
`systemd-id128 --app-specific`, which exists so that a machine ID can stay private. A second
installation on the same system therefore gives the same ID.

**How private it is.** The machine ID cannot be computed back from our ID. But on KVM guests systemd
usually derives `/etc/machine-id` from the SMBIOS UUID that the hypervisor gave the machine. Who
knows that UUID can compute our ID and confirm a guess. So the ID is not a secret, and KDIVE never
accepts it as proof of anything. KDIVE shows it only to a platform operator, and leaves it out of
logs and other replies. Anybody who may connect to the host's libvirt, even read-only, can read it
there.

### Who creates it (part 1)

`scripts/operations/host-id.sh ensure` does, as root or as the owner of the libvirt daemon. The
live-stack scripts and the Ansible playbooks run it. Each libvirt daemon keeps its own pools, so the
ID must be created in the daemon that KDIVE uses. The playbooks do that for the system daemon, and
the live-stack scripts for the one that they start. It does nothing if the right ID exists. If the
stored ID does not fit this machine, it changes nothing and asks for `renew`, because then the
system was copied or its machine ID was changed.

| Event | Result |
|---|---|
| KDIVE is installed again | Same ID. |
| The operating system is installed again, or `/etc/machine-id` is reset | New ID. |
| A disk or VM image is cloned and gets a new machine ID | The copy still carries the old ID until `ensure` refuses it and somebody runs `renew`. Until then the two count as one host. |
| A clone keeps the same machine ID | Same ID. The two count as one host. |
| An old backup of the same machine is restored | Same ID, or none if the backup is older than the ID. |

### Who reads it (part 1)

The periodic reconciler reads the ID over the same connection settings as the list of domains, and
stores the last ID that each host reported in `resources.host_id`. Nobody can send an ID to KDIVE
through a tool. A caller cannot claim the ID of another host, but the administrator of a host can:
whoever controls its libvirt can define any pool.

A read has one of these results:

- *An ID.*
- *Missing:* libvirt says that there is no such pool. Only this answer means missing.
- *Unreadable:* any other error, such as a host that is down or a storage daemon that is not
  installed. It proves nothing and changes nothing.

A missing ID empties the column. Each reconciler process warns once about each problem,
and again if a repaired ID is lost. It does not print the ID. A failed read never hides the list of
domains. `ops.reconcile_now` stores no ID. It runs in the server, which may be on another machine,
where a local URI means another host.

Only the script compares the ID with the machine ID, because it runs on the host itself. The
reconciler may run in a container, or read the libvirt of another machine. Its own machine ID would
then prove nothing, and a sound host would look like a copy.

A synthetic host reports an ID made from its name. No file or daemon is involved.

### When a host is closed (part 2)

A row keeps the ID that it was accepted with, next to the last one read. A row that never had an ID
opens at its first good read, because there is nothing yet that it could contradict. It takes no
work before that. Afterwards the host is closed when

- its ID is missing,
- its ID differs from the accepted one, or
- another open row has the same accepted ID.

A unique index allows one open row for each ID, so two registrations that race cannot both open.
The row that opened first stays open.

A missing ID empties the last one read, and never the accepted one. So a replaced machine that gets
its ID later is still compared with the ID that the row was accepted with, and stays closed.

Closing never ends by itself. If the ID keeps changing, the host closes once with one warning, and
later reads only update the last ID read. A failed read neither closes nor opens a host.

This is separate from the cordon and from the leaked-domain block. Each ends on its own, and the
reply to the operator names what still blocks the host. Others see in `resources.availability` only
that the host needs inspection, and never the name of another row.

### Running work and slots (part 2)

Closing stops new placement only. Running Systems continue, and teardown stays possible. Holds
([ADR-0902](0902-claim-begin-settle-and-recover-job-work.md)) and leaked-domain records stay on
their row and need no change.

Slots and PCIe devices are counted over all rows with the same ID. A guest that was placed through
a row which is now closed still occupies the machine. The limit is that of the open row.

`ops.reconcile_now` will use a listing only if the ID read with it is the accepted ID of the row.

### What the operator does (part 2)

The operator looks at the host, runs `host-id.sh show` on it, and passes that ID to
`resources.set_scheduling`. KDIVE accepts it only if it is also the last ID that it read itself. So
the operator confirms a reading, and cannot set one.

- **Move the capacity to another row**, after a new name or address: cordon the old row, then accept
  the ID on the new one. A cordoned row gives up the ID in the same transaction and is closed as a
  duplicate. While the old row is open, the call is refused and names it. So an old row never locks
  a machine for ever.
- **A host in `systems.toml` is renamed.** That is a new row. The old one is deleted, or cordoned if
  it still has work. In the first case the new row opens by itself, in the second the operator
  accepts the ID on it.
- **Its URI changes under the same name.** The row and its accepted ID stay. If the address leads to
  the same machine, the host stays open. If not, it closes.

### Upgrade

Part 1 changes no placement. The reconciler names every host that has no ID yet. Run the script once
on each host, or for the system daemon the playbook again. The live-stack scripts do it themselves.
After part 2, a host without an ID takes no new work until that is done.

## Consequences

- KDIVE needs the storage driver of libvirt on every host. Remote hosts need it already.
- After part 2, somebody who deletes the pool closes the host. `ensure` creates it again with the
  same ID.
- Removing a host from the inventory deletes its row, and with it the ID. After part 2, a host that
  is added again opens at the first good read.
- Two machines with the same machine ID behind one address are not told apart.
- A worker on another machine can still act for the row of a host. The worker does not check the ID.

## Considered & rejected

- **libvirt's own host UUID**, which needs no installation. verified: on one machine the system
  daemon and a session daemon report different values, because an unprivileged daemon cannot read
  the UUID of the firmware. Setting `host_uuid` means editing a shared configuration file and
  restarting the daemon.
- **A random ID.** judgment: a new installation would change it, and a copied disk could not be
  recognized, because there is nothing to compare it with.
- **A file on the host, read by KDIVE.** judgment: KDIVE cannot read files on a remote host. That
  needs a new service or a login.
- **The reconciler compares the ID with its own machine ID.** judgment: it cannot know that it runs
  on the host. The case that matters, a copy next to its original, shows as two rows with one ID.
- **KDIVE's lifecycle service.** judgment: it would answer for the worker's machine only, and a
  change of its protocol stops the hosts that are not upgraded yet.
- **A tool that sets the ID.** judgment: a caller could then claim another host.
- **Refuse a second registration.** judgment: at that moment nobody has read the ID.

### Amendment (2026-12-25): part 2, one open row for each host (#3941)

Part 2 is active from here on. It works as decided above, with these additions.

**Columns.** `resources.accepted_host_id` is the ID that the row was accepted with.
`resources.host_block` says why the row is closed: `not_read`, `missing`, `changed` or `duplicate`.
It is empty if the row is open. A new row starts as `not_read`. The partial unique index
`resources_one_open_row_per_host` allows one open row for each accepted ID. A `duplicate` also keeps
the accepted ID, because its guests occupy the same machine.

**The migration** uses the IDs that part 1 already read. Of several rows with one ID it opens one: a
row that is not cordoned before a cordoned one, then the oldest, then the smallest row ID. The others
become `duplicate`. A row without a stored ID becomes `not_read`, and opens at the first good read
like a new one.

**`byo-host` is exempt.** KDIVE has no libvirt connection to such a host and cannot ask it for an ID.
It is the only kind that is never closed. So KDIVE does not notice two `byo-host` resources for one
machine.

**The refusal.** `allocations.request` says that the ID of a matching host was not read yet, or that
an operator must inspect the host. It names neither the host nor another row.

**No new guest on a host that lost its machine.** An allocation can still have no System when its
host closes. Its slot counts on the accepted machine, but the guest would run on the one that the
address leads to now. So KDIVE creates no guest on a row that has an accepted ID and is `missing` or
`changed`. `systems.provision` and `systems.reprovision` refuse, and change nothing. Their job asks
again before each of its calls, under the lock of the System, because the host can close after the
request. The job then fails the System without a call, also before it removes the old guest of a
reprovision. The refusal does not concern teardown, release or other work on a guest that exists. Nor
does it concern a `duplicate`, which still reports the ID of the same machine, or a row that never had an ID, as right
after the upgrade.

**Shared counting.** A machine is every row with the same accepted ID. Its slots, its PCIe devices
and its blocking leaked domains are counted over all of them, whether they are open or closed. No
new lock is needed. Placement holds a shared lock on its row until the grant is saved, and whoever
closes the row waits for that lock. So the next open row sees every earlier grant.

**A row that still holds slots does not take the ID of another machine.** Those slots would count on
the new machine from then on, and no longer on the machine where the guests are. A third row for the
old machine could then be filled again. The operator first releases the allocations, or registers the
new machine under another name. The same holds for leaked domains that nobody inspected: their records
would close the new machine and no longer the old one. An operator can also mark a `removing` record
of such a row as inspected, because the sweep does not look at it there any more. Accepting the ID
that the row already has needs none of this.

**A pass first notes the IDs of all rows that never had one, then opens rows.** Otherwise one row of
a machine could take work before the slots of another row are counted there.

**The sweep of leaked domains** uses a listing only for rows that were accepted with the ID read with
it. The address of the others now leads to another machine. If the ID is missing, the periodic pass
uses the listing only for rows that never had one. If the ID could not be read, it uses the listing
as before, but not for a row that is already `missing` or `changed` and had an ID. The on-demand pass
uses neither. A System that belongs to another row of the same machine is not a leaked one.

**Limits.**

- A row whose ID was never read is not known to belong to a machine, so its guests do not count there
  until it is read. That can take long if its host does not answer, and another row of the machine
  can be open meanwhile. The unread row takes no new work. The reconciler warns once about a row to
  which no host in its listing belongs.
- Whoever controls the libvirt of a host can make it report the ID of another one. That row is then a
  `duplicate`, and its slots and leaked domains count on the other machine until an operator removes
  it or accepts its own ID.
- A host can close between the last check of a job and the call to its provider.
- If the System of a closed row is torn down, the job asks the new machine, finds no guest and ends
  as done, although the guest can still run on the old machine. If the old machine is registered
  under another address, the sweep finds the guest there and closes that resource. If not, nothing
  finds it.
- The provision job of an authority-owned System is refused before it asks the authority, but does
  not fail the System at once. It is repeated like any attempt without a receipt, up to the attempt
  limit of the job. Then the System stays `provisioning` and keeps its slot until somebody calls
  `systems.teardown`. Before the authority confirmed that teardown, the allocation can neither be
  released nor expire (ADR-0754).
- If one pass finds that an address leads to another machine, and also reads a new row for the old
  machine, the new row can become a `duplicate`, because the other one still had the ID when it was
  read. An operator then accepts it. Two known rows that exchange their machines both become
  `changed`.
- KDIVE writes the ID to no log. PostgreSQL itself logs it in the rare case that two transactions
  open a row for one ID at the same time.
- If the address of an open row starts to lead to another machine, the row still takes work until
  the next pass reads the new ID.
- A clone whose original is not registered looks like its original. That is one machine with one row,
  so no capacity is counted twice. It is told apart as soon as the original is registered: the two
  then share one ID, and only one of them is open.

### Amendment (2026-12-26): every way to end a refused provision (#3941)

The limits above name only `systems.teardown` as the way to end the refused provision of an
authority-owned System. `ops.force_teardown`, and `jobs.cancel` on its provision job, queue the same
teardown. The slot returns when the authority has confirmed it and the allocation has ended.

### Amendment (2026-12-29): no teardown while the address shows another ID (#3947)

This replaces "teardown stays possible" for one case, and the limit above that lets the teardown of
a closed row end as done on the new machine.

**Rule.** An ordinary teardown job (not authority-owned) is refused when the last ID that KDIVE read
for the row of its allocation differs from the accepted one, or when the last ID is missing on a row
that is already closed as `changed`. The job fails with `host_id_changed` before it records or
releases anything. This holds for every provider with a host ID. A row that only misses its ID is
not refused: nothing says that the address leads elsewhere. A `missing` row that later reads another
ID than the accepted one becomes `changed`, so the refusal holds when the ID reads as missing again.

**The reading is the stored one.** The worker does not read the ID itself. That would need a new
provider port, and the reconciler already stores what it reads. So a change that no pass has read
yet is not seen.

**The exception** is `ops.force_teardown`, which only a `platform_admin` can call. When the refusal
applies at the time of the call, the queued job carries `past_host_id_change_v1` and runs without
this refusal, and the scope of its `platform_audit_log` row ends in `:past-host-id-change`. The job
asks the machine that the address leads to now, ends the System and frees its slot. KDIVE does this
although the old guest may still run on the old machine, so the admin checks that first. The
ownership check on the domain (`domain_ownership_unproved`) is not skipped. Every other teardown
stays refused, and `systems.teardown` has no way to set the field. An ordinary teardown job that is
still queued or running is returned unchanged; after it is refused, a second call replaces it.

**The other way out** is to make the address lead to the accepted machine again, wait for the next
reading, and tear the System down again. Releasing the allocation does not help: the System keeps
its slot, and `resources.set_scheduling` accepts no other ID while the row holds slots. If the old
ID cannot come back, after a new machine ID on the same machine or `host-id.sh renew`, only the
exception frees the slot.

Rejected:

- **Tear down on the new machine as before.** judgment: the job reports the System as gone although
  its guest can still run on the old machine.
- **A live read by the worker.** judgment: a new port for every provider, to narrow a window of one
  reconciler pass.
