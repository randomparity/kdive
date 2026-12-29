#!/usr/bin/env bash
# The native live_vm spine (reaper -> stack -> mint -> preflight -> test, one shell), run by the
# `native` job of .github/workflows/live.yml, which supplies its environment. It is a file, not
# `run:` text, so that actionlint never pipes it to its checker (#4046) and no child can drain
# commands that Bash has not read yet (#2054).
set -euo pipefail

export PYTHONPATH="${GITHUB_WORKSPACE}/src"

# Persistent native runners keep their privileged lifecycle contract under Ansible
# ownership (ADR-0582). Check that it matches this checkout before the reaper or stack
# can mutate state. A mismatch names reprovisioning; this job never installs the contract.
# Exit 3 means the runner needs reprovisioning; surface it to the report job, still fail.
lifecycle_rc=0
scripts/live-stack/worker-lifecycle.sh compatibility || lifecycle_rc=$?
if [[ "$lifecycle_rc" == 3 ]]; then
  echo "lifecycle_drift=true" >>"$GITHUB_OUTPUT"
fi
[[ "$lifecycle_rc" == 0 ]] || exit "$lifecycle_rc"
echo "cleanup_required=true" >>"$GITHUB_OUTPUT"

# Use the exact dedicated session endpoint published by provisioning for the fixed
# workers. Parse it as literal data; never source the root-owned assignment as shell.
# Set it before the reaper and warm store so every actor — reaper, worker, mint,
# preflight and pytest — shares one daemon.
# shellcheck source=scripts/live-stack/libvirt-uri.sh
source scripts/live-stack/libvirt-uri.sh
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
KDIVE_LIBVIRT_URI="$(load_published_libvirt_uri)"
export KDIVE_LIBVIRT_URI

# This tier holds TWO allocations against the local host at once: mint-system.sh's
# (2 vcpu / 4 GB), held for the whole job, and the one live_vm proof that requests an
# allocation of its own (2 vcpu / 2 GB; the suite is serial — the spine passes no `-n`).
# LocalLibvirtDiscovery.from_env defaults the cap to 1, so the mint took the only slot
# and every later allocations.request was denied `at_capacity` mid-suite (#2560). The
# 4 vcpu / 6 GB that admits sits well inside the 8 vcpu / ~31 GB this host advertises.
#
# Placement is load-bearing, and NOT because of mint-system.sh. Per ADR-0384 the cap is
# operator-owned: discovery honors this variable when it INSERTS the resources row and
# preserves the stored value on every later refresh. The first process to insert here is
# the reconciler that stack-services.sh starts, several steps ahead of mint-system.sh —
# so the export must precede stack-services.sh, and an export placed anywhere after it
# silently no-ops. What makes the insert branch the one taken at all is the pre-job
# reaper's `docker compose down -v` below, which drops the tracking volume; a run that
# somehow kept a stale resources row would hold cap 1 and reproduce #2560 with this
# export still in place. test_live_workflow_shape pins both the value and that ordering.
export KDIVE_LIBVIRT_ALLOCATION_CAP=2

# Pre-job reaper: a run cancelled mid-boot (cancel-in-progress is false, but a crash or
# timeout still leaves state) must not collide with this run's on-box stand-up. `virsh
# destroy` only powers off a RUNNING domain; a crash leaves shut-off domain definitions and
# multi-GB disks that `docker compose down -v` (which wipes the tracking DB) then orphans.
# So destroy-then-undefine WITH storage removal, tolerant of already-absent/shut-off state.
# Sweep the selected session endpoint (where this gate's domains live) AND system
# (legacy leftovers from before the session move). Assumes a SINGLE runner per libvirt
# host: the `^kdive-` match is host-wide, so a second concurrent runner would reap a
# peer's in-flight domains (runbook).
for uri in "$KDIVE_LIBVIRT_URI" qemu:///system; do
  for dom in $(virsh -c "$uri" list --all --name 2>/dev/null | grep -E '^kdive-'); do
    virsh -c "$uri" destroy "$dom" 2>/dev/null || true
    virsh -c "$uri" undefine --nvram --remove-all-storage "$dom" 2>/dev/null || true
  done
done
docker compose down -v 2>/dev/null || true
df -h /var/lib/libvirt 2>/dev/null | tail -1 || true # disk-free observability (leak check)

# Throwaway family rootfs from the warm store. Its pins come from a dispatch override
# else the operator-set repo vars; unset -> warm-store.sh dies loud (deployment-specific,
# no sane default). A rebuild boots build-fs through the selected session endpoint so the
# customize guest runs as the runner user (qemu:///system would hit the root-readback wall
# for the non-root runner). Capture-then-eval so a failure fails
# HERE with its own die message (set -e does not catch `eval "$(cmd)"` directly).
export KDIVE_WARM_STORE_TARGET_NVR="${WARM_NVR_INPUT:-${WARM_NVR_VAR}}"
export KDIVE_WARM_STORE_IMAGE="${WARM_IMAGE_INPUT:-${WARM_IMAGE_VAR}}"
export DEBUGINFOD_URLS="${DEBUGINFOD_INPUT:-${DEBUGINFOD_VAR}}"
warm_wiring="$(scripts/live-vm/warm-store.sh)"
eval "$warm_wiring"
# emit_wiring prints BARE assignments (no `export`), so eval leaves them non-exported;
# export them here so the child mint-system.sh / preflight / pytest inherit the rootfs path.
export KDIVE_LIVE_VM_ROOTFS KDIVE_LIVE_VM_BZIMAGE KDIVE_LIVE_VM_VMLINUX

