#!/usr/bin/env bash
# The hosted live_vm_tcg spine (stage -> up -> preflight -> test, one shell), run by the `tcg` job of
# .github/workflows/live.yml, which supplies its environment and the kdive-live-control group. It is
# a file, not `run:` text, so that actionlint never pipes it to its checker (#4046) and no child can
# drain commands that Bash has not read yet (#2054).
set -euo pipefail

control_gid="$(getent group kdive-live-control | cut -d: -f3)"
libvirt_gid="$(getent group kdive-live-libvirt | cut -d: -f3)"
for required_gid in "$control_gid" "$libvirt_gid"; do
  case " $(id -G) " in
  *" ${required_gid} "*) ;;
  *)
    echo "hosted spine lacks required group ${required_gid}" >&2
    exit 1
    ;;
  esac
done
.venv/bin/python - <<'PY'
import socket

with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
    connection.connect("/run/kdive/live-worker-lifecycle.sock")
PY

# Use the exact dedicated session endpoint the root-owned installer published for the
# fixed workers. Parse it as literal data; never source the root-owned assignment as shell.
# This must precede every libvirt consumer so up, preflight and pytest share one daemon.
# shellcheck source=scripts/live-stack/libvirt-uri.sh
source scripts/live-stack/libvirt-uri.sh
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
KDIVE_LIBVIRT_URI="$(load_published_libvirt_uri)"
export KDIVE_LIBVIRT_URI
# Front-load the HOST contract (libvirt reachable, /dev/kvm usable). build-fs opens
# libvirt only after minutes of image work, so without this a missing daemon costs a
# whole run to discover — the same fail-fast rule the tool preflights already follow.
scripts/live-vm/preflight-env.sh host

# Stage the ppc64le TCG image set onto /mnt under the measured budget (#1292); it exports
# KDIVE_LIVE_VM_ROOTFS / _BZIMAGE / _VMLINUX. Capture-then-eval so a staging failure
# (enforce_budget die, a fetch error) fails HERE with its own message — set -e does not
# catch a non-zero exit inside `eval "$(cmd)"` directly.
# Stage INSIDE the provider's allowed root (provisioned by the job, and backed by /mnt): the
# provisioner rejects a rootfs path outside it. A SUBDIR, never the root itself — the
# stager rm -rf's + recreates KDIVE_TCG_STAGE_DIR, which would otherwise take the
# provider's per-System overlay dir with it. The parent is already runner-owned.
export KDIVE_TCG_STAGE_DIR=/var/lib/kdive/rootfs/tcg-set
# On schedule/push TCG_IMAGE_INPUT is empty, so this fallback must be a REAL catalog entry
# (kept identical to the workflow_dispatch tcg_image default in live.yml) — a bogus name like the
# old `fedora-ppc64le` made every non-dispatch run fail at build-fs. test_live_workflow_shape
# pins both this literal and the input default as catalog entries and pins them equal.
export KDIVE_TCG_IMAGE="${TCG_IMAGE_INPUT:-fedora-kdive-ready-43-cloud-ppc64le}"
export DEBUGINFOD_URLS="${DEBUGINFOD_INPUT:-https://debuginfod.fedoraproject.org/}"
tcg_wiring="$(scripts/live-vm/stage-tcg-images.sh)"
eval "$tcg_wiring"

# The proof steps below read KDIVE_KERNEL_SRC as their kernel fixture; the workers do not
# (#3193). Resolve it before sourcing env.sh, whose ${HOME}/src/linux default no hosted
# runner has.
export KDIVE_KERNEL_SRC
KDIVE_KERNEL_SRC="$(
  scripts/fetch-kernel-tree.sh /var/lib/kdive/build/systemd-proof-linux
)"

