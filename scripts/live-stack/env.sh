#!/usr/bin/env bash

# shellcheck disable=SC2034 # callers source env.sh and use the resolved checkout root
repo_root="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"

# One libvirt endpoint for every consumer a live-stack entry point starts, whichever entry point
# that is (#2480). This file set none at all, so the bare `scripts/live-stack/stack-services.sh`
# invocation the runbooks prescribe left the daemons on qemu:///system while the lifecycle worker
# used the published session URI, and every server-side tool reading domain XML failed on a
# healthy System. The resolution order (explicit > published session URI > qemu:///system) lives in
# libvirt-uri.sh so this file and lib.sh share one implementation.
# shellcheck source=scripts/live-stack/libvirt-uri.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/libvirt-uri.sh"
resolve_libvirt_uri || return $?

# Host-published ports for the compose backends. Each is the single source of truth for BOTH the
# compose publish side (docker-compose.yml reads the same ${VAR:-default}) and the client-facing
# URLs below, so one override moves the container's host port and the DSN/endpoint that reach it in
# lockstep. Exported so the `docker compose` subprocess stack-services.sh spawns inherits them. The
# container-INTERNAL ports never move (a service always binds its canonical port inside its netns);
# only the host mapping does — so an operator whose host already runs e.g. Postgres on 5432 or a
# vLLM on 8000 can relocate kdive's mapping without touching any container.
export KDIVE_POSTGRES_PORT="${KDIVE_POSTGRES_PORT:-127.0.0.1:5432}"
export KDIVE_SEAWEEDFS_PORT="${KDIVE_SEAWEEDFS_PORT:-127.0.0.1:8333}"
export KDIVE_OIDC_PORT="${KDIVE_OIDC_PORT:-127.0.0.1:8090}"
export KDIVE_PROMETHEUS_PORT="${KDIVE_PROMETHEUS_PORT:-9090}"
export KDIVE_GRAFANA_PORT="${KDIVE_GRAFANA_PORT:-3000}"

# shellcheck source=scripts/live-stack/backend-endpoint.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/backend-endpoint.sh" || return $?

postgres_endpoint="$(backend_endpoint KDIVE_POSTGRES_PORT)" || return $?
seaweedfs_endpoint="$(backend_endpoint KDIVE_SEAWEEDFS_PORT)" || return $?
oidc_endpoint="$(backend_endpoint KDIVE_OIDC_PORT)" || return $?

