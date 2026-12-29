# 0574 — Systemd retains host worker incarnations

## Status

Accepted (2026-08-21)

> **Partially superseded by [0582](0582-native-live-workers-execute-the-tested-checkout.md)**
> (2026-08-27): the native client checks protocol compatibility and runs checkout code as the fixed
> worker account instead of requiring an exact installed Git revision.

> **Partially superseded by [0657](0657-a-successor-invocation-is-terminal-evidence.md)**
> (2026-09-15): a successor invocation reported for the retained unit on the retained boot is
> terminal evidence for the retained invocation. See the amendment below.

## Context

ADR-0533 requires an authority to register each worker incarnation before startup, deliver its
unique credential privately, and publish exact termination evidence before its artifact fences can
be recovered. The Compose gate and Kubernetes witness provide that ordering, but the supported
host-process live stack starts workers directly. Mandatory incarnation authentication therefore
makes every host worker exit before it can claim work.

The two live-VM jobs must keep workers on the host because they need the host libvirt socket,
staged images, and provider runtime paths. The self-hosted runner has no sudo during a job, so a
launcher that depends on ad hoc privilege escalation cannot be the supported path. The repair is a
live-stack deployment facility, not a general KDIVE process supervisor.

## Decision

Provision fixed system units `kdive-live-worker@1.service` through
`kdive-live-worker@8.service`. Each instance runs as its own no-login account, uses
`Restart=no`, `KillMode=control-group`, `ExitType=cgroup`, and `RemainAfterExit=yes`, and receives
its incarnation credential through `LoadCredential`. A root-owned environment file supplies only
that slot's immutable local-systemd identity and worker-role runtime settings. Workers never
receive the lifecycle-witness database authority ([ADR-0536](0536-enforce-worker-fence-authority-boundaries.md)).

A systemd socket activates a request-scoped root lifecycle witness. It accepts only bounded
`start`, `status`, `stop`, and `diagnostics` requests. The socket is `root:kdive-live-control` mode
`0660`, that group contains only the configured operator account, and the service requires the
connection's `SO_PEERCRED` UID to equal that provisioned account before parsing a request. The
caller may supply a worker count and allowlisted unprivileged worker settings, but never a unit
name, command, credential, state path, or lifecycle-witness DSN. One host lock serializes requests.
The service exits after each request; systemd units and root-owned per-slot state retain authority
between requests.

The supported topology has one live-stack flow per host. The configured operator serializes the
whole interval from `up` through `down`; hosted jobs get a fresh host and the persistent native job
keeps its existing non-cancelling workflow concurrency. The request lock prevents simultaneous
mutations but is not a cross-flow lease. `start` deliberately replaces the host's current worker
fleet and `stop` deliberately stops the current fleet, so overlapping local flows are unsupported.

For each slot, the witness mints a random generation and 256-bit credential, atomically publishes
their fixed files, derives `local-systemd:<unit>:<generation>`, and places that exact non-secret ID
in the per-start environment handoff. The unit first runs a root-installed gate wrapper as the slot
UID; the wrapper loads no application code and cannot `exec` the worker until the witness creates
its fixed root-owned release marker. The wrapper accepts the marker only when its bounded contents
equal both the generation in the root-owned environment and systemd's `INVOCATION_ID` for its own
process. The witness starts that gate, durably records the host boot ID and invocation ID, then
registers the incarnation bound to the unit, generation, boot, and invocation. Only after
registration commits does it publish the matching marker and let the wrapper `exec` the worker;
worker authentication must return the same incarnation ID. The marker remains part of the retained
generation and is removed only after terminal evidence commits.

A crash before registration leaves either no invocation or an exact gated invocation that the next
request can adopt without worker code having run. A crash after registration replays the same facts
and releases or adopts that invocation. Stop sends SIGTERM to the complete unit cgroup and waits for
that exact invocation to become empty. The witness publishes the mapped terminal outcome through
the lifecycle-witness database role before resetting the unit or removing the credential and state.
A database or systemd failure retains those objects for an idempotent retry; absence within the same
host boot is never termination evidence.

### Amendment (2026-09-15): a successor invocation is terminal evidence (#2485)

This amendment qualifies only the preceding claim that absence within the same host boot is never
termination evidence. [ADR-0657](0657-a-successor-invocation-is-terminal-evidence.md) decides that
a *different* invocation identity reported for the retained unit on the retained boot is the
presence of a successor rather than absence, and therefore proves the retained invocation ended:
the witness records the retained incarnation as `killed`. Absence itself is unchanged — an
observation carrying no invocation identity on the retained boot still yields no termination
evidence — and ADR-0574's gate marker binding, credential, witness, and cleanup decisions remain
in force.

The boot ID is part of the immutable binding because a host restart destroys every process and
cgroup from the prior boot. When retained state names a different boot ID, the witness records that
exact incarnation as `killed` before cleanup and replacement. It never applies this rule when the
boot ID is unreadable or unchanged.

