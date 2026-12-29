#!/usr/bin/env bash
# Shared helpers for the local live-stack lifecycle scripts (stack-services.sh, stack-down.sh, stack-status.sh).
# SOURCED, never executed: it defines variables and functions and must have no side effects
# beyond that. Consumers source env.sh themselves when they need the KDIVE_* runtime config.

# scripts/live-stack/ -> repo root is two levels up (matches the other scripts in this directory).
repo_root="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
# KDIVE_PYTHON overrides the interpreter (the #1293 self-hosted CI job points it at /opt/kdive's
# libguestfs venv); unset, it stays the workspace .venv so operator use is unchanged.
py="${KDIVE_PYTHON:-${repo_root}/.venv/bin/python}"
log_dir="${KDIVE_STACK_LOG_DIR:-${repo_root}/.live-stack-logs}"

# Canonical backend compose services. NEVER the kdive:dev app tier (migrate/server/worker/
# reconciler) — the host processes own that tier.
# shellcheck disable=SC2034 # consumed by sourcing scripts
KDIVE_BACKEND_SERVICES=(postgres seaweedfs seaweedfs-init oidc)

# The subset `--wait` may cover. `docker compose up --wait` treats ANY container exit as a
# wait failure, so including the run-to-completion seaweedfs-init here would make a healthy
# stack report failure. The one-shot runs separately, below, where its exit status propagates.
# shellcheck disable=SC2034 # consumed by sourcing scripts
KDIVE_BACKEND_LONG_RUNNING=(postgres seaweedfs oidc)

# Bring the compose backends up and prove the artifacts bucket. Sourced-only (this file runs
# nothing at source time); callers invoke it explicitly. No arguments; requires `docker` on PATH
# and the repo root as cwd. Returns 0 when the three long-running backends are healthy and the
# artifacts bucket exists and is versioned; non-zero otherwise, propagating the one-shot's status.
live_stack_backends_up() {
  # When KDIVE_OIDC_IMAGE is unset the oidc service builds from ./deploy/mock-oidc (ADR-0357).
  # Pre-build it so the following `up` finds kdive-mock-oidc:dev locally instead of attempting
  # a doomed pull against a local-only tag, which prints a "pull access denied" warning that
  # reads as a hard failure. Skip when the image exists: its inputs change rarely and
  # `compose build` re-contacts the registry on every call even when fully cached. The skip is
  # announced so an operator editing deploy/mock-oidc knows to remove the tag to force one.
  if [[ -z "${KDIVE_OIDC_IMAGE:-}" ]]; then
    if docker image inspect kdive-mock-oidc:dev >/dev/null 2>&1; then
      echo "using cached kdive-mock-oidc:dev — run 'docker rmi kdive-mock-oidc:dev' to force a rebuild after editing deploy/mock-oidc" >&2
    else
      docker compose build oidc
    fi
  fi

  # --wait-timeout is required because the backends carry `restart: on-failure`
  # (docker-compose.yml): a container that keeps failing cycles Exited -> Restarting instead of
  # settling, so without a bound the convergence poll can block indefinitely rather than
  # reporting.
  # Two of the three deployments are non-interactive CI actors that cannot run `docker compose
  # ps` themselves, and --wait's timeout names no service — where the postgres poll this
  # replaces named its own. Dump the table so the job log carries the same signal.
  # The Postgres initdb bind source resolves to each checkout's absolute path. A second worktree
  # changes Compose's hash and would recreate a healthy database; apply backend config/image
  # changes explicitly with stack-down.sh before bringing it up again.
  # oidc is stateless and publishes ${KDIVE_OIDC_PORT} only at container creation, so reusing a
  # container left by a failed attempt under another port serves nothing on the new one. Recreate
  # it alone (--no-deps) here; the wait below then covers it and `--no-recreate` still protects
  # postgres and seaweedfs.
  docker compose up --detach --force-recreate --no-deps oidc || {
    docker compose ps >&2
    return 1
  }
  docker compose up --no-recreate --wait --wait-timeout 120 "${KDIVE_BACKEND_LONG_RUNNING[@]}" || {
    docker compose ps >&2
    return 1
  }

  # Creates the bucket, enables versioning, verifies Enabled, then exits. `run --rm` so a
  # failure here fails bring-up: the replaced `up -d` form never surfaced this exit status,
  # and a missing bucket then surfaced much later as a worker store check (ADR-0655).
  docker compose run --rm seaweedfs-init
}

