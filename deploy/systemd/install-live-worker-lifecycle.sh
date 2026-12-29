#!/bin/bash
set -euo pipefail

_created_source_link=""
_libvirt_family=""
_libvirt_daemon=""
_libvirt_executable=""
_libvirt_config=""
_libvirt_socket=""
_libvirt_pid=""
_libvirt_uri=""
_libvirt_tuple_action=""
_libvirt_tuple_pid=""
_libvirt_tuple_pid_live="false"
_libvirt_tuple_process_uid=""
_libvirt_tuple_process_name=""
_libvirt_tuple_socket_state="absent"
_libvirt_tuple_pid_identity=""
_libvirt_tuple_socket_identity=""
_libvirt_runtime_root=""
_libvirt_runtime_child=""
_libvirt_runtime_operator_uid=""
_libvirt_runtime_group_gid=""
_libvirt_runtime_root_locked="false"
_libvirt_runtime_child_locked="false"

_fixture_files=(
  manifest.yaml
  rootfs_catalog.toml
  profiles/console-ready_ppc64le.yaml
  profiles/console-ready_x86_64.yaml
)

_link_system_guestfs_binding() (
  local venv_python="$1" base_python system_site venv_site source
  local -a native_modules sources
  # The binding is a C extension for one interpreter ABI and has no PyPI package, so it is linked
  # from the interpreter this venv was built on, whose site-packages is where a system package or a
  # from-source build installs it. Ubuntu 26.04 and Fedora 44 ship the project's 3.14 as
  # /usr/bin/python3 with the distro binding. Enterprise Linux ships 3.12 there, packages 3.14
  # separately, and builds python3-libguestfs only for 3.12. The EL10 host role builds a
  # matching-source 3.14 binding into the base interpreter before this installer runs. A binding
  # copied into the venv by hand would not last either:
  # _prepare_attested_runtime_root empties the runtime root on every run. This venv is the worker
  # that provisions, and provisioning extracts the baseline kernel through the binding (ADR-0272),
  # as do build-fs, built-kernel staging, external boot and local kdump capture, so a missing
  # binding fails the install. Failing rather than warning is deliberate: the play runs this
  # installer with its output censored and reports stderr only on a non-zero exit. The base is
  # whichever python3.14 uv selected from PATH below, so a non-distro 3.14 earlier on PATH needs
  # its own binding; the failure names that interpreter so the operator can see which one it was.
  base_python="$(readlink -f -- "$venv_python")"
  system_site="$(
    "$base_python" -c \
      'import guestfs, pathlib; print(pathlib.Path(guestfs.__file__).resolve().parent)'
  )" || {
    echo "$base_python, the interpreter the lifecycle worker venv is built on, cannot import" \
      "the guestfs binding (error above), so there is nothing to link. The lifecycle worker" \
      "needs it to provision (baseline-kernel extraction), build-fs, stage built kernels," \
      "external boot and local kdump capture. Install the distribution's binding for that" \
      "interpreter (python3-guestfs on Debian/Ubuntu, python3-libguestfs on Fedora), then" \
      "re-run this installer. On Enterprise Linux 10, apply the local_worker_host role" \
      "with CRB/CodeReady Builder and a distribution source repository enabled; it builds" \
      "the matching Python 3.14 binding before worker installation" \
      "(docs/operating/install.md)." >&2
    return 1
  }
  venv_site="$(
    "$venv_python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))'
  )"
  [[ -d $venv_site && ! -L $venv_site ]] || {
    echo "lifecycle worker venv site-packages is not a real directory: $venv_site" >&2
    return 1
  }
  shopt -s nullglob
  native_modules=("$system_site"/libguestfsmod*.so)
  ((${#native_modules[@]} > 0)) || {
    echo "system guestfs native module is absent from $system_site" >&2
    return 1
  }
  sources=("$system_site/guestfs.py" "${native_modules[@]}")
  for source in "${sources[@]}"; do
    [[ -f $source ]] || {
      echo "system guestfs binding file is absent: $source" >&2
      return 1
    }
    ln -sfnT -- "$source" "$venv_site/$(basename -- "$source")"
  done
  "$venv_python" -c 'import guestfs' || {
    echo "lifecycle worker venv cannot import the linked guestfs binding" >&2
    return 1
  }
)

_require_real_directory() {
  local path="$1" owner="$2" group="$3" mode="$4"
  if [[ -e $path || -L $path ]]; then
    [[ -d $path && ! -L $path ]] || {
      echo "fixture directory must be a real directory: $path" >&2
      return 1
    }
  else
    install -d -o "$owner" -g "$group" -m "$mode" -- "$path"
  fi
  chown -h "$owner:$group" -- "$path"
  chmod "$mode" -- "$path"
}

_check_host_dump_acl() {
  python3 - <<'PYTHON'
import os
from pathlib import Path

root = Path('/var/lib/kdive/host-dump')
try:
    for path, forbidden in (
        (root.parent, {'system.posix_acl_default'}),
        (root, {'system.posix_acl_access', 'system.posix_acl_default'}),
    ):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if path == root:
                continue
            raise
        try:
            if forbidden.intersection(os.listxattr(fd)):
                raise SystemExit('host_dump preparation refuses ACLs; inspect and remove '
                                 'the incompatible ACLs before rerunning host preparation')
        finally:
            os.close(fd)
except OSError as exc:
    raise SystemExit('host_dump ACL safety cannot be established; inspect the real spool '
                     'path and ACL access before rerunning host preparation') from exc
PYTHON
}

_label_host_dump_spool() {
  local mode
  if ! command -v getenforce >/dev/null; then
    return 0
  fi
  mode="$(getenforce)"
  [[ $mode == Enforcing ]] || return 0
  if ! command -v semanage >/dev/null || ! command -v restorecon >/dev/null; then
    echo "host_dump SELinux preparation requires semanage and restorecon; install policycoreutils-python-utils" >&2
    return 1
  fi
  if ! semanage fcontext -a -t svirt_image_t '/var/lib/kdive/host-dump(/.*)?'; then
    semanage fcontext -m -t svirt_image_t '/var/lib/kdive/host-dump(/.*)?' || return
  fi
  restorecon -R /var/lib/kdive/host-dump
}

_fixture_inventory_is_exact() {
  local catalog="$1" entry relative
  [[ -d $catalog && ! -L $catalog ]] || return 1
  while IFS= read -r entry; do
    case "$entry" in
    d:profiles | f:manifest.yaml | f:rootfs_catalog.toml | \
      f:profiles/console-ready_ppc64le.yaml | f:profiles/console-ready_x86_64.yaml) ;;
    *) return 1 ;;
    esac
  done < <(find -P "$catalog" -mindepth 1 -printf '%y:%P\n')
  for relative in "${_fixture_files[@]}"; do
    [[ -f $catalog/$relative && ! -L $catalog/$relative ]] || return 1
  done
}

