#!/usr/bin/env bash
# Report whether this host can run the local-libvirt provider. Report-only: never
# installs, never escalates. Each runtime probe is a small function so tests can drive
# pass/fail via PATH stubs (virsh, id) and the KDIVE_KVM_NODE override. Exit 1 if any
# required check fails. Run before deploying; the service `doctor` covers post-deploy.
set -euo pipefail

readonly KVM_NODE="${KDIVE_KVM_NODE:-/dev/kvm}"

# The RedHat family ships the host's OWN emulator here, off PATH: no EL package provides
# /usr/bin/qemu-system-<arch> (ADR-0641). Overridable for tests, mirroring KDIVE_KVM_NODE.
readonly QEMU_LIBEXEC="${KDIVE_QEMU_LIBEXEC:-/usr/libexec/qemu-kvm}"
# KDIVE_PYTHON is the checkout/CLI interpreter. Its guestfs and drgn imports serve
# build-fs and CLI kdump tooling; this probe does not certify the installed worker.
# Prefer the .venv sibling of this script when present (in-repo dev loop) so
# `just check-local-libvirt` needs no env var; fall back to system python3, which a
# host-services deployment overrides via KDIVE_PYTHON=/opt/kdive/.venv/bin/python.
#
# Path derived via parameter expansion, not `dirname` — the script's own tests run it under a
# stubbed PATH containing only the test stubs (no coreutils), so an external `dirname` call fails.
# BASH_SOURCE[0] is often relative (`bash scripts/operations/check-local-libvirt.sh` from the repo root gives a
# single-slash path), so anchor it to $PWD first (a builtin, unlike dirname) to stay CWD-independent;
# without this the strips below miss the repo venv and silently fall back to system python3.
# `${var%/*}` strips one component; three applications (filename, operations/, scripts/) give the
# repo root, then append `.venv/bin/python`.
_repo_venv_py="${BASH_SOURCE[0]}"
[[ "${_repo_venv_py}" == /* ]] || _repo_venv_py="${PWD}/${_repo_venv_py}"
_repo_venv_py="${_repo_venv_py%/*}"
_repo_venv_py="${_repo_venv_py%/*}"
_repo_venv_py="${_repo_venv_py%/*}/.venv/bin/python"
if [[ -z "${KDIVE_PYTHON:-}" && -x "${_repo_venv_py}" ]]; then
  readonly PY="${_repo_venv_py}"
else
  readonly PY="${KDIVE_PYTHON:-python3}"
fi
unset _repo_venv_py
# The installed lifecycle worker's own venv, which provisions: baseline-kernel extraction imports
# guestfs there (ADR-0272), so this probe is required whenever that venv exists.
readonly LIFECYCLE_PY="${KDIVE_LIFECYCLE_PYTHON:-/opt/kdive-live-worker-lifecycle/.venv/bin/python}"
# The fixed worker's search path. kdive-live-worker-gate sets exactly this value (_WORKER_PATH)
# and passes no caller PATH, so a tool that this shell finds can still be missing for the worker:
# a host with a separate /usr/sbin, such as Debian and Ubuntu, holds tune2fs only there (#3889).
# A test compares the two values. CHECK_WORKER_PATH is a test seam, not an operator knob.
readonly WORKER_PATH="${CHECK_WORKER_PATH:-/usr/sbin:/usr/bin:/sbin:/bin}"
# The tools that the worker's rootfs build runs by bare name, in
# providers/local_libvirt/rootfs_build.py and the provenance probes it calls
# (images/planes/provenance_probes.py). A test compares this list with the argv lists of those
# two modules.
readonly WORKER_BUILD_TOOLS=(
  virt-builder virt-tar-out virt-make-fs tune2fs qemu-img guestfish virt-inspector
)
# runs.install stages the kernel/initrd here before booting the System; must be writable
# by the worker user and live under a path the qemu user can traverse (see the boot check).
readonly INSTALL_STAGING="${KDIVE_INSTALL_STAGING:-/var/lib/kdive/install}"
# The worker's image root; with INSTALL_STAGING it must carry svirt_image_t on an
# SELinux-enforcing host, or a confined domain cannot write or map its disks (ADR-0640).
readonly ROOTFS_DIR="${KDIVE_ROOTFS_DIR:-/var/lib/kdive/rootfs}"
# The traffic-capture pcap root the confined domain writes into (ADR-0640 amendment, #3270). The
# provider hardcodes it, so this is a test seam, not an operator knob.
readonly PCAP_DIR="${CHECK_PCAP_DIR:-/var/lib/kdive/pcap}"
# libguestfs builds its supermin appliance from a host kernel under this dir; Debian/Ubuntu ship
# /boot/vmlinuz-* root:0600, unreadable by a non-root worker, so build-fs fails (ADR-0222, #694).
# ppc64le names the kernel /boot/vmlinux-* (ELF, no 'z') instead — probe both patterns so a POWER
# host is not passed vacuously (#1156). Probe ALL present kernels — supermin selects by
# version-sort, not the running one. Override for tests.
readonly BOOT_DIR="${KDIVE_BOOT_DIR:-/boot}"
# Worker connection URI + effective uid drive the non-root-readability advisory (ADR-0223, #699):
# under qemu:///system, virtlogd/QEMU write root-owned files a non-root worker cannot read back.
# KDIVE_EFFECTIVE_UID overrides $EUID for tests, mirroring the KDIVE_KVM_NODE override.
readonly LIBVIRT_URI="${KDIVE_LIBVIRT_URI:-qemu:///system}"
readonly EFFECTIVE_UID="${KDIVE_EFFECTIVE_UID:-$EUID}"
# The KDIVE_PYTHON guestfs/drgn probe covers the checkout's CLI tooling (build-fs, kdump). A host
# that must capture kdump cores (the CI runner, `just onboard`) keeps it as a FAIL; a first-run
# developer box can downgrade it to a WARN with KDIVE_PREFLIGHT_KDUMP=optional. Every other check,
# including the lifecycle worker venv's guestfs probe, stays required.
readonly KDUMP_PREFLIGHT="${KDIVE_PREFLIGHT_KDUMP:-required}"
case "${KDUMP_PREFLIGHT}" in
required | optional) ;;
*)
  printf "KDIVE_PREFLIGHT_KDUMP=%s is not valid; set 'required' (default) or 'optional'\n" \
    "${KDUMP_PREFLIGHT}" >&2
  exit 2
  ;;
esac
fail=0

note_fail() {
  printf "\nFAIL  %s\n" "$1" >&2
  printf "  fix: %s\n\n" "$2" >&2
  fail=1
}

# Advisory: report-only guidance that does NOT fail the preflight (the named combination still
# works for the build and kdump-capture planes, so it must not reject an otherwise-ready host).
note_warn() {
  printf "\nWARN  %s\n" "$1" >&2
  printf "  fix: %s\n\n" "$2" >&2
}

note_ok() {
  printf " OK   %s\n" "$1" >&2
}

note_info() {
  printf "INFO  %s\n" "$1" >&2
}

# The arches KDIVE can provision. The qemu system-emulator binary is arch-named and NOT a plain
# `uname -m`: ppc64le maps to `qemu-system-ppc64` (POWER has no `-ppc64le` binary). A host arch
# outside this set has no native qemu KDIVE can name and is reported unsupported, not defaulted to
# x86 (the prior hardcode). Kept in sync with scripts/check-setup-deps.sh and arch_traits.py.
readonly SUPPORTED_ARCHES=(ppc64le x86_64)

qemu_binary_for_arch() {
  case "$1" in
  ppc64le) printf "qemu-system-ppc64" ;;
  x86_64) printf "qemu-system-x86_64" ;;
  *) printf "" ;;
  esac
}

arch_is_supported() {
  local candidate
  for candidate in "${SUPPORTED_ARCHES[@]}"; do
    [[ "${candidate}" == "$1" ]] && return 0
  done
  return 1
}

supported_arches_csv() {
  local out="" arch
  for arch in "${SUPPORTED_ARCHES[@]}"; do
    out="${out:+${out}, }${arch}"
  done
  printf "%s" "${out}"
}

_has_kvm() { [[ -r "${KVM_NODE}" && -w "${KVM_NODE}" ]]; }
_cmd() { command -v "$1" >/dev/null 2>&1; }
# Resolve a qemu emulator to a RUNNABLE path, not a boolean: the fadump probe below execs it for
# --version. The RedHat off-PATH location holds the host's OWN emulator and is never a foreign-arch
# one, so the fallback applies only when the requested arch is this host's (ADR-0641 decision 2).
_resolve_emulator() {
  local binary="$1" arch="$2" resolved
  if resolved="$(command -v "${binary}" 2>/dev/null)"; then
    printf "%s" "${resolved}"
    return 0
  fi
  if [[ "${arch}" == "${host_arch:-}" && -f "${QEMU_LIBEXEC}" && -x "${QEMU_LIBEXEC}" ]]; then
    printf "%s" "${QEMU_LIBEXEC}"
    return 0
  fi
  return 1
}
_in_libvirt_group() { [[ " $(id -nG 2>/dev/null) " == *" libvirt "* ]]; }
_is_system_libvirt_uri() {
  case "${LIBVIRT_URI}" in
  qemu:///system | qemu:///system\?* | qemu+unix:///system | qemu+unix:///system\?*) return 0 ;;
  *) return 1 ;;
  esac
}
_virsh_connects() { virsh -c "${LIBVIRT_URI}" list >/dev/null 2>&1; }
_default_net_active() {
  local out
  out="$(virsh -c "${LIBVIRT_URI}" net-info default 2>/dev/null || true)"
  [[ "$out" == *"Active:"*[Yy]es* ]]
}
# `type -P` searches only the given PATH (no builtin, function or hash lookup); the subshell keeps
# the worker's search path out of this script's own lookups.
_worker_finds() { (PATH="${WORKER_PATH}" && type -P "$1") >/dev/null 2>&1; }
_venv_imports_kdump_deps() { "${PY}" -c "import guestfs, drgn" >/dev/null 2>&1; }
_lifecycle_venv_imports_guestfs() { "${LIFECYCLE_PY}" -c "import guestfs" >/dev/null 2>&1; }
_host_kernels_readable() {
  local k found=0
  # A BOOT_DIR this user cannot list hides every kernel from the globs below, which would
  # otherwise reach the `found=0` skip and report OK — the state this probe exists to catch.
  # check-setup-deps.sh's probe_boot_kernels carries the same guard.
  [[ -d "${BOOT_DIR}" ]] && { [[ ! -r "${BOOT_DIR}" ]] || [[ ! -x "${BOOT_DIR}" ]]; } && return 1
  # vmlinuz-* on x86_64, vmlinux-* on ppc64le (#1156) — probe both so neither arch is missed.
  for k in "${BOOT_DIR}"/vmlinuz-* "${BOOT_DIR}"/vmlinux-*; do
    [[ -e "$k" ]] || continue # no-match glob stays literal under no-nullglob; skip it
    found=1
    [[ -r "$k" ]] || return 1
  done
  ((found)) || return 0 # no kernels present: unusual layout, do not false-fail
  return 0
}
_selinux_enforcing() { _cmd getenforce && [[ "$(getenforce 2>/dev/null)" == Enforcing ]]; }
_selinux_type() {
  local type
  IFS=: read -r _ _ type _ <<<"$(stat -c %C -- "$1" 2>/dev/null)"
  printf "%s" "${type:-unknown}"
}
_dir_writable() {
  local dir="$1" probe
  [[ -d "$dir" && -w "$dir" ]] || return 1
  probe="${dir}/.kdive-write-probe.$$"
  if : >"${probe}" 2>/dev/null; then
    rm -f "${probe}"
    return 0
  fi
  return 1
}

printf "=== local-libvirt preflight ===\n\n" >&2

# ── Host / KVM ──────────────────────────────────────────────────────────────
printf "%s\n" "-- KVM & tools" >&2
if _has_kvm; then
  note_ok "${KVM_NODE} readable/writable"
else
  note_fail "${KVM_NODE} not readable/writable (KVM unavailable)" \
    "enable virtualization in BIOS and load kvm modules; ensure your user can access ${KVM_NODE}"
fi
for c in virsh qemu-img; do
  if _cmd "$c"; then
    note_ok "${c} found on PATH"
  else
    note_fail "${c} not found on PATH" \
      "install it via your distribution (see scripts/check-setup-deps.sh hints)"
  fi
done

# ── QEMU emulators ──────────────────────────────────────────────────────────
printf "\n%s\n" "-- QEMU emulators" >&2

# Require the host's native qemu emulator (arch-derived, not the old x86 hardcode) only on a
# supported host arch. An unsupported host arch cannot run native guests, so it is reported once
# rather than failed for a missing x86 emulator. Each supported foreign arch whose emulator is
# present is advertised as TCG-only (informational; the native arch runs under KVM).
host_arch="$(uname -m 2>/dev/null || true)"
native_qemu="$(qemu_binary_for_arch "${host_arch}")"
if arch_is_supported "${host_arch}" && [[ -n "${native_qemu}" ]]; then
  if native_path="$(_resolve_emulator "${native_qemu}" "${host_arch}")"; then
    note_ok "${native_path} present (native KVM-HV for ${host_arch})"
  else
    note_fail "${native_qemu} not found on PATH or at ${QEMU_LIBEXEC}" \
      "install it via your distribution (see scripts/check-setup-deps.sh hints)"
  fi
  for guest_arch in "${SUPPORTED_ARCHES[@]}"; do
    [[ "${guest_arch}" == "${host_arch}" ]] && continue
    foreign_qemu="$(qemu_binary_for_arch "${guest_arch}")"
    [[ -z "${foreign_qemu}" ]] && continue
    if _cmd "${foreign_qemu}"; then
      note_info \
        "guest arch ${guest_arch} available via TCG only (foreign emulator ${foreign_qemu} present; scaled by KDIVE_LIBVIRT_TCG_DEADLINE_MULTIPLIER)"
    fi
  done
else
  note_info "host arch ${host_arch} is not a supported kdive provisioning arch (supported: $(supported_arches_csv))"
fi

# Advisory (ADR-0349): fadump on POWER pseries needs QEMU >= 10.2 (the ibm,configure-kernel-dump
# RTAS). Report-only — an absent/old qemu-system-ppc64 does not fail this host (kdump is the spine
# and x86 is unaffected); it only tells an operator whether fadump systems can be provisioned here.
if _ppc_qemu="$(_resolve_emulator qemu-system-ppc64 ppc64le)"; then
  # `|| true` because this advisory is report-only and the script runs under `set -o pipefail`:
  # without it an emulator whose --version exits nonzero aborts the whole preflight. Resolving the
  # off-PATH emulator widened which hosts reach this line, so the guard is load-bearing.
  _ppc_ver="$("${_ppc_qemu}" --version 2>/dev/null |
    sed -n 's/^QEMU emulator version \([0-9]*\)\.\([0-9]*\).*/\1 \2/p')" || true
  read -r _ppc_maj _ppc_min <<<"${_ppc_ver:-0 0}"
  if ((_ppc_maj > 10 || (_ppc_maj == 10 && _ppc_min >= 2))); then
    note_ok "${_ppc_qemu} ${_ppc_maj}.${_ppc_min} implements pseries fadump (>= 10.2)"
  else
    note_warn \
      "${_ppc_qemu} ${_ppc_maj}.${_ppc_min} predates QEMU 10.2, so pseries fadump is unavailable" \
      "upgrade QEMU to >= 10.2 to provision fadump systems here, or validate fadump on native POWER; kdump is unaffected"
  fi
fi

# ── libvirt connectivity ─────────────────────────────────────────────────────
printf "\n%s\n" "-- libvirt" >&2
if _is_system_libvirt_uri; then
  if _in_libvirt_group; then
    note_ok "invoking user is in the 'libvirt' group"
  else
    note_fail "invoking user is not in the 'libvirt' group" \
      "sudo usermod -aG libvirt \"\$USER\" and re-login"
  fi
fi
if _cmd virsh; then
  if _virsh_connects; then
    note_ok "virsh connects to configured libvirt endpoint"
  else
    if _is_system_libvirt_uri; then
      note_fail "cannot connect to configured libvirt endpoint (KDIVE_LIBVIRT_URI)" \
        "start the system libvirt daemon: systemctl enable --now virtqemud.socket (or libvirtd); check the configured socket"
    else
      note_fail "cannot connect to configured libvirt endpoint (KDIVE_LIBVIRT_URI)" \
        "check KDIVE_LIBVIRT_URI and its daemon/socket (for sessions: XDG_RUNTIME_DIR and linger)"
    fi
  fi
  if _is_system_libvirt_uri; then
    if _default_net_active; then
      note_ok "libvirt 'default' network is active"
    else
      note_fail "libvirt 'default' network is not active" \
        "virsh -c \"\${KDIVE_LIBVIRT_URI:-qemu:///system}\" net-start default && virsh -c \"\${KDIVE_LIBVIRT_URI:-qemu:///system}\" net-autostart default"
    fi
  fi
fi

# ── KDIVE_PYTHON & host paths ─────────────────────────────────────────────────
printf "\n%s\n" "-- KDIVE_PYTHON & host paths" >&2
if _venv_imports_kdump_deps; then
  note_ok "KDIVE_PYTHON (${PY}) imports guestfs and drgn"
elif [[ "${KDUMP_PREFLIGHT}" == "optional" ]]; then
  note_warn \
    "KDIVE_PYTHON (${PY}) cannot 'import guestfs, drgn' (build-fs and CLI kdump tooling from the checkout); the installed lifecycle venv is probed separately" \
    "uv sync --group live (drgn); run just prepare-local-libvirt-host to link the matching guestfs binding into the checkout venv (on EL10, first enable CRB and source repositories so the host role can build its Python 3.14 binding) — see docs/operating/install.md"
else
  note_fail \
    "KDIVE_PYTHON (${PY}) cannot 'import guestfs, drgn' (build-fs and CLI kdump tooling)" \
    "uv sync --group live (drgn); run just prepare-local-libvirt-host to link the matching guestfs binding into the checkout venv (on EL10, first enable CRB and source repositories so the host role can build its Python 3.14 binding) — see docs/operating/install.md"
fi

if [[ ! -x "${LIFECYCLE_PY}" ]]; then
  note_info "lifecycle worker venv (${LIFECYCLE_PY}) is not installed; its guestfs probe and the worker search path probe are skipped (run this preflight again after the worker install)"
elif _lifecycle_venv_imports_guestfs; then
  note_ok "lifecycle worker venv (${LIFECYCLE_PY}) imports guestfs"
else
  note_fail \
    "lifecycle worker venv (${LIFECYCLE_PY}) cannot 'import guestfs'; the worker needs it to provision (baseline-kernel extraction), build-fs, stage built kernels, external boot and local kdump capture" \
    "run just prepare-local-libvirt-host to install the matching guestfs binding (on EL10, first enable CRB and source repositories so the host role can build its Python 3.14 binding); see docs/operating/install.md"
fi

if [[ -x "${LIFECYCLE_PY}" ]]; then
  for c in "${WORKER_BUILD_TOOLS[@]}"; do
    if _worker_finds "$c"; then
      note_ok "worker finds ${c} on its search path"
    else
      note_fail \
        "worker cannot find ${c} on its search path (${WORKER_PATH}); the fixed worker does not use the PATH of this shell, and its rootfs build (images.publish) runs ${c}" \
        "install the package that provides ${c} so that it is in one of those directories (deploy/ansible/roles/libvirt_stack/defaults/main.yml lists the packages for each distribution family)"
    fi
  done
fi

if _host_kernels_readable; then
  note_ok "host kernels under ${BOOT_DIR} are readable"
else
  note_fail \
    "a host kernel under ${BOOT_DIR} (vmlinuz-* on x86_64, vmlinux-* on ppc64le) is not readable by this user (libguestfs build-fs appliance, ADR-0222)" \
    "run this preflight as the worker user; if Debian/Ubuntu (root:0600 kernels): run 'KDIVE_LIFECYCLE_WITNESS_DATABASE_URL=... just prepare-local-libvirt-host', which sets root:kvm 0640 and installs the durable post-upgrade hook, or for a one-off only: sudo chgrp kvm ${BOOT_DIR}/vmlinu?-* && sudo chmod 0640 ${BOOT_DIR}/vmlinu?-* (the glob matches both arches; re-apply only this fallback after a kernel upgrade)"
fi

if _dir_writable "${INSTALL_STAGING}"; then
  note_ok "install staging ${INSTALL_STAGING} is writable"
else
  note_fail \
    "install staging ${INSTALL_STAGING} is not a directory writable by the worker user (KDIVE_INSTALL_STAGING; runs.install stages the kernel/initrd here)" \
    "create it writable under a world-traversable path (NOT \$HOME, which a 0700 mode hides from the qemu user that boots the VM): sudo install -d -o \"\$USER\" ${INSTALL_STAGING}"
fi

if _selinux_enforcing; then
  for dir in "${ROOTFS_DIR}" "${INSTALL_STAGING}" "${PCAP_DIR}"; do
    label="$(_selinux_type "${dir}")"
    if [[ "${label}" == svirt_image_t ]]; then
      note_ok "${dir} is labeled svirt_image_t"
    else
      note_fail "${dir} is labeled ${label}, not svirt_image_t (SELinux enforcing; a confined domain cannot write or map its images, ADR-0640)" \
        "on Fedora/Enterprise Linux run 'KDIVE_LIFECYCLE_WITNESS_DATABASE_URL=... just prepare-local-libvirt-host', which labels the default /var/lib/kdive/rootfs, /var/lib/kdive/install and /var/lib/kdive/pcap; for another path or distribution family run: source examples/local-libvirt/selinux-label.sh && kdive_label_svirt_image $(printf %q "${dir}")"
    fi
  done
fi

# Warn when the effective libvirt identity is non-root under qemu:///system: that identity
# cannot read back the root-owned console log / core virtlogd/QEMU write.
if [[ "${LIBVIRT_URI}" == "qemu:///system" && "${EFFECTIVE_UID}" -ne 0 ]]; then
  note_warn \
    "non-root worker under qemu:///system: boot-confirmation and host_dump capture cannot read the root-owned console log / core that virtlogd/QEMU write (ADR-0223, #699)" \
    "set KDIVE_LIBVIRT_URI=qemu:///session (worker-owned QEMU), or grant the worker group read access to the libvirt/virtlogd output; build and kdump capture still work as-is"
fi

# ── Summary ──────────────────────────────────────────────────────────────────
if ((fail)); then
  printf "\n=== local-libvirt host is NOT ready (see FAIL entries above) ===\n" >&2
  exit 1
fi
printf "\n=== local-libvirt host is ready ===\n" >&2