# The local-libvirt provider connects at KDIVE_LIBVIRT_URI and stores per-System qcow2 overlays
# under KDIVE_ROOTFS_DIR. It uses user-mode SLIRP networking and qemu-img overlays — NO libvirt
# network or storage pool is involved. The endpoint is resolved and exported by libvirt-uri.sh,
# which env.sh calls too, so stack-down.sh (which sources only this file) and the bare
# stack-services.sh invocation reach the same daemon as the lifecycle worker.
# shellcheck source=scripts/live-stack/libvirt-uri.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/libvirt-uri.sh"
resolve_libvirt_uri
export KDIVE_ROOTFS_DIR="${KDIVE_ROOTFS_DIR:-/var/lib/kdive/rootfs}"

# Arches for which grafana publishes no upstream manifest (ADR-0356 accept-gap, #1261); it ships
# amd64 + arm64 only. On a listed arch, stack-services.sh skips grafana and brings prometheus (which does
# publish ppc64le) up on its own, so a missing-manifest pull can't abort the metrics store.
GRAFANA_UNSUPPORTED_ARCHES=(ppc64le)

# Returns 0 if grafana publishes an image for the given `uname -m` arch (start it), 1 if not
# (skip it). An empty/unknown arch is treated as supported, so a host where `uname` is absent
# still attempts grafana best-effort rather than silently skipping it.
grafana_supports_arch() {
  local candidate
  for candidate in "${GRAFANA_UNSUPPORTED_ARCHES[@]}"; do
    [[ "$candidate" == "$1" ]] && return 1
  done
  return 0
}

# Matches ordinary host daemon argv, e.g. ".venv/bin/python -m kdive server". `[.]` is a literal
# dot, so awk's dynamic-regex engine does not warn about an unescaped metacharacter.
_daemon_match='[.]venv/bin/python -m kdive (server|reconciler)'

# `-ww` is required, not cosmetic: ps truncates each line to COLUMNS when that is set, and a
# checkout path plus " -m kdive reconciler" runs past 80 characters for any ordinary worktree. In
# an 80-column shell the untruncated form finds NO daemons, so stop_daemons reports none running
# and wait_for_daemons_to_settle counts zero alive — a bring-up that fails on a display setting.
# shellcheck disable=SC2054 # the commas are ps's own -o field separator, not array separators
_PS_WIDE=(ps -ww -eo "pid=,comm=,args=")

# PIDs of the real python daemons only — comm must be python, so a `bash -c` launcher
# wrapper (whose argv also matches) is excluded. Workers are NOT matched: they are systemd units
# (`kdive-live-worker@1..8.service`) owned by the lifecycle witness and invisible to this scan by
# construction; the witness's stop/status/diagnostics operations are their lifecycle surface.
daemon_pids() {
  "${_PS_WIDE[@]}" | awk -v re="$_daemon_match" '$2 ~ /^python/ && $0 ~ re {print $1}'
}

# Does signalling every pid in <pid-csv> need sudo? Returns 0 (yes) or 1 (a bare kill suffices).
#
# The test is "is any pid NOT mine", never "is any pid root's". A daemon left by another account on
# a shared host is exactly as unsignalable as a root-owned one, and both pid scans above match on
# interpreter path rather than on owner, so either can list one; a root-only test sends the caller
# to a bare kill that dies with EPERM. Numeric uids, because `ps -o user=` truncates a name past
# eight characters and would then mis-compare a long-named caller against itself. root needs sudo
# for nothing, so it short-circuits before spawning ps.
#
# Unknown ownership answers YES. If ps reports no row for a pid the scan just listed, the usual
# cause is that the process exited in between — where both forms are equally harmless no-ops — and
# the only other cause is a ps that cannot report uids. There `sudo kill` still works on a
# self-owned process, while a bare `kill` does not work on a foreign one, so the unknown case is
# safe in exactly one direction. Only a row actually read licenses dropping sudo. ps is read into a
# variable rather than piped, because these scripts run under `set -o pipefail`, where a pipeline's
# status would come from ps's own exit-1-on-no-match and silently invert that decision.
pids_need_sudo() {
  local rows
  ((EUID != 0)) || return 1
  rows="$(ps -o uid= -p "$1" 2>/dev/null || true)"
  [[ -z "${rows//[[:space:]]/}" ]] && return 0
  awk -v me="$EUID" '$1 != me { foreign = 1 } END { exit !foreign }' <<<"$rows"
}

