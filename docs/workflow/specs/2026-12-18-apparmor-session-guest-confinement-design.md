# AppArmor session guest confinement (#3906)

Decision record: [ADR-0879](../../adr/0879-apparmor-session-guests-get-per-domain-profiles.md).
Base: `bd838b485e2149c3ac0ef6b9745b078de22518a3`.

## Problem

On a Debian-family (AppArmor) host, guests of the KDIVE session libvirtd run `unconfined`,
because the unprivileged daemon disables its AppArmor driver (ADR-0741). The host-install cell
asserts `libvirt-<uuid> (enforce)` and fails on x86_64 and ppc64le. Native evidence: Ubuntu
26.04, libvirt 12.0.0, AppArmor 5.0.2, session daemon log `Failed to read AppArmor profiles list
'/sys/kernel/security/apparmor/profiles': Permission denied`.

## Scope

In: the `live_vm_host` role on AppArmor hosts, the two direct-start paths
(`ensure_session_libvirtd` in `scripts/live-stack/lib.sh`, `_start_libvirt_daemon` in
`deploy/systemd/install-live-worker-lifecycle.sh`), three new deploy assets under
`deploy/apparmor/`, the install, provider and live-testing docs, and focused tests.

Out (approved exclusions): SELinux hosts; remote-libvirt hosts (#3849); a per-guest profile
through the system endpoint. Not changed: `label_confined()`, worker groups, worker libvirt
URI, the provider-authority session daemon (a different account; see Failure model).

## Design

### Components

| Part | Installed at | Owner in repo |
|---|---|---|
| Confinement shim (POSIX sh) | `/usr/bin/kdive-qemu-confine`, root 0755 | `deploy/apparmor/kdive-qemu-confine` |
| Emulator links | `/usr/lib/kdive/qemu-confine/qemu-system-<arch>` → the shim | role |
| Profile helper (Python 3, stdlib only) | `/usr/lib/kdive/kdive-guest-apparmor`, root 0755 | `deploy/apparmor/kdive-guest-apparmor` |
| Helper settings | `/etc/kdive/guest-apparmor.json`, root 0644 | role template |
| Ownership markers | `/var/lib/kdive/guest-apparmor/<uuid>`, dir root 0700 | helper |
| Hook | `/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor`, root 0755 | `deploy/apparmor/50-kdive-guest-apparmor` (operator UID templated by role) |
| sudoers drop-in | `/etc/sudoers.d/kdive-guest-apparmor`, root 0440 | role, `visudo -cf` validated |

"AppArmor host" means `/sys/module/apparmor/parameters/enabled` reads `Y` and the
`os_family` is `Debian`. All new role tasks run only there.

### Start sequence (one domain start on the KDIVE daemon)

1. A worker defines/creates the domain through the existing socket. KVM domains carry no
   `<emulator>`; libvirt fills the default from `PATH`, which now starts with
   `/usr/lib/kdive/qemu-confine`. TCG domains carry the discovered emulator, which is the same
   link because discovery reads the same capabilities.
2. libvirt runs the `prepare begin` hook with the live XML on stdin. The hook, running as the
   operator, execs `sudo -n /usr/lib/kdive/kdive-guest-apparmor prepare`.
3. The helper validates the XML and loads `libvirt-<uuid>` (details below). Any failure exits
   non-zero; libvirt aborts the start and reports the helper's stderr.
4. libvirt execs the link. The shim finds exactly one `-uuid <u>`, writes
   `exec libvirt-<u>` to `/proc/self/attr/apparmor/exec` (falling back to `/proc/self/attr/exec`
   when the first path is absent), and execs `/usr/bin/qemu-system-<arch>` with the unchanged
   arguments. A failed write exits 1 with `kdive-qemu-confine: profile libvirt-<u> is not
   loaded` on stderr.
5. On stop, the `release end` hook runs `... release`; the helper unloads and deletes the
   profile and its marker.

### Profile helper contract

Input: argv `prepare` or `release`; stdin at most 1 MiB. Refusals (exit 1, one-line stderr naming
the check and the remedy):

- input over the bound, or containing `<!DOCTYPE` or `<!ENTITY`;
- not a `<domain>` root; `<uuid>` not canonical lowercase; `id` not decimal (prepare only);
- prepare: emulator directory not `/usr/lib/kdive/qemu-confine`;
- a process whose `/proc/<pid>/attr/current` starts with `libvirt-<uuid> ` (both operations);
- prepare: `/etc/apparmor.d/libvirt/libvirt-<uuid>` exists without a KDIVE marker;
- any `virt-aa-helper` non-zero exit (prepare then runs `-D` and removes the marker).

Prepare: remove a stale KDIVE-owned profile (`virt-aa-helper -D`), write the marker, run
`virt-aa-helper -c -u libvirt-<uuid>` with the XML, then one
`virt-aa-helper -r -u libvirt-<uuid> -F <path>` per rendered domain path. Release without a
marker exits 0 (domain started before install, or prepare failed).

Domain paths come from `domain_paths` in the settings file. Each entry is rendered with only
`{id}` (the validated domain id) and `{system_id}` (the UUID in a `kdive-<uuid>` domain name;
an entry using it is skipped for other names). The initial set is:

- `<operator home>/.config/libvirt/qemu/lib/domain-{id}-*/master-key.aes` — the session
  daemon's master key, which libvirt writes after the hook (`qemuDomainWriteMasterKeyFile`);
- `/var/lib/kdive/pcap/{system_id}/*.pcap` — the per-System capture file (ADR-0385).

An added entry must stay scoped by `{id}` or `{system_id}` under the session daemon's own
directories or a KDIVE per-System directory. Any other path is a design change.

### Daemon start paths

- The system unit gets `Environment=PATH=/usr/lib/kdive/qemu-confine:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`
  on AppArmor hosts only.
- `ensure_session_libvirtd` and the standalone installer's `_start_libvirt_daemon` prepend
  `/usr/lib/kdive/qemu-confine` to `PATH` for the `libvirtd` (Debian) daemon when that
  directory exists.
- The role never restarts a running daemon. `verify.yml` refuses a running daemon whose `/proc/<pid>/environ` `PATH` does not start with the link directory,
  with the existing drain-then-`systemctl restart kdive-libvirtd-live.service` remedy. libvirt
  reads hook scripts only at daemon start, so the same restart activates the hook.

### Shim freshness

libvirt keys its capabilities cache on the emulator file's timestamps. The role renders the
shim with a comment line carrying each real `qemu-system-*` binary's modification time, so a QEMU
upgrade followed by `just prepare-local-libvirt-host` rewrites the shim.

## Success

1. A domain started by the KDIVE session daemon on a converged AppArmor host runs with
   `/proc/<qemu pid>/attr/current` equal to `libvirt-<uuid> (enforce)`.
2. The host-install cell (`--family debian`) records `confinement` passed on x86_64 and on
   ppc64le, with `scripts/host_install_proof.py` unchanged.
3. For a domain on an operator-UID daemon, each refusal listed above stops the start, and no
   QEMU process for that domain runs.
4. Workers gain no group, sudo rule, socket or endpoint.
5. `install.md`, `providers/local-libvirt.md` and `runbooks/live-testing.md` describe the
   confined posture and the refusal remedies.

## Failure model

1. Actors and deployments
   - Operator account that runs `kdive-libvirtd-live` (or its direct-start fallback) on a
     Debian-family AppArmor host, x86_64 and ppc64le.
   - Fixed worker accounts with access to that daemon's socket.
   - A guest that compromises its QEMU process.
   - The self-hosted KVM runner, which uses the same role and gets the same change.
2. Invariants and assets
   - No guest of the KDIVE daemon runs unconfined after convergence.
   - A worker or confined QEMU cannot change a profile it does not own or a profile in use.
   - System-daemon guest profiles are never replaced or removed by KDIVE.
3. Accepted failure classes
   - Runtime-added paths (disk hotplug, captures outside the per-System dir) are denied:
     the operation fails visibly instead of running unconfined.
   - Profiles leak after a daemon crash until the next prepare of that UUID: bounded to one
     small profile per crashed domain.
   - A worker can choose a UUID so that its own start fails ("profile exists"): self-denial only.
   - Domains of operator-UID session daemons outside KDIVE that do not use the shim are
     refused: KDIVE hosts are dedicated (ADR-0741 operator).
   - A daemon started by hand without the `PATH` entry: its domains are refused by the hook.
4. Covered elsewhere
   - SELinux session confinement: ADR-0640.
   - Remote-libvirt hosts: #3849.
   - Provider-authority session daemon (authority account): follow-up candidate; the
     host-install cell runs no authority (`tests/integration/test_host_install_live.py`).

## Threat model

Boundaries added: (B1) worker-supplied domain XML reaches a root program through the hook;
(B2) the operator account may run two root commands; (B3) the shim selects a profile from
QEMU arguments. Boundary widened: none for workers.

Actors: a compromised worker (already controls domain XML and `<qemu:commandline>`); a guest
that escaped into QEMU (operator UID, then confined); the operator account (trusted for its own
daemon, not for host root).

Controls:

- B1: size bound, DOCTYPE/ENTITY refusal, canonical UUID, fixed profile name, marker ownership,
  live-process check, `virt-aa-helper` path validation under its own AppArmor profile. Leaks
  only the refusal reason.
- B2: sudoers allows exactly `prepare` and `release`; `sudo -n` never prompts. A confined QEMU
  cannot raise privilege through sudo: QEMU runs with seccomp `elevateprivileges=deny`
  (no-new-privileges), and the live-process check refuses changes to its own profile.
- B3: exactly one `-uuid`, canonical form; no transition requested without one; failure exits.

Out of scope: a compromised operator account (it already controls the daemon and every guest);
kernel or `apparmor_parser` defects; AppArmor rules inside `abstractions/libvirt-qemu`, which
the distro owns.

## Validation

Focused tests (CI, any host): helper refusals and command sequence with an injected runner and
`/proc` root; shim argument handling and fail-closed exit with a stand-in emulator and attribute
file; hook operation routing; role task text for the unit `PATH`, the sudoers validation and
the AppArmor-only guards; `ensure_session_libvirtd` `PATH`.

Live (campaign lead, native hosts):

1. Premises, on the Debian host before build: `sudo grep -nE 'usr/bin/\* PUx|hooks|change_profile' /etc/apparmor.d/usr.sbin.libvirtd`,
   `sudo --version`, `ls -l /usr/lib/libvirt/virt-aa-helper /etc/apparmor.d/libvirt/TEMPLATE.qemu`.
2. After build, on each Debian host: the host-install `run` in
   `docs/development/coverage-qualification.md` with `--family debian`, the guest image for
   that arch, and `--candidate` at the PR head. Pass: the `confinement` assertion passed in
   both boots.
3. On a denial during that run, the lead collects
   `sudo journalctl -k | grep 'apparmor="DENIED"' | grep libvirt-`. Paths that fit the
   domain-path rule above are added as entries; others stop the build for a design decision.