database_host="${postgres_endpoint}/kdive"
# One DSN per host database authority (#1929): the migration owner plus one login member per
# runtime process. No process may receive another authority's DSN, so there is deliberately no
# shared KDIVE_DATABASE_URL default here; every consumer names its own variable and
# apply-migrations.sh scrubs the runtime DSNs from the migration process environment. The live-tier
# harness (live_stack cells, the installed authority carriers) has its own least-privilege login
# that the role bootstrap creates (ADR-0769); tests take it as KDIVE_DATABASE_URL.
# The following five values are development credentials. # pragma: allowlist secret
default_migration_login="kdive-migration:kdive-migration-local" # pragma: allowlist secret
default_migration_url="postgresql://${default_migration_login}@${database_host}"
default_server_login="kdive-server-member:kdive-server-local" # pragma: allowlist secret
default_server_url="postgresql://${default_server_login}@${database_host}"
default_worker_login="kdive-worker-member:kdive-worker-local" # pragma: allowlist secret
default_worker_url="postgresql://${default_worker_login}@${database_host}"
reconciler_login="kdive-reconciler-member:kdive-reconciler-local" # pragma: allowlist secret
default_reconciler_url="postgresql://${reconciler_login}@${database_host}"
harness_login="kdive-harness:kdive-harness-local" # pragma: allowlist secret
default_harness_url="postgresql://${harness_login}@${database_host}"
export KDIVE_MIGRATION_DATABASE_URL="${KDIVE_MIGRATION_DATABASE_URL:-${default_migration_url}}"
export KDIVE_SERVER_DATABASE_URL="${KDIVE_SERVER_DATABASE_URL:-${default_server_url}}"
export KDIVE_WORKER_DATABASE_URL="${KDIVE_WORKER_DATABASE_URL:-${default_worker_url}}"
export KDIVE_RECONCILER_DATABASE_URL="${KDIVE_RECONCILER_DATABASE_URL:-${default_reconciler_url}}"
export KDIVE_HARNESS_DATABASE_URL="${KDIVE_HARNESS_DATABASE_URL:-${default_harness_url}}"
export KDIVE_OIDC_ISSUER="${KDIVE_OIDC_ISSUER:-http://${oidc_endpoint}/default}"
export KDIVE_OIDC_JWKS_URI="${KDIVE_OIDC_JWKS_URI:-http://${oidc_endpoint}/default/jwks}"
export KDIVE_OIDC_AUDIENCE="${KDIVE_OIDC_AUDIENCE:-kdive}"
# Lifetime (seconds) of the demo token onboard.sh and examples/local-libvirt/mint-token.sh mint.
# Single source of truth: both scripts source this file, so this one default reaches both. The
# bundled mock issuer accepts any caller and enforces no maximum, so locally the lifetime is a UX
# choice, not a security boundary — default 30d so a multi-day build->boot->debug->capture cycle
# never hits mid-session expiry (each expiry forces a re-mint AND an MCP client reconnect, since
# the client only re-reads ${KDIVE_TOKEN} on reconnect). Overridable; DEMO ONLY.
export KDIVE_TOKEN_TTL="${KDIVE_TOKEN_TTL:-2592000}"
# The published ppc64le+amd64 mirror of deploy/mock-oidc (ADR-0358). Two hosts pull it instead
# of building deploy/mock-oidc, because the build's Maven Central resolve fails there:
#
# - QEMU-emulated ppc64le. The maven builder stage's JVM TLS is unreliable (reproducible
#   bad_record_mac / Tag mismatch fetching runtime jars from Maven Central, with `curl` from the
#   same container succeeding — a JDK-on-emulated-POWER crypto path defect, not a network or
#   compose issue). Real POWER hosts build fine; only emulation is affected.
# - A GitHub-hosted Actions runner. Maven Central rate-limits the shared runner addresses: it
#   answered HTTP 429 to every plugin POM for the whole three-minute resolve, so the hosted
#   live_vm_tcg job failed before its proofs ran (Dec 20 and twice on Dec 22, 2026). A
#   self-hosted runner and a developer host still build from source.
#
# Explicit KDIVE_OIDC_IMAGE (including empty) overrides this and is honored verbatim.
kdive_published_oidc_image="ghcr.io/randomparity/mock-oauth2-server@sha256:e11ba633538714499356765720c05ef57ecb0ac70db4ca780f6a44d2e49a070a"
if [[ -z "${KDIVE_OIDC_IMAGE+set}" ]]; then
  if [[ "$(uname -m 2>/dev/null || true)" == "ppc64le" ]] &&
    grep -q 'emulated by qemu' /sys/firmware/devicetree/base/model 2>/dev/null; then
    export KDIVE_OIDC_IMAGE="${kdive_published_oidc_image}"
  elif [[ "${GITHUB_ACTIONS:-}" == "true" && "${RUNNER_ENVIRONMENT:-}" == "github-hosted" ]]; then
    export KDIVE_OIDC_IMAGE="${kdive_published_oidc_image}"
  fi
