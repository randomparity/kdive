# 0879 — AppArmor session guests get per-domain profiles from a root profile helper

## Status

Proposed (2026-12-18)

- Issue: #3906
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
  daemons. `virhook.c` has no privilege check. The `prepare begin` hook gets the live domain
  XML on stdin before the master key is written and before QEMU starts (`qemu_process.c`). A
  non-zero exit stops the start.
- The daemon finds a domain's default emulator by searching `PATH`
  (`virQEMUCapsFindBinary`, `qemu_capabilities.c`).
- The daemon profile allows `/usr/bin/* PUx` and `/etc/libvirt/hooks/** rmix`. It has no exec
  rule for `/usr/local`.
- `virt-aa-helper -c` refuses when the profile file exists ("profile exists").

## Decision

Keep the operator-owned session daemon, its socket, the worker groups and the worker libvirt
authority. On AppArmor hosts, `live_vm_host` installs four root-owned parts:

1. **Confinement shim.** `/usr/bin/kdive-qemu-confine`, with a symlink to it named
   `qemu-system-<arch>` in `/usr/lib/kdive/qemu-confine/` for each `/usr/bin/qemu-system-*`.
   The three KDIVE start paths put that directory first on the daemon's `PATH`. These are the
   system unit, the `ensure_session_libvirtd` direct-start fallback and the standalone
   installer's daemon start. Then libvirt's default emulator is the shim. The shim requests the
   `libvirt-<uuid>` profile for the next exec, which is the same `change_onexec` that libvirt's own driver does. Then the shim execs the
   real `/usr/bin/qemu-system-<arch>`. If the arguments have one `-uuid`, a failed request
   stops the start. If they have no `-uuid` (capability probes), the shim execs the real
   binary with no change. Two or more `-uuid` values stop the start.
2. **Profile helper.** `/usr/lib/kdive/kdive-guest-apparmor prepare|release`, a Python program
   that uses only the standard library and reads the domain XML on stdin. It validates the
   XML. It refuses a profile that KDIVE did not create, and it refuses while any process runs
   under that profile. It loads the profile through the distro's `virt-aa-helper`, and it adds
   the session-daemon paths that are scoped to that domain. It records KDIVE ownership of the
   profile in `/var/lib/kdive/guest-apparmor/`.
3. **sudoers rule.** The rule lets only the operator run exactly those two helper commands as
   root without a password.
4. **Hook.** `/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor`. It ends with no action
   unless it runs as the operator UID. For the operator's daemons it runs the helper on
   `prepare begin` and `release end`. The helper refuses a domain whose emulator is not in the
   shim directory, so that domain does not start.

The sudoers rule gives the profile-load privilege to the operator account only for profiles
named `libvirt-<uuid>`. Workers get no new group, socket, sudo or libvirt endpoint.

## Consequences

- Each guest that a KDIVE operator-UID session daemon starts on an AppArmor host runs as
  `libvirt-<uuid> (enforce)`. A host without the installed parts keeps the ADR-0741 posture.
- New trust boundary: domain XML from a worker reaches a root program. This is the boundary
  that the system daemon already exposes to its clients. It is held by input bounds, the
  ownership marker, the live-process check and `virt-aa-helper`'s own path checks and
  AppArmor profile.
- QEMU opens some paths after start, and these are not in the profile. Examples are a new
  disk from hotplug and a pcap from a later traffic capture outside the per-System directory.
  These operations fail with an AppArmor denial instead of running unconfined.
- A domain from an operator-UID daemon that names an emulator outside the shim directory
  does not start. This includes a persistent definition from before the upgrade, until the
  install path defines it again, and the operator's own non-KDIVE session domains on that host.
- After a QEMU package upgrade, libvirt can keep stale capabilities, because it checks the
  shim's timestamps. The shim records each real emulator's modification time in its content, so a later
  `just prepare-local-libvirt-host` changes it.
- If the session daemon dies, profiles can stay loaded until the next `prepare` of that UUID.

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
  peer-credential protocol to do what one sudoers line restricts. Under QEMU's seccomp
  `elevateprivileges=deny`, a confined QEMU also cannot use sudo.
- **Set `<emulator>` in KDIVE's domain XML.** judgment: it needs changes to the renderer and to
  the emulator comparison in the authority manifest, and it does not cover domains that KDIVE
  does not render. `PATH` covers every default emulator.
- **Keep ADR-0741 (do nothing).** verified: the Debian host-install cell fails on
  `confinement not observed (guest label unconfined)` on x86_64 and ppc64le, and #2818 needs
  that cell to pass.
