# 0879 — AppArmor session guests get per-domain profiles from a root profile helper

## Status

Accepted (2026-12-18)

- Issue: #3906
- Operator decisions: design approved 2026-12-18 (Q-3906-DESIGN); install placement in the
  shared `local_worker_host` role 2026-12-18 (Q-3906-OWNER).
- Refines [ADR-0741](0741-apparmor-session-confinement-posture.md): its documented-unconfined
  posture is replaced on hosts where this deployment is installed. Its daemon ownership,
  worker groups and rejected alternatives stay in force.

## Context

On a Debian-family host the KDIVE session libvirtd runs as the operator under the distro's
enforcing `libvirtd` AppArmor profile, but its AppArmor security driver is disabled. libvirt
12.0.0 `use_apparmor()` (`src/security/security_apparmor.c`) disables the driver when
`access("/sys/kernel/security/apparmor/profiles", R_OK)` fails. The daemon profile allows that
read (`/sys/kernel/security/apparmor/profiles r,` in upstream `usr.sbin.libvirtd.in`), so the
operator's missing kernel privilege causes the failure, not policy. Guest QEMU runs
`unconfined`. The host-install cell requires the label `libvirt-<uuid> (enforce)`
(`label_confined()` in `scripts/host_install_proof.py`).

A per-domain profile needs two separate things. The first is a profile load, which needs
`CAP_MAC_ADMIN`; libvirt does it through `virt-aa-helper -c -u libvirt-<uuid>`, with the domain
XML on stdin. The second is a profile transition of the QEMU process at exec. Upstream
libvirt 12.0.0 facts that the design uses:

- The daemon runs the scripts in `/etc/libvirt/hooks/qemu.d/` for privileged and session
  daemons. `virhook.c` has no privilege check, and it scans for scripts once, at daemon start.
- The `prepare begin` hook gets the domain XML on stdin after the domain id is allocated and
  before `qemuProcessPrepareDomain`, the master key and QEMU start (`qemu_process.c`). A
  non-zero exit stops the start.
- The daemon finds a domain's default emulator by searching `PATH` for
  `qemu-system-<guest arch>` first (`virQEMUCapsGetDefaultEmulator`, `qemu_capabilities.c`).
- The daemon profile allows `/usr/bin/* PUx`, `/etc/libvirt/hooks/** rmix` and
  `include if exists <local/usr.sbin.libvirtd>`. It has no exec rule for `/usr/local` or
  `/usr/lib/cargo`.
- `virt-aa-helper -c` refuses when the profile file exists ("profile exists"). `-D` unloads the
  profile and deletes only its `.files` include. `-r` reloads an existing profile file.

## Decision

Keep the operator-owned session daemon, its socket, the worker groups and the worker libvirt
authority. On AppArmor hosts, the `local_worker_host` role installs these root-owned parts, and
removes them when the host is no longer an AppArmor host. Both host plays run that task file:
`local-libvirt-host.yml` (`just prepare-local-libvirt-host`) through the role, and the runner
play through `live_vm_host`'s `import_role`, as it already imports the shared worker groups
and installation paths:

1. **Confinement shim.** `/usr/bin/kdive-qemu-confine`. Each `/usr/bin/qemu-system-*` name
   gets a symlink to the shim in `/usr/lib/kdive/qemu-confine/`. The three KDIVE start paths
   put that directory first on the daemon's `PATH`. These are the system unit, the
   `ensure_session_libvirtd` direct-start fallback and the standalone installer's daemon start.
   Then libvirt's default emulator is the shim. The shim requests the `libvirt-<uuid>` profile
   for the next exec, which is the same `change_onexec` that libvirt's own driver does. Then the
   shim execs `/usr/bin/<its invoked name>`. If the arguments have one `-uuid`, a failed request
   stops the start. If they have no `-uuid` (capability probes), the shim execs the real binary
   with no change. Two or more `-uuid` values stop the start.
2. **Profile helper.** `/usr/lib/kdive/kdive-guest-apparmor prepare|release`, a Python program
   that uses only the standard library and reads the domain XML on stdin. It validates the
   XML. It refuses a profile that KDIVE did not create, and it refuses while any process runs
   under that profile. It drives the distro's `virt-aa-helper` as libvirt's own driver does:
   `-c` or `-r` on prepare, then `-F` for each session-daemon path scoped to that domain, and
   `-D` on release. It records KDIVE ownership of each profile file in
   `/var/lib/kdive/guest-apparmor/`.