_fixture_source_is_safe() {
  local current="$1"
  while [[ $current != / ]]; do
    [[ ! -L $current && -d $current ]] || return 1
    current="$(dirname -- "$current")"
  done
}

_fixture_catalog_matches() {
  local source="$1" destination="$2" owner="$3" group="$4" relative metadata
  _fixture_inventory_is_exact "$destination" || return 1
  [[ "$(stat -c '%u:%g:%a' "$destination")" == "$owner:$group:750" ]] || return 1
  [[ "$(stat -c '%u:%g:%a' "$destination/profiles")" == "$owner:$group:750" ]] || return 1
  for relative in "${_fixture_files[@]}"; do
    cmp -s -- "$source/$relative" "$destination/$relative" || return 1
    metadata="$(stat -c '%u:%g:%a' "$destination/$relative")"
    [[ $metadata == "$owner:$group:640" ]] || return 1
  done
}

_clear_fixture_catalog() {
  local catalog="$1"
  _fixture_inventory_is_exact "$catalog" || {
    [[ -d $catalog && ! -L $catalog ]] || return 1
  }
  find -P "$catalog" -mindepth 1 -delete
}

install_fixed_fixture_catalog() (
  local source_catalog="$1" destination_catalog="$2" owner="$3" group="$4"
  local fixture_parent stage relative
  if ! _fixture_source_is_safe "$source_catalog" || ! _fixture_inventory_is_exact "$source_catalog"; then
    echo "fixed local-libvirt fixture catalog has an unsafe inventory" >&2
    return 1
  fi
  fixture_parent="$(dirname -- "$destination_catalog")"
  _require_real_directory "$fixture_parent" "$owner" "$group" 0750 || return 1
  if [[ -e $destination_catalog || -L $destination_catalog ]]; then
    [[ -d $destination_catalog && ! -L $destination_catalog ]] || {
      echo "fixture catalog destination must be a real directory" >&2
      return 1
    }
  fi
  _fixture_catalog_matches "$source_catalog" "$destination_catalog" "$owner" "$group" && exit 0
  stage="$(mktemp -d "$fixture_parent/.fixture-stage.XXXXXX")"
  trap 'find -P "$stage" -mindepth 1 -delete 2>/dev/null || :; rmdir "$stage" 2>/dev/null || :' EXIT
  install -d -m 0700 -- "$stage/profiles"
  for relative in "${_fixture_files[@]}"; do
    cp --no-dereference -- "$source_catalog/$relative" "$stage/$relative"
  done
  _fixture_inventory_is_exact "$stage" || return 1
  _require_real_directory "$destination_catalog" "$owner" "$group" 0750 || return 1
  _clear_fixture_catalog "$destination_catalog" || return 1
  install -d -o "$owner" -g "$group" -m 0750 -- "$destination_catalog/profiles"
  for relative in "${_fixture_files[@]}"; do
    install -o "$owner" -g "$group" -m 0640 -- "$stage/$relative" "$destination_catalog/$relative"
  done
)

_libvirt_tuple_error() {
  local reason="$1" socket_path="$2" pid_path="$3"
  echo "contradictory selected libvirt tuple: $reason; $socket_path and $pid_path left untouched." \
    "Recovery: inspect those exact paths and their owning process, correct the evidence, then rerun." >&2
  return 1
}

_libvirt_cleanup_error() {
  local reason="$1" socket_path="$2" pid_path="$3"
  echo "selected libvirt stale cleanup failed: $reason; start is blocked." \
    "Recovery: inspect $socket_path and $pid_path, correct the exact residue, then rerun." >&2
  return 1
}

_restore_libvirt_runtime() {
  local restore_status=0 authority expected_authority

  expected_authority="$_libvirt_runtime_operator_uid:$_libvirt_runtime_group_gid:750"

  if [[ $_libvirt_runtime_child_locked == true ]]; then
    if ! chown -h "$_libvirt_runtime_operator_uid:$_libvirt_runtime_group_gid" \
      "$_libvirt_runtime_child" || ! chmod 0750 "$_libvirt_runtime_child"; then
      echo "could not restore operator ownership on $_libvirt_runtime_child" >&2
      restore_status=1
    else
      authority="$(stat -c '%u:%g:%a' "$_libvirt_runtime_child" 2>/dev/null || :)"
      [[ $authority == "$expected_authority" ]] || restore_status=1
    fi
  fi
  if [[ $_libvirt_runtime_root_locked == true ]]; then
    if ! chown -h "$_libvirt_runtime_operator_uid:$_libvirt_runtime_group_gid" \
      "$_libvirt_runtime_root" || ! chmod 0750 "$_libvirt_runtime_root"; then
      echo "could not restore operator ownership on $_libvirt_runtime_root" >&2
      restore_status=1
    else
      authority="$(stat -c '%u:%g:%a' "$_libvirt_runtime_root" 2>/dev/null || :)"
      [[ $authority == "$expected_authority" ]] || restore_status=1
    fi
  fi
  if [[ $restore_status -eq 0 ]]; then
    _libvirt_runtime_child_locked="false"
    _libvirt_runtime_root_locked="false"
  fi
  return "$restore_status"
}