# The live_vm preflight and proofs read this built kernel tree; workers do not (#3193).
export KDIVE_KERNEL_SRC
KDIVE_KERNEL_SRC="$(
  scripts/fetch-kernel-tree.sh /var/lib/kdive/build/native-live-linux
)"

# Provisioned family on the box: bring up the stack, then mint one System. The fixed
# systemd worker accounts use the operator-owned session libvirt socket, so the domain
# and console log remain runner-owned/readable.
scripts/live-stack/stack-services.sh --skip-obs
# stack-services.sh sources env.sh in its OWN process; source it here for
# KDIVE_S3_* + KDIVE_STACK_BASE_URL.
# shellcheck disable=SC1091
source scripts/live-stack/env.sh
# A fixed worker that fails readiness never dequeues the provision job. Check its
# loopback listener before mint, and expose only the filter's component booleans.
# Bound startup retries so persistent host drift fails here rather than after 15 min.
readiness_line=""
for attempt in {1..10}; do
  if readiness_line="$({
    curl --silent --connect-timeout 2 --max-time 4 --max-filesize 4096 \
      http://127.0.0.1:9465/readyz |
      python3 scripts/live-stack/filter-worker-readiness-evidence.py
  } 2>/dev/null)" && [[ "$readiness_line" == "worker_readiness ready=true "* ]]; then
    echo "$readiness_line"
    break
  fi
  if ((attempt == 10)); then
    echo "${readiness_line:-worker readiness evidence unavailable}" >&2
    echo "fixed worker unready before System mint; see docs/operating/runbooks/self-hosted-kvm-runner.md" >&2
    exit 1
  fi
  sleep 2
done
# Keep the published URI exported for mint, preflight and pytest; env.sh honors it.
export KDIVE_PROVISION_EVIDENCE_TARGET="$RUNNER_TEMP/kdive-provision-evidence.target"
KDIVE_LIVE_VM_SYSTEM_ID="$(scripts/live-vm/mint-system.sh)"
export KDIVE_LIVE_VM_SYSTEM_ID
# env.sh exports no KDIVE_GUEST_IMAGE (#2518), so once this job reaches pytest again the
# console-part proof would skip rather than run, and this tier has no `<N> passed` gate to
# catch that (#2540). Point it at the rootfs mint-system.sh just staged INSIDE the
# provider's allowed root; the warm-store path in KDIVE_LIVE_VM_ROOTFS is outside that
# root and the provider rejects it with CONFIGURATION_ERROR. Same name and `:-` default
# as mint-system.sh, which env.sh does not export; test_live_workflow_shape.py pins the
# two together.
export KDIVE_GUEST_IMAGE="${KDIVE_ROOTFS_DIR:-/var/lib/kdive/rootfs}/live-vm-provisioned-rootfs.qcow2"
# _preflight reads bare KDIVE_DATABASE_URL, which env.sh deliberately does not export —
# one DSN per authority since #1929. Alias the server role here, in the spine, exactly as
# spine-tcg.sh does; this is a test-side alias, never a fourth authority DSN, so it
# belongs here and not in preflight-env.sh. Without it the proof skips on the database
# gate instead of the image gate and the tier still reports green (#2518).
export KDIVE_DATABASE_URL="${KDIVE_SERVER_DATABASE_URL}"

scripts/live-vm/preflight-env.sh throwaway provisioned debug-stepping
# Run pytest directly under the /opt/kdive interpreter — NOT `just test-live`, whose
# `uv run` would ignore KDIVE_PYTHON, sync a fresh workspace .venv (violating the
# never-uv-sync-in-workspace invariant), and omit the `live` group that carries drgn (a
# native live_vm test imports drgn in-process). /opt/kdive already has drgn + guestfs, so
# this also needs no `just` on the self-hosted runner.
# A run that proved nothing is RED here, never green (#2540). pytest exits 0 when every
# proof skips and 5 when none is collected, so neither code separates "the tier passed"
# from "the tier never ran" — the silent green ADR-0389 exists to kill, closed for the
# tcg spine in spine-tcg.sh and left open here. The spine file runs under `-o pipefail`, which
# is load-bearing: without it `| tee` would report tee's status and a genuinely failing
# proof run would trade one silent green for another.
rc=0
native_summary="$(mktemp)"
"$KDIVE_PYTHON" -m pytest -m "live_vm and not live_vm_tcg" -q | tee "$native_summary" ||
  rc=$?
if ! scripts/pytest-terminal-summary-has-passes.sh "$native_summary"; then
  echo "native live_vm spine: ran ZERO native live_vm proofs (no '<N> passed' summary, pytest rc=$rc); a skipped tier must never read green" >&2
  exit 1
fi
exit "$rc"
