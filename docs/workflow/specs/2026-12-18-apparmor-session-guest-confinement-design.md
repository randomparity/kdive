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

In: a new `local_worker_host` task file `guest_apparmor.yml`, which both host plays run
(`local-libvirt-host.yml`, the host-install cell's `just prepare-local-libvirt-host`, through
the role's `main.yml`; `runner.yml` through `live_vm_host`'s `import_role`); the `live_vm_host`
session unit and its running-daemon check; the two direct-start paths
(`ensure_session_libvirtd` in `scripts/live-stack/lib.sh`, `_start_libvirt_daemon` in
`deploy/systemd/install-live-worker-lifecycle.sh`); three role files under
`deploy/ansible/roles/local_worker_host/files/`; the install, provider and live-testing docs; and focused tests.

Out (approved exclusions): SELinux hosts; remote-libvirt hosts (#3849); a per-guest profile
through the system endpoint. Not changed: `label_confined()`, worker groups, worker libvirt
URI, the provider-authority session daemon (a different account; see Failure model).

## Design

### Components

| Part | Installed at | Owner in repo |
|---|---|---|
| Confinement shim (POSIX sh) | `/usr/bin/kdive-qemu-confine`, root 0755 | `deploy/ansible/roles/local_worker_host/files/kdive-qemu-confine` |
| Emulator links | `/usr/lib/kdive/qemu-confine/<name>` → the shim, one per `/usr/bin/qemu-system-*` name, regular file or symlink | role |
| Profile helper (Python 3, stdlib only) | `/usr/lib/kdive/kdive-guest-apparmor`, root 0755 | `deploy/ansible/roles/local_worker_host/files/kdive_guest_apparmor.py` |
| Ownership markers | `/var/lib/kdive/guest-apparmor/<uuid>`, dir root 0700 | helper |
| Hook (Python 3, stdlib only) | `/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor`, root 0755 | `deploy/ansible/roles/local_worker_host/files/kdive_guest_apparmor_hook.py` (operator UID substituted by the role) |
| sudoers drop-in | `/etc/sudoers.d/kdive-guest-apparmor`, root 0440 | role, `visudo -cf` validated |
| Daemon profile local rules | `/etc/apparmor.d/local/usr.sbin.libvirtd`: `<resolved sudo path> PUx,` and `/usr/bin/kdive-qemu-confine PUx,` (the shim runs unconfined, so its `exec` request needs no `change_profile` rule) | role, then `apparmor_parser -r` of the daemon profile |

The gate is the fact `local_worker_host_guest_apparmor`, set in `guest_apparmor.yml`: `ansible_facts.os_family == 'Debian'` and
`ansible_facts.apparmor.status == 'enabled'`. When it is true the role installs every part; when
it is false the role removes every part. The direct-start paths key on the link directory, which
exists exactly when the role installed the parts.

The emulator links include symlinked names because libvirt looks up `qemu-system-<guest arch>`
first (`virQEMUCapsGetDefaultEmulator`), and Debian ships `qemu-system-ppc64le` as a symlink to
`qemu-system-ppc64`. The shim execs `/usr/bin/<its invoked name>`, so an alias resolves as before.

### Start sequence (one domain start on the KDIVE daemon)

1. A worker defines/creates the domain through the existing socket. KVM domains carry no
   `<emulator>`; libvirt fills the default from `PATH`, which now starts with
   `/usr/lib/kdive/qemu-confine`. TCG domains carry the discovered emulator, which is the same
   link because discovery reads the same capabilities.
2. libvirt runs the `prepare begin` hook with the domain XML on stdin. This XML predates
   `qemuProcessPrepareDomain`, so it lacks paths libvirt assigns later. The hook runs inside the
   daemon's AppArmor profile (`/etc/libvirt/hooks/** rmix`) and runs no external command except
   `sudo -n /usr/lib/kdive/kdive-guest-apparmor prepare`.
3. The helper validates the XML and loads `libvirt-<uuid>` (details below). Any failure exits
   non-zero; libvirt aborts the start and reports the helper's stderr.
4. libvirt execs the link. The shim finds exactly one `-uuid <u>`, writes
   `exec libvirt-<u>` to `/proc/self/attr/apparmor/exec` (or `/proc/self/attr/exec` when the
   `apparmor` directory is absent), and execs `/usr/bin/<invoked name>` with the unchanged
   arguments. A failed write exits 1 with `kdive-qemu-confine: profile libvirt-<u> is not
   loaded` on stderr.
5. On stop, the `release end` hook runs `... release`; the helper unloads the profile.

### Profile helper contract

Input: argv `prepare` or `release`; stdin at most 1 MiB; `SUDO_UID` names the operator, whose
home directory the domain paths use. Refusals (exit 1, one-line stderr naming the check and the
remedy):

- input over the bound, not UTF-8, with a NUL byte, or containing `<!DOCTYPE` or `<!ENTITY`;
  no `SUDO_UID` account;
- not a `<domain>` root; `<uuid>` not canonical lowercase; `id` not decimal or `name` outside
  `[A-Za-z0-9._+-]+` (prepare only);
- prepare: emulator not `/usr/lib/kdive/qemu-confine/qemu-system-<name>`;
- a process whose `/proc/<pid>/attr/current` starts with `libvirt-<uuid> ` (both operations;
  defense in depth against a caller outside the hook, since libvirt runs prepare only for a
  stopped domain and release only after QEMU exits);
- prepare: `/etc/apparmor.d/libvirt/libvirt-<uuid>` exists without a KDIVE marker;
- any `virt-aa-helper` non-zero exit.

The helper mirrors libvirt's own driver. `virt-aa-helper -D` unloads a profile and deletes its
`.files` include but keeps the profile file, so the marker stays with the file. Prepare writes
the marker, then runs `virt-aa-helper -r` when the KDIVE profile file exists and `-c` otherwise,
with the XML. Then it runs one `virt-aa-helper -r -u libvirt-<uuid> -F <path>` per domain path.
On a failure after the marker it runs `-D`, and removes the marker only if no profile file
exists. Release runs `-D` when a marker exists; without a marker it exits 0 (the domain started
before install, or its prepare was refused).

Domain paths are a helper constant. Each is rendered only from `{home}` (the `SUDO_UID`
account's home), `{id}` and `{name}` (validated), and `{system_id}` (the UUID in a
`kdive-<uuid>` name; an entry using it is skipped for other names). The initial set mirrors the
system-mode rules `virt-aa-helper` writes for a QEMU domain:

- `{home}/.config/libvirt/qemu/lib/domain-{id}-*/*` — the session daemon's per-domain private
  directory, including the master key written after the hook;
- `/run/kdive/live-libvirt/libvirt/qemu/run/{name}.pid` — QEMU's pid file;
- `/run/kdive/live-libvirt/libvirt/qemu/run/channel/{id}-*/*` — the guest-agent channel socket,
  which libvirt binds after the hook and passes to QEMU;
- `/var/lib/kdive/pcap/{system_id}/*.pcap` — the per-System capture file (ADR-0385);
- `/var/lib/kdive/host-dump/capture-*/vmcore` — the host-dump file (ADR-0211). libvirt opens it
  in the daemon and passes QEMU the descriptor, and its directory name is random, so this entry
  is not scoped to one domain (operator decision Q-3906-HOSTDUMP, 2026-12-19).

Any other added entry must be scoped by `{id}`, `{name}` or `{system_id}` under the session
daemon's own directories or a KDIVE per-System directory. Any other path is a design change.

### Daemon start paths

- The system unit gets `Environment=PATH=/usr/lib/kdive/qemu-confine:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`
  when the gate is true.
- `ensure_session_libvirtd` and the standalone installer's `_start_libvirt_daemon` prepend
  `/usr/lib/kdive/qemu-confine` to `PATH` for the `libvirtd` (Debian) daemon when that
  directory exists.
- Neither role restarts a running daemon. On the runner, `live_vm_host`'s `verify.yml` refuses
  a running daemon whose `/proc/<pid>/environ` `PATH` does not start with the link directory,
  with the existing drain-then-`systemctl restart kdive-libvirtd-live.service` remedy. On a
  local host the daemon has no unit: the installer's `_start_libvirt_daemon` (during
  `just prepare-local-libvirt-host`) or `ensure_session_libvirtd` (from a direct invocation of
  `scripts/live-stack/stack-services.sh`) starts it. The `demo-up.sh` preflight requires a
  reachable daemon before it invokes the stack script.
  When either finds a `libvirtd` already running and the link directory exists, it reads that
  daemon's `/proc/<pid>/environ` and refuses to adopt it unless `PATH` starts with the link
  directory, naming the drain, stop and rerun remedy. A daemon from before the change does not
  run the hook, so the helper cannot refuse its guests; these checks are the only guard. libvirt
  reads hook scripts only at daemon start, so the same restart activates the hook.

