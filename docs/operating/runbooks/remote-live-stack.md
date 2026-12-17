# Runbook: remote live-stack end-to-end bring-up

Operator guide for driving the kdive spine against a remote `qemu+tls://`
libvirt/QEMU host the server/worker tier does not share a filesystem with. It mirrors the
[local live-stack runbook](live-stack.md) and runs the same `live_stack` suite
(`tests/integration/test_remote_live_stack.py`), but adds what a remote host needs over the
local one: worker→host TLS, the gdbstub-port ACL, and object-store reachability for the
two-phase vmcore upload. See [ADR-0042](../../adr/0042-live-stack-e2e-mcp-http.md) (the operator-run
e2e shape), [ADR-0076](../../adr/0076-remote-libvirt-provider-package.md) (the provider package +
portability gate), [ADR-0079](../../adr/0079-remote-live-debug-transport.md) (the gdbstub ACL +
in-guest debug), and [ADR-0084](../../adr/0084-remote-control-two-phase-vmcore-retrieve.md) (the
two-phase KDUMP capture). See [the live-testing map](live-testing.md) for the test tiers.

This is **operator-run, not CI**: the suite is `live_stack`-marked and CI deselects it. The
preflight skips when remote inventory, the base-volume test input, or the required stack
services are absent. With those inputs present, the tests allocate Systems and intentionally
crash guests; use a disposable test deployment. A preflight pass does not validate image contents
or the built kernel tree.

## Prerequisites

- A reachable libvirt/QEMU host exporting `qemu+tls://…/system`, with x509 mutual TLS configured
  on `libvirtd` or `virtproxyd` (server cert signed by a CA the worker trusts; `no_verify` is forbidden).
- An **operator-staged base-OS qcow2 volume** on the remote host's storage pool, carrying:
  qemu-guest-agent (enabled), a kdump-capable base OS, `drgn`, and current in-guest install helpers.
  Upload matching kernel DWARF when live analysis is required. Provisioning verifies the volume **exists**, not its contents — these
  image-content obligations are the operator's (ADR-0078/0079).
- The local stack backends up (Postgres + SeaweedFS + mock OIDC) and the host
  `server`/`worker`/`reconciler` running, exactly as in the [local runbook](live-stack.md)
  steps 1–4. The remote variant changes only the **target** of provisioning, not the control
  plane.
- The repo set up (`just setup`).
- An already-built **x86_64** kernel tree at `KDIVE_KERNEL_SRC` on the test client, including
  the boot image, modules, and unstripped `vmlinux` with a GNU build ID. The tests package and
  upload these artifacts; they do not compile the kernel. See the
  [build and upload guide](../external-build-upload.md). The kernel must include the root
  filesystem driver of the guest image: `CONFIG_BTRFS_FS` for the Fedora-family cloud bases
  (btrfs root), `CONFIG_XFS_FS` for the XFS-rooted guests; the pinned fixture fragment builds
  both in. A kernel without the driver ends `boot_timeout`. The spine preflight names
  `CONFIG_BTRFS_FS=y` only when its caller passes `root_fs="btrfs"`. No shipped caller does yet:
  the remote authority cells pass no `root_fs`, which checks only for ext4 or XFS.

## 1. Worker → host TLS reachability

The remote provider is **opt-in**: composition registers it only when the host URI is set
(`providers/remote_libvirt/config.py`). The TLS client cert, key, and CA are
**secrets-by-reference** — the worker resolves the refs, materializes them into a private per-op
`pkipath`, points the URI at it, and deletes them on every exit path. The connection identity now
lives in a `[[remote_libvirt]]` instance in the `systems.toml` inventory (ADR-0112), pointed at by
`KDIVE_SYSTEMS_TOML`; declaring one is the provider opt-in gate:

```toml
[[remote_libvirt]]
name = "host"
uri = "qemu+tls://host.example/system"          # control transport
gdb_addr = "192.0.2.10"                            # ACL'd gdbstub listen address (see §2)
gdbstub_range = "47000:47099"                    # per-System port range
ssh_addr = "192.0.2.10"                            # optional: ACL'd SSH-forward addr (see §2.1)
ssh_range = "47200:47299"                        # optional: per-System SSH-forward port range
client_cert_ref = "clientcert.pem"               # mutual-TLS client cert (SecretBackend ref)
client_key_ref = "clientkey.pem"                 # mutual-TLS client key  <!-- pragma: allowlist secret -->
ca_cert_ref = "cacert.pem"                       # CA to verify the libvirtd server cert
base_image = "fedora-kdive-remote-base-43"       # an [[image]] name (the staged base volume)
cost_class = "remote"
vcpus = 16
memory_mb = 65536
```

The libvirt storage pool / network / machine knobs that the inventory model does not carry stay
operational env settings (`KDIVE_REMOTE_LIBVIRT_STORAGE_POOL`, `_NETWORK`, `_MACHINE`,
`_PCAP_POOL`).

`control.capture_traffic` writes into a dedicated `kdive-pcap` dir pool at
`/var/lib/libvirt/kdive-pcap`, which `site.yml` provisions
([ADR-0432](../../adr/0432-remote-libvirt-traffic-capturer.md) amendment): `root:root 0711`,
labelled `svirt_image_t` on an SELinux-enforcing host, and allowed through a write-only
`libvirt-qemu.d` drop-in on an AppArmor host. The provider pre-creates each capture file, owned by
the domain's DAC seclabel uid with mode `0600`, so QEMU can write its own capture but never create,
unlink or link anything in the directory. A domain whose live XML lacks a usable DAC seclabel fails
`dac_seclabel_unusable`. On an AppArmor host, and under SELinux at `s0`, a compromised QEMU that
guesses a capture's name could still open another System's in-flight capture. The remote data NIC renders without
vhost-net, because QEMU refuses a capture filter on a vhost netdev. After upgrading, rerun
`site.yml` on each provider host and reprovision existing remote Systems: a capture on an
unprovisioned host fails `pcap_pool_missing`, and one on a System defined with vhost fails
`capture_netdev_vhost`. A pool directory that is not root-owned, or that another account can
write, fails `pcap_pool_unsafe` (rerun `site.yml`). The storage daemon must be allowed to `chown`
the pre-created file: under SELinux a denial fails `pcap_volume_create_denied`, so check
`ausearch -m AVC -c virtstoraged` and allow `chown` and `fowner` with a local policy module.
Drain capture jobs before upgrading; afterwards
`virsh vol-list <storage_pool>` should show no `kdive-pcap-` volume, because the reaper now looks
only in the pcap pool.

### Delivering the inventory and TLS refs to the fixed workers