_lock_libvirt_runtime() {
  local runtime_parent="$1" runtime_root="$2" operator_uid="$3" group_gid="$4"
  local lock_uid="$5" lock_gid="${6:-$5}"

  _libvirt_runtime_root="$runtime_root"
  _libvirt_runtime_child="$runtime_root/libvirt"
  _libvirt_runtime_operator_uid="$operator_uid"
  _libvirt_runtime_group_gid="$group_gid"
  _libvirt_runtime_root_locked="false"
  _libvirt_runtime_child_locked="false"
  if [[ -L $runtime_parent || (-e $runtime_parent && ! -d $runtime_parent) ]]; then
    echo "libvirt runtime parent must be a real directory: $runtime_parent" >&2
    return 1
  fi
  [[ -d $runtime_parent ]] || mkdir -- "$runtime_parent"
  chown -h "$lock_uid:$lock_gid" "$runtime_parent"
  chmod 0755 "$runtime_parent"
  if [[ -L $runtime_root || (-e $runtime_root && ! -d $runtime_root) ]]; then
    echo "libvirt runtime root must be a real directory: $runtime_root" >&2
    return 1
  fi
  [[ -d $runtime_root ]] || mkdir -- "$runtime_root"
  chown -h "$lock_uid:$group_gid" "$runtime_root"
  chmod 0750 "$runtime_root"
  _libvirt_runtime_root_locked="true"
  if [[ -L $_libvirt_runtime_child ||
    (-e $_libvirt_runtime_child && ! -d $_libvirt_runtime_child) ]]; then
    echo "libvirt runtime child must be a real directory: $_libvirt_runtime_child" >&2
    _restore_libvirt_runtime || :
    return 1
  fi
  [[ -d $_libvirt_runtime_child ]] || mkdir -- "$_libvirt_runtime_child"
  chown -h "$lock_uid:$group_gid" "$_libvirt_runtime_child"
  chmod 0750 "$_libvirt_runtime_child"
  _libvirt_runtime_child_locked="true"
}

# The directories _lock_libvirt_runtime just created live on /run, which is tmpfs: they are gone
# after the next reboot and nothing else recreates them. kdive-libvirtd-live.service names the
# pid file under the child directory but cannot create it -- a user unit runs as the operator,
# and /run/kdive is root-owned 0755 -- so a missing root leaves that unit restart-looping on
# `libvirtd: error: Unable to obtain pidfile`, and every entry point that resolves the published
# session URI then fails with "dedicated session daemon could not be started". A tmpfiles rule is
# the only mechanism that runs as root early enough: systemd-tmpfiles-setup.service is ordered in
# sysinit.target, well before any lingering user manager starts this unit.
#
# Modes and ownership mirror _lock_libvirt_runtime's post-restore state exactly. Keep the two in
# agreement -- tmpfiles reapplies them on every boot, so a disagreement here silently overwrites
# what the installer set.
_install_libvirt_runtime_tmpfiles() {
  local conf=/etc/tmpfiles.d/kdive-live-libvirt.conf tmpfiles_temp=""

  install -d -o root -g root -m 0755 /etc/tmpfiles.d
  # Staged then installed, like every other file this script writes, so an interrupted run
  # cannot leave a half-written rule in place. The template deliberately ends in random
  # characters rather than `.conf`: systemd-tmpfiles reads only `*.conf`, so a stray temp left
  # by a signal is inert rather than a parse error on the next boot.
  tmpfiles_temp="$(mktemp /etc/tmpfiles.d/.kdive-live-libvirt.XXXXXX)"
  cat >"$tmpfiles_temp" <<TMPFILES
# Managed by deploy/systemd/install-live-worker-lifecycle.sh -- do not edit by hand.
# Recreates the dedicated session libvirt runtime root on every boot. /run is tmpfs, so the
# directories the installer creates do not survive one, and kdive-libvirtd-live.service cannot
# create them itself.
d /run/kdive 0755 root root -
d /run/kdive/live-libvirt 0750 ${operator} ${libvirt_group} -
d /run/kdive/live-libvirt/libvirt 0750 ${operator} ${libvirt_group} -
# The environment and commands of the live server and reconciler, which hold passwords.
d /run/kdive/live-stack 0700 ${operator} root -
TMPFILES
  install -o root -g root -m 0644 "$tmpfiles_temp" "$conf"
  unlink "$tmpfiles_temp"

  # Apply now as well as at boot, so an installer run repairs a host whose runtime root is
  # already missing without waiting for a reboot.
  if command -v systemd-tmpfiles >/dev/null 2>&1; then
    systemd-tmpfiles --create "$conf" || {
      echo "systemd-tmpfiles could not apply ${conf}; the session libvirt runtime root may be missing" >&2
      return 1
    }
  fi
}

