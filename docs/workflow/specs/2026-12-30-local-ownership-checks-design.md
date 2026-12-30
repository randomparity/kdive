# Ownership checks before a local domain is changed (#3949)

## Problem

Power, forced crash, SysRq, GDB, SSH, snapshot and device calls act on whatever local domain has the
System's name. Provisioning prepares files before it finds another domain, and reuses leftovers.

## Scope

- Those calls, and the reads around a forced crash, run `require_owned_domain` (#3947) on the domain
  they found, before using it. One lookup per adapter does this; the shared hot-plug class takes an
  optional check, so remote-libvirt does not change.
- `KDIVE_LIBVIRT_ROOTFS_ROOT` is declared for the server and reconciler too.
- Power and SysRq report the refusal unchanged. A refused restore leaves the System `ready`; a
  refused plug drops its unattached row and a refused un-plug keeps the row's state.
- Live debug tests use a System-shaped guest on `qemu:///session`, which no reconciler lists.
- `provision` starts by refusing: a foreign domain (`domain_ownership_unproved`); the System's own
  domain, overlay or baseline directory (`provision_leftovers`). The authority lane is exempt.
- `fault_inject` shows both refusals in the ports it has; it has no snapshot port.
- ADR 0902 amendment; operator runbook with the accepted limits. No migration, no fallback.

### Failure model

Actors and deployments:
- Local worker, server and reconciler; operators and tools defining domains on the same libvirt.

Invariants and assets:
- A call above changes nothing in a domain not proved to be the System's.
- KDIVE's own guest, also after a disk-only snapshot or hot-plug, works as before.

Accepted failure classes:
- Forged metadata: whoever defines domains controls the host.
- A domain redefined between check and call, or replaced while a gdb session is open.
- Lost worker without host reboot, early `cycle` success, replaced console log, foreign pause.

Covered elsewhere:
- Capture power-off (#3950); install and boot (#3948); authority lane, withdrawn features (#3951).

Threat model: the boundary is libvirt's domain XML, read by the existing bounded parser. Refusals
carry no XML.

## Success

1. Each call above refuses a foreign or unreadable domain of the name and changes nothing; the job
   ends without a retry and a refused crash leaves the System `ready`.
2. The same calls work on the System's own domain, also with snapshot overlays and added disks.
3. A refused provision touches no file or port.

## Validation

- Fake refusals: `focused-test`, `tests/providers/fault_inject/test_domain_ownership.py`; red: no
  error raised.
- Job outcomes: `focused-test`, `tests/integration/ownership/test_converted_{power,crash,sysrq,debugger}.py`;
  red: the job succeeds or reports `power_not_repeated`.
- Refused restore, plug and un-plug: `focused-test` in the handler tests; red: System or device
  `failed`.
- Local adapters: `focused-test`, `tests/providers/local_libvirt/test_domain_ownership.py`; red: a
  changing libvirt call is recorded. Positive: own guest with snapshot overlay and added disk.
- Provisioning: `focused-test`, `tests/providers/local_libvirt/test_provisioning.py`; red: files are
  prepared.
- ADR and runbook: `task-test-not-applicable`; prose, no executable consumer.
- Lab: own and foreign guest, and the changed live tests, on Fedora 44.