fi
unset kdive_published_oidc_image
export KDIVE_S3_ENDPOINT_URL="${KDIVE_S3_ENDPOINT_URL:-http://${seaweedfs_endpoint}}"
export KDIVE_S3_BUCKET="${KDIVE_S3_BUCKET:-kdive-artifacts}"
export KDIVE_S3_REGION="${KDIVE_S3_REGION:-us-east-1}"
export AWS_ACCESS_KEY_ID="${AWS_ACCESS_KEY_ID:-kdive}"
export AWS_SECRET_ACCESS_KEY="${AWS_SECRET_ACCESS_KEY:-kdive-demo-secret}"
export KDIVE_HTTP_HOST="${KDIVE_HTTP_HOST:-127.0.0.1}"
export KDIVE_HTTP_PORT="${KDIVE_HTTP_PORT:-8000}"
export KDIVE_STACK_BASE_URL="${KDIVE_STACK_BASE_URL:-http://${KDIVE_HTTP_HOST}:${KDIVE_HTTP_PORT}/mcp}"
default_worker_workspace="/var/lib/kdive/build"
default_worker_fixture_catalog="/var/lib/kdive/fixtures/local-libvirt"
# Worker provider paths live under the group-provisioned /var/lib/kdive tree (live_vm_host role),
# not inside the checkout: the lifecycle worker units run as fixed accounts whose only write
# access to the checkout is the group mode the provisioner grants. KDIVE_FIXTURE_CATALOG_PATH is
# the same catalog named separately because the lifecycle request schema carries it as its own
# field (the witness validates each provider path's accessibility per worker account).
export KDIVE_BUILD_WORKSPACE="${KDIVE_BUILD_WORKSPACE:-${default_worker_workspace}}"
build_component_roots="${KDIVE_BUILD_COMPONENT_ROOTS:-${default_worker_fixture_catalog}}"
export KDIVE_BUILD_COMPONENT_ROOTS="$build_component_roots"
export KDIVE_INSTALL_STAGING="${KDIVE_INSTALL_STAGING:-/var/lib/kdive/install}"
export KDIVE_FIXTURE_CATALOG_PATH="${KDIVE_FIXTURE_CATALOG_PATH:-${default_worker_fixture_catalog}}"
# Inputs the checkout-side lifecycle client folds into each start request. KDIVE_ACCEPTED_LANES
# bounds what the fixed worker fleet dispatches; KDIVE_LOG_LEVEL is the workers' structured-log
# level (the registry setting of the same name). The lane default must match
# core_settings._DEFAULT_ACCEPTED_LANES: provision jobs route to state-fenced (ADR-0550/0574), so
# a default-only fleet never claims them and the spine starves its own provision jobs (#2058).
export KDIVE_ACCEPTED_LANES="${KDIVE_ACCEPTED_LANES:-default,state-fenced}"
export KDIVE_LOG_LEVEL="${KDIVE_LOG_LEVEL:-INFO}"
# KDIVE_GUEST_IMAGE is deliberately NOT exported here (#2518), unlike its sibling prerequisite
# below: it names a built artifact with no distro- or arch-neutral default, since
# /var/lib/kdive/rootfs/local carries one qcow2 per family and architecture and any default this
# file picked would be wrong on most hosts. Its owners are `python -m kdive build-fs` (which
# prints the exact export line), examples/local-libvirt/env.sh for the local demo, and live.yml's
# native job for CI. A live_vm proof that cannot resolve it now fails instead of skipping, so an
# absent value can no longer read as a passing tier.
#
# KDIVE_KERNEL_SRC: the built kernel tree the live proofs and operator scripts read as their
# fixture (workers never read it; ADR-0316). An explicit value is honored verbatim. The
# HOME-relative default ${HOME}/src/linux is exported only when it exists, so a privileged
# shell ($HOME -> /root) leaves it unset and each proof's own preflight names the gap.
if [[ -n "${KDIVE_KERNEL_SRC:-}" ]]; then
  export KDIVE_KERNEL_SRC
elif [[ -n "${HOME:-}" && -d "${HOME}/src/linux" ]]; then
  export KDIVE_KERNEL_SRC="${HOME}/src/linux"
fi