_inspect_libvirt_pid() {
  local pid_path="$1" operator_uid="$2" socket_path="$3"
  local authority pid_mode

  [[ -e $pid_path || -L $pid_path ]] || return 0
  if [[ ! -f $pid_path || -L $pid_path ]]; then
    _libvirt_tuple_error "pid residue has wrong type" "$socket_path" "$pid_path"
    return
  fi
  authority="$(stat -c '%u:%a' "$pid_path")"
  pid_mode="${authority#*:}"
  if [[ ${authority%%:*} != "$operator_uid" ]] ||
    ((!(8#$pid_mode & 8#400) || (8#$pid_mode & 8#022))); then
    _libvirt_tuple_error "pid residue has wrong authority" "$socket_path" "$pid_path"
    return
  fi
  _libvirt_tuple_pid="$(<"$pid_path")"
  if [[ ! $_libvirt_tuple_pid =~ ^[1-9][0-9]*$ ]]; then
    _libvirt_tuple_error "pid residue is not one numeric pid" "$socket_path" "$pid_path"
    return
  fi
  _libvirt_tuple_pid_identity="$(stat -c '%d:%i:%u:%a' "$pid_path")"
  if ! kill -0 "$_libvirt_tuple_pid" 2>/dev/null; then
    return 0
  fi
  _libvirt_tuple_pid_live="true"
  if ! _libvirt_tuple_process_uid="$(stat -c '%u' "/proc/$_libvirt_tuple_pid")" ||
    ! IFS= read -r _libvirt_tuple_process_name <"/proc/$_libvirt_tuple_pid/comm"; then
    _libvirt_tuple_error "pid process changed during inspection" "$socket_path" "$pid_path"
  fi
}

_probe_libvirt_socket() {
  /usr/bin/python3 - "$1" <<'PY'
import socket
import sys

client = socket.socket(socket.AF_UNIX)
client.settimeout(0.5)
try:
    client.connect(sys.argv[1])
except ConnectionRefusedError:
    raise SystemExit(3)
except OSError:
    raise SystemExit(4)
finally:
    client.close()
PY
}

_inspect_libvirt_socket() {
  local socket_path="$1" operator_uid="$2" group_gid="$3" pid_path="$4"
  local authority probe_status

  [[ -e $socket_path || -L $socket_path ]] || return 0
  if [[ ! -S $socket_path || -L $socket_path ]]; then
    _libvirt_tuple_error "socket residue has wrong type" "$socket_path" "$pid_path"
    return
  fi
  authority="$(stat -c '%u:%g:%a' "$socket_path")"
  if [[ $authority != "$operator_uid:$group_gid:770" ]]; then
    _libvirt_tuple_error "socket residue has wrong authority" "$socket_path" "$pid_path"
    return
  fi
  _libvirt_tuple_socket_identity="$(stat -c '%d:%i:%u:%g:%a' "$socket_path")"
  if _probe_libvirt_socket "$socket_path"; then
    _libvirt_tuple_socket_state="live"
    return 0
  else
    probe_status=$?
  fi
  if [[ $probe_status -eq 3 ]]; then
    _libvirt_tuple_socket_state="stale"
    return 0
  fi
  _libvirt_tuple_error "socket listener state is indeterminate" "$socket_path" "$pid_path"
}

_verify_stale_libvirt_tuple_unchanged() {
  local socket_path="$1" pid_path="$2"
  local current_identity probe_status

  if [[ -n $_libvirt_tuple_pid_identity ]]; then
    current_identity="$(stat -c '%d:%i:%u:%a' "$pid_path" 2>/dev/null || :)"
    if kill -0 "$_libvirt_tuple_pid" 2>/dev/null ||
      [[ $current_identity != "$_libvirt_tuple_pid_identity" ]]; then
      _libvirt_tuple_error "pid residue changed during inspection" "$socket_path" "$pid_path"
      return
    fi
  fi
  if [[ -n $_libvirt_tuple_socket_identity ]]; then
    current_identity="$(stat -c '%d:%i:%u:%g:%a' "$socket_path" 2>/dev/null || :)"
    if [[ $current_identity != "$_libvirt_tuple_socket_identity" ]]; then
      _libvirt_tuple_error "socket residue changed during inspection" "$socket_path" "$pid_path"
      return
    fi
    if _probe_libvirt_socket "$socket_path"; then
      _libvirt_tuple_error "socket gained a listener during inspection" "$socket_path" "$pid_path"
      return
    else
      probe_status=$?
    fi
    if [[ $probe_status -ne 3 ]]; then
      _libvirt_tuple_error "socket state changed during inspection" "$socket_path" "$pid_path"
      return
    fi
  fi
}

_remove_stale_libvirt_tuple() {
  local socket_path="$1" pid_path="$2"

  _verify_stale_libvirt_tuple_unchanged "$socket_path" "$pid_path" || return
  if [[ -n $_libvirt_tuple_pid_identity ]] && ! unlink "$pid_path"; then
    _libvirt_cleanup_error "could not remove stale pid residue" "$socket_path" "$pid_path"
    return
  fi
  if [[ -n $_libvirt_tuple_socket_identity ]] && ! unlink "$socket_path"; then
    _libvirt_cleanup_error "could not remove stale socket residue" "$socket_path" "$pid_path"
    return
  fi
  if [[ -e $pid_path || -L $pid_path || -e $socket_path || -L $socket_path ]]; then
    _libvirt_cleanup_error "stale residue survived exact removal" "$socket_path" "$pid_path"
    return
  fi
}

_reconcile_libvirt_tuple() {
  local socket_path="$1" pid_path="$2" daemon="$3" operator_uid="$4" group_gid="$5"

  _libvirt_tuple_action=""
  _libvirt_tuple_pid=""
  _libvirt_tuple_pid_live="false"
  _libvirt_tuple_process_uid=""
  _libvirt_tuple_process_name=""
  _libvirt_tuple_socket_state="absent"
  _libvirt_tuple_pid_identity=""
  _libvirt_tuple_socket_identity=""
  _inspect_libvirt_pid "$pid_path" "$operator_uid" "$socket_path" || return
  _inspect_libvirt_socket "$socket_path" "$operator_uid" "$group_gid" "$pid_path" || return

  if [[ $_libvirt_tuple_pid_live == true ]]; then
    if [[ $_libvirt_tuple_process_uid != "$operator_uid" ||
      $_libvirt_tuple_process_name != "$daemon" || $_libvirt_tuple_socket_state != live ]]; then
      _libvirt_tuple_error "live pid, daemon identity, and socket do not agree" \
        "$socket_path" "$pid_path"
      return
    fi
    _libvirt_tuple_action="adopt"
    return 0
  fi
  if [[ $_libvirt_tuple_socket_state == live ]]; then
    _libvirt_tuple_error "socket has a listener without the exact selected pid" \
      "$socket_path" "$pid_path"
    return
  fi
  _remove_stale_libvirt_tuple "$socket_path" "$pid_path" || return
  _libvirt_tuple_action="start"
}

# `--daemon` returns once the daemon has written its pid file and is listening, but libvirt
# initializes its drivers only afterwards, in a background thread, and accepts no client until
# that finishes. Driver initialization creates state directories under the runtime tree, so
# locking the tree before it is done makes initialization fail and the daemon exit (#3208). A
# completed client connection is the first outside sign that it is done. Every check here is
# read-only: the tree stays exactly as the daemon is writing it. The operator owns the tree until
# the lock and can repoint the pid file at anything, so it is read as the operator, with a bound.
_await_libvirt_daemon_ready() {
  local pid_path="$1" operator="$2" uri="$3" timeout_seconds="$4" deadline pid="" probe_error=""

  deadline=$((SECONDS + timeout_seconds))
  while ((SECONDS < deadline)); do
    if [[ -z $pid && -f $pid_path && ! -L $pid_path ]]; then
      pid="$(
        timeout -k 1 1 runuser -u "$operator" -- head -c 32 -- "$pid_path" 2>/dev/null
      )" || pid=""
      [[ $pid =~ ^[1-9][0-9]*$ ]] || pid=""
    fi
    if [[ -n $pid ]] && ! kill -0 "$pid" 2>/dev/null; then
      echo "session libvirt daemon $pid exited during initialization" >&2
      return 1
    fi
    if [[ -n $pid ]] && probe_error="$(
      timeout 5 runuser -u "$operator" -- virsh -q -c "$uri" uri 2>&1 >/dev/null
    )"; then
      return 0
    fi
    sleep 0.2
  done
  echo "session libvirt daemon was not ready within ${timeout_seconds}s;" \
    "last probe: ${probe_error:-none}" >&2
  return 1
}

# A daemonized libvirt daemon detaches from the installer's stderr. Where journald runs it logs
# there; otherwise to ~/.cache/libvirt/<daemon>.log of the account it runs as.
_report_libvirt_daemon_log() {
  local operator_uid="$1" daemon="$2" since="$3"

  echo "the daemon's own journal since its launch:" >&2
  journalctl --no-pager --quiet --output=short-iso --lines=40 --since="@$since" \
    "_UID=$operator_uid" "_COMM=$daemon" >&2 || :
  echo "(without journald the daemon logs to ~/.cache/libvirt/$daemon.log of uid $operator_uid)" >&2
}

_start_libvirt_daemon() {
  local runtime_parent="$1" runtime_root="$2" operator="$3" operator_uid="$4" group_gid="$5"
  local lock_uid="$6" libvirt_pid_path libvirt_socket_path launched_at ready=true

  if ! command -v virsh >/dev/null; then
    echo "virsh is required to confirm the session libvirt daemon is ready" >&2
    return 1
  fi
  libvirt_pid_path="$runtime_root/libvirt/$_libvirt_pid"
  libvirt_socket_path="$runtime_root/libvirt/$_libvirt_socket"
  launched_at="$(date +%s)"
  # Launch with explicit core and memlock limits rather than whatever the escalation path left.
  # The session daemon starts QEMU workloads and needs to pass both limits through. We are root
  # here, so raising their hard limits is permitted before runuser drops privileges.
  if ! prlimit --memlock=unlimited --core=unlimited -- runuser -u "$operator" -- \
    env XDG_RUNTIME_DIR="$runtime_root" \
    "$_libvirt_executable" --daemon --config "/etc/kdive/$_libvirt_config" \
    --pid-file "$libvirt_pid_path"; then
    echo "selected $_libvirt_family $_libvirt_daemon failed to start" >&2
    _report_libvirt_daemon_log "$operator_uid" "$_libvirt_daemon" "$launched_at"
    return 1
  fi
  _await_libvirt_daemon_ready "$libvirt_pid_path" "$operator" "$_libvirt_uri" 60 || ready=false
  _lock_libvirt_runtime "$runtime_parent" "$runtime_root" \
    "$operator_uid" "$group_gid" "$lock_uid" "$lock_uid"
  _reconcile_libvirt_tuple "$libvirt_socket_path" "$libvirt_pid_path" "$_libvirt_daemon" \
    "$operator_uid" "$group_gid"
  _restore_libvirt_runtime
  if [[ $ready != true || $_libvirt_tuple_action != adopt ]]; then
    echo "selected $_libvirt_family $_libvirt_daemon did not produce a complete live tuple;" \
      "inspect $libvirt_pid_path and $libvirt_socket_path, then rerun" >&2
    _report_libvirt_daemon_log "$operator_uid" "$_libvirt_daemon" "$launched_at"
    return 1
  fi
}

_select_libvirt_tuple() {
  local os_release="$1"
  local ID="" ID_LIKE="" distro_tokens

  if [[ ! -r $os_release ]]; then
    echo "cannot read distro identity from $os_release" >&2
    return 1
  fi
  # shellcheck disable=SC1090 # The caller supplies the os-release path for isolated tests.
  source "$os_release"
  distro_tokens=" ${ID:-} ${ID_LIKE:-} "
  case "$distro_tokens" in
  *" debian "* | *" ubuntu "*)
    _libvirt_family="Debian-family"
    _libvirt_daemon="libvirtd"
    _libvirt_config="libvirtd-live.conf"
    _libvirt_socket="libvirt-sock"
    _libvirt_pid="libvirtd.pid"
    _libvirt_uri="qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock"
    ;;
  *" rhel "* | *" fedora "* | *" centos "* | *" rocky "* | *" almalinux "*)
    _libvirt_family="Red Hat-family"
    _libvirt_daemon="virtqemud"
    _libvirt_config="virtqemud-live.conf"
    _libvirt_socket="virtqemud-sock"
    _libvirt_pid="virtqemud.pid"
    _libvirt_uri="qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/virtqemud-sock"
    ;;
  *" suse "* | *" sles "* | *" opensuse "* | *" opensuse-tumbleweed "*)
    _libvirt_family="SUSE-family"
    _libvirt_daemon="virtqemud"
    _libvirt_config="virtqemud-live.conf"
    _libvirt_socket="virtqemud-sock"
    _libvirt_pid="virtqemud.pid"
    _libvirt_uri="qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/virtqemud-sock"
    ;;
  *)
    echo "unsupported distro family in $os_release (ID=${ID:-unset}, ID_LIKE=${ID_LIKE:-unset})" >&2
    return 1
    ;;
  esac

  if ! _libvirt_executable="$(command -v "$_libvirt_daemon")"; then
    echo "selected $_libvirt_family $_libvirt_daemon executable is missing" >&2
    return 1
  fi
}

