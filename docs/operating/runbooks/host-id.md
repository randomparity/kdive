# KDIVE host ID

Every physical host carries one KDIVE host ID. With it KDIVE sees that two resources are the same
machine, or that an address now leads to another machine. The reasons are in
[ADR-0903](../../adr/0903-physical-host-id.md).

Today KDIVE only reads and shows the ID. It closes no host. A later release will give no new work to
a host without a valid ID, so install the ID on every host now.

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

## Look at it

`host-id.sh --connect <uri> show` prints the ID on the host. A platform operator sees the last one
that KDIVE read in `data.host_id` of `resources.describe`. The reconciler reads it in every pass.

The ID is not a secret and proves nothing about a caller. Whoever may connect to the host's libvirt
can read it there. The machine ID cannot be computed back
from it. But on many virtual machines the machine ID comes from the UUID that the hypervisor gave
the machine. Who knows that UUID can compute the ID and confirm a guess.

## Warnings

Each reconciler process warns once about each problem of a host:
`the KDIVE host ID of <host> is <problem>`.

| Problem | Meaning | What to do |
|---|---|---|
| `missing` | libvirt answered that there is no ID. After an upgrade this is normal. On a host that had an ID, the pool was deleted, the operating system was installed again, or the address leads to another machine. | If the host had an ID, check the address and the machine first. Then install it, as above. KDIVE does not warn again when the new ID is another one. |
| `not the one that it reported before` | The address leads to another machine, the operating system was installed again, or somebody ran `renew`. | Check the address and the machine. The guests that KDIVE knows may be on the old one. |
| `unreadable` | The read failed, for example because the storage daemon (`virtstoraged`) is not installed. This says nothing about the ID, and KDIVE keeps the last one. | The reconciler logs the error at level `INFO`. Test with `virsh -c <uri> pool-list --all`. |

`data.host_id` is empty for `missing`, and before the first good read.

Two resources with the same ID are normally one physical host, and each offers its own capacity.
First make sure that they are not two machines, of which one is a clone (see below). If it is one
machine, remove one of the resources, or cordon it.

## The stored ID belongs to another machine

`ensure` and `show` say this if the ID was made for another machine: this system was cloned, or its
machine ID was reset. Make sure that this is the machine you think it is. Then run
`host-id.sh --connect <uri> renew` on it.

The Ansible role stops for the same reason, and its later steps have not run then. After `renew`, run
the playbook again.

`renew` deletes the old ID before it creates the new one. If it stops in between, the host has no
ID, and the reconciler reports it as `missing`. Run `renew` again.

The reconciler does not compare the ID with the machine. A clone that was not renewed therefore
shows the ID of its original. A clone that keeps the machine ID of the original has the same host
ID. Give every clone its own machine ID before you install KDIVE on it.
