# Platform and architecture support

KDIVE implements local-libvirt paths for `x86_64` and `ppc64le`. This page separates current
catalog and runtime behavior from recorded live evidence. A dated proof establishes that tested
configuration and revision; it does not certify every distro release or the current checkout.

Use the [cross-platform guide](../development/cross-platform.md) for development prerequisites,
container choices and native POWER host integration. Use [live testing](runbooks/live-testing.md)
to validate a deployment.

## What 0.6.0 does not ship

0.6.0 keeps the code of these features and switches them off. A refused request fails with
`configuration_error` before any effect. Clean-up and teardown of an existing System still work on a
local host. 0.6.0 cannot tear down a System that an earlier version left on a remote-libvirt host: the
teardown job fails with `configuration_error` (`provider_change_not_recoverable`), and the System
keeps its state. The exception is a System that the provider-host authority owns. A `torn_down` System
needs nothing. Tear down remote Systems with the old version
[before you upgrade](install.md#provider-limits-in-060).

| Feature | x86_64 guest, local host | ppc64le guest, local host | Remote-libvirt host |
|---|---|---|---|
| Traffic capture | off | off | off |
| External boot | available, not verified | off | off |
| Snapshots and restore, `control.power` `resume` | available, not verified | off | off |
| Device hot-plug and unplug | available, not verified | off | off |
| Host dump | available, not verified | off | off |
| fadump | not offered | off | off |
| Live drgn, `introspect.run`, `introspect.script` | available, not verified | off | off |
| Guest fault injection | available, not verified | off | off |
| New System | yes | yes | off |

- An emulated ppc64le guest on an x86_64 host counts as ppc64le.
- A refused external boot never falls back to the ordinary boot.
- New activations are refused on ppc64le; recovery stays available: release, conflict
  resolution, stranded-activation recovery and orphan repair.
- These stay available on both architectures and are not verified in 0.6.0: image and rootfs
  uploads, image writes, `runs.bind`, public build reuse, distributions other than Fedora,
  emulation, Compose and Helm, and your own inventory.
- The required qualification is a Fedora 44 host and a matching Fedora 44 guest on local libvirt,
  native x86_64/KVM and ppc64le/KVM-HV, with kdump and GDB.
- Traffic capture needs a redesign before it returns.

The rest of this page describes what the code implements and what was recorded before this
decision. It does not make a switched-off feature available.

## Host and guest distributions

The host column describes the standalone local-libvirt worker installed by
`just prepare-local-libvirt-host`. The guest column lists only images in the
[bundled rootfs catalog](../../fixtures/local-libvirt/rootfs_catalog.toml), not every OS that
could boot from an operator-supplied disk. Host admission by the
[`local_worker_host` role](../../deploy/ansible/roles/local_worker_host/tasks/preflight.yml)
does not establish a working installation: the [lifecycle installer](
../../deploy/systemd/install-live-worker-lifecycle.sh) requires Python 3.14 and an importable
`guestfs` binding built for that interpreter. It fails when the binding is absent. A guest row
means the image build path exists, not that every live operation has been proved on that release.
In the host column, **yes** identifies a release with a documented matching-binding path;
**conditional** means the role admits the distro but the complete host path has not been proved;
**blocked** means the installer has a known binding failure; **no** means the role rejects it.

| Distribution | Local-libvirt worker host | Bundled guest image |
|---|---|---|
| Fedora | Yes for 44: matching system Python 3.14 binding; other releases need an import check | 43 and 44: x86_64, ppc64le |
| Ubuntu | Yes for 26.04: matching system Python 3.14 binding; other releases need an import check | 24.04 and 26.04: x86_64 |
| Debian | Conditional: role admits it, but no matching-binding host result is recorded | 12 and 13: x86_64 |
| Rocky Linux | Conditional for 10 on x86_64; no on ppc64le ([ADR-0877](../adr/0877-remove-ppc64le-enterprise-host-install-cell.md)): host prep builds a Python 3.14 binding from the matching signed libguestfs source RPM. The focused Rocky 10.2 proof below passed; the complete host play and KDIVE provisioning stack have not run. Other releases need an import check. | 8: x86_64; 9 and 10: x86_64, ppc64le |
| RHEL / AlmaLinux | Conditional for 10 on x86_64; no on ppc64le: same source-build path, with CRB/CodeReady Builder and a distro source repository; no live host result is recorded. Other releases need an import check. | No bundled entry |
| CentOS Stream | No: worker role rejects it | 9 and 10: x86_64, ppc64le |
| openSUSE Tumbleweed | Conditional: role admits it, but no matching-binding host result is recorded | Snapshot 20260919: x86_64 |
| SLES | Conditional: role admits it, but no matching-binding host result is recorded | No bundled entry |
| openSUSE Leap | No: worker role rejects it | 15.6: x86_64 |
| Arch | No: worker role rejects it | No bundled entry |

The installer uses `uv` to select an installed Python 3.14 with downloads disabled; this
project's `uv` dependency set does not supply the native `guestfs` binding. Installing Python
3.14 alone therefore does not clear the Enterprise Linux host gap. The EL10 host role
builds the extension from the distribution's matching signed libguestfs source RPM. The
[installation guide](install.md#local-libvirt-host-preparation)
and [provider guide](providers/local-libvirt.md#family-differences-that-matter) describe that
build route and its prerequisites. Guest image architecture and the available live proofs are
detailed below.

### Remote-libvirt provider hosts

The [Ansible provider-host play](../../deploy/ansible/README.md) targets Ubuntu 26.04 and Fedora 44
(x86_64 or ppc64le), and RHEL/Rocky 10 and openSUSE Leap 16 (x86_64). The play uses
`libvirt_stack`, which refuses Enterprise Linux on ppc64le. A provider host needs no
guestfs binding for a worker, so the worker-host column above does not apply to it: openSUSE
Leap is rejected as a worker host but admitted as a provider host. On Leap 16 the play serves
libvirt TLS through the modular `virtproxyd`, keeps the QEMU emulator and `qemu-img` at the
build of the QEMU modules, and builds `rocky-10-kdive-remote-base` with GRUB on the serial
console. The three remote-libvirt x86_64 resource-boundary cells (#3118) passed with a Leap 16
x86_64 provider host and a Rocky 10.2 control plane; see the
[remote resource-boundary cells](runbooks/remote-live-stack.md#10-remote-resource-boundary-cells-3118).

### EL10 binding proof (2026-09-27)

The tested builder source is recorded in commit `edfd3e4e9b1735d114482f51333fc3a7e2bf7b5a`.
On a disposable Rocky 10.2 x86_64 KVM VM, the host builder downloaded the signed
`libguestfs-1.58.1-9.el10_2.src.rpm` matching installed `libguestfs` and
`libguestfs-devel`, compiled the extension for AppStream Python 3.14.7, and made the base
interpreter import it. The actual lifecycle installer's binding-link function linked it into
a fresh Python 3.14 venv and imported it again after that venv was deleted and recreated.
The files selected by the checkout playbook also imported from a separate fresh Python 3.14 venv.
From the venv as an unprivileged user, libguestfs launched its
appliance, inspected a SHA-256-verified Rocky 10.2 cloud image, mounted its root and `/boot`,
and downloaded a guest kernel. Re-running the builder reused the same versioned binding.
A direct `kdive build-fs` attempt with the catalog URL stopped at `base_unreachable` because
the disposable VM had no outbound network. Serving the same pinned image from a VM-local
source let the build reach a nested customization guest: `kdive-customize.service` started,
but its `dnf` log recorded repeated 30-second mirror timeouts and no completion marker
appeared before the 180-second proof limit. The full
`local-libvirt-host` play, lifecycle installer, and KDIVE provisioning stack were not run,
so the host row remains conditional.

## Architecture and accelerator tiers

| Guest and accelerator | Implementation and evidence |
|---|---|
| x86_64 + KVM | Primary local-libvirt target; exercised by the native live suite. |
| ppc64le + KVM-HV | Native POWER path. The [July 2026 proof](../design/2026-07-15-power-native-kvm-hv-validation-1156-proof-record.md) records the kdump spine on POWER9. POWER10 shares the architecture; that record is not a POWER10 end-to-end result. |
| ppc64le + TCG | Foreign-architecture path on x86_64, used by the hosted live tier. Recorded [uploaded boot](../design/2026-07-13-ppc64le-boot-bundle-proof-record-1146.md) and [kdump](../design/2026-07-13-ppc64le-kdump-proof-record-1148.md) proofs. The [September 2026 emulated-POWER record](../design/2026-09-09-ppc64le-emulated-power-live-proof-2383-proof-record.md) re-validates the uploaded-kernel banner scan against #2382's rewrite; on that host both capture drivers stopped before the crash step on a guest-side systemd failure, so it adds no capture evidence. |
| x86_64 + TCG | Available for foreign x86_64 guests on POWER or native guests without KVM. Availability alone is not a dedicated end-to-end proof. |

### The TCG boot-deadline multiplier

The local provider scales two guest waiting windows: ordinary boot readiness and image
customization completion. KVM uses `1.0`; TCG and an unknown/`NULL` accelerator use
`KDIVE_LIBVIRT_TCG_DEADLINE_MULTIPLIER` (default `10.0`, minimum `1.0`). Set `1.0` to disable
scaling. This increases those windows; it does not scale every job, request or guest-operation
timeout, or guarantee readiness on a slow host. The [configuration reference](../guide/reference/config.md)
owns the base windows and setting contract.

### Cross-architecture guests

The local provider uses TCG for foreign-architecture guests. Native guests use KVM when it is
available and can fall back to TCG; inspect the worker's diagnostic result rather than assuming
hardware acceleration from the host architecture alone.

To enable foreign-arch guests, install the foreign arch's QEMU system emulator. The package
name is distro-specific (and matches what `scripts/check-setup-deps.sh` reports):

| distro | ppc64le emulator (`qemu-system-ppc64`) | x86_64 emulator (`qemu-system-x86_64`) |
|--------|----------------------------------------|----------------------------------------|
| Fedora | `qemu-system-ppc` | `qemu-system-x86` |
| RHEL / CentOS Stream / Rocky / AlmaLinux | *not packaged* | *not packaged* |
| Debian / Ubuntu | `qemu-system-ppc` | `qemu-system-x86` |
| Arch | `qemu-system-ppc` | `qemu-system-x86` |
| openSUSE | `qemu-ppc` | `qemu-x86` |

For example, to enable ppc64le guests on an x86_64 Fedora host: `dnf install qemu-system-ppc`.

`libvirt_stack` installs the ppc64le emulator alongside the native emulator on Debian/Ubuntu,
openSUSE/SLES, and Fedora hosts. It deliberately leaves Enterprise Linux hosts native-only:
Enterprise Linux has no foreign-architecture emulator package, so its provisioned hosts cannot run
`live_vm_tcg`.

**Enterprise Linux lacks the TCG tier.** It ships no `qemu-system-*` package, so neither
foreign-arch emulator can be installed there and `just test-live-tcg` cannot run on such a host.
On x86_64, its own emulator comes from `qemu-kvm` at `/usr/libexec/qemu-kvm`, off `PATH`; the
three diagnostics below resolve that location as well as `PATH`. Default EL ppc64le repositories
provide no native `qemu-kvm` package, so `libvirt_stack` refuses that host before DNF rather than
requesting an unavailable package. Enterprise Linux on ppc64le is therefore not a supported KDIVE
host, and the qualification contract has no host-install cell for it
([ADR-0877](../adr/0877-remove-ppc64le-enterprise-host-install-cell.md)). Subscribed RHEL channels
were not checked; the role refuses the host whatever repository is enabled. Fedora is unaffected: `qemu-kvm` there is a metapackage that pulls
`qemu-system-x86` (or `qemu-system-ppc` on ppc64le), and foreign emulators install normally.

For a local-libvirt worker, three diagnostics report the per-arch accelerator:

- `scripts/check-setup-deps.sh` prints a cross-arch line per foreign arch — "available via
  TCG only" when its emulator is present, or the exact package to install when it is not.
- `scripts/operations/check-local-libvirt.sh` fails the host when its own native emulator is
  absent, and reports whether the ppc64le emulator is new enough for pseries fadump.
- The service `doctor` (`kdivectl doctor --json`) carries a `guest_arch_accel` check whose
  `data` maps each schedulable arch to `kvm` or `tcg`, and which fails only when the host
  lacks its own native-arch emulator. This is a worker-local probe; a remote provider does not
  require that worker to have the remote host's emulator.

The [deadline multiplier](#the-tcg-boot-deadline-multiplier) applies to emulated guests.

## Distro customize-boot matrix

`build-fs` customizes catalog images by booting them and running their family package manager.
The rhel family covers Fedora, Rocky and CentOS Stream; the debian family covers Debian and
Ubuntu; the suse family covers the cataloged openSUSE releases. All use an in-guest boot pass, so
package installation does not need the libguestfs appliance network. A shared family path and a
catalog entry are not a completed live proof.

The current rootfs catalog contains these combinations:

| Catalog releases | x86_64 | ppc64le |
|---|---|---|
| Fedora 43, 44 | Present | Present |
| Rocky 9, 10; CentOS Stream 9, 10 | Present | Present |
| Rocky 8 | Present | No entry |
| Debian 12, 13 | Present | No entry |
| Ubuntu 24.04, 26.04 | Present | No entry |
| openSUSE Tumbleweed snapshot 20260919; Leap 15.6 | Present | No entry |

The [rootfs catalog](../../fixtures/local-libvirt/rootfs_catalog.toml) owns the entries. A missing row
here makes no claim about what an upstream distributor currently publishes. Image-specific
introspection readiness is reported by `images.describe` in `capability_signals.live_drgn`;
see the [images reference](../guide/reference/images.md#imagesdescribe), rather than inferring
it from the distro family.

Recorded customization evidence:

| Configuration | Result and source |
|---|---|
| Fedora 44 x86_64/KVM and ppc64le/TCG | Built and published in the [2026-07-14 unified customization proof](../design/2026-07-13-unified-customization-boot-proof-record-1147.md). This does not establish Fedora 43. |
| Fedora 44 ppc64le/TCG with EL compatibility fixes | Built and published in the [catalog-parity proof](../design/2026-07-14-ppc64le-catalog-parity-1152-proof-record.md); component checks on EL images did not establish an EL completion. |
| Rocky 9 x86_64/KVM | Reached the completion marker and published in the [2026-07-15 EL9 proof](../design/2026-07-15-el9-customize-boot-1174-proof-record.md). This does not establish CentOS Stream or EL10. |
| openSUSE Tumbleweed 20260919 and Leap 15.6 x86_64/KVM | Both catalog images completed the real customization boot and the live HTTP provisioning/SSH proof for #825. The same proof boots the v7.0 kernel and requires the structured incomplete-core recovery described below; see the [SUSE proof record](../design/2026-09-22-suse-rootfs-825-proof-record.md). |

### openSUSE guest-tool limits

`opensuse-tumbleweed-kdive-ready` records makedumpfile 1.7.7 and drgn 0.1.0 from the
distribution repository. `opensuse-leap-kdive-ready-15.6` records makedumpfile 1.7.4 and no drgn
package. Both rows therefore report kdump as incapable for the v7.0 target kernel; Leap reports
`live_drgn` as `not_applicable`, while Tumbleweed advertises the installed drgn capability. The
catalog entries remain usable debug rootfs images: the live proof distinguishes successful image
build and SSH boot from the expected incomplete-core capture result. Neither row implies SLES,
ppc64le, build-host, remote-libvirt, or hosted-CI coverage.

### Known gap — EL customize-boot on ppc64le

The cited EL9 proof records a CentOS Stream 9 package-download stall under TCG/SLIRP before
customization completed. It does not establish an end-to-end ppc64le EL build or show that only
native hardware can resolve the stall. Treat the EL ppc64le rows as available through the shared
mechanism with no successful completion in these records. Fedora 44 has the recorded ppc64le
customization proof above.

## Crash-capture methods by arch

| Method | Architecture and evidence |
|---|---|
| kdump | Implemented on both arches. ppc64le capture is recorded under TCG and native POWER9 in the proofs above. |
| host_dump | QEMU-side mechanism; off on ppc64le and remote-libvirt in 0.6.0, not verified on x86_64. |
| fadump | Off in 0.6.0. The code and the proof recorded below are kept. |

### Native POWER fadump capture — proven 2026-09-11

0.6.0 refuses a fadump profile. When the feature returns, a fadump profile must select `ppc64le`, opt in through `debug.fadump`, carry a `crashkernel`
reservation, and resolve to at least **4096 MiB** guest memory (ADR-0363, #1181). Admission
also requires the host's `pseries_fadump` capability. The detector compares the discovered
emulator's QEMU version with the repository's **10.2** floor and rejects missing or failed probes.
The driver skips non-ppc64le hosts and non-KVM accelerators (ADR-0349, #2398); confirm KVM is
selected for a native proof.

The [2026-09-11 native-POWER proof record](../design/2026-09-11-native-power-fadump-kdump-proof-2383.md)
establishes the complete fadump crash→capture cycle on a native POWER9 host (sys-R1,
Ubuntu 26.04.1 LTS, QEMU 10.2.1 KVM-HV) against merged `main` (`f18b5da05`). Key evidence:
`rtas fadump: Registration is successful!` at 0.1 s of guest time; `force_crash` triggered;
capture kernel reported `Firmware-assisted dump is active.`; `fadump-capture.service` found
`/proc/vmcore`, ran `makedumpfile`, and saved the vmcore; worker harvested `vmcore-fadump`.
`test_ppc64le_fadump_captures_a_vmcore_under_tcg` PASSED in 5:22 (5:18 on the second run).

Historical capture records: the
[2026-07-14 TCG record](../design/2026-07-14-ppc64le-fadump-proof-record-1151.md) reached
fadump registration then a guest Oops under TCG emulation; the
[2026-07-15 RAM-floor record](../design/2026-07-15-power-native-fadump-ram-floor-1181-proof-record.md)
confirmed the admission fix and POWER10 prerequisites without executing the capture; the
[2026-09-09 emulated-POWER record](../design/2026-09-09-ppc64le-emulated-power-live-proof-2383-proof-record.md)
reached RTAS registration under TCG-inside-TCG then a systemd freeze before run-readiness.