_prepare_attested_runtime_root() {
  local runtime_root="$1" owner="$2" group="$3" parent owner_uid group_gid
  local current_uid current_gid current_mode
  parent="$(dirname -- "$runtime_root")"
  if [[ ! -d $parent || -L $parent ]]; then
    echo "lifecycle-runtime-error component=lifecycle_runtime_parent reason=not_real_directory" >&2
    return 1
  fi
  install -d -o "$owner" -g "$group" -m 0755 -- "$parent"
  if [[ -L $runtime_root || (-e $runtime_root && ! -d $runtime_root) ]]; then
    echo "lifecycle-runtime-error component=lifecycle_runtime_root reason=not_real_directory" >&2
    return 1
  fi
  owner_uid="$(id -u "$owner" 2>/dev/null || printf '%s' "$owner")"
  group_gid="$(getent group "$group" 2>/dev/null | cut -d: -f3 || printf '%s' "$group")"
  if [[ -d $runtime_root ]]; then
    read -r current_uid current_gid current_mode < <(stat -Lc '%u %g %a' "$runtime_root")
    if [[ $current_uid != "$owner_uid" || $current_gid != "$group_gid" ||
      $current_mode != 755 ]]; then
      echo "lifecycle-runtime-error component=lifecycle_runtime_root reason=untrusted_existing" >&2
      return 1
    fi
  fi
  install -d -o "$owner" -g "$group" -m 0755 -- "$runtime_root"
  find -P "$runtime_root" -xdev -mindepth 1 -delete
}

_harden_runtime_tree() {
  local runtime_root="$1"
  if [[ ! -d $runtime_root || -L $runtime_root ]]; then
    echo "refusing non-directory lifecycle runtime root" >&2
    return 1
  fi
  find -P "$runtime_root" -xdev \( -type f -o -type d \) -exec chmod go-w -- {} +
  chmod 0755 -- "$runtime_root"
}

_prepare_source_link() {
  local source_root="$1" install_link="$2"
  if [[ -L $install_link ]] &&
    [[ $(readlink -f "$install_link") == "$(readlink -f "$source_root")" ]]; then
    return
  fi
  if [[ -e $install_link || -L $install_link ]]; then
    echo "$install_link already exists and does not name --source" >&2
    return 1
  fi
  ln -s "$source_root" "$install_link"
  _created_source_link="$install_link"
}