## Success

1. A domain started by the KDIVE session daemon on a converged gated host runs with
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
   - Operator account that runs `kdive-libvirtd-live` (or a direct-start fallback) on a
     Debian-family AppArmor host, x86_64 and ppc64le.
   - The self-hosted KVM runner, which uses the same role and gets the same change.
   - Fixed worker accounts with access to that daemon's socket.
   - A guest that compromises its QEMU process.
2. Invariants and assets
   - No guest of the KDIVE daemon runs unconfined after convergence.
   - A worker or confined QEMU cannot change a profile it does not own or a profile in use.
   - System-daemon guest profiles are never replaced or removed by KDIVE.
3. Accepted failure classes
   - Runtime-added paths (disk hotplug, captures outside the per-System dir and the domain's
     private directory) are denied: the operation fails visibly instead of running unconfined.
   - While a host dump runs, any confined guest of the same daemon may write that capture's
     `vmcore`, because the host-dump rule is shared (operator decision Q-3906-HOSTDUMP).
   - Unloaded profile files stay in `/etc/apparmor.d/libvirt`, as libvirt's own driver leaves
     them; after a daemon crash a profile stays loaded until the next prepare or release of
     that UUID. Bounded to one small profile per domain.
   - A worker can choose a UUID so that its own start fails ("profile exists"). With the UUID
     of a system-daemon domain that never started on this host, it leaves a KDIVE profile file
     that makes that system guest fail the same way. Bounded: KDIVE hosts are dedicated; remedy:
     remove the KDIVE-marked `/etc/apparmor.d/libvirt/libvirt-<uuid>` files.
   - Domains of operator-UID session daemons outside KDIVE that do not use the shim are
     refused: KDIVE hosts are dedicated (ADR-0741 operator).
   - A daemon started by hand without the `PATH` entry after the hook is installed: its domains
     are refused by the helper. One started by hand before the hook exists, and not later adopted
     by prepare, `demo-up.sh` or the runner's verify, runs its guests unconfined (ADR-0741
     posture) until it restarts.
   - If the QEMU module directory premise below fails, libvirt keeps stale capabilities after a
     QEMU upgrade until the operator removes the operator's
     `~/.cache/libvirt/qemu/capabilities` and restarts the daemon.
