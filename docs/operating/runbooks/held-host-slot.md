# Host slot held after its lease ended

A host slot and its PCIe devices stay in use until the System that used them is confirmed gone, even
after the Allocation was released or expired
([ADR-0676](../../adr/0676-at-capacity-denial-host-wide-breakdown.md), #3941). Normally the
reconciler tears the System down and the slot returns within a few passes. Use this runbook when it
does not, or when an upgrade shows slots in use that used to be counted as free. The
[last section](#keep-the-disk-of-a-failed-system) says how to keep the disk of a failed System.

## Symptom

`allocations.request` is denied with `at_capacity`, and `in_use_held_only` is above zero. In
`resources.availability`, `in_use` is higher than the number of live Allocations on the host.

## Find the System

As platform auditor, run `inventory.list` with the host's `resource_id`. Look for a System that is
not `torn_down` and whose Allocation is `released`, `expired` or `failed`. A `failed` System holds
the slot only if its guest may still exist; the listing does not show which, and repeating its
teardown is safe. `resources.drain` and `resources.deregister` report live Allocations only, not
these Systems.

The listing starts with the newest System and shows 50, or up to 200 with `limit`. If
`data.truncated` is still true, filter by project too, or read them from the database, oldest first:

```sql
SELECT s.id, s.project, s.state, a.state AS allocation_state, s.created_at
FROM systems s JOIN allocations a ON a.id = s.allocation_id
WHERE a.resource_id = '<resource-id>' AND s.state <> 'torn_down'
  AND a.state IN ('released', 'expired', 'failed')
ORDER BY s.created_at;
```

The reconciler tears down each System by itself, a `failed` one included. If the teardown was canceled
while the Allocation was live, the reconciler queues it once more after the Allocation ended, but not
while a change to the System is unfinished, and not if a removal of the guest that began after the
teardown was requested has an unknown result. If the reconciler does not get the System torn down, the
slot stays in use:

| What happened | Reconciler log |
|---|---|
| The teardown of a `failed` System failed or was canceled, or that of another System did before the System became `tearing_down`, for example because the worker refused it | one warning, `orphaned system ... has a ... teardown job`, with the System and the job; the teardown is not repeated, except as described above. The warning can come before that, while a change is unfinished |
| The teardown of another System failed after that | `stuck in tearing_down behind teardown job`; it may be repeated once |
| The teardown of another System was canceled after the System became `tearing_down`, and is not queued again | none |
| The last change to a `failed` System is a teardown whose result is unknown, for example in a reprovision, and the System has no teardown job | one warning, `failed system ... was torn down with an unknown result`, with the System |

It never repeats a teardown whose result is unknown, unless an admin had asked for the repeat and that
request was canceled while the Allocation was live. The warnings are not repeated on every
pass, but a restart, a later change to the job or the System can repeat one.

After the Allocation ended, only a project `admin` can cancel the teardown job, also the one that the
reconciler queued. A canceled one is then not queued again. The slot stays in use, although neither
the project's Allocation quota nor, for a `failed` System, its System quota counts it any more. The
audit log names who canceled, and `ops.force_teardown` still clears the slot, unless the job is
refused (see below). Watch `in_use_held_only`
and the warnings above on hosts that several projects share.

`systems.get` returns `data.recovery` if a change to the System is unfinished. It names what is
still missing.

## Clear it

1. If `data.recovery` is present, do what it says first. The slot stays held until that change is
   settled, and nothing else can change the System.
2. Run `systems.teardown <system-id>`, which needs the project `admin` role. A `platform_admin`
   outside the project can use
   `kdivectl ops force-teardown <system-id> --reason "<why>" --force` instead.
3. Wait for the job. If it fails, correct the cause that it reports and run the teardown again. A
   `failed` System stays `failed`, with its failure category, but no longer holds the slot.

Two causes need work on the host:

- `host_id_changed`: the address leads to another machine. See
  [a refused teardown](host-id.md#a-refused-teardown), which also says when a `platform_admin` can
  free the slot with `ops.force_teardown`.
- `domain_ownership_unproved`: the libvirt domain named `kdive-<system-id>` does not carry that
  System's KDIVE metadata and root disk, so KDIVE left it and its files alone. Compare
  `virsh dumpxml` of it with what you expect. A guest from an older KDIVE version whose definition
  differs is refused too, and so is every guest after `KDIVE_LIBVIRT_ROOTFS_ROOT` was changed to
  another directory; put the old value back. Remove a domain that you know to be safe to remove with `virsh`, then run
  the teardown again, which removes the System's files.

A System in `tearing_down` with external-boot history has [its own
runbook](stuck-tearing-down-system.md). A host that takes no work although it has free slots can be
[closed by a leaked domain](leaked-domain.md).

## A domain that is not proved to be the System's

On local-libvirt, these calls first check that the domain `kdive-<system-id>` carries that System's
KDIVE metadata and root disk: `control.power`, `control.force_crash`, diagnostic SysRq, debug attach,
SSH access, snapshots, device changes and `vmcore.fetch` with `host_dump`. A System run by the
lifecycle authority that reports its own SSH port gets that port without the check. Installing and
booting are not covered by this.
A refused call ends with `domain_ownership_unproved` and changes nothing. Look at the domain as described above, then run
the call again. The server, the reconciler and the workers need the same
`KDIVE_LIBVIRT_ROOTFS_ROOT`; with different values every such call is refused.

A provision is refused with `provision_leftovers` if the System's own domain, overlay or baseline
directory is already there. Tear the System down and create a new one.

Do not pause or resume a KDIVE guest with other tools: KDIVE does not notice it, and ending a GDB
session can resume the guest. Do not replace the guest by hand while a debug session is open: gdb keeps
using the saved port. A successful `cycle` only means that libvirt accepted the restart
request; check the console, or use `reset`. If the host replaces a large console log, some console
text can be missing, so missing text does not prove that nothing was printed. If a worker is lost
during a power action, a forced crash or a SysRq, the System stays held until its host is restarted.

## Remote-libvirt

Remote-libvirt refuses teardown until #3934, except of a System that a provider-host authority owns.
Any other remote System whose lease ended keeps its slot until that is available. Keep the host
cordoned. Or, after confirming on the host that the guest is gone, a `platform_operator` can raise
its capacity by one with `ops.set_host_capacity`. PCIe devices stay claimed either way.

Set the old capacity again *before* the teardown that frees the slot. After it, the host can take one
guest too many first. If the host is declared in `systems.toml` and any of its settings still differs
from the file, a `platform_admin` must then run `inventory.clear_override` for it. Until then the
reconciler does not apply the file's settings to this host. If the host is as the file declares it,
the next reconciler pass clears the override by itself, and `not_found` from
`inventory.clear_override` means that there is nothing to clear.

## After an upgrade

Systems from before provider changes were recorded are judged by their old records. A `failed`
System that was once ready and has no successful teardown job holds its slot. The reconciler tears
it down if it has no teardown job at all, at most 100 Systems in a pass; otherwise you must. **This
deletes the disks of old failed Systems.** Copy any that you need before the upgrade. A System that
failed before it was ever ready holds no slot, even if part of its guest is left.

A teardown that was canceled before the upgrade to the version with #4017 is not queued again, because
the job does not say whether the Allocation was live then. As project `admin`, request
`systems.teardown` for such a System, which also works after its Allocation ended. A platform admin can
use `ops.force_teardown` instead.

## Keep the disk of a failed System

The teardown deletes the System's disk. The failure category, job errors, recorded changes and audit
rows stay.

The time to act is short. When its only System has failed, an Allocation is released by the
reconciler and not only by its lease: on the next pass, if the Allocation has not changed for two
minutes. The teardown follows in the same pass or the next, so the disk can be gone minutes after the
failure. A renewal only delays it.

A failed System of local-libvirt still has a disk after:

- a restore that failed or was interrupted;
- a reprovision that ended before its first change, for example because it was canceled in the queue.
  The old guest is untouched and may still run;
- a reprovision that could not remove the old guest;
- a provision, or the second half of a reprovision, that returned an error, but only if the provider
  could not remove what it had created. Normally it does, and no disk is left.

A provision or reprovision that is interrupted during a change does not wait for the Allocation: the
reconciler tears the System down when it marks it `failed`. The exception is a teardown whose result is
unknown, which is repeated only on request.

To inspect the disk of a local-libvirt System:

1. Stop the reconciler service. No lease expires and no request is promoted until it runs again.
   `ops.reconcile_now` needs the service, so a call then repairs nothing; the next pass answers it.
2. Check with `jobs.list` that no teardown job of the System is queued or running. Cancel a queued one
   with `jobs.cancel`, as project `operator`, or as `admin` if the Allocation has ended. If it had
   ended, you must then tear the System down yourself later. If it was live, the reconciler does it
   after the end, so finish the copy before step 5.
3. On the host, check with `virsh` whether the guest still runs, and shut it down. A copy of a disk in
   use is not consistent.
4. Copy `<system-id>-overlay.qcow2` from the directory in `KDIVE_LIBVIRT_ROOTFS_ROOT` (default
   `/var/lib/kdive/rootfs`). It holds only the changes to its base image, which
   `qemu-img info --backing-chain` names; copy that too, or merge both with `qemu-img convert`.
5. Start the reconciler again, and inspect the copy.
