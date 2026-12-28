#!/usr/bin/env bash
# Request bounded host-worker lifecycle operations through the provisioned witness.
set -euo pipefail

here="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/live-stack/lib.sh
source "${here}/lib.sh"
# shellcheck disable=SC1091 # repo-relative env script
source "${here}/env.sh"
# shellcheck source=scripts/live-stack/libvirt-uri.sh
source "${here}/libvirt-uri.sh"

readonly LIFECYCLE_SOCKET=/run/kdive/live-worker-lifecycle.sock
readonly WORKER_PYTHON=/opt/kdive-live-worker-lifecycle/.venv/bin/python
readonly WORKER_EXECUTABLE="${here}/worker-from-checkout"
# Test-staging seam, not an operator knob (no KDIVE_ prefix): the root-published route file.
: "${AUTHORITY_ROUTE_ENV:=/etc/kdive/live-worker-authority.env}"
AUTHORITY_ROUTE_NAMES=(
  KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_INSTANCE
  KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_REQUEST_SOCKET
  KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_SERVER_CA_REF
  KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_CERT_REF
  KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_KEY_REF
)

usage() {
  echo "usage: scripts/live-stack/worker-lifecycle.sh" \
    "compatibility|start COUNT|status|stop|diagnostics|recover" >&2
}

require_exact_file() {
  local file="$1" mode="$2" metadata
  metadata="$(stat -c '%u:%g:%a' "$file" 2>/dev/null || true)"
  [[ -f "$file" && ! -L "$file" && "$metadata" == "0:0:${mode}" ]] || {
    echo "lifecycle prerequisite has untrusted metadata: ${file}" >&2
    return 1
  }
}

# Exit status that tells CI the runner needs reprovisioning (live.yml keys its drift issue on it).
readonly DRIFT_STATUS=3

require_compatible_lifecycle() {
  local expected installed
  expected="$("$py" -I -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from kdive.processes.lifecycle.systemd.systemd_worker_contract import lifecycle_protocol_identity; print(lifecycle_protocol_identity())' \
    "${repo_root}/src" \
    2>/dev/null)" || {
    echo "checkout lifecycle compatibility probe failed" >&2
    return 1
  }
  installed="$(env -u PYTHONPATH "$WORKER_PYTHON" -I -c \
    'from kdive.processes.lifecycle.systemd.systemd_worker_contract import lifecycle_protocol_identity; print(lifecycle_protocol_identity())' \
    2>/dev/null)" || {
    echo "installed lifecycle protocol is unavailable; reprovision the runner" >&2
    return "$DRIFT_STATUS"
  }
  [[ "$installed" == "$expected" ]] || {
    echo "installed lifecycle protocol does not match this checkout; reprovision the runner" >&2
    return "$DRIFT_STATUS"
  }
}

