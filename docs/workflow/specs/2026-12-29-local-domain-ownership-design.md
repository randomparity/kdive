# Ownership check before a local domain is changed or removed (#3947, part 1)

## Problem

The local provider destroys, redefines and strips a libvirt domain after a lookup by name. A domain
of that name that is not the System's can be destroyed. Teardown also runs on a host reporting
another KDIVE host ID.

## Scope

- A local domain is owned if its XML passes `parse_owned_xml`: name `kdive-<System ID>`, KDIVE
  System metadata, and that System's overlay as the only `vda` root disk.
- The local adapter checks this after the lookup and before redefine, destroy and undefine, snapshot
  `delete_all` and scratch-disk `remove_all`. An absent domain passes. Foreign or unreadable is a
  `conflict` with reason `domain_ownership_unproved`; no file is removed.
- A failed define needs no other change: its cleanup reaches the same check.
- `fault_inject` refuses teardown, provision and device release for a domain whose recorded System
  differs from the one in its name.
- The teardown handler refuses, before anything is recorded or released, when the row's last read
  host ID differs from its accepted one (`host_id_changed`, ADR 0903 amendment).
- No fallback exists for older guests that fail. No ownership move: callers and port signatures stay. Remote-libvirt is excluded.

### Failure model

Actors and deployments:
- KDIVE worker on the host of a local-libvirt daemon; operators and other tools that define domains
  there; another host behind a remote provider address (host ID only).

Invariants and assets:
- A domain, disk or snapshot that KDIVE did not prove to own is not changed or removed.
- KDIVE's own guest stays removable.

Accepted failure classes:
- Someone who can define domains can forge the metadata: they already control the host.
- A domain changes between check and call: the libvirt handle is bound to one domain UUID.
- A host ID changed since the last reconciler pass is not seen; ADR 0903 has the same window.

Covered elsewhere:
- install, boot (#3948); power, console, GDB (#3949); kdump (#3950); authority lane (#3951).

Threat model: the boundary is the domain XML read from libvirt, parsed by the existing bounded
parser; the control is the check above. Messages name the domain and reason, not XML or host IDs.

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
- ADR wording: `task-test-not-applicable`; prose without an executable consumer.
- Lab: teardown, both snapshot kinds with restore, hot-plugged disk, surviving foreign domain.
