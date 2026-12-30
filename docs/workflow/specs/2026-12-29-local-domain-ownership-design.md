# Ownership check before a local domain is changed or removed (#3947, part 1)

## Problem

The local provider destroys, redefines and strips a domain found by name, so a foreign domain
of that name can be destroyed. Teardown also runs on a host reporting
another KDIVE host ID.

## Scope

- A local domain is owned if its XML, parsed with `projected=True`, has the name `kdive-<System
  ID>`, KDIVE metadata for that System, and one `vda` root disk: its overlay, or a libvirt snapshot
  overlay `<System ID>-overlay.<suffix>` beside it (a disk-only snapshot moves `vda` there);
  normalized, no symlink or `..`.
- The local adapter checks this after the lookup and before redefine, destroy and undefine, snapshot
  `delete_all` and scratch-disk `remove_all`. An absent domain passes. Foreign or unparseable is a
  `conflict` with reason `domain_ownership_unproved`; no file is removed.
- A failed define needs no other change: its cleanup reaches the same check.
- `fault_inject` refuses teardown, provision and device release for a domain whose recorded System
  differs from the one in its name.
- The ordinary teardown handler refuses, before recording or releasing, on `host_id_changed`
  (ADR 0903 amendment). `host-id.md` and `held-host-slot.md` say so.
- Older guests that fail get no fallback. Ports are unchanged; remote-libvirt is excluded.

### Failure model

Actors and deployments:
- Local worker; operators and tools defining domains on its host; another host behind a remote
  address (host ID only).

Invariants and assets:
- The calls listed above change nothing that KDIVE did not prove to own.
- KDIVE's own guest stays removable while its host reports the accepted ID.

Accepted failure classes:
- Someone who can define domains can forge the metadata: they already control the host.
- A domain changes between check and call: the libvirt handle is bound to one domain UUID.
- A host ID changed since the last reconciler pass is not seen; ADR 0903 has the same window.

Covered elsewhere:
- install, boot (#3948); power, console, GDB (#3949); kdump (#3950); authority lane (#3951).
- snapshot create, revert and single delete, device plug and unplug: withdrawn under #3951.

Threat model: the boundary is libvirt's domain XML, read by the existing bounded parser and
controlled by the check above. Messages carry no XML or host IDs.

## Success
1. A foreign or unreadable domain of a System's name survives teardown, a failed provision, snapshot
   and device release, and keeps its disks.
2. KDIVE's own domain is torn down as before, also with snapshots and hot-plugged disks.
3. A teardown on a row with another host ID changes nothing; a row that only misses its ID is torn
   down.

## Validation
- Fake rule: `focused-test`, `tests/providers/fault_inject/`; red: foreign domain is forgotten.
- Local adapter (teardown, redefine, failed define, snapshot, scratch disks): `focused-test`,
  `tests/providers/local_libvirt/`; red: `destroy` recorded on a foreign domain.
- Host ID refusal: `focused-test`, `tests/integration/ownership/`; red: the job succeeds.
- ADR and runbooks: `task-test-not-applicable`; prose, no executable consumer.
- Lab: teardown, both snapshot kinds with restore, hot-plugged disk, surviving foreign domain.