The live stack's workers are the fixed `kdive-live-worker@N` slots (ADR-0574). Their accounts have
no home directory, so they never see the XDG default `~/.config/kdive/systems.toml`. When the
operator's inventory declares a `[[remote_libvirt]]` instance, `scripts/live-stack/worker-lifecycle.sh
start` sends the path the operator's server and reconciler resolve to the root lifecycle witness.
The witness writes it into each slot's environment as `KDIVE_SYSTEMS_TOML`. An inventory with no
remote instance is not sent, so the request a local-only stack sends is unchanged.

Place the inventory where the slot accounts can read it but cannot write it, and point the server
and reconciler at it:

```bash
sudo install -o root -g root -m 0644 systems.toml /etc/kdive/systems.toml
export KDIVE_SYSTEMS_TOML=/etc/kdive/systems.toml
```

Each check below fails before anything starts or stops:

- **Launcher.** It refuses an inventory that any `kdive-worker-N` account cannot read, for example
  one under a 0700 or 0750 home.
- **Witness.** It inspects only metadata and never opens the file. It returns `invalid_request` /
  `correct_request` when the path:
  - is relative or not normalized;
  - traverses a symlink;
  - is not a regular file;
  - can be written by a slot account, through any slot group or `kdive-live-libvirt`, or by other
    users. This covers the file and every ancestor directory, except a sticky one such as `/tmp`.

Adding or removing a `[[remote_libvirt]]` block takes effect at the next `worker-lifecycle.sh
start`. Host entries are re-read on every operation, so replace the file atomically (write a
sibling, then rename) rather than editing it in place. The delivered inventory also governs the
fixed workers' other inventory-driven behavior, such as `[[local_libvirt]] guest_egress`.

The TLS refs resolve under the fixed secrets root `/var/lib/kdive/secrets`. Workers never take
another root, and the launcher refuses to start remote workers while `KDIVE_SECRETS_ROOT` names a
different directory. Keep the remote client material in its own subdirectory:

```text
/var/lib/kdive/secrets                    root:root            0711
/var/lib/kdive/secrets/remote-libvirt     root:kdive-live-libvirt 0750
/var/lib/kdive/secrets/remote-libvirt/*   root:kdive-live-libvirt 0440
```

Supply the existing `local_worker_host` role (also reused by the runner role) with
these three controller-local source paths:

- `local_worker_host_remote_libvirt_client_certificate_source`
- `local_worker_host_remote_libvirt_client_key_source`
- `local_worker_host_remote_libvirt_ca_certificate_source`

Each defaults to an empty string. Supplying any requires all three. Sources must be
nonempty regular files, not symlinks, with mode 0400 or 0600 on the controller.
The role installs `clientcert.pem`, `clientkey.pem` and `cacert.pem` in the fixed
layout above, suppresses sensitive copy output/diffs, and refuses substituted
parent or child directories. Repeating identical inputs changes nothing; leaving
all inputs empty preserves existing credentials. Copies are individually atomic,
not transactional as a set: retry a failed installation with the validated inputs.
Certificate issuance and coordinated rotation remain operator responsibilities.

For a host prepared by the standalone lifecycle installer, run the same TLS tasks
after that installer has created the provider group. From the repository root,
use an Ansible play with the three source variables supplied privately:

```yaml
- hosts: worker_hosts
  become: true
  gather_facts: false
  tasks:
    - name: Install operator-supplied remote TLS refs
      ansible.builtin.import_role:
        name: local_worker_host
        tasks_from: remote_libvirt_tls.yml
```

Use `ANSIBLE_ROLES_PATH=deploy/ansible/roles` with this play and the worker-host
inventory. This entrypoint creates the missing secrets parent without installing
packages or changing the lifecycle contract. The installer adds both the slot
accounts and operator to `kdive-live-libvirt`. Inventory refs then read
`client_cert_ref = "remote-libvirt/clientcert.pem"`, and likewise for the key and CA.
The launcher checks that every slot account can traverse the secrets root.

Confirm the worker host can actually reach libvirtd over TLS before running the spine:

```bash
virsh -c "qemu+tls://host.example/system" list --all
```

A failure here surfaces in the spine as a `transport_failure` at the provision or discovery
phase — fix the URI, the cert chain, or host/CA hostname mismatch first.

## 2. The gdbstub-port ACL

The gdb-MI debug tier connects **directly over TCP** from the worker to the host's QEMU gdbstub
port — `qemu+tls://` does not tunnel it. The gdbstub is unauthenticated and unencrypted, so the
**ACL is the auth**: bind it to the worker pool's source only, and one System's port must be
unreachable by other tenants/guests. Each running System gets a distinct port the provisioning
profile allocates and records in the domain XML; the Connect port reads it back.

The `[[remote_libvirt]]` instance's `gdb_addr` is the ACL'd listen address (e.g. `192.0.2.10`) — the
security boundary — and `gdbstub_range` (e.g. `47000:47099`) is the per-System port range. Both
are required instance fields.

`gdb_addr` is a required field and provisioning **fails closed** without it, so the remote
preflight requires it — an unset address skips the suite rather than letting it fail at the
provision phase. Restrict the address + port range to the worker pool's source at the host
firewall; this is a security boundary, not a convenience note.

## 2.1 The SSH-forward ACL (optional agent SSH parity, ADR-0291)

Setting **both** `ssh_addr` and `ssh_range` turns on agent SSH parity with local-libvirt: each
provisioned System gets a per-System QEMU user-mode `hostfwd` bound to `ssh_addr`, its port
allocated from `ssh_range` and recorded in the domain XML. The worker injects the per-System
bootstrap key over the guest agent at provision, so `systems.ssh_info` returns a reachable
`(ssh_addr, port)` and `systems.authorize_ssh_key` appends an agent's key over that forward.

- Both fields are optional; leaving them unset keeps remote at guest-agent-only (no SSH forward,
  no key injected). Setting exactly one is a `configuration_error`. When `ssh_addr == gdb_addr`,
  `ssh_range` must not overlap `gdbstub_range` (they would contend for one host socket).
- `ssh_addr` is a security boundary exactly like `gdb_addr`: restrict `ssh_addr:ssh_range` to the
  worker pool (and any agent host that must SSH in) at the host firewall. The worker→guest SSH does
  not verify the guest host key (`StrictHostKeyChecking=no`), so the ACL is the trust boundary —
  see ADR-0291.
- The base image must carry the SSH-forward return route (ADR-0721). Without it, the provider
  host accepts TCP on the forward but the guest never answers, and `systems.authorize_ssh_key`
  fails `transport_failure`. Rebuild a Fedora or Rocky image staged before that change with
  `force_image_rebuild=true` (see the
  [host setup's image section](remote-libvirt-host-setup.md#2-prepare-guest-images)). The Ubuntu
  24.04 and bare images do not carry it yet (#3091).

### Remote authority Systems (ADR-0815)

On an instance with `authority_instance`, the remote authority defines the System's domain on its
own session daemon, which the server cannot read. The authority picks the port from its manifest
entry's `ssh_port_min`..`ssh_port_max`, binds the forward to the entry's `ssh_addr`, and reports
the port with the provision result. The SSH tools use the instance's `ssh_addr` with that stored
port ([ADR-0815](../../adr/0815-remote-authority-system-ssh-port-is-reported-by-the-authority.md)).

- **Address.** The instance's `ssh_addr` must reach the forward the manifest entry binds: the
  entry's `ssh_addr` when it is a routable host address, or an authority-host address the workers
  can reach when the entry binds a wildcard. Nothing checks this. With a wrong address, `systems.authorize_ssh_key` fails
  `transport_failure` (`guest SSH endpoint is unreachable`), and the `systems.check_ssh_reachable`
  job succeeds with `reachable: false`, `detail: unreachable`, `layer: tcp_connect`. A firewall
  that blocks the range shows the same way.
- **Range.** The instance still declares `ssh_range` with `ssh_addr` (one without the other is a
  `configuration_error`), but `ssh_range` does not bound the reported port. The manifest entry's
  range does, enforced by the authority. The server checks only that the port is within
  1024-65535; outside it the tools fail `configuration_error`, `reason=authority_ssh_forward_invalid`.
  Open the manifest entry's range, not `ssh_range`, from the worker pool in the host firewall.
- **Port contention.** The authority picks the lowest free port among the domains its own session
  daemon sees, not the host's system daemon. Keep every manifest SSH range apart from the other
  SSH ranges on the host, such as an ordinary instance's `ssh_range`. Nothing enforces this. A
  collision shows up as a domain start failure, or, while the authority System's domain is shut
  off, as another guest bound to its stored port: the SSH tools then reach that guest,
  `systems.check_ssh_reachable` can report it reachable, and bootstrap-key authentication fails.
- **Systems from before the change.** A System that reached `ready` before the authority reported
  ports (#3586) has no stored port. `systems.ssh_info` refuses it with `configuration_error`,
  `reason=authority_ssh_forward_unreported` (`authority_system_not_attachable` once it leaves
  `ready` and `activated`). The two job tools report the first-activation fence below until the
  System's first activation, and `authority_ssh_forward_unreported` after it. kdive does not backfill the port; that is the operator's call, for
  example a teardown and a new System on the upgraded authority.
- **Order.** `systems.ssh_info` answers from the first provision. `systems.authorize_ssh_key` and
  `systems.check_ssh_reachable` refuse with `authority_system_preactivation_mutation_fenced` until
  the System's first external-boot activation, and `systems.authorize_ssh_key` also refuses with
  `external_boot_restricted` while an activation is active. Authorize keys after
  `runs.release_external_boot` succeeds.

## 3. Object-store reachability for the presigned PUT

The guest downloads the installed kernel with a presigned GET and uploads a kdump vmcore
with a presigned PUT. It must reach the endpoint embedded in those URLs, not only the worker.
Follow the [host setup's object-store reachability requirements](remote-libvirt-host-setup.md#3-register-remote-libvirt-on-the-deployment),
including the loopback restriction and guest-to-store firewall route. No standing object-store
credential is installed in the guest.

## 4. The base-image volume (a test/runbook input)

The operator-staged qcow2 base volume is declared as a `staged` `[[image]]` in `systems.toml` and
referenced by the `[[remote_libvirt]]` instance's `base_image` field (ADR-0112). The test also
requires `KDIVE_REMOTE_BASE_IMAGE_VOLUME`; it passes this value directly as the provision
profile's `base_image_volume`. Set it to the same storage-pool volume:

```toml
[[image]]
provider = "remote-libvirt"
name = "fedora-kdive-remote-base-43"
arch = "x86_64"
format = "qcow2"
root_device = "/dev/vda"
visibility = "public"
[image.source]
kind = "staged"
volume = "kdive-base-fedora.qcow2"   # the operator-staged libvirt volume name
```

```sh
export KDIVE_REMOTE_BASE_IMAGE_VOLUME=kdive-base-fedora.qcow2
```

## 5. Run the suite

```bash
just test-live-stack
```

This runs `pytest -m live_stack`, which now collects both the local
(`test_live_stack.py`) and the remote (`test_remote_live_stack.py`) spines. The remote spine
drives allocate(`remote-libvirt`) → provision(disk-image) → upload external build → install → boot →
attach(gdb-MI direct TCP) → force-crash → two-phase KDUMP capture →
introspect(`from_vmcore`) → release → reconciler teardown → accounting report, each step under a
per-project role token.

Three operational notes:

- **The app tier does not hot-reload.** Only the *libvirt host* is remote here; the kdive
  server, worker and reconciler are the same host processes from the
  [live-stack runbook](live-stack.md) §4, and they load your source once, at start. A source fix
  does not reach a running worker until you re-run `scripts/live-stack/stack-services.sh`. A remote spine
  driven against a worker that predates its own fix produced a meaningless green during #1610;
  the version-skew preflight (ADR-0482, live-stack runbook §5) now names that case at preflight
  time instead. `KDIVE_STACK_SKEW_POLICY=off` disables it.
- **Capture budget.** The capture phase drains a job that waits out a ~300s server-side readiness
  window while the guest reboots out of the kdump capture kernel, then uploads. The spine budgets
  900s for it; if the operator's reboot is slower, raise `_CAPTURE_DEADLINE_S` in the remote test.
- **Completion evidence.** A successful run writes `remote-accounting-report.json` to the artifact
  dir (`KDIVE_ARTIFACT_DIR`, or an out-of-tree temp default) — attach it as the record that the
  remote spine completed end-to-end.

## 6. Four-method capture capstone

The remote provider advertises four capture methods —
`{console, host_dump, gdbstub, kdump}` — pinned by the drift guard in
`tests/scripts/test_provider_capture_coverage.py`. The capstone exercise
(`test_remote_four_method_capture_over_the_wire`) proves all four against the live remote spine.
It runs under the same `live_stack` gate as the spine above: configure the prerequisites in steps
1–4, then `just test-live-stack` collects it.

The test chooses two Systems with distinct bound Runs. Both vmcore methods require a CRASHED
System, but `ensure_method_match` binds the stored capture method to the **Run**, not globally
to the System. The topology below is this test's setup, not a requirement that every method
use a different System. Use the Run ID for `vmcore.fetch`; see the
[postmortem guide](../../guide/toolsets/postmortem.md).

| method | System | what it proves |
|--------|--------|----------------|
| `host_dump` | **A**, with a bound Run — provisioned to `ready`, then crashed | host-side `virDomainCoreDumpWithFormat` → storage-pool volume → stream-download ([ADR-0094](../../adr/0094-remote-host-dump-via-coredump-volume.md)); **no** in-guest kdump kernel needed |
| `gdbstub` | **B** — booted | direct-TCP gdb-MI attach to a running System ([ADR-0083](../../adr/0083-remote-connect-debug-plane.md)) |
| `kdump` | **B** — booted, then crashed | the two-phase in-guest capture kernel → presigned-PUT upload ([ADR-0084](../../adr/0084-remote-control-two-phase-vmcore-retrieve.md)) |
| `console` | **B** — boot→crash lifetime | the reconciler-hosted `virDomainOpenConsole` collector ([ADR-0095](../../adr/0095-reconciler-remote-console-collector.md)); the single artifact assembles on teardown-finalize, so it is asserted **after** System B is `torn_down` |

Operator notes:

- **Two crashes, two cores.** A crashed kernel exports VMCOREINFO reliably; an absent VMCOREINFO
  is the documented `configuration_error`, **not** a 4/4 pass — do not accept a missing-build-id
  skip as success.
- **Metering.** The exercise seeds the project for two concurrent allocations/Systems; no extra
  quota staging is needed.
- **Capture budget.** Each vmcore drain reuses the spine's 900s `_CAPTURE_DEADLINE_S`; the kdump
  leg additionally waits out the guest's crash→reboot→upload window.
- **Record.** Attach the run log (the per-phase names identify any failing leg) as the recorded
  evidence that the remote spine reached 4/4.

## 7. Remote deep lifecycle (#2810)

`tests/integration/test_remote_deep_lifecycle_live.py::test_remote_deep_lifecycle` has one
parameter for each `deep-lifecycle/remote-libvirt/<arch>` contract cell, with the parameter ID
`<arch>-<family>-<baseline>`: on x86_64, four families times the two pinned baselines in
`fixtures/kernel/baselines.toml`. Fedora runs on `fedora-kdive-remote-base-43` and Enterprise
Linux on `rocky-10-kdive-remote-base` (`REMOTE_REPRESENTATIVES` in
`tests/integration/live_stack/remote_lifecycle.py`, keyed by family and architecture). Debian uses
`ubuntu-2404-kdive-remote-base`, rebuilt with its native install helper (ADR-0766).
SUSE uses `opensuse-leap-15.6-kdive-remote-base` with its native helper and Wicked
policy (ADRs0767/0768). Each family still requires deployed networking and actual
traffic evidence. A parameter provisions the representative, uploads its baseline's
fixture kernel, completes the build, installs and boots it in the guest, reconnects over the SSH
forward with the same key, checks the running release and GNU build ID against the fixture, reads
the digest of the guest's `/boot/kdive/vmlinuz-<release>` for Debian/SUSE or
`/boot/vmlinuz-<release>` for other families, loads the `loop` module and compares its
bytes with the uploaded copy, then releases and proves on the provider host that the domain is
undefined, its volumes are gone and no new `kdive-*` domain remains, with kdive's capacity back to
its starting value. The node skips, without a record, a cell whose architecture is not the
provider host's. The ppc64le cells (Fedora and Enterprise Linux) run on a ppc64le provider with
`fedora-kdive-remote-base-43-ppc64le` and the ppc64le build of `rocky-10-kdive-remote-base`. Both
images are defined, but nobody has built or booted them on POWER yet (#3860). A cell uploads a
kernel of its own architecture, so it records `blocked` before it provisions when the controller
that runs pytest has another architecture; run the ppc64le cells from a ppc64le controller. Then
`bindings` leaves the kernel fields null and prints a note. A 5 GiB cloud image keeps its size:
the provider does not grow the overlay
(`src/kdive/providers/remote_libvirt/lifecycle/storage.py:188`), so a kernel install that needs
more root space can fail in the guest. Only a native build and install can settle this risk.

Topology and prerequisites, in addition to steps 1–4:

- The control plane runs the stack at the candidate SHA, and pytest runs there: the evidence reads
  the deployed role revisions from that host. The provider is a separate x86_64 or ppc64le host, used by
  this lane alone while it runs (another allocation there fails the domain-set check).
- Prepare the provider with the `libvirt_tls` and `libvirt_pool_net` roles and
  `deploy/ansible/playbooks/image.yml` with
  `host_images: [fedora-kdive-remote-base-43, rocky-10-kdive-remote-base]`, and stage both as
  `[[image]]` entries. A ppc64le provider uses
  `host_images: [fedora-kdive-remote-base-43-ppc64le, rocky-10-kdive-remote-base]` in its
  `host_vars`: the default list holds x86_64-only images, and the role refuses an image that
  does not declare the host architecture. Images built before #3094 fail the `enterprise` cells at boot (the
  [host setup's image section](remote-libvirt-host-setup.md#2-prepare-guest-images) says why):
  rebuild them with `force_image_rebuild=true`. Declare exactly one `[[remote_libvirt]]`
  instance, with `ssh_addr` and `ssh_range` (§2.1). Allow `ssh_addr:ssh_range` from the control
  plane in the provider's firewall (a source-restricted firewalld rich rule, as `gdbstub_acl`
  writes for the gdbstub range). An instance routed to a remote authority instead needs the
  manifest entry's SSH range open ([Remote authority Systems](#remote-authority-systems-adr-0815)).
- `REMOTE_PROVIDER_SSH=user@host` gives the test its own access to the provider host: an `ssh`
  destination that works non-interactively from the control plane (key and known host entry),
  whose user is in the provider's `libvirt` group. The test reads the host's `os-release`,
  `uname -m` and `systemd-detect-virt` over it, hashes the base volume there with
  `virsh vol-download`, and opens `qemu+ssh://<destination>/system` to observe domains and
  volumes. It never reads the worker's TLS
  material, and the evidence never records the destination.
- Fixtures as in the [live-testing runbook](live-testing.md#deep-lifecycle-across-representative-guests-2809).

```bash
sha=$(git rev-parse HEAD)
export KDIVE_FIXTURE_ROOT=$HOME/kfix REMOTE_PROVIDER_SSH=<user>@<provider-host>
export KDIVE_SYSTEMS_TOML=<the stack's systems.toml>  # live tests ignore the XDG default
uv run python -m tests.integration.live_stack.remote_lifecycle bindings --candidate "$sha" --out inputs.json
export KDIVE_ARTIFACT_DIR=$(mktemp -d)
uv run python -m pytest -m live_stack tests/integration/test_remote_deep_lifecycle_live.py
uv run python -m tests.integration.live_stack.evidence assemble \
  "$KDIVE_ARTIFACT_DIR/coverage-evidence" --candidate "$sha" --out results.json
uv run python -m scripts.coverage_campaign qualify --inputs inputs.json --results results.json
```

An unset or malformed `REMOTE_PROVIDER_SSH`, an unreachable provider host, a provider of another
architecture, other than one `[[remote_libvirt]]` instance, an unstaged representative, or a
missing or invalid fixture is `blocked` (`missing-prerequisite`). A cell blocked before the
provider host is observed records the control-plane host, so `qualify` lists context-mismatch
reasons beside `missing-prerequisite` for it; the pytest line names the actual cause. After an
interrupted run, release the leftover allocation with `allocations.release` (or let the lease
expire) and check the provider for a leftover `kdive-*` domain and its overlay volume.

Last run: candidate `b5c5141c8` (server, worker and reconciler at that SHA; both base images rebuilt
from it) on snapshot-capable disposable lab test hosts: an Ubuntu 26.04 x86_64 control plane and a
separate Rocky Linux 10.2 x86_64 provider host, itself a KVM guest (`systemd-detect-virt` `kvm`;
domains run with the `kvm` accelerator, nested). Fixtures `v6.18.54` (longterm) and `v7.2.8`
(stable). Two provider-host steps existed only because of open defects and are not product coverage:
firewalld installed and enabled before `site.yml` (#3083), and a runtime `DOCKER-USER` rule
accepting forwarded traffic to and from `virbr0` so guests reach the object store past docker's
`FORWARD` drop policy (#3093).

| Cell (`deep-lifecycle/remote-libvirt/x86_64/…`) | Guest | Outcome | Failing assertion |
|---|---|---|---|
| `fedora/longterm`, `fedora/stable` | `fedora:43` | success | — |
| `enterprise/longterm`, `enterprise/stable` | `rocky:10` | success | — |
| `debian/longterm`, `debian/stable` | — | blocked | no Debian install helper (#3081) |
| `suse/longterm`, `suse/stable` | — | blocked | no SUSE remote image (#3082) |

`qualify` accepted the Fedora and Enterprise cells; the four blocked cells do not qualify, and
also list context-mismatch reasons, because they stop before the provider host is observed.

## 8. Remote System tool cells (#3080)

`tests/integration/test_system_tool_cells_live.py::test_system_tool_cell` also carries the 120
x86_64 remote-libvirt cells of `systems.provision`, `systems.ssh_info`,
`systems.authorize_ssh_key`, `systems.check_ssh_reachable`, `systems.reprovision` and
`systems.teardown`: two configurations, two exposures, one functional and four rejection cells
each. Their parameter ids contain `remote-libvirt`, so `-k remote-libvirt` selects them and leaves
the local cells of the [live-testing runbook](live-testing.md#system-lifecycle-tool-cells-3062)
out. The frame, the per-tool effects and the rejection boundaries are the local cells'; the
[design](../../workflow/specs/2026-10-06-remote-system-tool-cells-design.md) lists what differs.
Every remote cell boots `fedora-kdive-remote-base-43` on the provider host. Its domain XML, its
volumes and the provider's `kdive-*` domain set are read over the §7 observer, and the cell
records the provider host's OS and architecture as its host. `systems.ssh_info` must answer the
domain's own `hostfwd` address and port, which is `ssh_addr` here. These cells use an instance
without `authority_instance`; on an authority-routed instance the port comes from the authority's
manifest, not `ssh_range` ([Remote authority Systems](#remote-authority-systems-adr-0815)).

A rejection cell aims at one target per stack and provider: a remote System provisioned, observed,
torn down and released by the first remote rejection cell. That cell's project then must not
change. Each rejection record carries the target's provider-host, guest and image identity and its
cleanup proof.

Prerequisites, in addition to §7's topology, observer access and SSH-forward rule:

- `fedora-kdive-remote-base-43` (`fedora-kdive-remote-base-43-ppc64le` on a ppc64le provider)
  is staged on the provider and declared as an `[[image]]`. The Rocky representative is not
  needed.
- The control-plane stack runs the tool-cell lanes of the live-testing runbook: the sourced
  `env.sh`, `KDIVE_DATABASE_URL="$KDIVE_HARNESS_DATABASE_URL"`, an exported
  `KDIVE_SYSTEMS_TOML` that declares the `[[remote_libvirt]]` instance, and the `default` and
  `KDIVE_WORKER_DEATH_VERIFIER=docker` (`recovery`) bring-ups.

```bash
sha=$(git rev-parse HEAD)
export REMOTE_PROVIDER_SSH=<user>@<provider-host> KDIVE_SYSTEMS_TOML=<the stack's systems.toml>
uv run python -m tests.integration.live_stack.tool_cells bindings --remote --candidate "$sha" --out inputs.json
export KDIVE_ARTIFACT_DIR=$(mktemp -d)        # one evidence root for both lanes
examples/local-libvirt/demo-up.sh             # default configuration
uv run python -m pytest -m live_stack tests/integration/test_system_tool_cells_live.py -k remote-libvirt
KDIVE_WORKER_DEATH_VERIFIER=docker examples/local-libvirt/demo-up.sh  # recovery configuration
uv run python -m pytest -m live_stack tests/integration/test_system_tool_cells_live.py -k remote-libvirt
uv run python -m tests.integration.live_stack.evidence assemble \
  "$KDIVE_ARTIFACT_DIR/coverage-evidence" --candidate "$sha" --out results.json
uv run python -m scripts.coverage_campaign qualify --inputs inputs.json --results results.json
```

The same node also carries the 48 remote-libvirt rejection cells (12 scenario ids) of
`faultinject.inspect`, `faultinject.reset` and `faultinject.set` per guest architecture (#3846). They aim at the same
target and answer as the local ones. The 12 remote functional cells per guest architecture of
those tools are the contract's provider refusal: each provisions the representative in a fresh
project, calls the tool on the `ready` System, and requires `configuration_error` with
`data.reason` `capability_unsupported` and the project unchanged. The
break-glass node carries the remote cells of `ops.recover_stranded_activation`: its rejection
cells, and a functional cell that stops `blocked`, because a remote settle refuses
`stranded_observation_unsupported` (ADR-0816; #3859). Both nodes skip a remote cell whose guest
architecture differs from the provider host's. With no ppc64le remote image in the lane, every
other ppc64le remote cell boots `fedora-kdive-remote-base-43-ppc64le` on a ppc64le provider (#3860).
A remote cell with kernel inputs records `blocked` when the controller architecture differs from
its guest architecture, and `bindings --remote` then leaves its kernel fields null and prints a
note.

`bindings --remote` observes the provider host first and exits 2 naming the blocker when it
cannot. On an x86_64 provider, each pytest run records the 90 cells of its configuration (60
lifecycle, 24 faultinject rejection and 6 faultinject refusal cells) and skips the other
configuration's 90 and every ppc64le cell. A
blocked remote prerequisite (§7's list) blocks the cell. A cell blocked before the provider host
is observed records the control-plane host, so `qualify` adds context-mismatch reasons beside
`missing-prerequisite`. After the run, `demo-down.sh --wipe --yes` clears the stack. Then check
the provider: `virsh list --all` shows no `kdive-` domain, and the pool holds no `kdive-` overlay
volume.

Last run: candidate `ee349c788` (server, worker and reconciler at that SHA in both lanes; later
commits change only this record). The control plane was a disposable Fedora 44 x86_64 lab guest
with SELinux enforcing. The provider was a separate disposable Rocky Linux 10.2 x86_64 host, itself
a KVM guest whose domains ran with the `kvm` accelerator (nested), prepared with `site.yml` and
`image.yml` for `fedora-kdive-remote-base-43` alone. One provider-host step existed only because
of an open defect and is not product coverage: firewalld was installed and enabled before
`site.yml` (#3083). The §7 `DOCKER-USER` rule (#3093) was not needed, because these cells never
send guest traffic to the object store. Each lane recorded its 60 cells in about eight minutes and
skipped the other lane's 60. The `KDIVE_WORKER_DEATH_VERIFIER=docker` lane proved `recovery`.
`qualify` reported all 120 qualified: 24 `success` and 96 `rejection`, every record carrying the
provider host as `rocky:10.2` and the guest as `fedora:43`. No record or artifact carried a host
name or address. After the run the provider defined no `kdive-` domain and held only its base
volume, and `demo-down.sh --wipe --yes` cleared the stack.

## 9. Remote run and image tool cells (#3120)

`tests/integration/test_run_tool_cells_live.py::test_run_tool_cell` also carries the 96 x86_64
remote-libvirt cells of `runs.install`, `runs.boot`, `runs.cancel`, `runs.release_external_boot`
and `images.publish`. Their parameter ids contain `remote-libvirt`, so `-k remote-libvirt` selects
them. The bodies and rejection boundaries are the local cells' of the
[live-testing runbook](live-testing.md#run-and-image-tool-cells-3119), on §8's remote lane; the
[design](../../workflow/specs/2026-10-07-remote-run-tool-cells-design.md) lists what differs.

- `runs.install` and `runs.boot` cells provision `fedora-kdive-remote-base-43`, upload the
  `longterm` fixture and run §7's checks, with the tool under test called through the cell's
  exposure. The install is in-guest, so the installed kernel is the digest of the guest's
  `/boot/vmlinuz-<release>`.
- A `runs.cancel` cell cancels an uploaded Run whose build it never completed. The System stays
  ready, the guest keeps its `boot_id`, and the System is freed for a new Run.
- The four `runs.release_external_boot` functional cells stop `blocked`: no runbook provisions a
  remote provider authority, and an authority on the instance would route every remote install
  and boot through external boot.
- The four `images.publish` functional cells record `unsupported`: `images.publish` refuses
  remote-libvirt at admission with `not_implemented`
  ([ADR-0759](../../adr/0759-remote-image-publication-admission.md)), and remote base images are
  staged with `deploy/ansible/playbooks/image.yml`. Each cell calls the tool as a platform operator
  through its exposure with a fresh image name. It requires the exact refusal envelope, with no
  job reference or next action, and an unchanged catalog, build-job count and `platform` snapshot.
  The cell observes the server alone: its record carries the control plane as its host, with no
  guest, image or accelerator. Plain `bindings` without `--remote` binds it, and a run on any
  candidate stack of its architecture proves it; it needs no provider host.
- The blocked release cells first probe the provider host, so their records carry it as their
  host.
- `runs.*` rejection cells aim at one unbound `remote-libvirt` Run in the stack's remote System
  target project. `images.publish` rejection cells aim at `fedora-kdive-remote-base-43` with
  provider `remote-libvirt`; their snapshot holds that name's catalog rows and build jobs.

Prerequisites, in addition to §8's:

- A verified `longterm` kernel fixture under `KDIVE_FIXTURE_ROOT`, built as in the
  [live-testing runbook](live-testing.md#deep-lifecycle-across-representative-guests-2809).
- `KDIVE_S3_ENDPOINT_URL` set, before the bring-up, to an object-store address the remote guests
  reach (§3): the install downloads the kernel in the guest. If the provider host runs Docker,
  its `FORWARD` drop policy also needs §7's `DOCKER-USER` rule (#3093).

```bash
sha=$(git rev-parse HEAD)
export KDIVE_FIXTURE_ROOT=$HOME/kfix REMOTE_PROVIDER_SSH=<user>@<provider-host>
export KDIVE_SYSTEMS_TOML=<the stack's systems.toml> KDIVE_S3_ENDPOINT_URL=<guest-reachable URL>
uv run python -m tests.integration.live_stack.tool_cells bindings --remote --candidate "$sha" \
  --out inputs.json --kernel-baseline longterm
export KDIVE_ARTIFACT_DIR=$(mktemp -d)        # one evidence root for both lanes
examples/local-libvirt/demo-up.sh             # default configuration, on a wiped stack
uv run python -m pytest -m live_stack tests/integration/test_run_tool_cells_live.py -k remote-libvirt
examples/local-libvirt/demo-down.sh --wipe --yes
KDIVE_WORKER_DEATH_VERIFIER=docker examples/local-libvirt/demo-up.sh  # recovery configuration
uv run python -m pytest -m live_stack tests/integration/test_run_tool_cells_live.py -k remote-libvirt
uv run python -m tests.integration.live_stack.evidence assemble \
  "$KDIVE_ARTIFACT_DIR/coverage-evidence" --candidate "$sha" --out results.json
uv run python -m scripts.coverage_campaign qualify --inputs inputs.json --results results.json
```

Each configuration records 48 cells: 6 `success`, 38 `rejection`, 2 `unsupported` and 2
`blocked`, and skips the other configuration's 48. `qualify` then qualifies 92 of the 96 and lists
the 4 blocked release cells, so it exits non-zero by design. After an interrupted run, release the leftover allocation as §7
says before the wipe. After the run, `demo-down.sh --wipe --yes` clears the stack. Then check the
provider: `virsh list --all` shows no `kdive-` domain, and the pool holds no `kdive-` overlay
volume.

Last run: candidate `da633d359` (server, worker and reconciler at that SHA in both
configurations; later commits change only this record). The control plane was a disposable
Fedora 44 x86_64 lab guest with SELinux enforcing, with the `longterm` fixture `v6.18.54` built
there. The provider was a separate disposable Rocky Linux 10.2 x86_64 host with SELinux
enforcing, itself a KVM guest whose domains ran with the `kvm` accelerator (nested), prepared
with `site.yml` (a fresh PKI from `playbooks/pki.yml`) and `image.yml` for
`fedora-kdive-remote-base-43` alone. One provider-host step existed only because of an open
defect and is not product coverage: firewalld was installed and enabled before `site.yml`
(#3083). The provider runs no Docker, so §7's `DOCKER-USER` rule (#3093) was not needed; the
guests reached the object store at the control plane's LAN address. Each configuration recorded
its 48 cells on a freshly wiped stack in about ten minutes and skipped the other 48. The
`KDIVE_WORKER_DEATH_VERIFIER=docker` lane proved `recovery`.

`qualify` qualified 88 of the 96 cells: 12 `success` (`runs.install`, `runs.boot` and
`runs.cancel`, both exposures, both configurations) and all 76 `rejection` cells, each record
carrying the provider host as `rocky:10.2` and the guest as `fedora:43`. The eight blocked
functional cells recorded the provider host but no guest or kernel, so `qualify` lists
`input-digest-mismatch` and `input-context-mismatch` beside `missing-prerequisite` for them, and
`deployed-role-missing` for the four release cells, which require the `authority` role. One
`images.publish` call for `remote-libvirt` with a name no image carries, made on the default
stack after its cells, enqueued an `IMAGE_BUILD` job that failed on its first attempt with
`configuration_error`, "provider-specific image build request is not implemented", provider
`remote-libvirt`. No record or artifact carried a host name or address. After each configuration
and after the final `demo-down.sh --wipe --yes`, the provider defined no `kdive-` domain and its
pool held only the base volume.

Last refusal run (#3151): candidate `4b5eb9bd7` (later commits change only this record), on a
Fedora 44 x86_64 host with no provider host. That host had no fixed worker lifecycle, so
`demo-up.sh` could not run there. The stack was `just stack-backends`, the runtime-role
bootstrap and the server process at the candidate. It ran without a worker or reconciler, which
the server-only refusal cells do not require. The run used the default configuration, then the
server restarted with `KDIVE_WORKER_DEATH_VERIFIER=docker` for `recovery`. Bindings came from
plain `bindings` without `--remote`, and `KDIVE_DATABASE_URL` was the migration-owner DSN. All
four x86_64 remote `images.publish` functional cells recorded `unsupported`, and `qualify`
qualified each one. Each record carried the control plane as its host, accelerator `none`, no
guest and only the `server` role. The catalog rows, build-job count and `platform` snapshot of
each fresh image name were unchanged across the call.

### Accepted-operation quiescence proof

The `live_vm_remote` carrier
`tests/integration/test_remote_capture_operation_quiescence_live.py::test_remote_capture_operation_waits_for_fresh_monitor_ordering`
provisions an Enterprise Linux System over HTTP, then uses that System's actual
Resource configuration for native libvirt TLS monitor clients. Export the normal
live-stack environment, server database DSN, and `REMOTE_PROVIDER_SSH` operator
observer destination. With that destination unset the carrier skips, because the native
`live_vm` tier collects it on hosts with no provider host. The staged Enterprise base image,
its guest agent and provider-side Python 3 are required. Guest identity is read through the
existing constrained agent seam; no forwarded guest SSH port is needed. The normal three roles and clean test checkout
must match the candidate commit.

Before running the carrier, record the expected provider host and staged image:

```sh
uv run python -m tests.integration.live_stack.remote_quiescence \
  --candidate "$(git rev-parse HEAD)" --out /tmp/quiescence-bindings.json
uv run python -m pytest \
  tests/integration/test_remote_capture_operation_quiescence_live.py -q
```

The task-owned provider listener binds only loopback, accepts an actual native NBD
request and withholds its handshake. A fresh production absence probe must remain
pending both before and after the submitting client is terminated. Releasing the
peer must allow matching absence evidence; the listener, processes, block node,
System, overlay and allocation are checked for cleanup. The listener has a
60-second total lifetime and closes on controller EOF. No firewall change or
installed external authority is part of this proof.

The cells are `remote-quiescence/remote-libvirt/{x86_64,ppc64le}`. The carrier has one parameter
per cell and skips, without a record, the cell whose architecture is not the provider host's. A ppc64le
provider binds the ppc64le build of `rocky-10-kdive-remote-base`, defined but not yet built or
booted on POWER (#3860). The original fault and resource-limit cells remain required under #3117
and #3118; POWER evidence remains under #2818. This finite ordering observation does not establish
those separate obligations or durable capture finalization.

## 10. Remote resource-boundary cells (#3118)

`tests/integration/test_resource_limits_live.py::test_remote_resource_boundary` has one parameter
per `failure-resource/remote-libvirt/<arch>/*` resource cell, with the parameter ID
`<arch>/<failure>`. Each node collects the cells of both native architectures and skips, without a
record, the cell whose architecture is not the provider host's. A ppc64le provider binds the
ppc64le build of the same base, defined but not yet built or booted on POWER (#3860). They
use the enterprise remote base (`rocky-10-kdive-remote-base`) and the longterm fixture kernel, with
the observer access of section 7 (`REMOTE_PROVIDER_SSH`). Each proves its resource outcome, no
duplicate owned System, domain or volume, a held Allocation and charged capacity throughout, and
cleanup.

- `minimum-cpu-ram` provisions the seeded `small` shape and requires 1 vCPU, 1024 MiB and a
  10 GiB overlay (remote overlays take the base's capacity), then boots the fixture kernel.
- `slow-boot` arms the guest delay unit before the guest agent. A delay inside half the 300 s
  remote boot window must succeed; one past it must end every attempt `boot_timeout`.
- `insufficient-disk` needs the provider host's `default` pool on a test-owned filesystem.
  The fixed workers only use that pool. Before `site.yml`, on a provider host assigned to this
  run alone, create a loop-backed ext4 filesystem (`mkfs.ext4 -m 0`) and set
  `storage_pool_target` to its mount point in the private inventory. On SELinux, label it with
  `semanage fcontext -a -t virt_image_t '<mount>(/.*)?'` and `restorecon -R <mount>`, not a
  `context=` mount option: the image playbook sets per-file labels, which such a mount refuses. Export `RESOURCE_LIMIT_POOL_IMAGE` as the loop's backing
  file. The cell refuses any other pool. It fills the filesystem with one ballast file, expects
  the overlay creation to fail `provisioning_failure`, then removes the ballast and checks the
  pool's volumes are unchanged.

```bash
uv run python -m tests.integration.live_stack.resource_limits bindings --remote \
  --candidate "$(git rev-parse HEAD)" --out inputs.json
uv run python -m pytest -m live_stack tests/integration/test_resource_limits_live.py \
  -k test_remote_resource_boundary
```

Last run: candidate `3a0081d02`, an openSUSE Leap 16 x86_64 provider host (KVM) behind a Rocky
10.2 control plane, with the bounded default pool on an 8 GiB loop filesystem. All three cells
qualified. `slow-boot` measured a 16 s baseline boot; a 75 s delay reached ready, and a 420 s
delay ended all three attempts `boot_timeout`, each retry waiting out the still-booting guest
before its baseline read. `insufficient-disk` left 60 KiB available; the worker logged the
overlay-create refusal and the job failed `provisioning_failure` with no partial volume.

## 11. Remote orchestration-fault cells (#3117)

`tests/integration/test_orchestration_faults_live.py::test_remote_orchestration_fault` has one
parameter for each `failure-resource/remote-libvirt/<arch>/*` orchestration cell, with the
parameter ID `<arch>/<failure>`. Each node collects the cells of both native architectures and
skips, without a record, the cell whose architecture is not the provider host's. A ppc64le provider binds
the ppc64le build of the enterprise base, defined but not yet built or booted on POWER (#3860). The cells run the same faults as the [local
cells](live-testing.md#local-orchestration-fault-cells-3117) against the enterprise remote base,
with the observer access of section 7 (`REMOTE_PROVIDER_SSH`):

- a worker pause;
- a lost provision response;
- a Postgres outage.

The fault window is the 180 s guest-agent wait of the remote provision. The worker, Postgres
and the preconditions are on the control-plane host; domains and volumes are checked on the
provider host.

```bash
uv run python -m tests.integration.live_stack.resource_limits bindings --remote \
  --failures orchestration --candidate "$(git rev-parse HEAD)" --out inputs.json
uv run python -m pytest -m live_stack tests/integration/test_orchestration_faults_live.py \
  -k test_remote_orchestration_fault
```

After the run, the provider host must define no `kdive-` domain the run added, and its pool must
hold the same volumes as before.

## 12. Remote power, snapshot and control tool cells (#3116)

`tests/integration/test_power_snapshot_tool_cells_live.py::test_power_snapshot_tool_cell` and
`tests/integration/test_control_tool_cells_live.py::test_control_tool_cell` also carry the 160
x86_64 remote-libvirt cells of `control.power`, `systems.snapshot`, `systems.restore`,
`systems.list_snapshots`, `systems.delete_snapshot`, `control.capture_traffic`,
`control.diagnostic_sysrq` and `control.watch_for_crash`: two configurations, two exposures, one
functional and four rejection cells each. Remote-libvirt supports every gated capability, so no
capability cell exists ([ADR-0722](../../adr/0722-tool-cell-exposure-configuration-and-rejection-evidence.md),
2026-10-13). Their parameter ids contain `remote-libvirt`, so `-k remote-libvirt` selects them.
The bodies and rejection boundaries are the local cells' of the
[live-testing runbook](live-testing.md), on §8's remote lane; the
[design](../../workflow/specs/2026-10-20-remote-power-snapshot-control-cells-design.md) lists
what differs:

- Every functional cell provisions `fedora-kdive-remote-base-43`, installs and boots the
  `longterm` fixture in the guest (the installed kernel is the digest of the guest's
  `/boot/vmlinuz-<release>`), then runs its tool's sequence.
- Domain state, native checkpoints, the QMP capture-filter list and domain definedness are read
  on the provider host through §7's observer. The QMP read is a monitor command, so the observer
  account needs read-write libvirt access, not a read-only connection.
- A remote capture writes `kdive-pcap-<system>-<job>.pcap` into the provider's pcap pool;
  the cell owns that volume and the cleanup proves it absent. The cell derives the name from the
  job id the way the capturer does and never sees the volume present, so a capturer that named
  it differently would pass that check vacuously: the provider check after the run is the
  backstop. The synthetic flow goes to the
  guest's libvirt-network default gateway, the NIC a remote capture taps; the user-mode SSH NIC
  is not captured.
- Disk-only snapshots and their restore may create overlay volumes beside the System's overlay;
  the cell owns each one it sees in the domain XML.
- Power and snapshot rejection cells aim at §8's remote System target. Control rejection cells
  aim at one torn-down remote System per stack whose Run booted the fixture; its protected state
  is the project's rows, the jobs naming the System or Run and the domain's definedness on the
  provider host.

Prerequisites are §9's: §8's lane, a verified `longterm` fixture under `KDIVE_FIXTURE_ROOT`,
and `KDIVE_S3_ENDPOINT_URL` set to an object-store address the remote guests reach (§3), with
§7's `DOCKER-USER` rule if the provider host runs Docker.

```bash
sha=$(git rev-parse HEAD)
export KDIVE_FIXTURE_ROOT=$HOME/kfix REMOTE_PROVIDER_SSH=<user>@<provider-host>
export KDIVE_SYSTEMS_TOML=<the stack's systems.toml> KDIVE_S3_ENDPOINT_URL=<guest-reachable URL>
uv run python -m tests.integration.live_stack.tool_cells bindings --remote --candidate "$sha" \
  --out inputs.json --kernel-baseline longterm
export KDIVE_ARTIFACT_DIR=$(mktemp -d)        # one evidence root for both lanes
examples/local-libvirt/demo-up.sh             # default configuration, on a wiped stack
uv run python -m pytest -m live_stack -k remote-libvirt \
  tests/integration/test_power_snapshot_tool_cells_live.py \
  tests/integration/test_control_tool_cells_live.py
examples/local-libvirt/demo-down.sh --wipe --yes
KDIVE_WORKER_DEATH_VERIFIER=docker examples/local-libvirt/demo-up.sh  # recovery configuration
uv run python -m pytest -m live_stack -k remote-libvirt \
  tests/integration/test_power_snapshot_tool_cells_live.py \
  tests/integration/test_control_tool_cells_live.py
uv run python -m tests.integration.live_stack.evidence assemble \
  "$KDIVE_ARTIFACT_DIR/coverage-evidence" --candidate "$sha" --out results.json
uv run python -m scripts.coverage_campaign qualify --inputs inputs.json --results results.json
```

Each configuration records 80 cells, 16 functional and 64 rejection, and skips the other
configuration's 80. A remote disk-only revert, memory-snapshot or pcap fetch-back failure is a
failing cell, not a skipped one. After the run, `demo-down.sh --wipe --yes` clears the stack.
Then check the provider: `virsh list --all` shows no `kdive-` domain, the storage pool holds no
`kdive-` overlay or snapshot overlay, and the `kdive-pcap` pool holds no `kdive-pcap-` volume.

Last run: candidate `88b339b16` (server, worker and reconciler at that SHA in both configurations;
later commits change only this record). The control plane was a disposable Fedora 44 x86_64 lab
guest with the verified `longterm` fixture (6.18.54). The provider was a separate disposable Rocky
Linux 10.2 x86_64 host, itself a KVM guest whose domains ran with the `kvm` accelerator (nested),
prepared with `site.yml` (a fresh PKI from `playbooks/pki.yml`), firewalld enabled (#3083) and §7's
`DOCKER-USER` rule. Its staged `fedora-kdive-remote-base-43` predated the ADR-0721 return route, so
`site.yml` kept it: every System then refused SSH through its forward and every functional cell
failed `authorize_ssh_key`. A first attempt of the default configuration stopped there after 22
failing cells and is not coverage. `image.yml -e force_image_rebuild=true` rebuilt the base, and
the image then carried the return route. One attempt per configuration followed, on one deployment:
the default configuration, a plain `demo-down.sh`, then `KDIVE_WORKER_DEATH_VERIFIER=docker`
(`recovery`). Each recorded its 80 cells in about 40 minutes and skipped the other 80.

`qualify` qualified 152 of the 160 cells: 24 `success` and all 128 `rejection`, each record
carrying the provider host as `rocky:10.2` and the guest as `fedora:43`. All 20 power and snapshot
functional cells passed (power, snapshot, running, paused and disk-only restore, list, delete), and
so did the 4 crash-watch functional cells. The 8 others recorded `failure` and are not coverage:

- the 4 `control.capture_traffic` functional cells (both configurations, both exposures): the
  capture job fails `infrastructure_failure` with `provider_execution_failed`, exception type
  `AttributeError`, and produces no pcap (#3294);
- the 4 `control.diagnostic_sysrq` functional cells: the job fails `configuration_error`,
  "no console output after SysRq injection" (#3295).

No record or artifact carried a host name or address. After the run, `demo-down.sh --wipe --yes`
cleared the stack, the provider defined no `kdive-` domain and its pool held only the base volumes.

A later run of the 2 default-configuration `control.capture_traffic` functional cells, at candidate
`89067afb1` (#3294) on the same kind of hosts with the base image rebuilt, no longer failed with an
`AttributeError`. Both failed `control_failure` with `capture_filter_rejected` on `object_add`:
QEMU refuses the `filter-dump` with "Vhost is not supported", because libvirt enables vhost-net on
the provider NIC that the capture taps. With vhost disabled by hand, QEMU then could not create the
pcap in the storage pool (SELinux enforcing): "Permission denied". Both are #3316's, which owns
these cells' success; the recovery configuration was not run.

## 13. Remote GDB debug tool cells (#3113)

`tests/integration/test_debug_tool_cells_live.py::test_debug_tool_cell` also carries the 480
x86_64 remote-libvirt cells of the 23 `debug.*` tools. Each tool has functional, authentication,
authorization, project-isolation and validation cells in both configurations and both exposures,
and `debug.start_session` has a `gdbstub` and a `drgn-live` variant. Their parameter ids contain
`remote-libvirt`, so `-k remote-libvirt` selects them. The bodies, ground truth and rejection
boundaries are the local cells' of the
[live-testing runbook](live-testing.md#gdb-debug-tool-cells-2813), on §8's remote lane; the
[design](../../workflow/specs/2026-10-20-remote-debug-tool-cells-design.md) lists what differs:

- Every functional cell provisions `fedora-kdive-remote-base-43` and installs and boots the
  `longterm` fixture in the guest. Remote-libvirt gives every System a gdbstub and pins
  `nokaslr`, so the guest's `vfs_read` must equal the fixture's `System.map`.
- After the body, the cell checks the gdb connection to the domain's `-gdb tcp:<addr>:<port>`
  endpoint. It counts ESTABLISHED sockets on the provider host (`ss` over
  `REMOTE_PROVIDER_SSH`) and on the control plane, whose MCP server holds the gdb session. Both
  counts must reach 0, and every session row of the Run must read `detached`. A fresh attach must
  then show one socket at each end, and none after it ends, so an observer that cannot see the
  connection fails the cell. Run the tests on the control-plane host.
- The `drgn-live` start cells require the installed DWARF and verify the guest's release.
- Rejection cells aim at one torn-down remote System per stack whose Run booted the fixture and
  whose gdbstub session ended. That target proves its own connection released the same way. Its
  protected state is the project's rows, the jobs naming the System or Run, and the domain's
  definedness on the provider host.

Prerequisites are §9's, plus §2's gdbstub ACL admitting the control plane to `gdbstub_range`.

```bash
sha=$(git rev-parse HEAD)
export KDIVE_FIXTURE_ROOT=$HOME/kfix REMOTE_PROVIDER_SSH=<user>@<provider-host>
export KDIVE_SYSTEMS_TOML=<the stack's systems.toml> KDIVE_S3_ENDPOINT_URL=<guest-reachable URL>
uv run python -m tests.integration.live_stack.tool_cells bindings --remote --candidate "$sha" \
  --out inputs.json --kernel-baseline longterm
export KDIVE_ARTIFACT_DIR=$(mktemp -d)        # one evidence root for both lanes
examples/local-libvirt/demo-up.sh             # default configuration, on a wiped stack
uv run python -m pytest -m live_stack -k remote-libvirt tests/integration/test_debug_tool_cells_live.py
examples/local-libvirt/demo-down.sh --wipe --yes
KDIVE_WORKER_DEATH_VERIFIER=docker examples/local-libvirt/demo-up.sh  # recovery configuration
uv run python -m pytest -m live_stack -k remote-libvirt tests/integration/test_debug_tool_cells_live.py
uv run python -m tests.integration.live_stack.evidence assemble \
  "$KDIVE_ARTIFACT_DIR/coverage-evidence" --candidate "$sha" --out results.json
uv run python -m scripts.coverage_campaign qualify --inputs inputs.json --results results.json
```

Each configuration records 240 cells, 48 functional and 192 rejection, and skips the other
configuration's 240. Expect 48 functional successes per configuration. After the run, `demo-down.sh --wipe --yes` clears the stack.
Then check the provider: `virsh list --all` shows no `kdive-` domain, and the pool holds no
`kdive-` overlay.

Last run (the 21-tool set, 440 cells, before #3690): candidate `43aa59e96` (server, worker and
reconciler at that SHA in both configurations; later commits change only this record). The control
plane was a disposable Fedora 44 x86_64 lab guest with the verified `longterm` fixture (6.18.54).
The provider was a separate disposable Rocky Linux 10.2 x86_64 host, itself a KVM guest whose
domains ran with the `kvm` accelerator (nested). It was prepared with `site.yml` (a fresh PKI from
`playbooks/pki.yml`), §7's `DOCKER-USER` rule, and `image.yml -e force_image_rebuild=true`, so the
staged `fedora-kdive-remote-base-43` carried the ADR-0721 return route. One attempt per
configuration ran: the default configuration, `demo-down.sh --wipe --yes`, then
`KDIVE_WORKER_DEATH_VERIFIER=docker` (`recovery`). Each recorded its 220 cells in about 95 minutes
and skipped the other 220.

`qualify` qualified 436 of the 440 cells: 84 `success` and all 352 `rejection`, each record
carrying the provider host as `rocky:10.2` and the guest as `fedora:43`. Every `success` record
carries the transport proof: no socket at either end after the body, one at each end for the
calibration attach, and no open session row. Both rejection targets carried the same proof. The
4 `drgn-live` start cells recorded `blocked` on `debuginfo_unloadable` (#3124) after the
fixture boot, so `qualify` lists them as `missing-prerequisite`. No record or artifact carried
a host name or address. After the run, `demo-down.sh --wipe --yes` cleared the stack, the
provider defined no `kdive-` domain, and its pool held only the base volumes.

A rerun at the #3690 candidate `c80461bb0` (server, worker and reconciler at that SHA in both
configurations; later commits change only this record) ran all 480 cells, 240 per configuration
(48 functional and 192 rejection). The control plane was a disposable Fedora 44 x86_64 lab guest
with SELinux enforcing and the `longterm` fixture (6.18.54) built on it. The provider was a
separate disposable Rocky Linux 10.2 x86_64 KVM guest whose domains ran with the `kvm` accelerator
(nested), prepared with a fresh PKI, `site.yml` and `image.yml -e force_image_rebuild=true`. One
attempt per configuration ran, with `demo-down.sh --wipe --yes` between them: each recorded 46
`success` and 2 `blocked` cells (the `drgn-live` starts, #3124), no `failure`, in about 105
minutes, and skipped the other 240. A first run of the 20 `debug.list_threads` and
`debug.select_thread` cells of the default configuration passed 20 of 20 in eleven minutes.
`qualify` qualified 476 of the 480: 92 `success` and 384 rejection, among them all 40 of the
`debug.list_threads` and `debug.select_thread` cells (8 `success`, 32 rejection). The 4
`drgn-live` start cells are `blocked` on `debuginfo_unloadable`, which `qualify` lists as
`missing-prerequisite`. The `select_thread` functional records show two vCPUs listed, the other
CPU selected, the clear and the refusal of an unlisted id on both exposures, so #3691's echo and
clear contract held through the remote gdbstub. Every record carries the provider host as
`rocky:10.2` and the guest as `fedora:43`. After the run the provider defined no `kdive-` domain
and its pool held only the base volumes. Two provider-host steps were environmental and are not
product coverage: `site.yml` stops at its Docker forwarding preflight until the §7 `DOCKER-USER`
rules exist, and `image.yml` needs a `virt-builder` repository index, so a provider host that
cannot reach `archive.libguestfs.org` must drop that repository from `/etc/virt-builder/repos.d/`
first.

## 14. Remote capture and introspection tool cells (#3114)

`tests/integration/test_capture_tool_cells_live.py::test_capture_tool_cell` also carries the 180
x86_64 remote-libvirt cells of `control.force_crash`, `vmcore.fetch`, `introspect.from_vmcore`,
`introspect.run`, `introspect.script` and `postmortem.crash`. That is 28 functional, 8
unsupported and 144 rejection cells over two configurations and two exposures; `-k remote-libvirt`
selects them. The bodies and rejection boundaries are the local cells' of the
[live-testing runbook](live-testing.md), on the remote lane of "Remote System tool cells (#3080)".
The [design](../../workflow/specs/2026-10-20-remote-capture-tool-cells-design.md) lists what
differs:

- The crash options edit the profile's `remote-libvirt` section: `kdump` reserves `crashkernel`,
  `host_dump` sets `host_dump: true`, and every crashing cell opts into `force_crash`.
- `vmcore.fetch` with `console` or `gdbstub` produces no core, so those 8 cells are `unsupported`
  ([ADR-0722](../../adr/0722-tool-cell-exposure-configuration-and-rejection-evidence.md),
  2026-10-20). Each crashes its own fixture System and proves the handler's refusal through the
  cell's exposure: `configuration_error`, "method does not produce a vmcore", no job, and the
  System still `crashed`.
- A remote `host_dump` capture owns `kdive-host-dump-<system>.kdump` in the provider's pool before
  the capture starts, and proves it absent right after the capture and again after release.
- The `introspect.run` and `introspect.script` functional cells install the uploaded DWARF
  and require guest symbol resolution.
- Rejection cells aim at one torn-down remote fixture System per stack, whose Run opened and ended a
  drgn-live session. Its protected state is the project's rows, the jobs naming the System or Run
  and the domain's definedness on the provider host.

Prerequisites are those of "Remote power, snapshot and control tool cells (#3116)". In addition,
`control.force_crash` reads the panic from the serial console. The image role writes the serial
GRUB console into `fedora-kdive-remote-base-43` only since #3236, and it skips a base that is
already staged. Rebuild an older one with `deploy/ansible/playbooks/image.yml -e
force_image_rebuild=true`.

```bash
sha=$(git rev-parse HEAD)
export KDIVE_FIXTURE_ROOT=$HOME/kfix REMOTE_PROVIDER_SSH=<user>@<provider-host>
export KDIVE_SYSTEMS_TOML=<the stack's systems.toml> KDIVE_S3_ENDPOINT_URL=<guest-reachable URL>
uv run python -m tests.integration.live_stack.tool_cells bindings --remote --candidate "$sha" \
  --out inputs.json --kernel-baseline longterm
export KDIVE_ARTIFACT_DIR=$(mktemp -d)        # one evidence root for both lanes
examples/local-libvirt/demo-up.sh             # default configuration, on a wiped stack
uv run python -m pytest -m live_stack -k remote-libvirt \
  tests/integration/test_capture_tool_cells_live.py
examples/local-libvirt/demo-down.sh --wipe --yes
KDIVE_WORKER_DEATH_VERIFIER=docker examples/local-libvirt/demo-up.sh  # recovery configuration
uv run python -m pytest -m live_stack -k remote-libvirt \
  tests/integration/test_capture_tool_cells_live.py
uv run python -m tests.integration.live_stack.evidence assemble \
  "$KDIVE_ARTIFACT_DIR/coverage-evidence" --candidate "$sha" --out results.json
uv run python -m scripts.coverage_campaign qualify --inputs inputs.json --results results.json
```

Each configuration records 90 cells and skips the other configuration's 90. Expect 18 successes and four unsupported System cells per configuration.
After the run, `demo-down.sh --wipe --yes` clears the stack. Then check the provider:
`virsh list --all` shows no `kdive-` domain, and the pool holds no `kdive-` overlay or
`kdive-host-dump-` volume.

Deploy a new candidate with `deploy.sh` or its full equivalent: `uv sync --locked --group live` in
the checkout and `just prepare-local-libvirt-host`, then rebuild the bootstrap manifest. A bare
`uv sync --locked` drops `drgn`, and the worker lifecycle venv keeps the previous build while
`/readyz` already reports the new commit. Check that both venvs import `drgn` before a run.

Last run: candidate `350d3ae2b` (server, worker and reconciler at that SHA in both configurations;
later commits change only this record and merge `main`). The control plane was a disposable
Fedora 44 x86_64 lab guest with the verified `longterm` fixture (6.18.54). The provider was a
separate disposable Rocky Linux 10.2 x86_64 host, itself a KVM guest whose domains ran with the
`kvm` accelerator (nested). It was prepared with `site.yml` (a fresh PKI from `playbooks/pki.yml`),
§7's `DOCKER-USER` rule, and `image.yml -e force_image_rebuild=true`, so the staged
`fedora-kdive-remote-base-43` carried the ADR-0721 return route and the serial console. The
default configuration's first attempt was stopped and is not coverage: a bare `uv sync` had left
the stack without `drgn` and the worker on the previous build. Its second attempt and one
`recovery` attempt each recorded 90 cells in about 36 minutes.

`qualify` qualified 172 of the 180 cells: 20 `success`, all 144 `rejection` and 8 `unsupported`,
each record carrying the provider host as `rocky:10.2` and the guest as `fedora:43`. The
`success` cells are both exposures and configurations of `control.force_crash` (console panic or
crash-kernel boot), `introspect.from_vmcore`, `postmortem.crash`, and `vmcore.fetch` with
`host_dump` and `kdump`. The `unsupported` cells are the `console` and `gdbstub` refusals. The 8
`introspect.run` and `introspect.script` cells recorded `blocked` on #3124. No record or artifact
carried a host name or address. After the run, `demo-down.sh --wipe --yes` cleared the stack, the
provider defined no `kdive-` domain, and its pool held only the base volumes.

## 15. Remote authority vmlinux staging (#3512)

The existing `tests/integration/test_authority_vmlinux_live.py` selects x86_64 or ppc64le from
the configured remote authority's observed host architecture. The unfiltered invocation remains:

```bash
uv run python -m pytest -m live_stack -s tests/integration/test_authority_vmlinux_live.py
```

Configure the [installed remote authority lane](live-testing.md#remote-authority-branch-3209),
including `KDIVE_LIVE_VM_REMOTE_AUTHORITY_CONFIG`, `KDIVE_SYSTEMS_TOML` and
`KDIVE_DATABASE_URL="$KDIVE_HARNESS_DATABASE_URL"`. Set `KDIVE_KERNEL_SRC` to a complete matching
kernel tree with boot image, config, modules and unstripped DWARF `vmlinux`; its filesystem
support must match the registered guest root (including `CONFIG_BTRFS_FS` for btrfs).
On a foreign controller, set `KDIVE_PPC64LE_BUNDLE` to a native POWER-produced directory holding
`kernel.tar.gz` and gzip `initrd.img`, built with `combined_kernel_tar` and `spine_initrd` in
`tests.integration.live_stack.spine`. Copy the matching `.config`, unstripped `vmlinux` and
`include/config/kernel.release` to the controller's `KDIVE_KERNEL_SRC`; the bundle supplies the
boot image and modules. Its boot GNU build ID and module release must match that tree. Leave
the bundle variable unset only when generating the artifacts on a matching native controller.
For a Debian authority image build, the prerequisite role selects the installed running
`vmlinuz-<release>` or `vmlinux-<release>` kernel. When the privileged direct libguestfs backend
has been verified to provide network access under the existing host confinement, run the image
playbook with `--skip-tags guest_image_prereqs_passt_relax` to preserve that policy. This skips
only the existing global userns/passt relaxations; kernel and dependency preparation still run.
The default role retains those blanket workarounds for other deployments. Record which
selection and network proof were used.

The guest needs drgn and a working guest agent. Authority and control-plane revisions must match
the candidate. The frame rechecks architecture before allocation and owns lifecycle cleanup.

The module appliance is a separately pinned immutable image: rebuild and install its fresh
manifest after changing the producer, then verify the installed kernel/initramfs digests as
well as both runtime revisions. Its repeated fixed `phase=accepted` advisory is throttled to
five appliance-monotonic seconds while work completes or the bounded depmod child remains alive;
it is not a durable phase or install proof. The 30-second console idle and 300-second invocation
caps remain in force; depmod's per-child 300-second deadline cannot extend the invocation.
A missing advisory or a blocked syscall can still produce an incomplete attempt. Preserve the
failed job/checkpoint and use existing recovery/teardown rather than counting operator cleanup
or a diagnostic image as a successful carrier.

The proof checks the uploaded SHA-256 at `/lib/modules/<release>/vmlinux`, real default-search
`drgn -k` resolution of `init_uts_ns`, restored absence after release and baseline boot, and
unchanged authority inventory/capacity. Native ppc64le completion requires an observed POWER
KVM-HV run; mocked boundary tests, a skipped lane or TCG do not establish it. Record the exact
candidate, accelerator, kernel/config provenance, observations and cleanup. The
[dated native proof](../../workflow/proofs/2026-11-04-remote-ppc-vmlinux-3512.md) records a pass at
`7be2770516a81684ae5325179e54efbadae59361`; it does not claim a hardware rerun of later heads.

## SUSE native image proof

On untouched first boot, record the completed JeOS marker, skipped wizard units,
stock SSH key-generation journal, hostkey metadata and actual listener before
authorizing SSH. Manual keygen, daemon restart or timeout changes cannot supply
this proof. Preserve prior failed firstboot evidence when rebuilding.

Build `opensuse-leap-15.6-kdive-remote-base` through the image playbook and retain
its source checksum, final image/package identity and installed helper hashes.
Deploy matching server/worker/reconciler source before running the SUSE parameters
of `tests/integration/test_remote_deep_lifecycle_live.py`. Both longterm and stable
cells require actual installed-kernel, module, boot and cleanup evidence.

The Leap image retains Wicked. Its adapter creates encoded per-device hardware-class
policies with native busctl createPolicy and verifies persistence before enable.
Prove owned replay and same-name foreign-policy refusal without changing that policy;
CLI success never proves acquisition. For a newly created test Ethernet fixture,
register its owned native policy before activation. Before qualification, observe clean first-boot
DHCP on both NICs, native generic batch processing, lease renewal/replacement and
removal/reactivation, then native daemon restart and guest reboot. Confirm table2291
source routing, preservation of primary/static routes, authenticated forwarded SSH
and primary egress after these transitions. Do not infer traffic from a successful
updater exit or Wicked's ready state; adapter failures are logged but are not a
native readiness barrier. Use only an owned disposable guest for negative/lease
replacement probes, and restore/clean its exact objects before qualification.
A missing prerequisite or failed arm remains unmet evidence under #3082.
