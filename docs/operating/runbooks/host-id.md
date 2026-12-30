# KDIVE host ID

Every physical host carries one KDIVE host ID. With it KDIVE sees that two resources are the same
machine, or that an address now leads to another machine. The reasons are in
[ADR-0903](../../adr/0903-physical-host-id.md).

A host without a valid ID takes no new work. Its running work goes on, and so does the teardown of
its Systems, unless the address showed another ID: see [a refused teardown](#a-refused-teardown).
If it had an ID that is now `missing` or `changed`, `systems.provision` and `systems.reprovision` are
refused as well, also for an allocation that was granted before, because the guest could start on
another machine. A job that finds this fails its System. The exception is a System that a
provider-host authority owns: it stays `provisioning`. In both cases tear the System down and request
another allocation. If that teardown does not end, see
[exhausted authority System provision](exhausted-authority-system-provision.md). Only `byo-host` resources are exempt, because KDIVE cannot ask them for an ID.

## Install it

The ID is created on the libvirt host itself, once. Repeating the step is harmless.

| How KDIVE is installed | Libvirt that it uses | Command |
|---|---|---|
| Local, started by `scripts/live-stack/stack-services.sh` | `KDIVE_LIBVIRT_URI`, or the one in `/etc/kdive/live-worker-libvirt.env`, or `qemu:///system` | None. The start script creates the ID, but not with `--skip-libvirt`: then use the command of the next row. |
| Local, systemd units | `KDIVE_LIBVIRT_URI` in `/etc/kdive/kdive.env`, or for units in user scope in `~/.config/kdive/kdive.env`, or `qemu:///system` if it is not set | `sudo scripts/operations/host-id.sh --connect qemu:///system ensure`. For a session daemon, use its URI and run it as the owner of that daemon, without `sudo`. |
| Remote host, with Ansible | `qemu:///system` on that host | Run `site.yml` again. |
| Remote host, without Ansible | `qemu:///system` on that host | `ssh <host> sudo bash -s -- ensure < scripts/operations/host-id.sh` |

Run the script on the host itself, not in a container, which has a machine ID of its own. Use the
libvirt that KDIVE uses. The system daemon and a session daemon keep separate pools. The
script uses `qemu:///system` unless you name another with `--connect <uri>` before `ensure`, `show`
or `renew`. The local playbooks create the ID in the system daemon only. The host needs
`systemd-id128` and the storage driver of libvirt.

The ID is the UUID of a storage pool named `kdive-host-id`. The pool is only a label: it is
inactive, holds nothing, and its directory need not exist. Do not start or delete it. If it is
deleted, `ensure` creates it again with the same ID.

## After an upgrade

Install the ID on every host. A host that never had one opens by itself at the next pass of the
reconciler, about half a minute later. Until then `allocations.request` refuses it. To see what is
left to do, ask for `data.host_block` of each resource (see below).

If two resources already had the same ID, one of them is open afterwards: the oldest one that is not
cordoned. The other one is a `duplicate`.

## Look at it

`host-id.sh --connect <uri> show` prints the ID on the host. A platform operator sees the last one
that KDIVE read in `data.host_id` of `resources.describe`. The reconciler reads it in every pass.

The ID is not a secret and proves nothing about a caller. Whoever may connect to the host's libvirt
can read it there. The machine ID cannot be computed back
from it. But on many virtual machines the machine ID comes from the UUID that the hypervisor gave
the machine. Who knows that UUID can compute the ID and confirm a guess.

## A closed host

`resources.availability` shows a closed host with `schedulable` false. As platform operator, run
`kdivectl resources describe <resource-id>`. `data.host_block` says why, or is empty if the ID does
not close the host. A cordon and a [leaked domain](leaked-domain.md) can still do that. Each of the
three ends on its own.

| `host_block` | Meaning | What to do |
|---|---|---|
| `not_read` | The reconciler did not read the ID yet. This is normal for a new host. | Wait for the next pass. If it stays, the reconciler does not run, the host does not answer, the ID cannot be read (the reconciler then warns `unreadable`), the provider is not enabled for the reconciler, or the resource has another URI than the reconciler uses for this host. |
| `missing` | libvirt answered that there is no ID. After an upgrade this is normal. On a host that had an ID, the pool was deleted, the operating system was installed again, or the address leads to another machine. | Install it, as above. A host that never had an ID opens by itself. One that had an ID stays closed, even when the ID is back: check the address and the machine, then accept the ID. |
| `changed` | The address leads to another machine, the operating system was installed again, or somebody ran `renew`. | Check the address and the machine. The guests that KDIVE knows may be on the old one. Then accept the ID. |
| `duplicate` | Another resource with the same ID takes the work of this machine. | See "Two resources for one machine" below. |

The reconciler warns once about a `not_read` resource to which no host in its listing belongs, and
once about each problem of a host:
`KDIVE host ID of <host>: <problem>, so the resource takes no new work`. It also warns about
`unreadable`: the read failed, for example because the storage daemon (`virtstoraged`) is not
installed. That proves nothing, so an open host stays open. The reconciler logs the error at level
`INFO`. Test with `virsh -c <uri> pool-list --all`.

`data.host_id` is empty for `missing`, and before the first good read.

## Accept an ID

Look at the host. Run `host-id.sh --connect <uri> show` on it, and give KDIVE what it prints:

```bash
kdivectl tool call resources.set_scheduling --allow-mutating \
  --json '{"resource_id": "<resource-id>", "accept_host_id": "<host-id>"}'
```

KDIVE refuses the call and changes nothing if

- the ID is not the one that it read last. The address then leads to another machine than the one you
  looked at, or the next pass of the reconciler has not run yet.
- another resource is open for this machine. The reply names it in `open_resource_id`.
- the resource still holds slots of the machine that it had before. The reply gives their number in
  `held_slots`. Those guests are on the old machine, so tear them down there before you accept:
  make the address lead to it again, or see [a refused teardown](#a-refused-teardown). If the old
  machine is gone for good, register a new remote host under another name. A local host keeps its
  resource.
- the resource still has [leaked domains](leaked-domain.md) of the machine that it had before, which
  nobody inspected. `kdivectl resources describe` shows them in `data.leaked_domains`. Look at them
  on the old machine, and name them in `inspected_domains` in a call of its own first. This also
  works for one in the state `removing`.

A guest can still run on the old machine although its System was torn down after the address changed
and before the reconciler read the new ID: the teardown asked the new machine and found nothing. Look
for `kdive-` domains on the old machine before you accept the new ID.

## A refused teardown

A teardown job fails with `host_id_changed` when the last ID read for the resource differs from the
accepted one, or is missing on a `changed` resource. Nothing was torn down or released. Make the
address lead to the accepted machine again, wait for the next pass of the reconciler, and run
`systems.teardown` again. Releasing the allocation does not return the slot.

If the old ID cannot come back, after `renew`, a reset machine ID or a reinstalled operating system
on the same machine, a `platform_admin` can end the System with `ops.force_teardown`:

1. Look on the old machine for the guest, the domain `kdive-<system-id>`, and remove it. KDIVE
   frees the slot although that guest may still run there.
2. Run `ops.force_teardown`. It asks the machine that the address leads to now. It still refuses a
   domain there that it cannot prove to own. The audit row's scope ends in `:past-host-id-change`.

The call skips the refusal only if it applies at the time of the call. A teardown job that is already
queued or running is returned unchanged; wait until it fails and call again. `host-id.sh` has no
command that brings an earlier ID back, so tear down the Systems of a resource before you run `renew`
on its machine.

## Two resources for one machine

This happens when a host is registered twice, with two addresses, or with two names for one local
URI. Only one of the resources takes new work. What still runs through the other one counts against
the same slots and PCIe devices, and a leaked domain on either one closes both.

First make sure that it is not two machines, of which one is a clone (see below). A resource that
reports the ID of a machine that it is not still takes slots of that machine and can close it with
its leaked domains. A cordon does not end that. Remove the resource, or give the host its own ID with
`renew` and accept that ID. A resource that still has Systems accepts no new ID, so tear them down
before you run `renew`.

If it is one machine, remove the resource that you do not need, or leave it as a `duplicate`. To move
the machine to the other resource, cordon the open one and accept the ID on the other. The cordoned
one is then the `duplicate`. This also helps after a host in `systems.toml` got a new name and the
old resource is still there with running work.

If the open resource was removed, the other one does not take over by itself. Accept the ID on it.

## The stored ID belongs to another machine

`ensure` and `show` say this if the ID was made for another machine: this system was cloned, or its
machine ID was reset. Make sure that this is the machine you think it is. Then run
`host-id.sh --connect <uri> renew` on it.

The Ansible role stops for the same reason, and its later steps have not run then. After `renew`, run
the playbook again.

On a host with running work, `renew` has a price. The host then has another ID than the resource was
accepted with. It takes no new work, creates no guest, and after the next pass of the reconciler
tears none down ([a refused teardown](#a-refused-teardown)). The old ID does not come back, so tear
down every System and see that its slot returned before you run `renew`.

If a second resource of this host was accepted with the new ID before, the reconciler can record the
running guests as [leaked domains](leaked-domain.md) on it, because their slots count under the other
ID. The host then stays closed until you have inspected them.

`renew` deletes the old ID before it creates the new one. If it stops in between, the host has no
ID, and the reconciler reports it as `missing`. Run `renew` again.

The reconciler does not compare the ID with the machine. A clone that was not renewed therefore
shows the ID of its original, and of the two only one takes work. After `renew`, accept the new ID on
the resource of the clone. A clone that keeps the machine ID of the original has the same host
ID. Give every clone its own machine ID before you install KDIVE on it.