require_start_prerequisites() {
  local slot component_root control_group
  local component_roots=()
  [[ "$WORKER_PYTHON" == /* && -f "$WORKER_PYTHON" ]] || {
    echo "installed worker Python is missing: ${WORKER_PYTHON}" >&2
    return 1
  }
  for slot in {1..8}; do
    id "kdive-worker-${slot}" >/dev/null 2>&1 || {
      echo "missing provisioned worker account kdive-worker-${slot}" >&2
      return 1
    }
  done
  control_group="$(getent group kdive-live-control | cut -d: -f3)"
  [[ -n "$control_group" ]] || {
    echo "missing provisioned kdive-live-control group" >&2
    return 1
  }
  [[ -S "$LIFECYCLE_SOCKET" ]] &&
    [[ "$(stat -c '%u:%g:%a' "$LIFECYCLE_SOCKET")" == "0:${control_group}:660" ]] || {
    echo "lifecycle socket is missing or has untrusted metadata: ${LIFECYCLE_SOCKET}" >&2
    return 1
  }
  for component_root in "$KDIVE_ROOTFS_DIR" "$KDIVE_BUILD_WORKSPACE" "$KDIVE_INSTALL_STAGING" \
    "$KDIVE_FIXTURE_CATALOG_PATH"; do
    [[ "$component_root" == /* && -d "$component_root" ]] || {
      echo "worker provider path must be an existing absolute directory: ${component_root}" >&2
      return 1
    }
  done
  IFS=: read -r -a component_roots <<<"$KDIVE_BUILD_COMPONENT_ROOTS"
  for component_root in "${component_roots[@]}"; do
    [[ "$component_root" == /* && -d "$component_root" ]] || {
      echo "worker provider path must be an existing absolute directory: ${component_root}" >&2
      return 1
    }
  done
  require_worker_path_access "$WORKER_PYTHON" rx "installed worker Python" || return 1
  require_worker_path_access "$WORKER_EXECUTABLE" rx "checkout worker launcher" || return 1
  require_worker_path_access "${repo_root}/src" rx "checkout worker source" || return 1
  require_worker_path_access "$KDIVE_ROOTFS_DIR" rwx "worker rootfs directory" || return 1
  require_worker_path_access "$KDIVE_BUILD_WORKSPACE" rwx "worker build workspace" || return 1
  require_worker_path_access "$KDIVE_INSTALL_STAGING" rwx "worker install staging" || return 1
  require_worker_path_access "$KDIVE_FIXTURE_CATALOG_PATH" rx "worker fixture catalog" || return 1
  for component_root in "${component_roots[@]}"; do
    require_worker_path_access "$component_root" rx "worker build component root" || return 1
  done
}

account_permission_bits() {
  local account_uid="$1" account_groups="$2" owner="$3" group="$4" mode="$5"
  mode="000${mode}"
  mode="${mode: -3}"
  if [[ $owner == "$account_uid" ]]; then
    printf '%s' "${mode:0:1}"
  elif [[ $account_groups == *" $group "* ]]; then
    printf '%s' "${mode:1:1}"
  else
    printf '%s' "${mode:2:1}"
  fi
}

permission_mask() {
  case "$1" in
  r) printf 4 ;;
  w) printf 2 ;;
  x) printf 1 ;;
  *) return 1 ;;
  esac
}

has_permissions() {
  local bits="$1" required="$2" permission mask position
  for ((position = 0; position < ${#required}; position++)); do
    permission="${required:position:1}"
    mask="$(permission_mask "$permission")" || return 1
    ((8#$bits & mask)) || return 1
  done
}

component_is_accessible() {
  local bits="$1" is_target="$2" required="$3"
  if [[ $is_target == true ]]; then
    has_permissions "$bits" "$required"
  else
    has_permissions "$bits" x
  fi
}

account_has_path_access() {
  local account="$1" target="$2" final_permissions="$3"
  local account_uid account_groups current resolved metadata owner group mode bits
  local index target_component
  local -a path_parts=()
  account_uid="$(id -u "$account")"
  account_groups=" $(id -G "$account") "
  resolved="$(realpath -e -- "$target")" || return 1
  current="$resolved"
  while :; do
    path_parts+=("$current")
    [[ $current == / ]] && break
    current="${current%/*}"
    [[ -n $current ]] || current=/
  done
  for ((index = ${#path_parts[@]} - 1; index >= 0; index--)); do
    current="${path_parts[index]}"
    metadata="$(stat -Lc '%u:%g:%a' "$current" 2>/dev/null)" || return 1
    IFS=: read -r owner group mode <<<"$metadata"
    bits="$(account_permission_bits "$account_uid" "$account_groups" "$owner" "$group" "$mode")"
    [[ $index -ne 0 ]] && target_component=false || target_component=true
    component_is_accessible "$bits" "$target_component" "$final_permissions" || return 1
  done
}

require_worker_path_access() {
  local target="$1" permissions="$2" description="$3" slot
  for slot in {1..8}; do
    account_has_path_access "kdive-worker-${slot}" "$target" "$permissions" || {
      echo "${description} is not accessible to kdive-worker-${slot};" \
        "fix ownership or group mode" >&2
      return 1
    }
  done
}

# Forward the installed fixed-worker authority route (ADR-0770, #3215). An absent file is a host
# without a worker authority client; a present one must be exact, and a contradicting preset is
# refused rather than honoured, because a worker on another route fails only later, at the
# authority. The content is literal data: names are matched against the allowlist before the
# indirect expansion, and nothing is evaluated.
load_published_authority_route() {
  local line name value seen=" "
  local invalid="${AUTHORITY_ROUTE_ENV} must contain exactly the five worker authority route"
  invalid+=" assignments"
  local -a lines
  [[ -e "$AUTHORITY_ROUTE_ENV" || -L "$AUTHORITY_ROUTE_ENV" ]] || return 0
  require_exact_file "$AUTHORITY_ROUTE_ENV" 644 || return 1
  mapfile -t lines <"$AUTHORITY_ROUTE_ENV"
  ((${#lines[@]} == ${#AUTHORITY_ROUTE_NAMES[@]})) || {
    echo "$invalid" >&2
    return 1
  }
  for line in "${lines[@]}"; do
    name="${line%%=*}"
    value="${line#*=}"
    [[ $line == *=* && -n $value && " ${AUTHORITY_ROUTE_NAMES[*]} " == *" ${name} "* &&
      $seen != *" ${name} "* ]] || {
      echo "$invalid" >&2
      return 1
    }
    seen+="${name} "
    if [[ -n ${!name:-} && ${!name} != "$value" ]]; then
      echo "${name} contradicts the installed route in ${AUTHORITY_ROUTE_ENV};" \
        "unset it to use the installed route" >&2
      return 1
    fi
    export "${name}=${value}"
  done
}

# Print the inventory path the operator's server and reconciler resolve, but only when it declares
# a [[remote_libvirt]] instance: a local-only stack sends today's request unchanged (#3086).
resolve_worker_inventory() {
  "$py" - <<'PY'
import sys
from pathlib import Path

from kdive.config.core_settings import SECRETS_ROOT
from kdive.inventory.path import systems_toml_path
from kdive.providers.remote_libvirt.config import is_remote_libvirt_configured
from kdive.security.secrets.secrets import secrets_root_from_env

if is_remote_libvirt_configured():
    inventory = systems_toml_path()
    if not inventory.is_absolute():
        print("KDIVE_SYSTEMS_TOML must resolve to an absolute path for fixed workers", file=sys.stderr)
        raise SystemExit(2)
    if secrets_root_from_env() != Path(SECRETS_ROOT.default):
        print(
            f"fixed workers resolve remote TLS refs only under {SECRETS_ROOT.default};"
            " unset KDIVE_SECRETS_ROOT",
            file=sys.stderr,
        )
        raise SystemExit(2)
    print(inventory)
PY
}

request() {
  local operation="$1" count="${2:-}" libvirt_uri="" inventory=""
  if [[ "$operation" != diagnostics ]]; then
    require_compatible_lifecycle || return 1
  fi
  if [[ "$operation" == start ]]; then
    require_start_prerequisites || return 1
    libvirt_uri="$(load_published_libvirt_uri)" || return 1
    load_published_authority_route || return 1
    inventory="$(resolve_worker_inventory)" || return
    if [[ -n "$inventory" ]]; then
      require_worker_path_access "$inventory" r "worker inventory" || return 1
      require_worker_path_access /var/lib/kdive/secrets x "worker secrets root" || return 1
    fi
  fi
  env -u KDIVE_DATABASE_URL -u KDIVE_MIGRATION_DATABASE_URL -u KDIVE_SERVER_DATABASE_URL \
    -u KDIVE_RECONCILER_DATABASE_URL -u KDIVE_HARNESS_DATABASE_URL \
    KDIVE_LIFECYCLE_OPERATION="$operation" \
    KDIVE_LIFECYCLE_COUNT="$count" \
    KDIVE_LIFECYCLE_LIBVIRT_URI="$libvirt_uri" KDIVE_WORKER_PYTHON="$WORKER_EXECUTABLE" \
    LIFECYCLE_SYSTEMS_TOML="$inventory" \
    KDIVE_EXPECTED_SLOTS="${KDIVE_LIFECYCLE_EXPECTED_SLOTS:-}" "$py" - <<'PY'
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from kdive.processes.lifecycle.systemd.systemd_worker_control import ProtocolRejected, request_path
from kdive.processes.lifecycle.systemd.systemd_worker_contract import LifecycleRequest, client_exit_status

try:
    operation = os.environ["KDIVE_LIFECYCLE_OPERATION"]
    if operation != "start":
        request = LifecycleRequest.model_validate({"operation": operation})
    else:
        count = int(os.environ["KDIVE_LIFECYCLE_COUNT"])
        lanes = tuple(filter(None, os.environ["KDIVE_ACCEPTED_LANES"].split(",")))
        binds = {
            slot: f"127.0.0.1:{9465 if slot == 1 else 9468 + slot}"
            for slot in range(1, count + 1)
        }
        request = LifecycleRequest.model_validate(
            {
                "operation": "start",
                "worker_count": count,
                "settings": {
                    "python": os.environ["KDIVE_WORKER_PYTHON"],
                    "rootfs_dir": os.environ["KDIVE_ROOTFS_DIR"],
                    "build_workspace": os.environ["KDIVE_BUILD_WORKSPACE"],
                    "build_component_roots": os.environ["KDIVE_BUILD_COMPONENT_ROOTS"],
                    "install_staging": os.environ["KDIVE_INSTALL_STAGING"],
                    "fixture_catalog_path": os.environ["KDIVE_FIXTURE_CATALOG_PATH"],
                    "worker_database_url": os.environ["KDIVE_WORKER_DATABASE_URL"],
                    "libvirt_uri": os.environ["KDIVE_LIFECYCLE_LIBVIRT_URI"],
                    "s3_endpoint_url": os.environ["KDIVE_S3_ENDPOINT_URL"],
                    "s3_bucket": os.environ["KDIVE_S3_BUCKET"],
                    "s3_region": os.environ["KDIVE_S3_REGION"],
                    "aws_access_key_id": os.environ["AWS_ACCESS_KEY_ID"],
                    "aws_secret_access_key": os.environ["AWS_SECRET_ACCESS_KEY"],
                    "accepted_lanes": lanes,
                    "build_user": os.environ.get("KDIVE_BUILD_USER", os.environ["USER"]),
                    "log_level": os.environ["KDIVE_LOG_LEVEL"],
                    "health_binds": binds,
                    "authority_instance": os.environ.get(
                        "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_INSTANCE"
                    ),
                    "authority_request_socket": os.environ.get(
                        "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_REQUEST_SOCKET"
                    ),
                    "authority_server_ca_ref": os.environ.get(
                        "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_SERVER_CA_REF"
                    ),
                    "authority_client_certificate_ref": os.environ.get(
                        "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_CERT_REF"
                    ),
                    "authority_client_key_ref": os.environ.get(
                        "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_KEY_REF"
                    ),
                    "authority_store_identity": os.environ.get(
                        "KDIVE_EXTERNAL_BOOT_AUTHORITY_STORE_IDENTITY"
                    ),
                    "authority_recovery_reserve_bytes": os.environ.get(
                        "KDIVE_EXTERNAL_BOOT_AUTHORITY_RECOVERY_RESERVE_BYTES"
                    ),
                    "authority_recovery_max_bytes": os.environ.get(
                        "KDIVE_EXTERNAL_BOOT_AUTHORITY_RECOVERY_MAX_BYTES"
                    ),
                    "external_boot_capacity_bytes": os.environ.get(
                        "KDIVE_LIBVIRT_EXTERNAL_BOOT_CAPACITY_BYTES"
                    ),
                    "systems_toml": os.environ["LIFECYCLE_SYSTEMS_TOML"] or None,
                },
            }
        )
except (KeyError, TypeError, ValueError, ValidationError):
    print("lifecycle request construction failed safely", file=sys.stderr)
    raise SystemExit(2) from None

try:
    response = request_path(Path("/run/kdive/live-worker-lifecycle.sock"), request)
except (OSError, ProtocolRejected):
    print("lifecycle request transport failed safely", file=sys.stderr)
    raise SystemExit(5) from None

if not response.ok:
    print(response.model_dump_json())
    raise SystemExit(client_exit_status(response))

try:
    expected = os.environ["KDIVE_EXPECTED_SLOTS"]
    if expected:
        expected_count = int(expected)
        if not 1 <= expected_count <= 8:
            raise ValueError
        want = tuple(range(1, expected_count + 1))
        actual = tuple(
            (slot.slot, slot.phase.value if slot.phase else None)
            for slot in response.slots
        )
        if actual != tuple((slot, "started") for slot in want):
            raise ValueError("lifecycle status does not report the requested started slots")
except ValueError:
    print("lifecycle status does not report the requested started slots", file=sys.stderr)
    raise SystemExit(5) from None
print(response.model_dump_json())
raise SystemExit(client_exit_status(response))
PY
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}" in
  compatibility)
    [[ $# == 1 ]] || {
      usage
      exit 2
    }
    require_compatible_lifecycle
    # The job that asks this starts the stack next, and an older installation has no such units.
    live_units_installed || {
      echo "the units of the live server and reconciler are missing, or belong to another account;" \
        "reprovision the runner with deploy/ansible/playbooks/runner.yml, see Prerequisites in" \
        "docs/operating/runbooks/live-stack.md" >&2
      exit "$DRIFT_STATUS"
    }
    ;;
  start)
    [[ "${2:-}" =~ ^[1-8]$ ]] || {
      usage
      exit 2
    }
    [[ $# == 2 ]] || {
      usage
      exit 2
    }
    request start "$2"
    ;;
  status)
    [[ $# == 1 ]] || {
      usage
      exit 2
    }
    request "$1"
    ;;
  stop | diagnostics | recover)
    [[ $# == 1 ]] || {
      usage
      exit 2
    }
    request "$1"
    ;;
  *)
    usage
    exit 2
    ;;
  esac
fi