# Set by stop_daemons so its caller can distinguish a process which ignored SIGTERM from one the
# caller could not signal. Process-local by design: the value describes only the latest stop pass.
STOP_DAEMONS_UNSIGNALLED=()

stop_daemons() {
  local pids pid
  local -a remaining
  STOP_DAEMONS_UNSIGNALLED=()
  mapfile -t pids < <(daemon_pids)
  ((${#pids[@]})) || {
    echo "no kdive daemons running"
    return 0
  }
  echo "stopping kdive daemons: ${pids[*]}"
  for pid in "${pids[@]}"; do
    if pids_need_sudo "$pid"; then
      sudo kill "$pid" 2>/dev/null || STOP_DAEMONS_UNSIGNALLED+=("$pid")
    else
      kill "$pid" 2>/dev/null || STOP_DAEMONS_UNSIGNALLED+=("$pid")
    fi
  done
  if ((${#STOP_DAEMONS_UNSIGNALLED[@]})); then
    echo "WARN: SIGTERM was not delivered to: ${STOP_DAEMONS_UNSIGNALLED[*]}" >&2
  fi
  # One scan per poll, reused by the WARN. A second `daemon_pids` down there was a separate `ps`,
  # so the set it printed was not the set that decided to warn — the same double-scan skew fixed
  # in wait_for_daemons_to_settle later in this file, and this list is likewise what an operator would
  # act on. Sleep FIRST so the surviving scan is the last thing observed rather than one already
  # half a second stale. The price is one extra 0.5s poll when every daemon exits immediately; the
  # gain is that the pids the WARN hands the operator were still there when it decided to warn.
  for _ in {1..20}; do
    sleep 0.5
    mapfile -t remaining < <(daemon_pids)
    ((${#remaining[@]})) || return 0
  done
  echo "WARN: daemons still running after stop: ${remaining[*]}" >&2
}

# End daemons which remain after stop_daemons' grace period. This is deliberately a separate
# helper: stop_daemons also runs during bring-up, where escalation would abandon legitimate work.
force_stop_daemons() {
  local current pid still_daemon
  local -a pids remaining unsignalled=()
  mapfile -t pids < <(daemon_pids)
  ((${#pids[@]})) || return 0
  echo "force-stopping kdive daemons: ${pids[*]}"
  for pid in "${pids[@]}"; do
    # Discovery and signalling cannot be atomic in portable shell. Narrow the PID-reuse window by
    # requiring the pid to match the daemon argv again immediately before the irreversible signal.
    still_daemon=0
    while read -r current; do
      [[ "$current" == "$pid" ]] && still_daemon=1
    done < <(daemon_pids)
    ((still_daemon)) || continue
    if pids_need_sudo "$pid"; then
      sudo kill -9 "$pid" 2>/dev/null || unsignalled+=("$pid")
    else
      kill -9 "$pid" 2>/dev/null || unsignalled+=("$pid")
    fi
  done
  if ((${#unsignalled[@]})); then
    echo "ERROR: SIGKILL was not delivered to: ${unsignalled[*]}" >&2
    return 1
  fi
  for _ in {1..20}; do
    sleep 0.5
    mapfile -t remaining < <(daemon_pids)
    ((${#remaining[@]})) || return 0
  done
  echo "ERROR: daemons still running after SIGKILL: ${remaining[*]}" >&2
  return 1
}

# Fail (return 1) if KDIVE_HTTP_PORT is already held by a foreign listener, printing the holder so
# the operator can free it or relocate the port. Returns 0 when the port is free — or when `ss` is
# unavailable to inspect it (never block the stack on a missing diagnostic tool). MUST be called
# AFTER stop_daemons: a kdive server we just stopped has released its LISTEN socket, so anything
# still on the port is genuinely foreign (e.g. a podman vLLM container). Without this guard the
# host daemon loses the bind race and dies with a bare uvicorn sys.exit(1) buried in server.log.
require_free_http_port() {
  local port holder
  port="${KDIVE_HTTP_PORT:-8000}"
  command -v ss >/dev/null 2>&1 || return 0
  # `sport = :N` matches only that exact port (not :N-suffixed ports); -H drops the header, -p adds
  # the owning process when visible (a foreign owner's pid needs privilege, but the LISTEN line
  # still prints without it, so the bind is detected regardless). The match is port-wide (any
  # address), not scoped to KDIVE_HTTP_HOST: the common conflicts — a 0.0.0.0 or 127.0.0.1 listener —
  # genuinely collide with the server's bind, and erring toward a clear, actionable message beats
  # reverting to the silent bind-race death. A listener on a different specific IP over-reports; the
  # remediation (override KDIVE_HTTP_PORT) still applies.
  holder="$(ss -ltnpH "sport = :${port}" 2>/dev/null)"
  [[ -n "$holder" ]] || return 0
  {
    echo "ERROR: KDIVE_HTTP_PORT ${port} is already in use — the kdive server cannot bind it:"
    echo "  ${holder}"
    echo "Free that port, or relocate the stack, e.g.:"
    echo "    KDIVE_HTTP_PORT=8001 scripts/live-stack/stack-services.sh"
  } >&2
  return 1
}

# How many `kdive worker` processes restart_host_processes() starts (KDIVE_WORKER_COUNT, default 1).
#
# A worker's claim loop runs jobs strictly one at a time, so a single worker gives the stack NO job
# concurrency: two MCP calls issued at the same instant queue behind each other. Worker
# *processes* are the concurrency unit — `queue.dequeue` claims under `FOR UPDATE SKIP LOCKED` so
# parallel workers take disjoint rows, job deadlines come from the database clock so no worker
# clocks need to agree, and `accepted_lanes` bounds what each one dispatches. Raising this is
# therefore the only way to make the local stack exercise a cross-worker path — the
# per-(investigation, checksum) rootfs fetch advisory lock is the one the live-testing runbook
# drives. Default 1 keeps the ordinary stack byte-identical to the single-worker shape.
#
# Ceilinged because every worker has its own database pool and auxiliary health port. A
# transposition typo must not ask the lifecycle witness to activate thousands of slots.
MAX_WORKER_COUNT=8

configured_worker_count() {
  local count="${KDIVE_WORKER_COUNT:-1}"
  [[ "$count" =~ ^[1-9][0-9]*$ ]] || {
    echo "KDIVE_WORKER_COUNT must be a positive integer, got '${count}'" >&2
    return 1
  }
  # Bound the MAGNITUDE before doing any arithmetic on it. The regex above bounds sign and format
  # but not size, and bash arithmetic is 64-bit signed, so any value past int64 silently wraps and
  # the comparison then judges the wrapped number rather than the one the operator typed: 2^63
  # lands on INT64_MIN, 2^64 on 0, and 2^64+1 .. 2^64+8 land inside the accepted range. No numeric
  # comparison can screen those, because by the time `((...))` sees the value it has already
  # wrapped — hence the digit-count test, which is exact here and needs no arithmetic at all: the
  # regex forbids a leading zero, so for two decimal strings more digits means strictly greater.
  #
  # Left unbounded this was not a cosmetic slip. The unwrapped string flowed on to the launch loop,
  # whose `index <= count` ran zero times, so a stack with no workers at all came up.
  ((${#count} <= ${#MAX_WORKER_COUNT} && count <= MAX_WORKER_COUNT)) || {
    echo "KDIVE_WORKER_COUNT=${count} is outside 1..${MAX_WORKER_COUNT}. A value past the ceiling —" >&2
    echo "or one so large it wraps bash's signed 64-bit arithmetic — is refused: each worker is a" >&2
    echo "worker process with its own database pool and aux health port; the live-testing runbook's" >&2
    echo "contention arm needs 2. Raise MAX_WORKER_COUNT in lib.sh if you genuinely need more." >&2
    return 1
  }
  printf '%s' "$count"
}

# The server and reconciler run as system units, so that the service witness can record their starts
# and ends. Members of kdive-live-control may start, stop and restart exactly these two.
LIVE_UNITS=(kdive-live-server.service kdive-live-reconciler.service)
LIVE_UNIT_LAUNCH_DIR=/run/kdive/live-stack

# Succeeds only for the operator that they were installed for: the units run as that account.
live_units_installed() {
  systemctl cat --no-pager "${LIVE_UNITS[@]}" >/dev/null 2>&1 && [[ -O "$LIVE_UNIT_LAUNCH_DIR" ]]
}

require_live_units() {
  live_units_installed && return
  echo "this host lacks the units of the live server and reconciler, or they belong to another" >&2
  echo "operator than $(id -un). Run deploy/systemd/install-live-worker-lifecycle.sh from this" >&2
  echo "checkout again." >&2
  return 1
}

manage_live_units() {
  systemctl --no-ask-password "$1" "${LIVE_UNITS[@]}" && return
  echo "could not $1 ${LIVE_UNITS[*]}; see systemctl status for each." >&2
  echo "If access was denied: the operator must belong to kdive-live-control, and polkit must be" >&2
  echo "installed (package polkitd on Debian and Ubuntu, polkit elsewhere)." >&2
  return 1
}

# Write what the unit of $1 runs, with the environment of this shell and the database URL $2.
# The file holds passwords, so only the operator can read it, and it is gone after a reboot.
write_live_unit_launch() (
  service="$1" log="${log_dir}/$1.log" mask="$(umask)"
  # Each daemon gets its own database login only (#1929), and the witness socket from its unit.
  unset KDIVE_HARNESS_DATABASE_URL KDIVE_MIGRATION_DATABASE_URL KDIVE_SERVER_DATABASE_URL \
    KDIVE_WORKER_DATABASE_URL KDIVE_RECONCILER_DATABASE_URL KDIVE_LIFECYCLE_WITNESS_DATABASE_URL \
    KDIVE_SERVICE_RUN_SOCKET
  export KDIVE_DATABASE_URL="$2"
  : >"$log" || exit 1
  umask 077
  {
    export -p
    printf 'umask %s\ncd -- %q || exit\n' "$mask" "$repo_root"
    printf 'exec %q -m kdive %s >>%q 2>&1 </dev/null\n' "$py" "$service" "$log"
  } >"${LIVE_UNIT_LAUNCH_DIR}/${service}"
)

# Restart the server and reconciler units and route every worker through the fixed lifecycle witness.
# Assumes env.sh is sourced and compose backends are up. KDIVE_WORKER_COUNT stays within 1..8.
restart_host_processes() {
  local worker_count
  worker_count="$(configured_worker_count)" || return 1
  [[ -x "$py" ]] || {
    echo "no venv python at ${py}; run 'just setup' first" >&2
    return 1
  }
  require_live_units || return 1
  mkdir -p "$log_dir"
  # The witness owns the whole worker fleet, so bring-up asks it to sweep before starting anything:
  # `diagnostics` proves the control plane answers, then `stop` retires any retained slots so the
  # start below replaces the fleet instead of racing a survivor from a previous stack.
  "${repo_root}/scripts/live-stack/worker-lifecycle.sh" diagnostics || {
    # Named, not run: recovery retires a dead worker's slot, and with it what diagnostics reads.
    echo "worker diagnostics failed. After a host reboot, slots still name the old workers:" >&2
    echo "run scripts/live-stack/worker-lifecycle.sh recover, then repeat this bring-up." >&2
    echo "Otherwise see docs/operating/runbooks/live-stack.md, wedged worker slot." >&2
    return 1
  }
  "${repo_root}/scripts/live-stack/worker-lifecycle.sh" stop || return 1
  manage_live_units stop || return 1
  # Then those that no unit runs, such as the daemons of an older checkout.
  stop_daemons
  # Stopped our own daemons above; anything still on KDIVE_HTTP_PORT is foreign — fail loudly rather
  # than let the new server lose the bind race and die silently.
  require_free_http_port || return 1
  local revision
  revision="$(git -C "$repo_root" rev-parse --short HEAD 2>/dev/null || echo '?')"
  echo "starting kdive host processes (${worker_count} lifecycle worker(s)) @ ${revision} ..."
  write_live_unit_launch server "$KDIVE_SERVER_DATABASE_URL" || return 1
  write_live_unit_launch reconciler "$KDIVE_RECONCILER_DATABASE_URL" || return 1
  manage_live_units start || return 1
  "${repo_root}/scripts/live-stack/worker-lifecycle.sh" start "$worker_count"
  wait_for_daemons_to_settle || return 1
  # Exact-fleet gate: status must report exactly the requested slots in the started phase, so a
  # slot the witness failed to activate fails bring-up instead of degrading to a silent shortfall.
  KDIVE_LIFECYCLE_EXPECTED_SLOTS="$worker_count" \
    "${repo_root}/scripts/live-stack/worker-lifecycle.sh" status
}

# systemd starts a daemon again when it exits with an error, so a unit that is active now proves
# little: bring-up has to outlast the startup budget of a daemon before it can call the stack up.
# Each waits up to POOL_OPEN_TIMEOUT_SECONDS for its first database connection and exits if it
# cannot get one, plus a bounded pool teardown (ADR-0449, ~11s total). The most reachable trigger is
# an unavailable role-specific database: that kills a daemon outright instead of showing up as a
# not-ready /readyz.
DAEMON_SETTLE_SECONDS=15

wait_for_daemons_to_settle() {
  local elapsed unit
  local -A restarts
  # Some versions of systemd still show the count of an earlier start.
  for unit in "${LIVE_UNITS[@]}"; do
    restarts[$unit]="$(systemctl show --property=NRestarts --value "$unit")"
  done
  for ((elapsed = 0; elapsed < DAEMON_SETTLE_SECONDS; elapsed++)); do
    sleep 1
    for unit in "${LIVE_UNITS[@]}"; do
      systemctl is-active --quiet "$unit" &&
        [[ "$(systemctl show --property=NRestarts --value "$unit")" == "${restarts[$unit]}" ]] &&
        continue
      echo "${unit} exited during startup; systemd keeps trying to start it" >&2
      echo "check ${log_dir}/*.log — 'no database connection within' means the backend was" >&2
      echo "unreachable, or its credentials or database name are wrong. For 'the service witness" >&2
      echo "did not record this start' see docs/operating/systemd.md" >&2
      return 1
    done
  done
}

# Worker startup lines live in the journald journals owned by the lifecycle witness (one unit per
# fixed slot), so only the ordinary host daemons have checkout-side logs to grade here.
report_build_stamps() {
  local head_sha
  head_sha="$(git -C "$repo_root" rev-parse --short HEAD 2>/dev/null || echo '?')"
  echo "=== build stamps (expect g${head_sha}) ==="
  _report_build_stamp server "${log_dir}/server.log"
  _report_build_stamp reconciler "${log_dir}/reconciler.log"
}

_report_build_stamp() {
  local stamp
  stamp="$(grep -h 'starting kdive' "$2" 2>/dev/null | tail -1 |
    grep -oE 'g[0-9a-f]+ [(][a-z]+[)]' || true)"
  printf '  %-11s %s\n' "$1" "${stamp:-<no startup log line>}"
}

# Returns 0 iff the host MCP server answers 401 (= up, auth required).
server_health() {
  local host port code
  host="${KDIVE_HTTP_HOST:-127.0.0.1}"
  port="${KDIVE_HTTP_PORT:-8000}"
  # Ride out FastMCP startup latency (server.log shows ~30–40s from process spawn to accepting
  # requests). Fail-open after the deadline so status reports honestly instead of hanging.
  #
  # `|| true` (not `|| echo 000`): curl already prints "000" to stdout on connection failure via
  # `-w %{http_code}`, so a fallback `echo 000` would DOUBLE the code into "000000" — the visible
  # bug we are fixing. `|| true` keeps set -e happy without appending to the captured stdout.
  for _ in {1..30}; do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://${host}:${port}/mcp" 2>/dev/null || true)"
    [[ "$code" == "401" ]] && break
    sleep 1
  done
  printf 'server http://%s:%s/mcp -> %s (401 = up, auth required)\n' "$host" "$port" "${code:-000}"
  [[ "$code" == "401" ]]
}

# libvirt daemon reachable. Sufficient as a libvirt signal: the provider needs no network/pool.
libvirt_ok() {
  virsh -c "$KDIVE_LIBVIRT_URI" list >/dev/null 2>&1
}

# Node-device enumeration reachable (#2401). Onboarding's resource discovery
# (VIR_CONNECT_LIST_NODE_DEVICES_CAP_PCI_DEV) needs this to work; under the modular daemon model
# that requires virtnodedevd specifically, while a monolithic libvirtd answers it without a
# separate unit.
#
# "The session-daemon recovery path is monolithic libvirtd" used to be part of that sentence and
# is no longer true of every host. ensure_session_libvirtd starts whichever daemon the published
# URI names, which is virtqemud on the Red Hat and SUSE families — modular, so it needs
# virtnodedevd separately. docs/design/2026-09-09-ppc64le-emulated-power-live-proof-2383-proof-record.md
# records that exact failure against a session virtqemud
# (`Failed to connect socket to '/var/run/libvirt/virtnodedevd-sock'`), fixed by enabling
# virtnodedevd.socket by hand. Since #2480 a bare bring-up on such a host reaches this gate by the
# session branch, which does not enable that unit; closing that is stack-services.sh's, not this
# file's. The Debian-family runner is unaffected — its session daemon is the monolithic libvirtd.
nodedev_ok() {
  virsh -c "$KDIVE_LIBVIRT_URI" nodedev-list >/dev/null 2>&1
}

# Operator-owned dedicated session libvirt daemon (#2032). The live_vm_host role provisions a
# dedicated session daemon for the runner account (config /etc/kdive/libvirtd-live.conf, runtime
# root /run/kdive/live-libvirt) and keeps it boot-persistent with a system unit running as that
# operator with fresh provider groups. stack-services.sh's
# recovery path starts this same daemon directly as the invoking user — the runner service account
# has no sudo and the Debian-family runner ships no virtqemud, so a system-daemon fallback can
# never work there. A direct start remains unmanaged even if the system unit is installed;
# provisioning requires a drain and targeted stop before taking ownership (ADR-0737).
#
# Idempotently ensure the dedicated session daemon is running. A pid file pointing at a live
# process short-circuits; otherwise start it exactly as the provisioning role does (same binary,
# config, pid file, and XDG_RUNTIME_DIR). Missing prerequisites fail loud naming each exact path;
# callers must die rather than fall back to a system daemon on this path. Positional overrides
# (binary, config, runtime root) exist only so tests can stage the contract.
ensure_session_libvirtd() {
  # The lifecycle installer picks the daemon by distro family and installs only that family's
  # config: libvirtd + libvirtd-live.conf on the Debian family, virtqemud + virtqemud-live.conf on
  # the Red Hat and SUSE families (install-live-worker-lifecycle.sh). Hardcoding libvirtd made this
  # branch name three paths a Red Hat-family host has never had — harmless while only the demo
  # entry point resolved the published URI, reachable from every entry point since #2480. The
  # published URI carries the choice in its socket basename, which is the only signal available
  # here: the config is under /etc/kdive, which the invoking user cannot enumerate reliably.
  local daemon=libvirtd
  if [[ "${KDIVE_LIBVIRT_URI:-}" == *virtqemud-sock ]]; then
    daemon=virtqemud
  fi
  local bin="${1:-/usr/sbin/${daemon}}"
  local conf="${2:-/etc/kdive/${daemon}-live.conf}"
  local runtime="${3:-/run/kdive/live-libvirt}"
  local pidfile="$runtime/libvirt/${daemon}.pid" pid=""
  if [[ -r "$pidfile" ]]; then
    pid="$(tr -d '[:space:]' <"$pidfile" 2>/dev/null || true)"
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  if [[ ! -x "$bin" || ! -r "$conf" || ! -d "$runtime" ]]; then
    echo "cannot start the dedicated session libvirt daemon as $(id -un):" >&2
    echo "  daemon binary: $bin (must be executable)" >&2
    echo "  config:        $conf (must be readable)" >&2
    echo "  runtime root:  $runtime (must exist)" >&2
    return 1
  fi
  XDG_RUNTIME_DIR="$runtime" "$bin" --daemon --config "$conf" --pid-file "$pidfile"
}

# The host prerequisites a local-libvirt provision actually needs. Returns 0 iff all are
# PRESENT (existence only — ownership/writability is the lifecycle witness's concern, not testable
# reliably as the invoking user). stack-services.sh creates the dirs before calling this.
provision_prereqs_ok() {
  local rc=0 staging="${KDIVE_INSTALL_STAGING:-/var/lib/kdive/install}"
  command -v qemu-img >/dev/null 2>&1 || {
    echo "  MISSING: qemu-img on PATH (needed for rootfs overlays)" >&2
    rc=1
  }
  [[ -d "$KDIVE_ROOTFS_DIR" ]] || {
    echo "  MISSING: ${KDIVE_ROOTFS_DIR} (per-System qcow2 overlay dir)" >&2
    rc=1
  }
  [[ -d "$staging" ]] || {
    echo "  MISSING: ${staging} (KDIVE_INSTALL_STAGING)" >&2
    rc=1
  }
  return "$rc"
}