# App tier as HOST PROCESSES, exactly as the native job runs it — never as compose
# services. The local-libvirt provider this gate exercises is deliberately NOT
# containerized (Dockerfile header): the kdive image carries no /dev/kvm, no libvirt
# socket and no privileged flag, so a containerized worker cannot boot the guest, cannot
# see the runtime dirs the job provisions, and cannot reach the rootfs staged on /mnt.
# Host processes also put the suite and the server on ONE OIDC identity. The mock issuer
# is host-header-relative: a token minted here carries iss=http://localhost:8090/default,
# while a compose `server` is configured iss=http://oidc:8080/default and JWTVerifier
# rejects it with a 401 that looks like an auth bug rather than a topology one.
# stack-services.sh owns the whole bring-up (backends + bucket, migrations, libvirt,
# host processes, inventory reconcile), so it replaces `just stack-backends` outright. The fixed systemd
# worker accounts use the operator-owned session libvirt socket; --skip-obs drops the
# prometheus/grafana this gate never reads.
scripts/live-stack/stack-services.sh --skip-obs

# stack-services.sh sources env.sh in its OWN process; source it here for the
# KDIVE_STACK_BASE_URL /
# _OIDC_ISSUER / _DATABASE_URL / _S3_* / AWS_* minioadmin the suite reads. Sourcing it
# rather than duplicating the values keeps them from drifting off the compose ports and
# re-declaring the credential literals.
# shellcheck disable=SC1091
source scripts/live-stack/env.sh
# Map C's store output onto the spine env (the tcg proofs read KDIVE_GUEST_IMAGE_PPC64LE,
# not the throwaway KDIVE_LIVE_VM_ROOTFS).
export KDIVE_GUEST_IMAGE_PPC64LE="$KDIVE_LIVE_VM_ROOTFS"
# KDIVE_PPC64LE_BUNDLE is the opt-in fourth proof; unset -> the three core proofs run.
[ -n "${BUNDLE_INPUT:-}" ] && export KDIVE_PPC64LE_BUNDLE="$BUNDLE_INPUT"
# Fund a project BEFORE the proofs (#2048): run 32577345199 concluded SUCCESS without
# ever invoking pytest because nothing failed on "proofs could not run". onboard.sh
# (#2047) self-aliases each authority DSN internally; on success it prints an
# `export KDIVE_TOKEN=...` line and only a WARN otherwise — capture it the way
# mint-system does and die loudly when the mint failed, so an unfunded tier can never
# read as green. Point KDIVE_PYTHON at this job's venv instead of onboard.sh's
# `uv run` fallback.
export KDIVE_PYTHON="$PWD/.venv/bin/python"
onboard_wiring="$(ONBOARD_PREFLIGHT=required scripts/live-stack/onboard.sh)"
if ! grep -q '^export KDIVE_TOKEN=' <<<"$onboard_wiring"; then
  echo "hosted live_vm_tcg spine: onboard.sh minted no KDIVE_TOKEN (funding incomplete); refusing to green-light an unproven tier" >&2
  exit 1
fi
eval "$(grep '^export KDIVE_TOKEN=' <<<"$onboard_wiring")"
# env.sh exports one DSN per authority since #2021/#1929, but the proof suite's
# _spine_preflight / _reachability_preflight read bare KDIVE_DATABASE_URL: without this
# alias every ppc64le proof silently skips and the tier still exits green. The server
# member holds SELECT/INSERT/UPDATE on budgets+quotas (migration 0107), fitting the
# suite's out-of-band seeding.
export KDIVE_DATABASE_URL="${KDIVE_SERVER_DATABASE_URL}"
export KDIVE_PROVISION_EVIDENCE_TARGET="$RUNNER_TEMP/kdive-provision-evidence.target"

scripts/live-vm/preflight-env.sh tcg
# Run pytest directly — not through the justfile recipe, whose exit-5 tolerance ("no
# tests collected -> clean skip") is exactly the silent-green hole #2048 closes: a
# zero-collect or all-skip run must be RED here, naming the tier, never green.
rc=0
tcg_summary="$(mktemp)"
.venv/bin/python -m pytest -m live_vm_tcg --strict-markers -q | tee "$tcg_summary" ||
  rc=$?
if ! scripts/pytest-terminal-summary-has-passes.sh "$tcg_summary"; then
  echo "hosted live_vm_tcg spine: ran ZERO live_vm_tcg proofs (no '<N> passed' summary); a skipped tier must never read green" >&2
  exit 1
fi
exit "$rc"
