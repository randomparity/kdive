# KDIVE systemd units

The generic units cover server/reconciler host services. The generic worker units do not
arrange the mandatory authority-issued incarnation credential; use the fixed live-worker
contract below for that handoff. System-scope units are in [`system/`](system/); user-scope
units are in [`user/`](user/). Backends
(Postgres, S3, OIDC) are external and are not ordered by these units.

For prerequisites, installation, configuration, and logs, follow the
[systemd operating guide](../../docs/operating/systemd.md). It owns the system-scope and
user-scope procedures. This directory also ships the separate live-worker contract below.

## Fixed live-worker lifecycle contract

The live-VM workflows use the separate fixed-slot contract from ADR-0555 and ADR-0575. It
installs eight retained worker templates, a root socket-activated lifecycle witness, isolated
slot accounts, and a dedicated group-accessible session-libvirt endpoint. It also installs the
service witness, which
[records the starts and ends](../../docs/operating/systemd.md#recorded-starts-and-ends) of the server
and reconciler units.

`kdive-live-server.service` and `kdive-live-reconciler.service` run the operator's checkout as the
operator. `scripts/live-stack/stack-services.sh` writes what they run and starts them. A
[polkit rule](polkit/50-kdive-live-stack.rules) lets members of `kdive-live-control` start, stop and
restart exactly these two units; they cannot enable or change them. If you remove the units, remove
this rule first.

On a disposable hosted runner, install the contract after the checkout's `uv sync`. Supply the
lifecycle-witness member DSN on standard input so it is absent from the installer command line:

```bash
read -r -s witness_dsn
printf '%s\n' "$witness_dsn" | sudo env "PATH=$PATH" \
  deploy/systemd/install-live-worker-lifecycle.sh \
    --operator "$(id -un)" --source "$PWD"
unset witness_dsn
```

Provisioning passes `--uv /usr/local/bin/uv` (or the inventory's existing
`live_vm_host_uv_bin`) so sudo's restricted PATH need not contain the installation.
An explicit selection must be an absolute executable regular file; its canonical file
and every ancestor must be root-owned and not group/other-writable. The installer checks
these permissions before executing `uv --version`, and rejects an unsuitable selection
before reading the DSN or changing the host. Supply the existing trusted installation;
do not change sudo policy or install a second copy. Omitting `--uv` preserves the
PATH-based direct invocation above, with the same early executable/version check.

The worker unit, its gate and the lifecycle service work only as one set (ADR-0574). Reinstall all
three with this installer or the `live_vm_host` role; do not copy one of them alone.

The installer is idempotent for one checkout on a fresh disposable host. It selects the host
distro's supported session daemon: Debian-family hosts use monolithic `libvirtd` and
`libvirt-sock`; Red Hat-family hosts use modular `virtqemud` and `virtqemud-sock`. An unsupported
distro, missing selected daemon, or missing distro `kvm` group fails before activation.
Persistent self-hosted runners receive the Debian-family tuple and the equivalent accounts,
files, modes, socket, witness environment, revision stamp, and session-libvirt resources from
the Ubuntu/Debian-only `live_vm_host` role.

The selected non-secret endpoint is published as `KDIVE_LIBVIRT_URI` in the root-owned,
world-readable `/etc/kdive/live-worker-libvirt.env`. The possible values are:

```text
qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock
qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/virtqemud-sock
```

Exactly one daemon tuple is activated; the installer does not create a compatibility socket alias.
`/run/kdive` is root-owned mode `0755`. Its `live-libvirt` and `live-libvirt/libvirt`
subdirectories are operator-owned mode `0750`, so workers can traverse to the explicit mode-`0770`
libvirt socket but cannot unlink or replace either control socket. Only provider data directories
are group-writable mode `2770`.

An existing endpoint is adopted only when its pid file names a live operator-owned process with
the selected daemon identity and its socket has the selected owner, group, mode, and a live
listener. A dead pid and refused, correctly owned selected socket are removed as exact stale
residues before restart. Contradictory process, type, ownership, or listener evidence is left
untouched; inspect the two paths named by the installer, correct that evidence, and rerun.
Before privileged inspection, the installer temporarily locks the runtime hierarchy as root,
rejects symlink or non-directory entries without following them, and restores operator ownership
on every exit. Stale removal rechecks file identity, process state, and the listener while locked;
any unlink or postcondition failure blocks startup and names the exact paths to inspect.

Only the configured operator belongs to `kdive-live-control`. Worker accounts keep distinct primary
groups and receive the `kdive-live-libvirt` and `kvm` supplemental groups; they never belong to the
control, sudo (or RedHat-family `wheel`), or Docker groups. The installer appends those groups to an
existing worker account, keeping memberships other provisioning added, such as the authority client
group, and refuses an account that holds one of those forbidden groups. It checks only those named
groups and prunes no others; the `local_worker_host` role, which sets each worker's exact
membership, is what removes any other group. The distro `kvm` authority lets every worker read
`root:kvm` mode-`0640` host kernels for libguestfs and use `/dev/kvm` without making either
world-accessible. The witness credential and service configuration are root-only beneath
`/etc/kdive`; per-slot state is root-owned beneath `/var/lib/kdive/live-workers`, and each slot
account can neither traverse nor replace a sibling slot.

The `start` request may also carry one optional absolute inventory path (`systems_toml`, delivered
as `KDIVE_SYSTEMS_TOML`). `scripts/live-stack/worker-lifecycle.sh` sends it only when the
operator's inventory declares a `[[remote_libvirt]]` instance. Before it touches any slot, the
witness checks the path with `lstat` alone and never opens the file. It rejects a relative or
non-normalized path, a symlink anywhere along it, a non-regular file, and any file or ancestor
directory that a slot account, any slot group, `kdive-live-libvirt`, or other users can write. A
sticky directory is the one exception. The launcher separately checks that every slot can read
the inventory. `KDIVE_SECRETS_ROOT`, `HOME`, and `XDG_CONFIG_HOME` are never passed. Workers
resolve secret refs only under the fixed `/var/lib/kdive/secrets`. The
[remote live-stack runbook](../../docs/operating/runbooks/remote-live-stack.md) gives the layout.

Adding the operator to `kdive-live-control` does not refresh an already-running process's kernel
group list. Interactive operators must start a new login session after installation before using
the installed socket.

`scripts/live-stack/stack-down.sh --wipe` reaps the kdive domains and their overlays with the
operator's own credentials, not under `sudo`, whenever the resolved endpoint is a session URI
(ADR-0662). The operator owns both paths it touches — the socket is `operator:kdive-live-libvirt`
mode `0770` and `/var/lib/kdive/rootfs` is `operator:kdive-live-libvirt` mode `2770` — so root
satisfies neither ACL; it bypasses both. The published endpoints name their socket path explicitly,
so `sudo` there reaches the *same* daemon with root's rights rather than a different one; against a
plain `qemu:///session`, whose socket is per-uid, it reaches root's own daemon instead and so a
different account's domains. Either way escalation is the wrong credential for the endpoint.
Because the reap unlinks overlays as the operator on that path, the operator must be able to
**write** `/var/lib/kdive/rootfs`, not merely list it. The installed mode-`2770` directory grants
that. A directory that has drifted away from it is refused up front, before anything is stopped or
dropped, so the run does not lose the data volumes to a reap it could never finish. The refusal
needs an overlay to be at stake: an unwritable directory holding none has nothing to remove, and
that reap still succeeds.
On a host with no lifecycle contract the endpoint resolves to root-owned `qemu:///system` and the
same reap keeps `sudo`, which is why the privilege is derived from the endpoint rather than fixed.
This governs the reap specifically, and creation is a separate question from access: the provider
data directories are *created* by `sudo install -d -o <operator> -g kdive-live-libvirt -m 2770`,
so root makes them and hands ownership over. `sudo` is the creation path even though every
subsequent access is the operator's. `scripts/live-stack/README.md` records the same split for
bring-up.

## Lifecycle retry actions

Every response from `scripts/live-stack/worker-lifecycle.sh` carries a `retry_action` field
alongside its `code`. It is a closed set, and it — not the code — says what to do next.

| `retry_action` | What it means | What to do |
|---|---|---|
| `none` | the operation succeeded | nothing |
| `correct_request` | the request itself was rejected: a `start` missing its worker count or settings, or a request frame the witness could not parse | fix the invocation; retrying it unchanged fails the same way |
| `retry_same_operation` | a transient condition: the request deadline expired, termination evidence was rejected, or another lifecycle request holds the control lock (`code=busy`) | wait for the named condition to clear, then re-run the same command |
| `restore_systemd` | systemd could not answer for the retained unit | restore systemd, then re-run |
| `restore_database` | the database authority is unavailable, or its schema is behind this checkout (`database schema is behind this checkout; run migrations`) | restore the database, or apply migrations with `just stack-backends`, then re-run |
| `operator_recovery` | any `conflict` response — retained lifecycle facts disagreeing with the observed unit, a worker incarnation disputed by an active fence, retained slot state that breaks a lifecycle rule, a systemd observation disagreeing with the retained lifecycle contract, a worker gate that refused the start or did not report ready, a worker unit and gate from different installs, or `recover` refusing a slot whose cgroup still holds live processes — an unmapped internal error, or a `diagnostics` capture that withheld at least one slot | inspect, then recover — see below |

`operator_recovery` is the one that never clears on its own: no retry of the same request will
change the outcome, because the retained facts and the observed unit disagree and something has to
resolve that disagreement. Run `scripts/live-stack/worker-lifecycle.sh status` and
`scripts/live-stack/worker-lifecycle.sh diagnostics` to find out which slot and why, then
`scripts/live-stack/worker-lifecycle.sh recover` to retire the slots proven dead. The procedure,
including how to read a withheld slot's reason, is in
[the live-stack runbook](../../docs/operating/runbooks/live-stack.md#recovering-a-wedged-worker-slot).

When `recover` itself returns `operator_recovery`, read each slot's refusal code rather than
assuming the unit has live processes:

- `recovery_refused` means the unit still has live processes. Stop the work that unit is doing,
  not `recover`.
- `recovery_refused_unreadable_identity` means the retained invocation identity is absent on its
  retained boot. Reboot before recovery; do not hand-edit the slot files or
  `worker_incarnations` row.
- `recovery_refused_incoherent_row` means the stored local authority binding names a different
  fixed worker unit. Inspect that stored unit binding and use the runbook's retained-evidence
  recovery path; do not treat this code as evidence of live processes.

The runbook paragraph above gives the corresponding recovery details.

`code=diagnostics_withheld` arrives with `operator_recovery`: `diagnostics` catches every per-slot
failure inside the capture and reports it as a withheld slot.