`start(count)` first scans for live `kdive worker` processes outside the fixed unit cgroups and
refuses to activate anything while one exists. It then applies the same evidence-before-cleanup
flow to every occupied slot in `1..8`, including slots above a reduced count, and starts exactly
slots `1..count`. Any unresolved termination blocks all new activation. The launcher has no root or
direct-worker option and reports an outsider without adopting or killing it. Before requesting a
replacement start, `up.sh` uses `status` to detect an occupied fleet and must successfully print the
existing bounded `diagnostics` snapshot; diagnostic failure leaves the fleet untouched.

Each request is at most 32 KiB and has a 120-second deadline measured on the service's monotonic
clock. Stop signals all selected cgroups and gives them 45 seconds within that per-request budget to
empty. Timeout returns an error and retains every unresolved unit, generation, credential, and
fence; the operator may run `diagnostics` or `status`, restore the dependency, and retry `stop`.
Diagnostics has a 30-second acquisition budget, reads at most 320 KiB per slot and 1.25 MiB total,
and emits at most 256 KiB per slot and 1 MiB total with a truncation marker. An over-limit request
is rejected without state change; an acquisition limit returns only safely redacted bounded output
and may be retried.

The host launcher continues to run server and reconciler as ordinary host processes, but gives
each process its role-specific database DSN. It invokes the existing local runtime-role bootstrap
after migrations. The worker accounts share only the provisioned session-libvirt socket and the
provider directories needed by the live topology.

### Amendment (2026-08-12): fixed workers also use distro KVM authority (#1926)