4. Covered elsewhere
   - SELinux session confinement: ADR-0640.
   - Remote-libvirt hosts: #3849.
   - Provider-authority session daemon (authority account): its guests keep the ADR-0741
     posture, and the docs say so. The campaign lead owns the follow-up (operator design
     decision, 2026-12-18). The host-install cell runs no authority
     (`tests/integration/test_host_install_live.py`).

## Threat model

Boundaries added: (B1) worker-supplied domain XML reaches a root program through the hook;
(B2) the operator account may run two root commands; (B3) the shim selects a profile from
QEMU arguments; (B4) the daemon profile may exec the resolved `sudo` unconfined. Boundary
widened: none for workers.

Actors: a compromised worker (already controls domain XML and `<qemu:commandline>`); a guest
that escaped into QEMU (operator UID, then confined); the operator account (trusted for its own
daemon, not for host root).

Controls:

- B1: size bound, UTF-8 without NUL, DOCTYPE/ENTITY refusal, canonical UUID, validated id and name, fixed profile
  name, marker ownership, `virt-aa-helper` path validation under its own AppArmor profile.
  Leaks only the refusal reason.
- B2: sudoers allows exactly `prepare` and `release`; `sudo -n` never prompts. A confined QEMU
  cannot reach sudo: libvirt's QEMU seccomp sandbox denies spawning and privilege elevation, the
  per-domain profile grants no exec of sudo, and the live-process check refuses changes to a
  profile in use.
- B3: exactly one `-uuid`, canonical form; no transition requested without one; failure exits.
- B4: two exec targets added to a daemon profile that already allows `/usr/bin/* PUx`.

Out of scope: a compromised operator account (it already controls the daemon and every guest);
kernel or `apparmor_parser` defects; AppArmor rules inside `abstractions/libvirt-qemu`, which
the distro owns.

## Validation

Focused tests (CI, any host): helper refusals and command sequence with an injected runner and
`/proc` root; shim argument handling and fail-closed exit with a stand-in emulator and attribute
file; hook operation routing and UID guard; role tasks for the link discovery, the gate, the
removal branch, the unit `PATH`, the sudoers validation and the running-daemon check; the two
direct-start `PATH` rules.

Live (campaign lead, native hosts):

1. Premises, on each Debian host before build. Each command's pass condition follows it.
   - `readlink -f "$(command -v sudo)" "$(command -v visudo)"`: record both paths; the role
     adds the resolved `sudo` path to the daemon profile.
   - `sudo grep -nE 'hooks|local/usr.sbin.libvirtd' /etc/apparmor.d/usr.sbin.libvirtd`: the
     hook rule and the `local` include are present.
   - `grep NoNewPrivs /proc/<session libvirtd pid>/status`: `0`, so the unconfined shim may
     move to a confined profile on exec.
   - `ls -l /usr/lib/libvirt/virt-aa-helper /etc/apparmor.d/libvirt/TEMPLATE.qemu`: both exist.
   - `ls -ld /usr/lib/*/qemu`: a QEMU module directory exists (libvirt invalidates its
     capabilities cache on its mtime).
   - `ps -o args= -C qemu-system-x86_64,qemu-system-ppc64`: a running guest's arguments carry
     `-sandbox on,` with `elevateprivileges=deny` and `spawn=deny`.
2. After build, on the ppc64le host:
   `virsh -c 'qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock'
   domcapabilities --arch ppc64le --virttype kvm | grep -o '<path>[^<]*'` names
   `/usr/lib/kdive/qemu-confine/`.
3. After build, on each Debian host: the host-install `run` in
   `docs/development/coverage-qualification.md` with `--family debian`, the guest image for
   that arch, and `--candidate` at the PR head. Pass: the `confinement` assertion passed in
   both boots.
4. On a denial during that run:
   `sudo journalctl -k | grep 'apparmor="DENIED"' | grep -E 'profile="(libvirt-|libvirtd)'`.
   Paths that fit the domain-path rule above are added as entries; others stop the build for a
   design decision.
