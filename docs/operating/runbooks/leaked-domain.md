# Host closed by a leaked domain

A *leaked domain* is a libvirt domain that KDIVE recognizes on a host, but that is not the guest of a
System which may still exist there. KDIVE never removes one because of its name or its age
([ADR-0111](../../adr/0111-orphaned-domain-name-fallback-reaping.md), #3941). While it is there, its
host takes no new allocations. The existing ones go on.

## Symptom

- `resources.availability` shows the host with `schedulable` false and `needs_inspection` true, as
  for a host that its [KDIVE host ID](host-id.md) closes. While
  KDIVE removes a domain by itself, `needs_inspection` is still false.
- The reconciler log has one warning for a domain that you must inspect:
  `leaked domain <name> on <host> needs an operator: <reason>`.
- A request that names the host is refused with `configuration_error`, `no schedulable resource`. A
  request for a kind or a pool uses another host, or finds none.

As platform operator, run `kdivectl resources describe <resource-id>`. `data.leaked_domains` names
each domain with its state:

| State | Meaning | Blocks new work |
|---|---|---|
| `removing` | It matched one System that is gone in everything, so KDIVE queued that System's teardown, once. Wait for the next pass after the job. | yes |
| `uninspected` | KDIVE leaves it alone. You must look at it. | yes, until you say that you did, even if the domain disappears |
| `inspected` | An operator looked at it. | no |

KDIVE deletes a `removing` or `inspected` record when a listing of the host no longer shows the
domain. A host that does not answer changes nothing. Nor does one that reports another
[KDIVE host ID](host-id.md) than the resource was accepted with. If that ID is `missing` or
`changed`, you can therefore also inspect a `removing` domain.

## Which domains count

- Any domain with a KDIVE ownership tag in its metadata, whatever its name is.
- A domain that is named `kdive-<uuid>`, even without a usable tag. The name finds it, but does not
  prove whose it is, so KDIVE does not remove it.

Other domains are ignored: those of other software, and also KDIVE's own build VMs (`kdive-build-...`)
and probe guests (`kdive-egress-probe-...`), which have no tag.

## Inspect it

The warning names the reason:

| Reason | What to check |
|---|---|
| `this database has no such System` | Another KDIVE database uses the same host, the database was reset, or a test left the domain. |
| `it has no usable ownership tag`, `its System uses another domain name`, `neither its tag nor its name identifies a System` | Somebody created, copied or renamed the domain by hand. |
| `its System belongs to another host` | The guest was moved or copied, or the host was registered again under another address. |
| `the teardown of its System is failed` or `canceled`, `the result of the last change to its System is unknown` | Read the error of the System's teardown job. |
| `its System belongs to a provider-host authority` | That authority managed the guest. Look at its records for the System before you remove anything. |
| `its provider cannot tear it down yet` | Remote-libvirt until #3934, or local-libvirt with a URI of another host. The domain matches its System in everything. |
| `the teardown of its System has no automatic repeat left` | KDIVE already queued that teardown by itself, and the job succeeded, so it has no error to read. The domain stayed or came back. Find out who defines it again. |
| `it was recorded before and is still there` | A teardown of the System that somebody requested succeeded after KDIVE recorded the domain, but the domain remains or came back. Find out who defines it again. |
| `its teardown could not be queued` | An earlier teardown job of the System could not run again. Look at that job. |

`systems.teardown` and `ops.force_teardown` do not help for a System that is already `torn_down`: they
only answer so, and its guest stays. If the System is `failed` and its teardown failed, the System can hold its slot as well, also after you end
the block. Then run `systems.teardown`, and see [Held host slot](held-host-slot.md).

On the host, `virsh dominfo <name>`, `virsh dumpxml <name>` and `virsh domblklist <name>` show
whether it runs, its tag and its disks. If nobody needs it, remove it yourself with `virsh destroy`
and `virsh undefine`, and delete its disks if no other domain uses them. `virsh undefine` can ask for
`--nvram` or `--snapshots-metadata`. KDIVE does not do this for you, and you may also leave the domain
where it is.

## End the block

Name every domain that you inspected:

```bash
kdivectl tool call resources.set_scheduling --allow-mutating \
  --json '{"resource_id": "<resource-id>", "inspected_domains": ["<domain-name>"]}'
```

The host opens when no `removing` or `uninspected` domain is left. This changes nothing on the host
itself, and it does not change a cordon that you set. In the same way,
`kdivectl resources set-scheduling <resource-id> schedulable` ends only the cordon.
If one of the names is unknown or still `removing`, the call is refused and changes nothing.

If two resources describe the same host, both are closed. End the block on each. A host can also be
closed because of its [KDIVE host ID](host-id.md), which `data.host_block` shows.

If an inspected domain disappears and later comes back, it is reported again.

## After an upgrade

Earlier versions destroyed such domains by name, or could not see them. The first reconciler pass
after the upgrade can therefore close hosts that still have old leftovers. Look at
`resources.availability` after that pass.

## Prevent it

- Run `ops.reconcile_now` only where the server runs on the same host as the worker. The check trusts
  that a local libvirt URI means the host of its own process, so a server elsewhere would compare the
  guests of its own machine with this host.
- Do not let two KDIVE databases use one libvirt host. Each sees the other's guests as leaked, and
  every new one closes the host again.
- Before you reset a database, tear down its Systems. Afterwards KDIVE no longer knows their guests.
- Removing an idle host from the inventory deletes its records. After you add the host again, the
  next pass reports its leaked domains anew. Until that pass has run, the host can take work.

A warning `<host> has KDIVE domains but is not a registered host` means that a libvirt host which
KDIVE is configured to use has no resource. Nothing is recorded for it. Register the host, or remove
its guests.
