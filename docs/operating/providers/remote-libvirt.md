# Remote-libvirt provider

The remote-libvirt provider runs QEMU/KVM guests on a separate Linux host. The KDIVE worker
connects over mutually authenticated libvirt TLS; it needs no local KVM. Remote-libvirt is
opt-in through a `[[remote_libvirt]]` instance in the `systems.toml` inventory.

> **0.6.0 switches remote-libvirt off.** It takes no new System: a new Allocation or provision is
> refused with `capability_unsupported`. The code and this page are kept; see
> [What 0.6.0 does not ship](../platform-support.md#what-060-does-not-ship). The steps below do
> not give a working System on 0.6.0.
>
> For a System from an older version, KDIVE also refuses reprovision, and it refuses teardown,
> `runs.install`, `runs.boot`, `control.power` except `resume`, `control.diagnostic_sysrq`, new
> vmcore captures and gdb sessions with `provider_change_not_recoverable`, because it cannot yet
> prove that an interrupted request on another host has ended (#3940, #3942, #3989). Systems that
> the provider-host authority owns keep teardown. `control.force_crash` is refused with
> `crash_not_observable` (#3934). `control.power` `resume`, live drgn and external boot, also the
> install and boot through a provider-host authority, are refused with `capability_unsupported`. Cores that were published before stay readable.
> Before you upgrade to this version, tear down every remote System.

## Setup path

1. [Prepare the target host](../runbooks/remote-libvirt-host-setup.md): configure virtualization,
   TLS, storage, firewall rules, and the base guest image.
2. Choose a control plane: the [Helm deployment runbook](../runbooks/kubernetes-deploy.md) covers
   Kubernetes; the [live-stack runbook](../runbooks/live-stack.md) covers host processes for tests.
3. [Register the target](../runbooks/remote-libvirt-host-setup.md#3-register-remote-libvirt-on-the-deployment)
   through the inventory and mount the TLS secret files on the worker.
4. [Onboard the project](../project-onboarding.md) with a budget and quota.
5. For the host-process test stack, run the [remote lifecycle tests](../runbooks/remote-live-stack.md).
   These tests intentionally crash disposable guests.

The [configuration reference](../../guide/reference/config.md) owns runtime settings. The
host-setup runbook owns inventory examples and secret mounting instructions.

## Connection and image requirements

- **Mutual TLS:** the host presents a server certificate, and the worker presents a client
  certificate, both verified against their trusted CA. Use a `qemu+tls://HOST/system` URI.
  Distribute the CA certificate to the worker; keep the CA signing key outside the runtime.
- **Libvirt listener:** the target exposes its TLS listener, usually port 16514, through
  `libvirtd` or the modular `virtproxyd` daemon. Permit connections from the worker.
- **Debug and optional SSH access:** these use separate ports, outside the TLS connection.
  Follow the [remote stack's firewall requirements](../runbooks/remote-live-stack.md#2-the-gdbstub-port-acl).
- **Guest image:** enable qemu-guest-agent and install the allowlisted helpers for kernel
  installation, capture, and artifact transfer. The [host setup procedure](../runbooks/remote-libvirt-host-setup.md)
  covers their packages and guest policy. Kernel compilation happens outside KDIVE;
  follow the [external-build upload guide](../external-build-upload.md).
- **ppc64le guest image:** also install `powerpc-utils` and `ppc64-diag` and enable
  `rtas_errd.service`. A pseries guest configures a hot-plugged NIC or disk only through that
  service, and the kernel under test needs the `rpaphp` driver. `deploy/ansible/playbooks/image.yml`
  does this on a ppc64le build host. A base volume staged before this change does not have the
  service: rebuild it with `-e force_image_rebuild=true`. To check a guest, run
  `systemctl is-enabled rtas_errd.service` in it.
- **Object store:** the guest must reach the endpoint used in presigned kernel-download and
  vmcore-upload URLs. Worker-only reachability is insufficient.

## Uploaded `vmlinux` and the work directory

When the Run's build uploaded a DWARF `vmlinux`, the external-boot authority installs it with the
modules at `/lib/modules/<release>/vmlinux`, so drgn-live finds symbols without a guest-side
step. The file travels in the module source tree: each module prepare and restore streams it
(at most 1.5 GiB) into `remote_module_work_dir` and builds a source image that holds a second
copy, so size that directory for about 3 GiB more than the module tree needs. The tree's existing
limits (200,000 entries, 8 GiB) count the file; a bundle whose combined tree would exceed them, or
that already has `lib/modules/<release>/vmlinux`, is installed without it. Keep the uploaded
`vmlinux` object version for as long as the kernel bundle: a restore reads it again, and a missing
version fails the restore before the System is stopped. Upgrade authority hosts before workers
and the server, and do not roll a host back while staged plans are stored.

## Preflight and CPU expectations

From a checkout on the connecting host, run `just check-remote-libvirt HOST USER URI`. It checks
SSH, local PKI/helper files, and a libvirt connection; it does not verify helpers inside a guest
or prove the debug-port ACL. The SSH probe accepts new host keys into the local known-hosts file.

Remote guests use a `host-model` CPU (ADR-0297). Verify a hard instruction-set requirement in the
running guest. The remote inventory path does not populate `host_cpu` through live discovery;
`systems.get` can therefore return a null `resolved_cpu`. Neither inventory reconciliation nor
`just setup-remote-libvirt` is a CPU-discovery refresh command.