Amended by the host-workers-use-KVM-provider-authority decision (lands as ADR-0575 via #1937): it
supersedes only the preceding claim about shared worker authority. Fixed workers also use the
distro's `kvm` group to read `root:kvm` host kernels and use `/dev/kvm`; ADR-0574's lifecycle,
credential, witness, and cleanup decisions remain in force.
Resolved: ADR-0575 landed as
[0575-host-workers-use-kvm-provider-authority.md](0575-host-workers-use-kvm-provider-authority.md)
(#1937).

Failure diagnostics are deliberately non-transactional. Before teardown, the fixed diagnostics
request reads only the current worker units. Every allowlisted worker setting is classified public
or secret, and the response removes every delivered secret literal, including the incarnation,
database, and object-store credentials, before bounding output. Both live workflows print that
output in an `if: failure() || cancelled()` step before any cleanup. The lifecycle repair does not
promise post-stop augmentation or durable cross-run journal archives.

### Amendment (2026-08-26): hosted TCG diagnostics also run on success (#2056)

This amendment qualifies only the preceding claim that both live workflows print diagnostics
under `if: failure() || cancelled()`. [ADR-0581](0581-hosted-provision-boundary-evidence.md)
requires the hosted TCG workflow to print the same bounded, redacted diagnostics on every outcome
before cleanup so a successful proof retains its immutable provision claim record. The native
workflow condition and ADR-0574's lifecycle, credential, witness, and cleanup decisions remain in
force.

### Amendment (2026-10-02): the inventory path is an allowlisted worker setting (#3086)

This amendment extends the allowlisted unprivileged worker settings with one optional absolute
inventory path, `systems_toml`, delivered to slot workers as `KDIVE_SYSTEMS_TOML`. Without it a
fixed worker cannot register the remote-libvirt runtime that the operator's server and reconciler
already grant. The launcher sends it only when the operator inventory declares a
`[[remote_libvirt]]` instance.

The root witness treats the path as untrusted operator input. Before any slot mutation it runs a
metadata-only `lstat` check, which never opens or parses the file, so the witness cannot act as a
confused deputy. The check rejects a non-normal path, a symlink, a non-regular file, or a path that
slot principals or `kdive-live-libvirt` can write. The rejection is
`invalid_request` / `correct_request`. The rules are listed in the
[#3086 design](../workflow/specs/2026-10-02-worker-remote-inventory-3086-design.md). Slot
readability is checked by the operator-side launcher, not by root. Delivery also makes fixed workers
honor the inventory's other entries, such as `[[local_libvirt]] guest_egress`.

The secrets root stays the fixed default `/var/lib/kdive/secrets`. Remote TLS refs resolve under
a `remote-libvirt/` subdirectory: the directory is `root:<group>` mode `0750` and the files are mode
`0440`, where the group holds the slot accounts and the operator. The launcher refuses a non-default
operator `KDIVE_SECRETS_ROOT` while a remote instance is declared. Slot homes stay `/nonexistent`;
neither `HOME` nor `XDG_CONFIG_HOME` is passed. Whether the remote runtime is registered is decided
at worker start, so adding or removing a `[[remote_libvirt]]` block needs a restart. Host entries
are re-read on each operation. The lifecycle protocol identity changes and the protocol version
stays 1. Every other ADR-0574 decision remains in force.

Considered & rejected:

- **Do nothing.** judgment: fixed workers are the supported host-process path, so every remote job
  on a fixed-worker stack would keep failing.
- **Pass `KDIVE_SECRETS_ROOT` through as a caller setting.** judgment: it lets the caller widen the
  confinement root that every worker secret ref resolves under. verified:
  `_SECRET_ENVIRONMENT_PATTERN` in `systemd_worker_runtime.py` matches `SECRET`, so diagnostics
  would treat the root path as a secret literal and scrub it everywhere it appears.
- **Pass `HOME` / `XDG_CONFIG_HOME` so the XDG default resolves.** judgment: it gives slot
  accounts an operator-chosen home, and that home is deliberately `/nonexistent` (#2300, #2333).
- **Have the witness copy the inventory into slot state.** judgment: root would then read an
  operator-named file, which is the confused-deputy path this amendment exists to avoid.

### Amendment (2026-12-24): the gate reports readiness to systemd (#4008)

With `Type=simple`, `systemctl start` returned before the gate ran, and systemd's own setup process
already filled the control group. The witness could therefore report a gate that was about to fail
as `started`, and could record a failed worker as `succeeded`.

The worker unit is now `Type=notify` with `NotifyAccess=main`. The gate sends `READY=1` after its
own checks pass and it finds no invalid release marker. The same message sets `NOTIFYACCESS=none`,
so on systemd 254 or later the worker that replaces the gate cannot send notifications. An older
systemd, such as 252 on Enterprise Linux 9 and Debian 12, ignores that field: `READY=1` still works,
but the worker process keeps notification access. It cannot forge termination evidence with it,
because that still needs an empty control group and a final unit state. The witness publishes the
release marker only while the unit is `active`. A start job that fails is refused, and the witness
records the exit that systemd holds for it.

An empty control group is terminal evidence only when systemd reports a final unit state. The kernel
empties the group before systemd records the exit, so the witness reads such a unit again for up to
5 seconds and then refuses with a conflict. It never assumes an outcome.

The unit, the gate and the witness must come from the same install. `start` checks that every fixed
unit is `Type=notify` before it changes any slot, and the gate refuses to run without a notification
socket. A gate that never reports ready is killed after `TimeoutStartSec=20`. That limit fits in the
120-second request deadline with two 45-second stops, one for the old fleet and one for rollback;
each stop signals all its slots at once. Slots start one after another, so several slow gates can
still reach the deadline. The request then fails as `deadline_exceeded`, starts nothing more, and
keeps the state of every slot, so a later `stop` or `start` can finish.

`started` still does not prove that the worker program stays up after its release. That needs a
signal from the worker itself, which is a separate decision. The request and response schema and
every other ADR-0574 decision remain in force.

Considered & rejected:

- **A fixed delay, or a retry in the test.** judgment: both hide the early read.
- **`Type=exec`.** verified: a failing gate was still reported as started in 9 of 30 runs, because
  `exec` proves only that the program was executed.

## Consequences

Supported host-process operation now requires systemd system units, provisioned worker accounts,
the control socket, and a group-accessible session-libvirt socket. Local operators install that
host contract explicitly; the self-hosted runner receives it from Ansible and hosted CI installs it
on its disposable VM.

An unresolved stop can retain a failed unit, credential, and active incarnation row. This is the
intentional fail-closed result: the next lifecycle request reconciles the same slot before
replacement. Force removal remains an operator recovery that may strand fences and cannot create
termination evidence.

The request-scoped witness does not monitor workers continuously. Unexpected exits remain retained
by systemd and are evidenced by the next `start`, `status`, or `stop` reconciliation. `diagnostics`
is observational and never writes lifecycle state or database evidence. This may delay recovery,
but it cannot authorize recovery early.

The design does not protect two trusted local operators from sequentially replacing or stopping
each other's live stack. That host is a single-flow development resource; callers needing concurrent
stacks use separate hosts.

### Amendment (2026-12-28): the live server and reconciler are system units too (#3989)

They run in `kdive-live-server.service` and `kdive-live-reconciler.service`, so that the
[service witness](0902-claim-begin-settle-and-recover-job-work.md) can record their starts and ends.
They still run as the operator, from the operator's checkout, each with its own database login.
A host without these units must run the installer or the role again; there is no fallback.

The launcher writes the environment of each service to a file in `/run/kdive/live-stack` that only
the operator can read, because a unit does not inherit the environment of a shell.

Members of `kdive-live-control` may start, stop and restart exactly these two units through a polkit
rule. They get no other unit and no other action. judgment: the group already controls the workers,
and `sudo` in the launcher stays rejected for the reasons below.

## Considered & rejected

- **A long-running host orchestration daemon.** Continuous monitoring shortens recovery latency but
  adds run ownership, helper supervision, and crash-recovery state unrelated to restoring startup.
- **Direct launcher processes or user systemd units.** The worker would share the invoking account's
  authority and could escape or interfere with the evidence boundary; the current direct path is
  also the defect being repaired.
- **Passwordless sudo commands from the launcher.** The self-hosted job intentionally has no sudo,
  and command-level sudo either exposes too much authority or recreates a control protocol in
  sudoers text.
- **Move the worker into Compose.** The live jobs require host session-libvirt and staged host
  artifacts that the application image does not carry or mount.