_cleanup_source_link() {
  if [[ -n $_created_source_link && -L $_created_source_link ]]; then
    unlink "$_created_source_link"
  fi
  _created_source_link=""
}

# Resolve before host mutation or reading secrets. Explicit provisioning selection uses
# the root-controlled canonical path; default direct callers retain their PATH contract.
_resolve_uv_bin() {
  local resolved candidate metadata owner mode version
  if (($#)); then
    resolved="$1"
    if [[ $resolved != /* || ! -f $resolved || ! -x $resolved ]]; then
      echo "uv selection must be an absolute executable regular file; supply --uv PATH to the installed uv." >&2
      return 1
    fi
    resolved="$(readlink -e -- "$resolved")" || return 1
    candidate="$resolved"
    while :; do
      metadata="$(stat -c '%u %a' -- "$candidate")" || return 1
      read -r owner mode <<<"$metadata"
      if [[ $owner != 0 ]] || (((8#$mode & 0022) != 0)); then
        echo "uv selection has unsafe ownership or permissions at $candidate; use a root-owned path without group/other write access." >&2
        return 1
      fi
      [[ $candidate != / ]] || break
      candidate="${candidate%/*}"
      [[ -n $candidate ]] || candidate=/
    done
  else
    resolved="$(command -v uv 2>/dev/null)" || resolved=""
    if [[ $resolved != /* || ! -f $resolved || ! -x $resolved ]]; then
      echo "uv is not resolvable as an executable from PATH=$PATH; sudo secure_path may hide it. Supply --uv PATH to the installed root-owned uv." >&2
      return 1
    fi
  fi
  if ! version="$("$resolved" --version </dev/null 2>/dev/null)" || [[ ! $version =~ ^uv\ [0-9]+\.[0-9]+\.[0-9]+($|[[:space:]]) ]]; then
    echo "uv selection at $resolved did not identify a working uv; supply --uv PATH to a working installation." >&2
    return 1
  fi
  printf '%s\n' "$resolved"
}

# Append, never replace, an existing worker's supplementary groups: the local_worker_host role
# adds each worker to the authority client group (ADR-0619) before the playbook runs this
# installer, and a replacing `usermod -G` stripped it (#2925). Appending no longer prunes, so
# refuse the memberships deploy/systemd/README.md says a worker never holds.
_converge_worker_account() {
  local worker="$1" libvirt_group="$2" control_group="$3" held group
  local -a held_groups
  getent group "$worker" >/dev/null || groupadd --system "$worker"
  if ! getent passwd "$worker" >/dev/null; then
    useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin \
      --gid "$worker" --groups "$libvirt_group,kvm" "$worker"
    return
  fi
  held="$(id -nG "$worker")"
  read -ra held_groups <<<"$held"
  for group in "${held_groups[@]}"; do
    case "$group" in
    "$control_group" | sudo | wheel | docker)
      echo "$worker belongs to the $group group, which a fixed worker must never hold;" \
        "remove it with 'gpasswd -d $worker $group' and re-run this installer" >&2
      return 1
      ;;
    esac
  done
  usermod -a -G "$libvirt_group,kvm" "$worker"
}

if [[ ${BASH_SOURCE[0]} != "$0" ]]; then
  return 0
fi

usage() {
  echo "usage: $0 --operator USER --source PATH [--uv PATH]" >&2
  exit 2
}

operator=""
source_root=""
uv_selection=()
while (($#)); do
  case "$1" in
  --operator)
    [[ $# -ge 2 ]] || usage
    operator="$2"
    shift 2
    ;;
  --source)
    [[ $# -ge 2 ]] || usage
    source_root="$2"
    shift 2
    ;;
  --uv)
    [[ $# -ge 2 ]] || usage
    uv_selection=("$2")
    shift 2
    ;;
  *) usage ;;
  esac
done

[[ $EUID -eq 0 ]] || {
  echo "install-live-worker-lifecycle.sh must run as root" >&2
  exit 1
}
[[ -n $operator && -d $source_root ]] || usage
[[ -d $source_root/fixtures/local-libvirt ]] || {
  echo "fixed local-libvirt fixture catalog is missing from the installation source" >&2
  exit 1
}
uv_bin="$(_resolve_uv_bin "${uv_selection[@]}")" || exit 1
operator_uid="$(id -u "$operator")"
_select_libvirt_tuple /etc/os-release
IFS= read -r witness_dsn || [[ -n $witness_dsn ]]
[[ -n $witness_dsn ]] || {
  echo "witness DSN on standard input must be non-empty" >&2
  exit 1
}

control_group="kdive-live-control"
libvirt_group="kdive-live-libvirt"
state_root="/var/lib/kdive/live-workers"
credential_temp=""
config_temp=""
revision_temp=""
uri_temp=""
unit_temp=""
manifest_temp=""

cleanup() {
  if ! _restore_libvirt_runtime; then
    echo "live-libvirt runtime ownership restoration failed; inspect before retrying" >&2
  fi
  [[ -z $credential_temp || ! -e $credential_temp ]] || unlink "$credential_temp"
  [[ -z $config_temp || ! -e $config_temp ]] || unlink "$config_temp"
  [[ -z $revision_temp || ! -e $revision_temp ]] || unlink "$revision_temp"
  [[ -z $uri_temp || ! -e $uri_temp ]] || unlink "$uri_temp"
  [[ -z $unit_temp || ! -e $unit_temp ]] || unlink "$unit_temp"
  [[ -z $manifest_temp || ! -e $manifest_temp ]] || unlink "$manifest_temp"
  _cleanup_source_link
}
trap cleanup EXIT

getent group "$control_group" >/dev/null || groupadd --system "$control_group"
getent group "$libvirt_group" >/dev/null || groupadd --system "$libvirt_group"
getent group kdive-service-run >/dev/null || groupadd --system kdive-service-run
getent group kvm >/dev/null || {
  echo "the required host KVM group is missing" >&2
  exit 1
}
IFS=: read -r _ _ libvirt_group_gid _ < <(getent group "$libvirt_group")
usermod -a -G "$control_group,$libvirt_group" "$operator"

for slot in {1..8}; do
  _converge_worker_account "kdive-worker-${slot}" "$libvirt_group" "$control_group"
done

install -d -o root -g root -m 0755 /usr/local/libexec /etc/kdive
# Traverse-only (0711), not 0700: the external-boot authority's non-root
# service account must reach its own private child (provider-authority,
# mode 0700) without listing siblings. Keep this in agreement with
# local_worker_host/tasks/worker_install_dirs.yml's mode for the same path
# (#2514) -- disagreement here makes the Ansible task flap `changed` forever.
install -d -o root -g root -m 0711 /etc/kdive/credentials
install -d -o root -g root -m 0755 "$state_root"
_prepare_attested_runtime_root /opt/kdive-live-worker-lifecycle root root
install -d -o root -g root -m 0711 "$state_root/slots"
_lock_libvirt_runtime /run/kdive /run/kdive/live-libvirt \
  "$operator_uid" "$libvirt_group_gid" 0 0
_restore_libvirt_runtime
_install_libvirt_runtime_tmpfiles
install -d -o "$operator" -g "$libvirt_group" -m 2770 \
  /var/lib/kdive/rootfs /var/lib/kdive/console \
  /var/lib/kdive/pcap /var/lib/kdive/build /var/lib/kdive/install
_require_real_directory /var/lib/kdive 0 0 0755
_check_host_dump_acl
_require_real_directory /var/lib/kdive/host-dump 0 "$libvirt_group_gid" 3770
_check_host_dump_acl
_label_host_dump_spool
_require_real_directory /var/lib/kdive/fixtures 0 "$libvirt_group_gid" 0750
install_fixed_fixture_catalog "$source_root/fixtures/local-libvirt" \
  /var/lib/kdive/fixtures/local-libvirt 0 "$libvirt_group_gid"

for slot in {1..8}; do
  install -d -o root -g "kdive-worker-${slot}" -m 0750 "$state_root/slots/${slot}"
done

install -o root -g root -m 0755 \
  "$source_root/deploy/systemd/bin/kdive-live-worker-gate" \
  /usr/local/libexec/kdive-live-worker-gate
install -o root -g root -m 0755 \
  "$source_root/deploy/systemd/bin/kdive-live-worker-lifecycle" \
  /usr/local/libexec/kdive-live-worker-lifecycle
for helper in kdive-service-witness kdive-service-run-end; do
  install -o root -g root -m 0755 "$source_root/deploy/systemd/bin/$helper" \
    "/usr/local/libexec/$helper"
done
for unit in kdive-live-worker@.service kdive-live-worker-lifecycle.socket \
  kdive-live-worker-lifecycle@.service kdive-service-witness.socket \
  kdive-service-witness@.service; do
  install -o root -g root -m 0644 "$source_root/deploy/systemd/system/$unit" \
    "/etc/systemd/system/$unit"
done
for unit in kdive-live-server.service kdive-live-reconciler.service; do
  # Not through /dev/stdin: uutils install refuses it when the destination exists.
  unit_temp="$(mktemp /etc/kdive/.live-worker-unit.XXXXXX)"
  sed "s/@OPERATOR@/$operator/" "$source_root/deploy/systemd/system/$unit" >"$unit_temp"
  install -o root -g root -m 0644 "$unit_temp" "/etc/systemd/system/$unit"
  unlink "$unit_temp"
  unit_temp=""
done
# The polkit package owns the mode of an existing directory.
[[ -d /etc/polkit-1/rules.d ]] || install -d -o root -g root -m 0755 /etc/polkit-1/rules.d
install -o root -g root -m 0644 \
  "$source_root/deploy/systemd/polkit/50-kdive-live-stack.rules" \
  /etc/polkit-1/rules.d/50-kdive-live-stack.rules

install -o root -g root -m 0644 "$source_root/deploy/systemd/$_libvirt_config" \
  "/etc/kdive/$_libvirt_config"

uri_temp="$(mktemp /etc/kdive/.live-worker-libvirt.env.XXXXXX)"
printf 'KDIVE_LIBVIRT_URI=%s\n' "$_libvirt_uri" >"$uri_temp"
install -o root -g root -m 0644 "$uri_temp" /etc/kdive/live-worker-libvirt.env
unlink "$uri_temp"
uri_temp=""

credential_temp="$(mktemp /etc/kdive/credentials/.live-worker-witness.dsn.XXXXXX)"
printf '%s\n' "$witness_dsn" >"$credential_temp"
install -o root -g root -m 0600 "$credential_temp" \
  /etc/kdive/credentials/live-worker-witness.dsn
unlink "$credential_temp"
credential_temp=""
config_temp="$(mktemp /etc/kdive/.live-worker-lifecycle.conf.XXXXXX)"
printf 'KDIVE_LIVE_WORKER_OPERATOR_UID=%s\n' "$operator_uid" >"$config_temp"
printf 'KDIVE_LIVE_WORKER_STATE_ROOT=%s\n' "$state_root" >>"$config_temp"
install -o root -g root -m 0600 "$config_temp" /etc/kdive/live-worker-lifecycle.conf
unlink "$config_temp"
config_temp=""

if [[ $source_root != /opt/kdive ]]; then
  _prepare_source_link "$source_root" /opt/kdive
fi
# A locked sync of the `live` group into a venv separate from the checkout: matches the
# `provider_authority_host` role's `UV_PROJECT_ENVIRONMENT` pattern
# (deploy/ansible/roles/provider_authority_host/tasks/install.yml). `--locked` fails the
# install instead of silently resolving a `uv.lock`-disagreeing `grpcio`; `--group live`
# supplies the `drgn` every debug-plane operation needs; `--no-dev` keeps ruff/ty/pytest out
# of the runtime venv; `--no-editable` installs the package rather than linking back to the
# checkout (kdive#2399, deviation 8 of the #2383 proof record).
# `--python-preference only-system` rather than a hard-coded `--python /usr/bin/python3`:
# that path is the project's Python on Ubuntu 26.04 and Fedora 44, but Enterprise Linux ships
# 3.12 there and packages the project's interpreter alongside it as /usr/bin/python3.14, so the
# hard-coded path failed the whole install with "requested interpreter resolved to Python
# 3.12.14, which is incompatible with the project's Python requirement". Letting uv discover a
# system interpreter keeps `UV_PYTHON_DOWNLOADS=never` hermetic while naming neither a path nor
# a version here — the requirement stays in pyproject.toml's `requires-python`, which is what
# uv matches against.
# `--reinstall-package kdive` because `--no-editable` installs a *copy*: uv keys the built wheel
# on the project name and version, so a checkout whose sources changed under an unchanged
# `version` in pyproject.toml re-syncs to the cached wheel and the venv silently keeps the old
# code. The lifecycle protocol identity is derived from that installed code
# (`lifecycle_protocol_identity`), so a stale copy makes `require_compatible_lifecycle` reject
# every request on a host provisioning just reported healthy. Only the project is reinstalled;
# third-party wheels stay cached (#2532).
# `GRPC_PYTHON_BUILD_SYSTEM_OPENSSL`/`_ZLIB`: grpcio (a core dependency via
# opentelemetry-exporter-otlp-proto-grpc) has no ppc64le wheel, and its vendored BoringSSL has
# no ppc64le target, so the source build needs the system OpenSSL/zlib. This installer runs as
# root under Ansible `become`, which does not carry an operator's exported flags, and root's `uv`
# cache is separate from the operator's, so the flags must be set here (#2666). Inert on an arch
# where grpcio installs from a wheel and never compiles.
UV_PROJECT_ENVIRONMENT=/opt/kdive-live-worker-lifecycle/.venv UV_PYTHON_DOWNLOADS=never \
  GRPC_PYTHON_BUILD_SYSTEM_OPENSSL=1 GRPC_PYTHON_BUILD_SYSTEM_ZLIB=1 \
  "$uv_bin" sync --locked --no-editable --no-dev --group live --reinstall-package kdive \
  --project /opt/kdive --python-preference only-system
_link_system_guestfs_binding /opt/kdive-live-worker-lifecycle/.venv/bin/python
chown -R root:root /opt/kdive-live-worker-lifecycle
# The readiness attestation rejects any replaceable ancestor, independent of the invoking umask.
_harden_runtime_tree /opt/kdive-live-worker-lifecycle

# The capture bootstrap manifest attests the interpreter and the installed package above, so it is
# derived from that venv and is only valid for it. Building it here keeps the two in step: every
# reinstall replaces the package the manifest describes, and a manifest that is stale or absent
# fails the worker's `capture_bootstrap_manifest` readiness check. That failure is silent in both
# directions — a not-ready worker skips `dequeue` (ADR-0090 s5) rather than erroring, so the queue
# simply never drains and neither the worker nor the caller reports anything. It must come after
# the hardening above, because the manifest records what it finds at that moment.
manifest_python=/opt/kdive-live-worker-lifecycle/.venv/bin/python
manifest_builder="$source_root/scripts/generate/build-capture-bootstrap-manifest.py"
manifest_source_root="$(
  "$manifest_python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))'
)"
manifest_temp="$(mktemp /var/tmp/.kdive-capture-bootstrap-manifest.XXXXXX)"
"$manifest_python" "$manifest_builder" build \
  --interpreter "$manifest_python" --source-root "$manifest_source_root" \
  --output "$manifest_temp"
"$manifest_python" "$manifest_builder" install \
  --staged "$manifest_temp" \
  --destination /usr/share/kdive/capture-bootstrap-manifest.json
"$manifest_python" "$manifest_builder" verify \
  --interpreter "$manifest_python" --source-root "$manifest_source_root" \
  --manifest /usr/share/kdive/capture-bootstrap-manifest.json
unlink "$manifest_temp"
manifest_temp=""

revision_temp="$(mktemp /opt/kdive-live-worker-lifecycle/.revision.XXXXXX)"
git -C "$source_root" rev-parse HEAD >"$revision_temp"
install -o root -g root -m 0444 "$revision_temp" \
  /opt/kdive-live-worker-lifecycle/revision
unlink "$revision_temp"
revision_temp=""

libvirt_socket_path="/run/kdive/live-libvirt/libvirt/$_libvirt_socket"
libvirt_pid_path="/run/kdive/live-libvirt/libvirt/$_libvirt_pid"
_lock_libvirt_runtime /run/kdive /run/kdive/live-libvirt \
  "$operator_uid" "$libvirt_group_gid" 0 0
_reconcile_libvirt_tuple "$libvirt_socket_path" "$libvirt_pid_path" "$_libvirt_daemon" \
  "$operator_uid" "$libvirt_group_gid"
libvirt_tuple_action="$_libvirt_tuple_action"
_restore_libvirt_runtime
if [[ $libvirt_tuple_action == start ]]; then
  _start_libvirt_daemon /run/kdive /run/kdive/live-libvirt \
    "$operator" "$operator_uid" "$libvirt_group_gid" 0
fi

systemctl daemon-reload
if ! systemctl enable --now kdive-live-worker-lifecycle.socket; then
  echo "could not enable the live-worker lifecycle socket" >&2
  systemctl status --no-pager --full kdive-live-worker-lifecycle.socket >&2 || :
  exit 1
fi
if ! systemctl enable --now kdive-service-witness.socket; then
  echo "could not enable the service witness socket" >&2
  systemctl status --no-pager --full kdive-service-witness.socket >&2 || :
  exit 1
fi

# Last: with the drop-in, a service needs the witness to start. The live stack starts its database
# itself, but the generic services run already, so for them the witness must first prove that it can
# record. Without --no-pager, `systemctl cat` fails under sudo on some hosts.
_install_service_run_drop_ins() {
  local unit
  for unit in "$@"; do
    install -d -o root -g root -m 0755 "/etc/systemd/system/$unit.d"
    install -o root -g root -m 0644 "$source_root/deploy/systemd/system/kdive-service-run.conf" \
      "/etc/systemd/system/$unit.d/50-service-run.conf"
  done
  systemctl daemon-reload
}
"$manifest_python" -I -c 'import kdive.processes.lifecycle.systemd.service_witness'
_install_service_run_drop_ins kdive-live-server.service kdive-live-reconciler.service
if KDIVE_SERVICE_RUN_SOCKET=/run/kdive/service-witness.sock \
  /usr/local/libexec/kdive-service-run-end --check; then
  _install_service_run_drop_ins kdive-server.service kdive-reconciler.service
elif systemctl cat --no-pager kdive-server.service >/dev/null 2>&1 ||
  systemctl cat --no-pager kdive-reconciler.service >/dev/null 2>&1; then
  echo "kdive-server and kdive-reconciler were not changed. Correct the cause above, which" \
    "docs/operating/systemd.md explains, and run this installer again." >&2
  exit 1
else
  echo "If the database is not ready yet, that is normal. Otherwise correct the cause above, which" \
    "docs/operating/systemd.md explains: until the witness can record, kdive-live-server and" \
    "kdive-live-reconciler do not start. If this host will run kdive-server or kdive-reconciler," \
    "run this installer again when the database is ready." >&2
fi