3. **sudoers rule.** The rule lets only the operator run exactly those two helper commands as
   root without a password.
4. **Hook.** `/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor`, a Python program. It ends
   with no action unless it runs as the operator UID. For the operator's daemons it runs the
   helper through `sudo -n` on `prepare begin` and `release end`. It runs no other command.
5. **Daemon profile rules.** `/etc/apparmor.d/local/usr.sbin.libvirtd` lets the daemon profile
   exec the resolved `sudo` binary and `/usr/bin/kdive-qemu-confine` with `PUx`. AppArmor
   matches the exec on the symlink target, so every shim name resolves to that one path. No
   profile attaches to the shim, so it runs unconfined, and an unconfined task may request
   any loaded profile for its next exec. The daemon profile therefore needs no
   `change_profile` rule and no write to its own `attr` files. The explicit shim rule keeps
   this independent of the daemon profile's broader `/usr/bin/* PUx` glob, because an exact
   rule takes precedence over a glob.

The sudoers rule gives the profile-load privilege to the operator account only for profiles
named `libvirt-<uuid>`. Workers get no new group, socket, sudo or libvirt endpoint.

## Consequences

- Each guest that a KDIVE operator-UID session daemon starts on an AppArmor host runs as
  `libvirt-<uuid> (enforce)`. A host without the installed parts keeps the ADR-0741 posture.
- New trust boundary: domain XML from a worker reaches a root program. This is the boundary
  that the system daemon already exposes to its clients. It is held by input bounds, the
  ownership marker, the live-process check and `virt-aa-helper`'s own path checks and
  AppArmor profile.
- The daemon profile gains two exec targets, `sudo` and the shim, with the mode of its existing
  `/usr/bin/* PUx`.
- QEMU opens some paths after start, and these are not in the profile. Examples are a new
  disk from hotplug and a pcap from a later traffic capture outside the per-System directory.
  These operations fail with an AppArmor denial instead of running unconfined.
- Host-dump capture (ADR-0211) keeps working through a fixed rule for
  `/var/lib/kdive/host-dump/capture-*/vmcore`. The capture directory has a random name, so the
  rule is not per domain: while a capture runs, one confined guest can write another guest's
  capture file. A KDIVE worker that controls a guest can then corrupt a concurrent dump of a
  different System. Operator decision Q-3906-HOSTDUMP (2026-12-19) accepts this.
- A domain from an operator-UID daemon that names an emulator outside the shim directory
  does not start. This includes a persistent definition from before the upgrade, until the
  install path defines it again, and the operator's own non-KDIVE session domains on that host.
- A worker can define a session domain with the UUID of a system-daemon domain that never
  started on the host. The kept profile file then makes that system guest fail with "profile
  exists" until the operator removes the file. KDIVE hosts are dedicated, so this is accepted.
- Unloaded profile files stay in `/etc/apparmor.d/libvirt`, as libvirt's own driver leaves
  them. If the session daemon dies, a profile stays loaded until the next prepare or release of
  that UUID.

## Considered & rejected

- **Move workers to the system endpoint, or to a private privileged daemon.** verified: libvirt
  12.0.0 `qemu_conf.c` sets fixed state and run directories for a privileged daemon, so a
  second privileged instance shares the host's namespace. ADR-0741 rejects the shared endpoint.
- **Force the session driver on, or give the daemon `CAP_MAC_ADMIN`.** verified: ADR-0741.
  judgment: the daemon would then load profiles for any client, with no KDIVE checks.
- **Load profiles from the provider before each `create`.** judgment: each start site (provision,
  install, power, customization boot) needs the call, and a missed site runs unconfined. The
  hook covers every start.
- **A socket-activated root service instead of sudo.** judgment: it adds more units and a
  peer-credential protocol to do what one sudoers line restricts, and the hook's socket
  connection would still need a live check under the daemon profile.
- **Set `<emulator>` in KDIVE's domain XML.** judgment: it needs changes to the renderer and to
  the emulator comparison in the authority manifest, and it does not cover domains that KDIVE
  does not render. `PATH` covers every default emulator.
- **Keep ADR-0741 (do nothing).** verified: the Debian host-install cell fails on
  `confinement not observed (guest label unconfined)` on x86_64 and ppc64le, and #2818 needs
  that cell to pass.
