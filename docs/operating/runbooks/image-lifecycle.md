# Image and rootfs lifecycle

Build and publish base images, register project-private uploads, and manage image retention.
Kernel compilation and packaging have a separate owner: the
[external-build guide](../external-build-upload.md).

## Build a local rootfs

`build-fs` drives `LocalLibvirtRootfsBuildPlane` directly (the Python successor to the deleted
bash rootfs builder): it customizes a base image (sshd + the kdive-managed authorized key + the
`kdive-ready` serial-readiness unit + the guest packages), repacks to a no-partition-table
whole-disk ext4 qcow2, normalizes fstab/crypttab/guest-SELinux, and records the pinned inputs as
provenance. On success it prints exactly one line to **stdout** — the `KDIVE_GUEST_IMAGE` wiring
for the live spine — while the human summary (the destination path and the `sha256:` content
digest) goes to **stderr** (the logger). Only use the printed export after the command succeeds.

> **How the packages get installed (ADR-0345, #1147, #1167).** `build-fs` never runs the guest's
> `dnf`/`apt-get` inside the host-arch libguestfs appliance — it repacks + normalizes the base
> first, injects the family customization as a one-shot firstboot unit (file-level, arch-safe),
> then **boots the image once** (KVM natively, TCG for a foreign arch such as ppc64le on an x86_64
> host) so the guest self-installs its packages with its own package manager (`dnf` on the `rhel`
> family, a non-interactive `apt-get` after an `apt-get update` on the `debian` family, and
> non-interactive `zypper` after a metadata refresh on the `suse` family), and seals the result.
> This makes foreign-arch image builds possible and removes the build host's dependency on the
> libguestfs appliance network (`passt`). A build boot needs guest network egress for the package
> fetch; a failed in-guest install surfaces the guest's error via the console tail rather than a
> silent timeout.
>
> The boot path extracts the base's baseline kernel with the libguestfs **Python binding**, so
> `build-fs` needs `import guestfs` to work from the venv it runs in — for every family, not only
> the kdump capture path that first required it. Follow the [cross-platform prerequisites](../../development/cross-platform.md)
> for the invoking interpreter; a missing binding
> fails the build with `missing_dependency` before the boot starts.

> **Building a foreign-arch image is slower (TCG).** When the target arch is not the build
> host's arch (e.g. a `ppc64le` image on an `x86_64` host), the customization boot runs under
> QEMU TCG emulation instead of KVM — slower than native execution. The host needs the foreign arch's QEMU
> system emulator installed (`qemu-system-ppc` on Fedora/Debian, `qemu-ppc` on openSUSE; see the
> [cross-architecture guests](../platform-support.md#cross-architecture-guests) table for every distro).
> The completion poll waits `KDIVE_LIBVIRT_CUSTOMIZATION_BOOT_WINDOW_S` (default `1800`, the
> native-KVM base) scaled by `KDIVE_LIBVIRT_TCG_DEADLINE_MULTIPLIER` (default `10.0`) for a TCG
> build, so raise the window if a large foreign-arch package set does not finish in time.

> **Agent-selectable disk requires a rebuilt image (ADR-0312, #985).** An `allocations.request`
> may size the guest disk via `disk_gb` (a custom triple or the `debug` shape). The platform grows
> the per-System overlay to that size at provision, and cloud-init's `resize_rootfs` grows the
> guest filesystem to fill it on first boot. That growth only happens on an image built with
> `resize_rootfs` enabled — **rebuild each rootfs with `build-fs` to gain it**. The build
> self-check refuses an image whose baked cloud-init drop-in has `resize_rootfs` off, so a freshly
> built image always has it; an older on-disk image grows its virtual disk but leaves the extra
> space unformatted until rebuilt. The per-request disk ceiling is derived live from the free
> capacity of `/var/lib/kdive/rootfs` (no operator env); a request over it is a
> `configuration_error`. remote-libvirt and fault-inject do not size disk this way and are not
> bounded.

Flags that shape the build:

- `--image NAME` is required. It selects a row from
  `fixtures/local-libvirt/rootfs_catalog.toml`, which owns the image name, distro, release,
  architecture, kind, family customizer, and pinned base source.
- `fedora-kdive-ready-44` is a debug rootfs. `fedora-kdive-build-44` is the
  cataloged build-host toolchain image. Add new images to the catalog rather than passing
  ad hoc distro/release flags.
- `--workspace DIR` (default `/var/lib/kdive/build/images`) is where the build stages and
  publishes the qcow2. Point it at a **user-writable** path to build first-run without a
  privileged `mkdir` of the root-owned default. A missing/un-writable workspace fails with an
  actionable message (the directory and a suggested `install -d` command), not a traceback.

```bash
python -m kdive build-fs \
  --image fedora-kdive-ready-44 \
  --workspace ~/.local/share/kdive/build/images \
  --package drgn --package kexec-tools --package makedumpfile
```

Build a build-host toolchain image instead:

```bash
python -m kdive build-fs \
  --image fedora-kdive-build-44 \
  --workspace ~/.local/share/kdive/build/images \
  --dest /var/lib/kdive/rootfs/local/fedora-kdive-build-44.qcow2
```

Build the two cataloged openSUSE debug images independently:

```bash
python -m kdive build-fs \
  --image opensuse-tumbleweed-kdive-ready \
  --workspace ~/.local/share/kdive/build/images \
  --dest /var/lib/kdive/rootfs/local/opensuse-tumbleweed-kdive-ready.qcow2

python -m kdive build-fs \
  --image opensuse-leap-kdive-ready-15.6 \
  --workspace ~/.local/share/kdive/build/images \
  --dest /var/lib/kdive/rootfs/local/opensuse-leap-kdive-ready-15.6.qcow2
```

These are x86_64 debug images, not build-host images. Tumbleweed installs the distribution's drgn
package; Leap 15.6 has no distribution drgn package and records that reviewed absence explicitly.
Both install their distribution-native makedumpfile, whose cataloged versions report the v7.0
kernel as outside filtered-kdump support. Use `images.describe` for the target-relative signal
rather than treating package installation as capture support.

After a successful build, copy the printed `export KDIVE_GUEST_IMAGE=...` line into the shell
that will run the live proof. Do not evaluate an unchecked command substitution: a failed build
could leave a previous image selected.

Record the printed `sha256:` digest — it is the image identity (a rootfs image has no kernel
`build_id`). For the default root-owned `--dest` an OS admin pre-creates the output directory once
and makes it writable by the build user; the per-build write and the final `chmod 0644` are
unprivileged. Under SELinux the output file also needs the `virt_image_t` label so the `qemu` user
can read it under `qemu:///system` (a host-side file label, independent of the guest-internal
SELinux the plane disables).

For worker-driven local publication, host preparation creates `/var/lib/kdive/build/images`
with the existing operator/shared-provider-group ownership and mode `2770`, and labels that
exact subtree `svirt_image_t` on enforcing SELinux hosts. The build handoff grants group
traversal on owned directories, group read on regular files, and group write only on the staged
customization disk. It preserves existing bits, owners/groups and the system-daemon access
path. The published qcow2 retains the disk's group-write bit after atomic rename; provider-group
members are cooperating principals, not isolated tenants ([ADR-0764](../../adr/0764-local-image-build-workspace-access.md)).

A custom workspace needs the same shared-group ancestry and confinement prerequisites supplied
by its operator. The runtime neither repairs ancestors nor changes service umasks or SELinux
enforcement. Symlinks, multiply linked regular files, foreign-owned nodes and other nonregular
nodes fail before customization boot; investigate the reported path rather than applying a
recursive permission rewrite.

Host preparation also owns `/var/lib/kdive/rootfs-cache` with the configured operator,
provider group and mode `2770`, using the same `svirt_image_t` policy
([ADR-0765](../../adr/0765-local-published-rootfs-cache-access.md)). This cache is persistent:
System overlays can reference its files after publication, so do not remove it as build cleanup.
Provider-group peers can replace entries; this policy does not provide hostile-peer isolation.

Before preparing a populated legacy cache, quiesce dependent Systems and inspect the exact root
and entries. Reconcile unexpected or symlinked roots first. The role converges only the root's
owner/group/mode; its existing label task preserves customizable security categories. An owner
or administrator may repair an individually inspected entry's necessary group/read access while
quiesced, preserving other bits, ownership and contents. Do not recursively chmod/chown the tree
or delete backing files. File modes, worker umask and cache-hit validation remain unchanged.

## Refresh a pruned cloud-image source

Versioned URLs can disappear from rolling vendor storage. A download failure does not justify
switching a row to an unchecked `latest` URL or disabling its SHA-256 check. Refresh the
selected row in `fixtures/local-libvirt/rootfs_catalog.toml`:

1. Find a versioned replacement for the same distribution, release and architecture in the
   vendor index: [CentOS Stream 9](https://cloud.centos.org/centos/9-stream/x86_64/images/),
   [CentOS Stream 10](https://cloud.centos.org/centos/10-stream/x86_64/images/), or
   [Tumbleweed appliances](https://download.opensuse.org/tumbleweed/appliances/).
   Tumbleweed's snapshot also determines the row's `version`; CentOS keeps its major release.
   The CentOS server answers HTTP 502, not 404, for a file that it removed, so compare the pinned
   filename with the index before you treat a 502 as an outage. The index listing suggests that the
   server keeps about one image for each older month and every image of the last weeks. The vendor
   does not promise this. Select the newest date of an older month, because the server seems to
   remove most of the recent dates later.
   Rocky keeps each point release in a versioned archive at
   `https://dl.rockylinux.org/vault/rocky/<point release>/images/<arch>/`, while
   `https://dl.rockylinux.org/pub/rocky/<major>/images/<arch>/` holds only the newest point
   release. A Rocky row pinned to a point release uses the archive URL.
2. Download that exact image and its vendor checksum metadata into an owned build workspace.
   CentOS publishes a `.SHA256SUM` sidecar with `SHA256 (filename) = digest`; Tumbleweed
   publishes `.sha256` with `digest  filename`. Match the checksum entry to the exact basename.
   Compute `sha256sum IMAGE` and compare the full digest before changing the catalog. Stop on
   a missing checksum, download failure or mismatch; rediscover the candidate if it was pruned
   during verification. Preserve the vendor URL, checksum record and downloaded byte digest.
   When the vendor moved the identical file to a versioned archive, fetch the `.CHECKSUM`
   file beside the archived image. If its SHA-256 entry for the exact basename equals the
   row's existing pin, change only the URL and keep the pin. Rocky's `.CHECKSUM` file uses
   the `SHA256 (filename) = digest` form.
3. Update the selected row's exact URL and SHA-256, and its snapshot version where applicable.
   Keep unrelated rows unchanged, including other architectures: an x86_64 download does not
   verify a ppc64le source. Build with the catalog's default package set; do not copy the
   Fedora example's `--package` overrides into another distribution. For example:

   ```bash
   python -m kdive build-fs \
     --image centos-stream-kdive-ready-9 \
     --workspace ~/.local/share/kdive/build/images \
     --dest ~/.local/share/kdive/build/images/centos-stream-kdive-ready-9.qcow2
   ```

   For another row, change both the image name and destination basename. The acquisition path
   independently verifies the catalog checksum again.
4. After a successful build, inspect the emitted provenance sidecar and the guest's installed
   package inventory. Check the recorded `makedumpfile_version` and `drgn_version` against the
   executable version markers produced by customization. Update the row's package annotations
   and corresponding curated expectations in `tests/images/test_rootfs_catalog.py` from those
   observations. Missing packages or incomplete version evidence require investigation.
5. Run the built-image verification below and the affected image-smoke parameters in the
   [live-testing guide](live-testing.md). Record candidate/deployed revisions, source and output
   digests, guest OS/architecture, accelerator, results and owned cleanup. A successful build
   or direct boot does not replace the MCP image-smoke cell. Keep a blocked or skipped cell
   explicit and rerun it once its prerequisite is available.
6. Run the catalog tests and repository guardrails before submitting the refresh. Retain the
   evidence with the change so the selected bytes and package observations are reviewable.

Repeat this procedure when a vendor prunes the replacement. The checksum binds the downloaded
bytes; it does not promise that the vendor will retain them indefinitely. No automatic updater
or archival mirror is configured by this procedure.

## Verify the built image

Follow [live-stack setup](live-stack.md) to configure and start the runtime, then the
[live-testing guide](live-testing.md) to select a boot proof and its fixtures. Set
`KDIVE_GUEST_IMAGE` to this successful build's destination in the proof environment and record
its digest. Confirm that the intended proof executed with that image; a skipped test does not
prove it boots. Building an image alone does not exercise provisioning, boot, or debugging.

The live-stack SUSE proof selects the two artifacts separately:

```bash
export KDIVE_GUEST_IMAGE_SUSE_TUMBLEWEED=/var/lib/kdive/rootfs/local/opensuse-tumbleweed-kdive-ready.qcow2
export KDIVE_GUEST_IMAGE_SUSE_LEAP_15_6=/var/lib/kdive/rootfs/local/opensuse-leap-kdive-ready-15.6.qcow2
just test-live-stack
```

Each variable gates its own parameter. A successful customization build is evidence only for the
image build; the family SSH parameter establishes provision/boot/network/sshd, and the SUSE
current-kernel parameter establishes the expected structured incomplete-core remediation for the
v7.0 test kernel. A skipped parameter establishes nothing. The dated evidence for the cataloged
artifacts is in the [SUSE rootfs proof record](../../design/2026-09-22-suse-rootfs-825-proof-record.md).

## Publish a catalog image

The same plane runs inside the `IMAGE_BUILD` job behind the operator verb; publishing promotes the
built image to a public, row-first catalog entry that the async resolver hands to provisioning:

```bash
kdivectl images publish --provider local-libvirt --name fedora-kdive-ready-44 \
                        --packages crash --packages drgn
kdivectl images list
```

`publish` authorizes as `platform_operator` and covers the whole build/validate/publish path —
there is no separate build verb (ADR-0461). Re-issuing it for the same `provider`/`name` returns
the job already in flight. The build worker runs the same plane this runbook drove inline,
validates the guest contract (libguestfs inspection — a build missing agent/kdump/drgn/helpers is
rejected, never published), and publishes row-first.

`publish` builds local-libvirt images only. An authorized `--provider remote-libvirt` request is
refused at once with `not_implemented`: it enqueues no job, writes no catalog row and returns no
job reference ([ADR-0759](../../adr/0759-remote-image-publication-admission.md)). Build and stage a
remote base volume with `deploy/ansible/playbooks/image.yml` instead, as the
[remote host setup](remote-libvirt-host-setup.md#2-prepare-guest-images) describes. An unauthorized
caller is still denied before the provider is considered.

## Catalog inputs and runtime capability

[`fixtures/local-libvirt/rootfs_catalog.toml`](../../../fixtures/local-libvirt/rootfs_catalog.toml)
owns local build inputs, pinned base sources, and curated guest-tool versions. Family customizers
own package installation; avoid copying their package/version tables into another guide.

Optional `retained_kernel` names the exact bare version or `vmlinuz-<version>` filename
for Fedora x86_64 builds (ADR-0761). It selects the customization boot and retains that release
in the finished image. After ordinary customization, RPM checks then removes only other-release
`kernel`, `kernel-core`, `kernel-modules-core`, `kernel-modules`, and `kernel-modules-extra`
packages using normal dependency checks and scriptlets. Selected-release and unrelated packages
remain. Publication requires exactly one non-rescue kernel matching the selection with its initramfs.
Omission preserves existing behavior. The retired `customization_kernel` key is rejected;
replace it only after accepting the package-removal effects. Missing/stale selections, unsupported
families or architectures, RPM dependency failures and invalid final inventories fail the build.
Inspect the template/package inventory and explicitly refresh the value or template, then rebuild
and rerun the unchanged unhinted image-smoke cell. This supplies no provisioning hint.

Runtime capture capability depends on the target kernel and available evidence. Use
`images.describe` and the [images guide](../../guide/toolsets/images.md) to distinguish supported,
unsupported, and unverified results. Catalog metadata does not prove that a particular guest's
capture kernel is armed or that a capture succeeded.

## Operator verbs (`kdivectl images`)

| verb | actor | authz | what it does |
|------|-------|-------|--------------|
| `images list` | member / operator | RBAC-filtered | public rows + the caller's project's private rows |
| `images upload --project P --name N --arch A --quarantine-key K [--lifetime-seconds S]` | project operator/admin | owning project | register a quarantined upload as a project-private image |
| `images delete <image_id>` | project operator/admin | owning project; no cross-project force path | delete an unreferenced private image |
| `images publish --provider P --name N [--packages PKG]...` | operator | `platform_operator` | enqueue `IMAGE_BUILD`, which builds, validates, and promotes to a public catalog row |
| `images prune-expired --expired --reason R` | operator | `platform_admin` break-glass | force the expired-private sweep now |
| `images extend <image_id> --seconds S --reason R` | operator | `platform_admin` break-glass | re-arm a private image's lifetime |

An expired image is not removed while a link from `images.kernel_config` is valid. After `images
delete` only its kernel config waits; the disk image goes as before. A link is valid 15 minutes by
default and at most 7 days (`KDIVE_ARTIFACT_DOWNLOAD_TTL_SECONDS`), plus 15 minutes for clocks that
differ. While an expired image is still listed, a project member can ask for another link, which starts
that time again and can keep the image past its lifetime; the audit log names who asked. The process that waits logs `removal of object … waits for a download link until …` at each
attempt, and the next pass of the reconciler tries again.

`prune-expired` requires the explicit `--expired` flag and an audited reason. Project-scoped
image mutations require the owning project's role; a platform role does not grant a
cross-project delete path.

### Project-private uploads

An upload lands as a quarantined object (ADR-0048 ingest), then `images upload` validates its guest
contract and registers it project-private with a required `expires_at` (clamped to
`KDIVE_IMAGE_PRIVATE_LIFETIME_MAX_SECONDS`):

- A non-conforming image (missing agent/kdump/drgn/helpers) is **rejected with the missing element
  named**, while still quarantined — it is never registered and never leaves the quarantine prefix.
- The per-project quota (`KDIVE_IMAGE_PRIVATE_MAX_COUNT` + `KDIVE_IMAGE_PRIVATE_MAX_BYTES`) is
  enforced fail-closed under the project lock; an over-cap upload is **denied and audited**.
- A registered private image resolves **only within its owning project** and shadows a same-name
  public image there; another project resolves only the public one.
- A ppc64le image must also install `powerpc-utils` and `ppc64-diag` and enable
  `rtas_errd.service`. A pseries guest receives PCI hot-plug as an RTAS event; `rtas_errd`
  handles the event and runs `drmgr` to configure the slot. Upload validation does **not** check
  this: without the service `systems.plug_device` still succeeds, and the guest never shows the
  device. The kernel under test also needs the `rpaphp` driver. The catalog builds
  (`images publish`, `build-fs`) add the packages and the service for each ppc64le row. A
  ppc64le catalog image that was built before this requirement does not have the service:
  build and publish it again. Image provenance does not record the two packages; to check an
  image, run `systemctl is-enabled rtas_errd.service` in a guest that booted it.

## Reconciliation (automatic)

The reconciler runs three deadline-guarded image sweeps each pass (counts surface on the
`ReconcileReport` as `leaked_images` / `dangling_images` / `expired_private_images`). Publish is
row-first (the catalog row is written before the object), so a live publish is never raced.

- **leaked images** — an object under the `images/` prefix with **no catalog row**, older than the
  publish grace (`KDIVE_IMAGE_PUBLISH_GRACE_SECONDS`, default 3600), is deleted.
- **dangling rows** — a non-`defined` row whose object HEAD is missing **past its publish deadline**
  (`pending_since + grace`) is removed. An object-less `defined` baseline is object-less by design
  and never dangling — it is skipped.
- **expired private images** — a private row with `expires_at < now()` is pruned (object + row),
  but is **reference-guarded** (an image a non-terminal System still references through its
  `provisioning_profile` catalog rootfs is skipped — its expiry defers) and **extend-fenced** (the
  `expires_at` is re-read under a per-row lock, so a concurrent operator `images extend` is
  honored). The object is deleted before the row, so a crash strands at most a dangling row the
  dangling sweep heals — never a rowless object.

To force the expired-private sweep immediately (e.g. to reclaim quota now), an operator runs
`kdivectl images prune-expired --expired --reason "<why>"` (`platform_admin` break-glass). The
`--reason` is the audited break-glass justification the tool requires; the CLI refuses the call
without it rather than sending an empty one.

## Runtime tool installs on local-libvirt (operator-gated egress)

An agent that has root in the guest (`systems.authorize_ssh_key`) can install tools at runtime
(`dnf`/`apt install trace-cmd`, `bpftrace`, `gcc`, kernel-headers, …) — **but only if the guest can
reach its distro mirrors**. On local-libvirt the guest NIC is a loopback-forwarded SSH channel with
QEMU `restrict=on`, which blocks **all** guest-initiated egress by default (ADR-0218 §1), so a
runtime install fails with `Could not resolve host: …`. This is the secure default and is unchanged
unless you opt in.

To let a local-libvirt resource's guests install tools at runtime (ADR-0313, #1031):

1. Set `guest_egress = true` on that resource's `[[local_libvirt]]` block in `systems.toml`. The
   block binds to the discovery-created resource by its `host_uri`, and reconcile renames that
   resource to the block's `name` (read it back with `kdivectl resources list`, or the `resources`
   catalog). Provision-time lookup uses the allocated resource's name, which is therefore the
   block's `name` once reconcile has applied the rename, so a `name` that differs from the
   discovered one still gets egress. A `host_uri`
   that matches no discovered host is reported as an `overlay deferred` warning; the block applies
   nothing and egress stays off until discovery sees that host.
2. Reconcile (`kdive reconcile-systems`, the deploy `migrate` step, or the reconciler loop).
3. **Re-provision** the System (the flag renders `restrict=off` into the domain XML at provision;
   it does not retrofit a running guest). New Systems pick it up on first boot.

`guest_egress` is resolved at provision time from the **worker's** `systems.toml`. If the worker runs
as a different user than the operator/reconciler (e.g. a root worker), make sure both read the same
file — set `KDIVE_SYSTEMS_TOML` to a shared absolute path rather than relying on the per-user XDG
default (`$HOME/.config/kdive/systems.toml`), or the worker will read a different inventory and the
opt-in silently stays off.

**Security — what you are accepting.** `restrict=off` drops the QEMU-level egress block, so an
agent-supplied (untrusted) kernel can send outbound traffic through the NIC. The QEMU block is no
longer the boundary — **your network zone's firewall is**. Enable this only for resources that live
in a lab micro-zone whose network firewall already restricts egress. When the flag is absent or
false, behavior is exactly as before (`restrict=on`, no egress).

**Security — host loopback is reachable too.** With `restrict=off`, QEMU user-mode networking
maps the guest's gateway address, `10.0.2.2`, to the host's loopback interface. An egress-enabled
guest can open TCP connections to any service that listens only on host loopback, as the account
libvirt runs QEMU as: the libvirt QEMU user under `qemu:///system`, the account that owns the
session daemon under `qemu:///session` (the operator on the installed local-libvirt lifecycle, not
a worker slot account). For an authority System with `guest_egress` in its manifest, remote
authority Systems included, it is the authority account that owns the private session daemon. Your
network-zone firewall does not see these connections, because they terminate on the host. That
includes kdive's own per-System listeners: other guests' loopback SSH forward ports and, on Systems
provisioned with `debug.gdbstub`, the unauthenticated QEMU gdbstub, which gives the reaching guest
control of that other guest. The image-build customization boot has its own ungated `restrict=off`
NIC with the same mapping, so it reaches host-loopback services whether or not `guest_egress` is
set. Before enabling `guest_egress`, treat every loopback-only service on that host as reachable by
the guest's kernel and userspace, or do not enable it on that host. ADR-0810 accepts
this exposure and kdive does not mitigate it, so it is part of what you accept (ADR-0313, amendment of 2026-11-03).

**Optional host firewall, and where it cannot be used.** An nftables rule that rejects new
connections from QEMU's uid to local addresses closes this path, but only on a host where no kdive
service or client uses that uid. **The `demo-up.sh` stack does not meet that condition:** the
session daemon, QEMU, `kdive server` and `kdive reconciler` all run as the operator. Keyed to the
operator, the rule took server and reconciler `/readyz` to 503 and stopped the operator's own
loopback clients until it was removed. Keyed to a worker slot account, it blocks no guest connection
and fails that worker's readiness. The `kdive` system units for the server and reconciler were not
run; do not assume the rule is safe there.

**A `provider_authority_host` with a network listener does not meet the condition either:** QEMU,
the authority's session daemon and the authority service all run as `kdive-provider-authority`.
Keyed to that uid on a Fedora 44 authority host, the rule blocked the guest's loopback connections,
but the authority failed its next readiness check, about 30 s later, with
`tls-health: handshake-failed`. That check opens a TLS connection from the service to its own
network listener, which routes through `lo`. Each of the four automatic restarts failed the same
way, systemd then stopped restarting the unit, and workers got connection refused on the listener
port.
Do not load the rule on such a host. If it was loaded, deleting the table does not bring the unit
back: run `systemctl reset-failed kdive-external-boot-authority.service`, then
`systemctl start kdive-external-boot-authority.service`. An authority without a network listener
was not run.

Where the condition does hold, this is the tested rule. Save it to a file, load it with
`nft -f <file>`, and remove it with `nft delete table inet kdive_guest_loopback`:

```text
table inet kdive_guest_loopback {
  chain output {
    type filter hook output priority filter; policy accept;
    meta skuid <qemu-uid> oif "lo" ct state new ip daddr <loopback-resolver> meta l4proto { tcp, udp } th dport 53 accept
    meta skuid <qemu-uid> oif "lo" ct state new counter reject
  }
}
```

- `<qemu-uid>`: read it from the running process, not from an account name you expect:
  `ps -eo uid=,comm= | grep -E 'qemu-(system|kvm)'`. If that lists several uids, each one needs its
  own pair of lines. The rule does not cut established connections, so load it
  before starting an egress guest; a guest without egress can supply the uid.
- `<loopback-resolver>`: the `nameserver` in the host's `/etc/resolv.conf` when it is a loopback
  address, `127.0.0.53` under the `systemd-resolved` stub. Without this line guest DNS and package
  installs fail. Delete the line on a host whose resolver is off-host. The field takes one IPv4
  address, and an IPv6 value such as `::1` stops the file loading. Add one line per loopback
  resolver; an IPv6 one needs `ip6 daddr`, which was not tested. A resolver on `127.0.0.1` was not
  tested either; expect the guest to reach it through `10.0.2.2:53` as well.
- `table inet` is required: the slirp IPv6 gateway `fec0::2` reaches `::1`. `oif "lo"` also covers
  the host's own routable addresses, which a loopback-only `daddr` match misses.

Ubuntu 26.04 and Fedora 44 on x86_64 with KVM proved it, with the results in ADR-0810 (amendment
of 2026-11-04). The guest lost IPv4 and IPv6 loopback services, the host's own address, loopback UDP, and other guests'
SSH and gdbstub ports. It kept DNS, outbound NAT and package installs, and clients on another
account kept SSH and gdbstub attach. The customization boot NIC is covered the same way when its
domain runs under the keyed uid. The proof used domains carrying kdive's NIC and gdbstub arguments,
not provisioned Systems, and a real customization boot was not run. Rocky, openSUSE, ppc64le and
`qemu:///system` are unproven.

The rule covers traffic the kernel routes through `lo`. Off-host destinations remain your network
zone's job. Containers and VMs behind a local bridge route out of the bridge device, so it does not
cover them; the host's own addresses, bridge gateways included, route through `lo`. Neither case
was tested. A host service you want guests to reach, such as a local object-store endpoint, is cut
too. It is not persistent: a reboot or `nft flush ruleset` removes it with no sign from QEMU, and
your distribution's `nftables.service` may run that flush on stop or reload. Confirm it with
`nft list table inet kdive_guest_loopback`, and from an egress guest confirm that a connection to
`10.0.2.2:<port>` of a host listener fails. A timeout counts: the guest sees IPv4 attempts time out
and IPv6 attempts refused.

**Note:** `restrict=off` opens the *route*; the guest still needs to DHCP the NIC and populate
`/etc/resolv.conf` (SLIRP hands out `10.0.2.15` with DNS at `10.0.2.3`). The `kdive-ready` images do
this under direct-kernel boot; if a custom image does not bring the NIC up, runtime installs still
fail even with egress enabled.
