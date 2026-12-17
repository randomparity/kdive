# Remote-libvirt guest helpers

Remote-libvirt invokes these fixed guest programs through qemu-guest-agent. The operator
installs them in the base image; KDIVE does not inject them into an already-running guest.
The [Ansible image catalog](../ansible/README.md#image-catalog-inventorygroup_varsallyml--host_vars)
owns automated package/helper installation. Build the image from the matching checkout and
verify its userland before provisioning.

## Entrypoints and source owners

| Installed program | Operations | Provider consumer |
| --- | --- | --- |
| `/usr/local/sbin/kdive-install-kernel` | `install`, `boot-id`, `boot`, `kdump-status` | [remote install/boot](../../src/kdive/providers/remote_libvirt/lifecycle/install.py) |
| `/usr/local/sbin/kdive-capture-vmcore` | `inspect`, `upload` | [remote retrieve](../../src/kdive/providers/remote_libvirt/retrieve/) |
| `/usr/local/sbin/kdive-drgn` | `tasks`, `modules`, `sysinfo`, `run-script` | [remote introspection](../../src/kdive/providers/remote_libvirt/debug/introspect.py) |
| `/usr/local/sbin/kdive-faultinject` | `read`, `set`, `reset` | none yet; local-libvirt debug images carry it for the #918 fault-injection tools ([ADR-0822](../../docs/adr/0822-guest-exec-allowlist-adds-kdive-faultinject.md)) |

The executable helpers in this directory own argv/stdout details and pass `just lint-shell`.
When changing a helper protocol, update its provider consumer and tests together.

`kdive-faultinject` reads and writes the `failslab` and `fail_page_alloc` debugfs knobs. Knob and
parameter names are a closed list, values are bounded integers, and a rejected `set` writes
nothing. Success prints one JSON object on stdout; failures print `{"error":...}` on stderr with
exit 2 (usage or bad value), 3 (debugfs not mounted), 4 (knob absent from the kernel) or 5 (a
parameter file unreadable, unwritable or not an integer). The bounds and defaults are in
[ADR-0822](../../docs/adr/0822-guest-exec-allowlist-adds-kdive-faultinject.md). It is staged in the
Debian, Fedora/RHEL and SUSE debug images and by the `guest_base_image` helper list, so an image
built earlier lacks it until rebuilt.

## Baked-in units

Not everything here is an entrypoint. `fadump-capture.service` is a systemd unit baked into
fadump-capable (ppc64le) debug images, not a program a provider invokes. It fires on the fadump
capture-kernel boot, where `kdumpctl` cannot rebuild the fadump initrd, and writes the vmcore
itself. It lives in this directory because both provisioning paths need one authoritative copy:
the [build-fs family customizer](../../src/kdive/images/families/rhel.py) uploads it from the
source tree, and the
[`guest_base_image` role](../ansible/roles/guest_base_image/tasks/build_one.yml) uploads the copy
this directory is staged as on the remote build host. The unit's own header documents the
`/var/crash` layout it owes the
[offline harvest](../../src/kdive/providers/local_libvirt/retrieve/guestfs.py) — change one side
and the `test_fadump_capture_unit_writes_only_paths_the_harvest_globs_match` test fails.

`kdive-ssh-return-route` is a NetworkManager dispatcher script, installed as
`/etc/NetworkManager/dispatcher.d/50-kdive-ssh-return-route` in images that ship NetworkManager.
Remote SSH parity ([ADR-0291](../../docs/adr/0291-remote-ssh-bootstrap-injection.md)) forwards
`ssh_addr:<port>` through a user-mode (slirp) NIC, and slirp delivers that connection with the
client's own source address. The script routes traffic sourced from the slirp lease back through
slirp's gateway, so the guest's reply does not leave through the default route on the libvirt NIC.
It keys on slirp's fixed lease subnet, never on an interface name.
[ADR-0721](../../docs/adr/0721-remote-ssh-forward-return-path-is-a-guest-source-route.md) records
the contract. An image without it accepts the forward's TCP connection but never answers.

`kdive-install-kernel install` fetches the kernel bundle and installs a deterministic GRUB
entry; `boot` selects that entry for one boot and starts a detached reboot. `boot-id` reads
the guest boot identity. `kdump-status` reports reserved crash memory and whether the capture
kernel is loaded. The provider skips that arming check for older helpers returning nonzero
or unparseable status; absence of the check is not proof that crash capture is ready.

A Run with uploaded DWARF adds `--debuginfo-url`, `--debuginfo-bytes` and
`--install-timeout-seconds` to the install command. Each attempt starts a guest monotonic
deadline before fetching the kernel bundle. The DWARF download and its curl retries share
the remaining install time (1,800 seconds total by default). On expiry the helper returns
75 and removes its partial file. It checks the deadline again after flushing the file,
before publishing it. This guest timer cannot cancel an earlier loss of contact with
the worker or interrupt a suspended VM or blocked filesystem operation.
The helper installs that object under
`/usr/lib/debug/lib/modules/<release>/vmlinux` and requires its byte count plus 512 MiB
free on the destination filesystem. An older helper rejects the added option. Rebuild
and restage the base image with `force_image_rebuild=true`, then provision a fresh System
from that image. A Run without uploaded DWARF still uses the kernel-only command.

Install exit `75` identifies a fetch failure the worker may retry with a fresh signed URL;
missing executables, invalid input, and other failures map to `install_failure`. Older helpers
that return `1` for every failure retain that non-retryable classification. Rebuild the image
to update the helper behavior. See [ADR-0489](../../docs/adr/0489-guest-helper-exit-code-names-transience.md)
for the decision history.

The capture helper's `inspect` reports core presence, checksum, size, build ID, and bounded
dmesg evidence; `upload` sends the raw core using the signed PUT and required headers.
A missing core is different from a failed transfer. Follow the
[postmortem guide](../../docs/guide/toolsets/postmortem.md) for the user-facing capture flow.

The drgn fixed reports produce JSON. `run-script <timeout>` consumes the caller's script
from stdin and runs it under the supplied timeout. The helper runs `drgn -k` without `-s`: no released drgn reads kernel BTF, so drgn's default
debug-info search finds the matching DWARF vmlinux at
`/usr/lib/debug/lib/modules/<release>/vmlinux` for the standard remote installer or
`/lib/modules/<release>/vmlinux` for the remote external-boot authority ([ADR-0723](../../docs/adr/0723-drgn-live-reads-a-staged-dwarf-vmlinux.md)).
Live analysis needs a working drgn, that staged vmlinux, plus the guest
access prerequisites in the [introspection guide](../../docs/guide/toolsets/introspect.md).
Shared report producers live under
[`providers/shared/debug_common`](../../src/kdive/providers/shared/debug_common/).

## Image and network prerequisites

Use the image-building roles to install executables, their system packages, ownership, modes,
and labels. The install path needs fetch/archive, module, initramfs, and GRUB tools; capture
needs its checksum/build-ID tools and configured kdump support. The actual role package lists
and helper programs define the requirements for the selected image family.

Guest images use SELinux permissive mode under
[ADR-0484](../../docs/adr/0484-guest-images-ship-selinux-permissive.md); a per-domain permissive
rule is insufficient for all helper children. Preserve the host's separate confinement policy.

Signed bundle GET and core PUT URLs must be reachable from the guest. A loopback object-store
address points back into that guest, not to the control plane. Configure the endpoint and guest
network using the [remote-libvirt setup](../../docs/operating/providers/remote-libvirt.md).

## Debian-family installation

The image role selects `debian/kdive-install-kernel` for Ubuntu/Debian while retaining
the same installed helper path and command/exit contract. Rebuild the image to receive
it. Ubuntu uses `update-initramfs`, `update-grub` and `grub-reboot`; the catalog supplies
these prerequisites. Uploaded artifacts live below `/boot/kdive` so native kernel
discovery does not move the distribution's default boot entry. One `42_kdive` generator
replaces the KDIVE slot; only `boot` selects it for the next boot.

For the `kdump` method the helper selects its actual kernel/initramfs in the existing
kdump-tools configuration and enables the service; unrelated settings are retained.
The native tool may report ordinary-layout discovery diagnostics before using these
explicit paths. Positive crash-loaded status after reboot is required arming evidence.
A missing uploaded kernel configuration can also produce an initramfs compression
warning: installation alone does not prove the resulting image boots. These are not
crash-capture results. See [ADR-0766](../../docs/adr/0766-debian-remote-kernel-install-helper.md).

## SUSE Leap installation and networking

The pinned prepared image completes the native JeOS firstboot marker before
staging, with vendor-unit and override admission. Stock sshd generates host keys
on untouched first boot; existing guests require a clean supported-image rebuild.

The Leap15.6 catalog row selects `suse/kdive-install-kernel`, using native dracut,
`grub2-mkconfig` and `grub2-reboot` with the same helper protocol. Uploaded artifacts
remain in `/boot/kdive`; persistent distribution boot selection is unchanged.
The kdump method selects that kernel through native `KDUMP_KERNELVER`. Service
installation or enablement alone is not evidence of a boot or armed crash kernel.

The clean pinned image gains per-device native Wicked hardware-class DHCPv4 policies. Its generic
updater invokes the private `kdive-wicked/netconfig` adapter, which delegates to
native netconfig before reconciling the existing source return route. It preserves
DNS and unrelated IPv6/non-DHCP processing. Only the slirp interface's DHCP default
is removed from the main table; static and primary-interface routes remain.
Native nanny startup encodes actual Ethernet names, checks selected native persisted
policy ownership and uses existing busctl createPolicy without transparent updates.
Exact owned policy loaded at startup is reused; foreign/duplicate/unsafe state or
a live collision fails visibly. Native persistence is checked before enabling devices
and replaying current leases; unsupported native names require a clean supported
topology. No temporary interface configuration or new daemon is installed. Native batch startup probing remains enabled by the executable name.

Foreign network policy or native reader changes stop image construction: rebuild
from the supported clean source instead of overwriting operator configuration.
Adapter errors reach stderr and syslog; Wicked readiness is not a routing barrier.
Verify native lease/rule/route state, authenticated forwarded SSH and primary egress
again after lease changes, daemon restart and reboot. See
[ADR-0767](../../docs/adr/0767-suse-remote-kernel-install-helper.md) and
[ADR-0768](../../docs/adr/0768-suse-wicked-remote-guest-network-policy.md).
