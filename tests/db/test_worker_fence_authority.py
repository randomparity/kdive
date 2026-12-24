"""Database authority boundaries for worker-incarnation artifact fences."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from queue import Empty, Queue
from threading import Event
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.sql import SQL, Identifier, Literal
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.db import migrate
from kdive.jobs import queue
from kdive.jobs.handlers.runs import install as runs_install
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools.jobs import cancel_job
from kdive.mcp.tools.ops import build_uses
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.reconciler.cleanup.artifacts.artifact_retention import gc_expired_build_artifacts
from kdive.security import audit
from kdive.security.authz.rbac import PlatformRole, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import (
    delete_system_bootstrap_key,
    ensure_system_bootstrap_key,
)
from kdive.worker_lifecycle.authority_store import CURRENT_WORKER_FENCE_PROTOCOL
from tests.db import conftest as db_conftest
from tests.db_waits import DEFAULT_WAIT_TIMEOUT_S, wait_until_blocked_by

_LOGIN_AUTHENTICATION = "worker-fence-test-authentication"
_BINDING_MAX_BYTES = 4096
_ROLE_LOCK_QUEUE_TIMEOUT_S = 90.0
"""Budget for a wait that is queued behind `db_conftest._cluster_global_role_lock`.

That lock is cluster-global rather than per-worker: the function-scoped `pg_conn` fixture
holds it for the whole body of every test that uses it, and `_migrated_db` holds it across a
full `apply_migrations`. Under the gate's `-n auto --maxprocesses=16` every worker queues on
that one lock, so what bounds such a wait is the depth of that queue. Sizing it against the
work instead — 5s, the state-observation budget in `tests/db_waits.py` — made the outcome a
function of machine load (#2177).

Four call sites take it: the migration waiting to be granted the lock, which is the one the
constant is named for, and the three completion waits that take it as the parameter default
— the guarded drop (which overrides it with `_DROP_COMPLETION_TIMEOUT_S`) and both control-arm
completions. The control arm queues behind nothing, so there the budget is generosity rather
than a queue allowance; it is what makes `_WORKER_STATEMENT_TIMEOUT_MS` as large as it is.
Everything performed while this module *holds* the lock uses `_LOCK_HELD_STEP_TIMEOUT_S`
instead, because a generous budget under the lock would push this module past the 60s
ceiling every other acquisition is bounded by.

Two distinct failures sit behind #2177, and only one of them is reproduced here. This module
reproduced the migration's pre-grant wait expiring at 5.015s, which raises `AssertionError`.
The gate symptom the issue records is a `TimeoutError`, which in the pre-change code could
only come from one of the two `future.result(timeout=5)` calls; quest-2163's log does not say
which, and it is not attributable from the issue record. Both are downstream of the same
inversion — every wait in the arm shared one 5s budget — so the split below addresses both,
but the 5.015s figure should be read as this module's own reproduction rather than as a
measurement of the gate's failure.

**This constant is not the margin that binds.** Both waits spend their queued phase inside a
`_cluster_global_role_lock` acquisition, which is itself capped at 60s (`timeout_ms` in
`db_conftest`) and raises there naming the backend PIDs holding it. So a queue deeper than
60s is a red test by that error, never by this budget, and the real headroom over the
measured peak is 60s. This sits above it only so that the lock's own diagnostic wins the
race instead of being pre-empted by a bare timeout here. Raising the 60s ceiling would mean
editing `tests/db/conftest.py`, which is outside this change.

The drop-completion wait is the one that can outlive its queued phase: past the 60s cap it
has been *granted* the lock, so the rest of that budget runs with the lock held. What bounds
the hold there is `_LOCKED_STATEMENT_TIMEOUT_MS`, not this constant.

Measurement scope, stated because it is narrower than the topology this must survive: three
`-n auto --maxprocesses=16` runs of `tests/db` alone, on an otherwise idle 48-core host,
where the queue wait peaked at 5.86s and every wait under the lock stayed at or below
0.021s. #2177 was observed in a full `just ci` gate, whose queue is deeper than a
`tests/db`-only run's; the three-orders-of-magnitude separation between the two classes is
the part that generalizes, not the absolute figures.

It is a backstop, not the synchronization. Ordering is established by observing `pg_locks`
state, and every wait below also ends the moment its future completes, so a genuine
regression is reported at once instead of after this budget expires.
"""

_LOCK_HELD_STEP_TIMEOUT_S = 8.0
"""Budget for a wait performed *while* this module holds the cluster-global fixture lock.

Every other acquisition of that lock is bounded at 60s (`timeout_ms` in `db_conftest`), and
that expiry is a fixture error rather than a test failure — it costs a worker `pg_conn` and
`migrated_url` for the rest of the run. So a failure here must release the lock well before
60s, or one red test in this module errors every other worker again by a second route.

Four waits can run under the lock: the pause edge, the drop's connect, the drop queueing,
and the migration completing. They are budgeted at this value each, so a failing run spends
at most 32s in them — and then hands the remainder to the executor join, which holds the
lock too and is bounded by `_LOCKED_STATEMENT_TIMEOUT_MS`. The two together are what must
stay under 60s, not these four alone.

The pause-edge wait also takes this budget in the control arm, where no lock is held and the
value is simply a short, sufficient one rather than a ceiling constraint.

Staying small costs nothing, because none of the four is queue-bound: over three
`-n auto --maxprocesses=16` runs of `tests/db` on a 48-core host they peaked at 0.021s,
0.006s, 0.021s and 0.004s respectively — this budget is some 380x the largest. The wait that
genuinely needs a large budget is the one *before* the grant, where this module holds
nothing, and keeping the two apart is what lets this one stay under the ceiling.
"""

_DROP_COMPLETION_TIMEOUT_S = 120.0
"""Budget for the guarded arm's wait on the role drop finishing.

Larger than `_ROLE_LOCK_QUEUE_TIMEOUT_S` because this participant composes two independent
bounds it may legitimately spend in series: up to 60s queued for the fixture lock behind
whichever sibling holds it once the migration releases it (`timeout_ms` in `db_conftest`),
and then up to `_LOCKED_STATEMENT_TIMEOUT_MS` for the `DROP ROLE` itself. A 90s budget would
fire at 90s on a drop still inside both of its own bounds, reporting a race that had not yet
gone wrong.

It does not lengthen how long the fixture lock is held: once granted, the drop's hold is
bounded by the statement ceiling, not by this budget.
"""

_LOCKED_STATEMENT_TIMEOUT_MS = 40_000
"""Server-side ceiling while a worker thread's statement runs under the fixture lock.

`ThreadPoolExecutor.__exit__` is `shutdown(wait=True)`, so a failed wait does not end the
test: it falls through to a join that waits on the worker, which is still holding the lock.
The hold therefore lasts until the worker's statement ends, and this is what ends it.

It bounds the whole hold, not just the join: whenever the last wait expires, the worker
statement started at the grant, so its own clock caps the total at this value. 40s leaves
20s of margin under the 60s sibling ceiling.

It must also stay *above* what the guarded arm legitimately needs, or a slow run is
cancelled rather than reported: `role_sql` is issued at the grant and stays in flight across
the pause edge, the drop's connect, the drop queueing and its own completion — four
`_LOCK_HELD_STEP_TIMEOUT_S` budgets, 32s. Both bounds move with that constant: keep
`4 * _LOCK_HELD_STEP_TIMEOUT_S` below this, and this below 60s.
"""

_WORKER_STATEMENT_TIMEOUT_MS = 240_000
"""Server-side ceiling where no fixture lock is held — the unguarded control arm.

Same purpose as `_LOCKED_STATEMENT_TIMEOUT_MS`: without a ceiling, a wedged backend makes
the join hang forever rather than report, which is the failure mode that made a single flake
cost a whole run (#2177). Nothing else is waiting on this arm, so it is sized purely to sit
above the longest *single* statement in flight rather than under a sibling's ceiling.

`statement_timeout` clocks one statement, not the test, and no statement spans every budget.
The longest is the control's `role_sql`, issued when the migration is submitted and in
flight across the pause edge, the drop's completion, and its own — 8 + 90 + 90 = 188s.
"""
_PROTECTED_TABLES = {
    "authority_system_attempts",
    "authority_system_ownership",
    "byo_console_leases",
    "capture_operation_cutoff",
    "capture_operations",
    "external_boot_acknowledged_retry_consumptions",
    "external_boot_activation_settlements",
    "external_boot_authorities",
    "external_boot_authority_acknowledgements",
    "external_boot_authority_audit",
    "external_boot_authority_counters",
    "external_boot_authority_journal_heads",
    "external_boot_teardown_receipts",
    "external_boot_recovery_quarantine",
    "external_boot_recovery_orphan_requests",
    "external_boot_release_cleanup_receipts",
    "investigation_build_use_recoveries",
    "investigation_build_uses",
    "schema_migrations",
    "worker_incarnations",
}
_ORDINARY_TABLES = {
    "allocations",
    "artifacts",
    "audit_log",
    "budgets",
    "capture_reap_state",
    "component_uploads",
    "cost_class_coefficients",
    "debug_sessions",
    "effects",
    "egress_probe_guests",
    "external_boot_activations",
    "external_boot_recovery_attempts",
    "external_boot_reservation_releases",
    "external_boot_reservations",
    "host_dump_volume_leases",
    "idempotency_keys",
    "image_catalog",
    "investigation_build_gc_cursor",
    "investigation_build_tombstones",
    "investigation_builds",
    "investigations",
    "inventory_overrides",
    "jobs",
    "ledger",
    "object_write_leases",
    "ops_control",
    "platform_audit_log",
    "provider_components",
    "quotas",
    "remote_module_attempt_obligations",
    "resources",
    "rootfs_fetch_leases",
    "run_steps",
    "runs",
    "snapshots",
    "system_bootstrap_keys",
    "system_devices",
    "system_object_sweep_cursors",
    "system_root_provenance",
    "system_shapes",
    "systems",
    "tool_invocation",
    "upload_manifests",
    "vmcore_capture_executions",
    "vmcore_retention_baseline",
}
_SERVER_MUTATIONS = {
    "INSERT": _ORDINARY_TABLES
    - {
        "capture_reap_state",
        "effects",
        "host_dump_volume_leases",
        "investigation_build_gc_cursor",
        "investigation_build_tombstones",
        "system_object_sweep_cursors",
        "vmcore_capture_executions",
        "vmcore_retention_baseline",
    },
    "UPDATE": _ORDINARY_TABLES
    - {
        "audit_log",
        "capture_reap_state",
        "effects",
        "host_dump_volume_leases",
        "investigation_build_gc_cursor",
        "investigation_build_tombstones",
        "ledger",
        "platform_audit_log",
        "external_boot_reservation_releases",
        "system_object_sweep_cursors",
        "system_root_provenance",
        "tool_invocation",
        "vmcore_retention_baseline",
    },
    "DELETE": {
        "artifacts",
        "component_uploads",
        "debug_sessions",
        "egress_probe_guests",
        "external_boot_reservations",
        "idempotency_keys",
        "image_catalog",
        "inventory_overrides",
        "provider_components",
        "resources",
        "rootfs_fetch_leases",
        "run_steps",
        "snapshots",
        "system_bootstrap_keys",
        "system_shapes",
        "tool_invocation",
        "upload_manifests",
    },
}
_WORKER_SELECT = {
    "allocations",
    "artifacts",
    "budgets",
    "component_uploads",
    "cost_class_coefficients",
    "debug_sessions",
    "effects",
    "egress_probe_guests",
    "external_boot_activations",
    "external_boot_recovery_attempts",
    "external_boot_reservation_releases",
    "external_boot_reservations",
    "host_dump_volume_leases",
    "image_catalog",
    "investigation_build_tombstones",
    "investigation_builds",
    "investigations",
    "jobs",
    "ledger",
    "object_write_leases",
    "ops_control",
    "provider_components",
    "quotas",
    "remote_module_attempt_obligations",
    "resources",
    "rootfs_fetch_leases",
    "run_steps",
    "runs",
    "snapshots",
    "system_bootstrap_keys",
    "system_devices",
    "system_shapes",
    "systems",
    "upload_manifests",
    "vmcore_capture_executions",
    "vmcore_retention_baseline",
}
_WORKER_MUTATIONS = {
    "INSERT": {
        "artifacts",
        "component_uploads",
        "effects",
        "egress_probe_guests",
        "host_dump_volume_leases",
        "image_catalog",
        "ledger",
        "object_write_leases",
        "rootfs_fetch_leases",
        "run_steps",
        "snapshots",
        "system_bootstrap_keys",
        "upload_manifests",
        "vmcore_capture_executions",
    },
    "UPDATE": {
        "allocations",
        "artifacts",
        "budgets",
        "component_uploads",
        "debug_sessions",
        "egress_probe_guests",
        "image_catalog",
        "investigation_builds",
        "investigations",
        "run_steps",
        "runs",
        "snapshots",
        "system_devices",
        "systems",
        "upload_manifests",
        "vmcore_capture_executions",
    },
    "DELETE": {
        "artifacts",
        "host_dump_volume_leases",
        "object_write_leases",
        "rootfs_fetch_leases",
        "run_steps",
        "snapshots",
        "system_bootstrap_keys",
        "system_devices",
        "upload_manifests",
    },
}
_RECONCILER_SELECT = _ORDINARY_TABLES - {
    "audit_log",
    "platform_audit_log",
    "system_root_provenance",
    "tool_invocation",
}
_RECONCILER_MUTATIONS = {
    "INSERT": {
        "artifacts",
        "capture_reap_state",
        "cost_class_coefficients",
        "image_catalog",
        "investigation_build_tombstones",
        "inventory_overrides",
        "jobs",
        "ledger",
        "resources",
    },
    "UPDATE": {
        "allocations",
        "budgets",
        "capture_reap_state",
        "cost_class_coefficients",
        "debug_sessions",
        "egress_probe_guests",
        "image_catalog",
        "investigation_build_gc_cursor",
        "investigation_builds",
        "investigations",
        "jobs",
        "resources",
        "runs",
        "snapshots",
        "system_devices",
        "system_object_sweep_cursors",
        "systems",
        "upload_manifests",
        "vmcore_capture_executions",
    },
    "DELETE": {
        "artifacts",
        "host_dump_volume_leases",
        "idempotency_keys",
        "image_catalog",
        "investigation_builds",
        "inventory_overrides",
        "jobs",
        "object_write_leases",
        "resources",
        "rootfs_fetch_leases",
        "run_steps",
        "snapshots",
        "system_bootstrap_keys",
        "system_devices",
        "upload_manifests",
    },
}
_EXPECTED_ROLE_TABLE_PRIVILEGES = {
    "kdive_server": {
        **_SERVER_MUTATIONS,
        "SELECT": _ORDINARY_TABLES
        | {
            "external_boot_activation_settlements",
            "external_boot_recovery_quarantine",
            "external_boot_recovery_orphan_requests",
        },
        "INSERT": _SERVER_MUTATIONS["INSERT"] | {"external_boot_recovery_orphan_requests"},
    },
    "kdive_worker": {"SELECT": _WORKER_SELECT, **_WORKER_MUTATIONS},
    "kdive_reconciler": {"SELECT": _RECONCILER_SELECT, **_RECONCILER_MUTATIONS},
    "kdive_lifecycle_witness": {},
    "unprivileged": {},
}


@dataclass(frozen=True)
class RoleDsns:
    """Connection strings and LOGIN names for the isolated runtime principals."""

    parameters: dict[str, str]
    logins: dict[str, str]

    def __call__(self, role: str) -> str:
        parameters = {
            **self.parameters,
            "user": self.logins[role],
            "password": _LOGIN_AUTHENTICATION,
        }
        return make_conninfo(**parameters)


class _RecordingGenerationStore:
    """Record exact generation-version deletion attempted by the real GC path."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_version(self, key: str, version_id: str) -> None:
        self.deleted.append(f"{key}@{version_id}")

    def delete_retired_key_batch(self, key: str, limit: int) -> bool:
        return True


@dataclass(frozen=True)
class _PaginatedUses:
    blocked: tuple[UUID, ...]
    recoverable: UUID
    foreign: UUID
    recoverable_holder: str


def _operator_context(
    *,
    platform_operator: bool = True,
    project: str | None = "project-a",
    project_role: Role | None = Role.VIEWER,
) -> RequestContext:
    projects = () if project is None else (project,)
    roles = {} if project is None or project_role is None else {project: project_role}
    return RequestContext(
        principal="operator-1",
        agent_session="session-1",
        projects=projects,
        roles=roles,
        platform_roles=(
            frozenset({PlatformRole.PLATFORM_OPERATOR}) if platform_operator else frozenset()
        ),
    )


@pytest.fixture
def role_dsn(pg_conn: psycopg.Connection) -> Iterator[RoleDsns]:
    """Create one uniquely named LOGIN principal for each non-login runtime role."""
    migrate.apply_migrations(pg_conn)
    database_suffix = pg_conn.info.dbname[-16:].replace("-", "_")
    logins = {
        "kdive_server": f"kdive_server_{database_suffix}",
        "kdive_worker": f"kdive_worker_{database_suffix}",
        "kdive_reconciler": f"kdive_reconciler_{database_suffix}",
        "kdive_lifecycle_witness": f"kdive_witness_{database_suffix}",
        "unprivileged": f"kdive_unprivileged_{database_suffix}",
    }
    for login in logins.values():
        pg_conn.execute(SQL("DROP ROLE IF EXISTS {}").format(Identifier(login)))
    for role, login in logins.items():
        membership = (
            SQL("") if role == "unprivileged" else SQL(" IN ROLE {}").format(Identifier(role))
        )
        pg_conn.execute(
            SQL("CREATE ROLE {} LOGIN PASSWORD {}{}").format(
                Identifier(login), Literal(_LOGIN_AUTHENTICATION), membership
            )
        )

    yield RoleDsns(dict(pg_conn.info.get_parameters()), logins)

    for login in logins.values():
        pg_conn.execute(SQL("DROP ROLE IF EXISTS {}").format(Identifier(login)))


@pytest.fixture
def residual_privilege_role_dsn(pg_conn: psycopg.Connection) -> Iterator[RoleDsns]:
    """Apply the authority migrations over compatible roles carrying residual grants."""
    suffix = pg_conn.info.dbname[-10:].replace("-", "_")
    roles = {
        "kdive_server": f"kdive_acl_server_{suffix}",
        "kdive_worker": f"kdive_acl_worker_{suffix}",
        "kdive_reconciler": f"kdive_acl_reconciler_{suffix}",
        "kdive_lifecycle_witness": f"kdive_acl_witness_{suffix}",
    }
    logins = {role: f"{isolated}_login" for role, isolated in roles.items()}
    role_list = SQL(", ").join(Identifier(role) for role in roles.values())
    for role in roles.values():
        pg_conn.execute(
            SQL(
                "CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(Identifier(role))
        )
    for canonical, login in logins.items():
        pg_conn.execute(
            SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                Identifier(login),
                Literal(_LOGIN_AUTHENTICATION),
                Identifier(roles[canonical]),
            )
        )

    try:
        pg_conn.execute(SQL("ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO {}").format(role_list))
        pg_conn.execute(
            SQL("ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO {}").format(role_list)
        )
        for migration in migrate.discover_migrations():
            pg_conn.execute(migration.sql.encode())
            if migration.version == "0103":
                break
        pg_conn.execute(
            SQL(
                "GRANT ALL ON TABLE worker_incarnations, investigation_build_uses, "
                "investigation_build_use_recoveries TO {}"
            ).format(role_list)
        )
        for filename in (
            "0104_worker_fence_roles.sql",
            "0105_worker_fence_functions.sql",
            "0106_worker_fence_protocol_claim.sql",
            "0108_worker_fence_runtime_paths.sql",
            "0109_kubernetes_credential_envelopes.sql",
            "0110_idempotent_worker_termination.sql",
            "0111_restrict_pinned_job_deletion.sql",
            "0112_capture_operation_supervision.sql",
            "0113_capture_publication_fence.sql",
            "0116_capture_claimable_queue_depth.sql",
        ):
            role_sql = (migrate.SCHEMA_DIR / filename).read_bytes()
            for canonical, isolated in roles.items():
                role_sql = role_sql.replace(canonical.encode(), isolated.encode())
            pg_conn.execute(role_sql)
        yield RoleDsns(dict(pg_conn.info.get_parameters()), logins)
    finally:
        pg_conn.execute(
            SQL("ALTER DEFAULT PRIVILEGES REVOKE ALL ON TABLES FROM {}").format(role_list)
        )
        pg_conn.execute(
            SQL("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM {}").format(role_list)
        )
        for login in logins.values():
            pg_conn.execute(SQL("DROP ROLE IF EXISTS {}").format(Identifier(login)))
        for role in roles.values():
            pg_conn.execute(SQL("DROP OWNED BY {}").format(Identifier(role)))
            pg_conn.execute(SQL("DROP ROLE {}").format(Identifier(role)))


def _login_operation_succeeds(conn: psycopg.Connection, operation: str) -> bool:
    try:
        if operation == "direct_terminate":
            conn.execute("UPDATE worker_incarnations SET state = 'terminated'")
        elif operation == "register":
            conn.execute(
                "SELECT public.register_worker_incarnation(%s, %s, %s, %s, %s)",
                (
                    "docker:authority-test",
                    "docker",
                    Jsonb({"container_id": "a" * 64}),
                    bytes(32),
                    CURRENT_WORKER_FENCE_PROTOCOL,
                ),
            )
        elif operation == "terminate_function":
            conn.execute(
                "SELECT public.terminate_worker_incarnation(%s, %s, %s, %s)",
                ("missing", "docker", Jsonb({"container_id": "a" * 64}), "failed"),
            )
        elif operation == "direct_delete_use":
            conn.execute("DELETE FROM investigation_build_uses")
        else:  # pragma: no cover - parameterization owns the operation names.
            raise AssertionError(f"unknown operation {operation}")
    except psycopg.Error:
        conn.rollback()
        return False
    return True


def _register(
    role_dsn: RoleDsns,
    incarnation: str,
    credential_hash: bytes,
    *,
    binding: dict[str, object] | None = None,
) -> None:
    with psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as conn:
        conn.execute(
            "SELECT public.register_worker_incarnation(%s, %s, %s, %s, %s)",
            (
                incarnation,
                "docker",
                Jsonb(binding or {"container_id": "a" * 64}),
                credential_hash,
                CURRENT_WORKER_FENCE_PROTOCOL,
            ),
        )


def _seed_claim(
    conn: psycopg.Connection,
    *,
    holder: str,
    project: str = "project-a",
    attempt: int = 1,
) -> tuple[UUID, UUID, UUID]:
    investigation_id, generation, run_id, job_id = uuid4(), uuid4(), uuid4(), uuid4()
    digest = "d" * 64
    build_ref = f"{digest}.{generation}"
    conn.execute(
        "INSERT INTO investigations (id, principal, project, title, state) "
        "VALUES (%s, 'principal', %s, 'title', 'active')",
        (investigation_id, project),
    )
    conn.execute(
        "INSERT INTO investigation_builds (investigation_id, generation, build_ref, "
        "content_digest, canonical_document, build_result, artifacts, target_kind, "
        "build_profile, expires_at) VALUES "
        "(%s, %s, %s, %s, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, "
        "'local-libvirt', '{}'::jsonb, now() + interval '1 day')",
        (investigation_id, generation, build_ref, digest),
    )
    conn.execute(
        "INSERT INTO runs (id, investigation_id, state, build_profile, target_kind, "
        "principal, project, build_ref) VALUES "
        "(%s, %s, 'running', '{}'::jsonb, 'local-libvirt', 'principal', %s, %s)",
        (run_id, investigation_id, project, build_ref),
    )
    conn.execute(
        "INSERT INTO jobs (id, kind, state, attempt, claim_number, max_attempts, worker_id, "
        "lease_expires_at, payload, authorizing, dedup_key) VALUES "
        "(%s, 'install', 'running', %s, %s, 3, %s, now() + interval '5 minutes', "
        "%s, %s, %s)",
        (
            job_id,
            attempt,
            attempt,
            holder,
            Jsonb({"run_id": str(run_id)}),
            Jsonb({"principal": "principal", "project": project}),
            f"worker-fence-{job_id}",
        ),
    )
    return investigation_id, generation, job_id


def _seed_queued_job(conn: psycopg.Connection) -> UUID:
    job_id = uuid4()
    conn.execute(
        "INSERT INTO jobs (id, kind, state, max_attempts, payload, authorizing, dedup_key) "
        "VALUES (%s, 'install', 'queued', 3, '{}'::jsonb, %s, %s)",
        (
            job_id,
            Jsonb({"principal": "principal", "agent_session": None, "project": "project-a"}),
            f"worker-fence-lease-{job_id}",
        ),
    )
    return job_id


def _acquire(
    role_dsn: RoleDsns,
    use_id: UUID,
    investigation_id: UUID,
    generation: UUID,
    job_id: UUID,
    attempt: int,
    credential_hash: bytes,
) -> bool:
    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as conn:
        row = conn.execute(
            "SELECT public.acquire_investigation_build_use(%s, %s, %s, %s, %s, %s)",
            (use_id, investigation_id, generation, job_id, attempt, credential_hash),
        ).fetchone()
    assert row is not None
    return bool(row[0])


def _seed_paginated_uses(pg_conn: psycopg.Connection, role_dsn: RoleDsns) -> _PaginatedUses:
    """Seed 100 blocked pins, one later recoverable pin, and one foreign pin."""
    blocked_holder = "docker:page-blocked"
    recoverable_holder = "docker:page-recoverable"
    foreign_holder = "docker:page-foreign"
    for holder, credential in (
        (blocked_holder, b"b" * 32),
        (recoverable_holder, b"r" * 32),
        (foreign_holder, b"f" * 32),
    ):
        _register(role_dsn, holder, credential)

    blocked_inv, blocked_generation, blocked_job = _seed_claim(
        pg_conn, holder=blocked_holder, project="project-a"
    )
    recoverable_inv, recoverable_generation, recoverable_job = _seed_claim(
        pg_conn, holder=recoverable_holder, project="project-a"
    )
    foreign_inv, foreign_generation, foreign_job = _seed_claim(
        pg_conn, holder=foreign_holder, project="project-b"
    )
    local_ids = sorted(uuid4() for _ in range(101))
    blocked, recoverable = tuple(local_ids[:100]), local_ids[100]
    foreign = uuid4()
    created_at = datetime.now(UTC) - timedelta(days=1)
    rows = [
        (
            use_id,
            blocked_inv,
            blocked_generation,
            blocked_job,
            blocked_holder,
            created_at,
        )
        for use_id in blocked
    ]
    rows.extend(
        (
            use_id,
            investigation_id,
            generation,
            job_id,
            holder,
            created_at,
        )
        for use_id, investigation_id, generation, job_id, holder in (
            (
                recoverable,
                recoverable_inv,
                recoverable_generation,
                recoverable_job,
                recoverable_holder,
            ),
            (foreign, foreign_inv, foreign_generation, foreign_job, foreign_holder),
        )
    )
    with pg_conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO investigation_build_uses "
            "(use_id, investigation_id, generation, job_id, attempt, holder_worker_id, "
            "lease_expires_at, created_at) VALUES (%s, %s, %s, %s, 1, %s, "
            "now() + interval '5 minutes', %s)",
            rows,
        )
    with psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness:
        assert witness.execute(
            "SELECT public.terminate_worker_incarnation(%s, 'docker', %s, 'killed')",
            (recoverable_holder, Jsonb({"container_id": "a" * 64})),
        ).fetchone() == (True,)
    return _PaginatedUses(blocked, recoverable, foreign, recoverable_holder)


def test_server_role_lists_build_uses_through_the_operator_tool(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The deployed server DSN can run bounded diagnostics without protected-table reads."""
    holder, credential = "docker:list-role-path", b"l" * 32
    foreign_holder, foreign_credential = "docker:list-role-foreign", b"f" * 32
    _register(role_dsn, holder, credential)
    _register(role_dsn, foreign_holder, foreign_credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, project="project-a")
    foreign_investigation, foreign_generation, foreign_job = _seed_claim(
        pg_conn, holder=foreign_holder, project="project-b"
    )
    use_id, foreign_use = uuid4(), uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )
    assert _acquire(
        role_dsn,
        foreign_use,
        foreign_investigation,
        foreign_generation,
        foreign_job,
        1,
        foreign_credential,
    )

    async def exercise() -> None:
        pool = AsyncConnectionPool(role_dsn("kdive_server"), min_size=1, max_size=1, open=False)
        await pool.open()
        try:
            denied = await build_uses.list_build_uses(
                pool, _operator_context(platform_operator=False), limit=100
            )
            assert denied.error_category == "authorization_denied"
            assert denied.items == []

            platform_only = await build_uses.list_build_uses(
                pool, _operator_context(project=None), limit=100
            )
            assert platform_only.status == "ok"
            assert platform_only.items == []

            membership_without_role = await build_uses.list_build_uses(
                pool, _operator_context(project_role=None), limit=100
            )
            assert membership_without_role.status == "ok"
            assert membership_without_role.items == []

            listed = await build_uses.list_build_uses(pool, _operator_context(), limit=10_000)
            assert listed.status == "ok"
            assert listed.data["limit"] == 100
            assert [item.object_id for item in listed.items] == [str(use_id)]
            assert listed.items[0].data == {
                "investigation_id": str(investigation_id),
                "generation": str(generation),
                "job_id": str(job_id),
                "attempt": "1",
                "holder": holder,
                "created_at": listed.items[0].data["created_at"],
            }
        finally:
            await pool.close()

    asyncio.run(exercise())


def test_server_role_pages_past_blocked_pins_without_cross_tenant_leak(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """A blocked first page cannot hide a later recoverable pin in the caller's tenant."""
    uses = _seed_paginated_uses(pg_conn, role_dsn)

    async def exercise() -> None:
        pool = AsyncConnectionPool(role_dsn("kdive_server"), min_size=1, max_size=1, open=False)
        await pool.open()
        try:
            first = await build_uses.list_build_uses(pool, _operator_context(), limit=100)
            assert [item.object_id for item in first.items] == [str(uid) for uid in uses.blocked]
            assert first.data["truncated"] is True
            cursor = first.data["next_cursor"]
            assert isinstance(cursor, str)

            blocked = await build_uses.recover_build_use(
                pool,
                _operator_context(),
                use_id=uses.blocked[0],
                holder="docker:page-blocked",
                reason="prove the active prefix is not recoverable",
            )
            assert blocked.error_category == "configuration_error"

            second = await build_uses.list_build_uses(
                pool, _operator_context(), limit=100, cursor=cursor
            )
            assert [item.object_id for item in second.items] == [str(uses.recoverable)]
            assert second.data["truncated"] is False
            assert second.data["next_cursor"] is None
            assert all(item.object_id != str(uses.foreign) for item in first.items + second.items)

            recovered = await build_uses.recover_build_use(
                pool,
                _operator_context(),
                use_id=uses.recoverable,
                holder=uses.recoverable_holder,
                reason="reached through the continuation page",
            )
            assert recovered.status == "recovered"

            terminal = await build_uses.list_build_uses(
                pool, _operator_context(), limit=100, cursor=cursor
            )
            assert terminal.items == []
            assert terminal.data["truncated"] is False
            assert terminal.data["next_cursor"] is None

        finally:
            await pool.close()

    asyncio.run(exercise())
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s",
        (uses.foreign,),
    ).fetchone() == (1,)


def test_server_role_recovers_one_exact_build_use_through_the_operator_tool(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The server request and platform audit wrap the exact evidence-checked SQL transition."""
    holder, credential = "docker:recover-role-path", b"r" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, project="project-b")
    use_id = uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )
    with psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness:
        assert witness.execute(
            "SELECT public.terminate_worker_incarnation(%s, 'docker', %s, 'killed')",
            (holder, Jsonb({"container_id": "a" * 64})),
        ).fetchone() == (True,)

    async def exercise() -> None:
        pool = AsyncConnectionPool(role_dsn("kdive_server"), min_size=1, max_size=1, open=False)
        await pool.open()
        try:
            denied = await build_uses.recover_build_use(
                pool,
                _operator_context(platform_operator=False),
                use_id=use_id,
                holder=holder,
                reason="attempted cross-project recovery",
            )
            assert denied.error_category == "authorization_denied"
            assert pg_conn.execute(
                "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
            ).fetchone() == (1,)
            cross_project = await build_uses.recover_build_use(
                pool,
                _operator_context(),
                use_id=use_id,
                holder=holder,
                reason="confirmed lifecycle termination",
            )
            missing = await build_uses.recover_build_use(
                pool,
                _operator_context(),
                use_id=uuid4(),
                holder=holder,
                reason="confirmed lifecycle termination",
            )
            assert cross_project.error_category == "configuration_error"
            assert missing.error_category == cross_project.error_category
            assert missing.status == cross_project.status
            assert missing.detail == cross_project.detail
            assert pg_conn.execute(
                "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
            ).fetchone() == (1,)

            platform_only = await build_uses.recover_build_use(
                pool,
                _operator_context(project=None),
                use_id=use_id,
                holder=holder,
                reason="confirmed lifecycle termination",
            )
            assert platform_only.error_category == cross_project.error_category
            assert platform_only.status == cross_project.status
            assert platform_only.detail == cross_project.detail
            recovered = await build_uses.recover_build_use(
                pool,
                _operator_context(project="project-b"),
                use_id=use_id,
                holder=holder,
                reason="confirmed lifecycle termination",
            )
            assert recovered.status == "recovered"
        finally:
            await pool.close()

    asyncio.run(exercise())
    assert pg_conn.execute(
        "SELECT project, investigation_id, generation, holder_worker_id, recovered_by, reason "
        "FROM investigation_build_use_recoveries WHERE use_id = %s",
        (use_id,),
    ).fetchone() == (
        "project-b",
        investigation_id,
        generation,
        holder,
        "operator-1",
        "confirmed lifecycle termination",
    )
    assert pg_conn.execute(
        "SELECT count(*) FROM platform_audit_log WHERE tool = 'ops.recover_build_use'"
    ).fetchone() == (4,)


def test_reconciler_cannot_delete_job_while_build_use_is_pinned(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Routine job cleanup cannot erase a live pin or forge recovery evidence."""
    holder, credential = "docker:job-delete-blocked", b"b" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder)
    use_id = uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )

    with (
        psycopg.connect(role_dsn("kdive_reconciler"), autocommit=True) as reconciler,
        pytest.raises(psycopg.errors.ForeignKeyViolation),
    ):
        reconciler.execute("DELETE FROM jobs WHERE id = %s", (job_id,))

    assert pg_conn.execute("SELECT count(*) FROM jobs WHERE id = %s", (job_id,)).fetchone() == (1,)
    assert pg_conn.execute(
        "SELECT job_id, holder_worker_id FROM investigation_build_uses WHERE use_id = %s",
        (use_id,),
    ).fetchone() == (job_id, holder)
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_use_recoveries WHERE use_id = %s",
        (use_id,),
    ).fetchone() == (0,)


def test_reconciler_can_delete_job_after_worker_releases_build_use(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """An ordinary worker release removes the pin before routine job cleanup."""
    holder, credential = "docker:job-delete-released", b"r" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder)
    use_id = uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )

    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
        released = worker.execute(
            "SELECT public.release_investigation_build_use(%s, %s)",
            (use_id, credential),
        ).fetchone()
    assert released == (True,)
    with psycopg.connect(role_dsn("kdive_reconciler"), autocommit=True) as reconciler:
        reconciler.execute("DELETE FROM jobs WHERE id = %s", (job_id,))

    assert pg_conn.execute("SELECT count(*) FROM jobs WHERE id = %s", (job_id,)).fetchone() == (0,)
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (0,)


def test_reconciler_can_delete_job_after_evidence_recovery(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Evidence recovery removes the pin while preserving its immutable audit row."""
    holder, credential = "docker:job-delete-recovered", b"e" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder)
    use_id = uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )
    with psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness:
        assert witness.execute(
            "SELECT public.terminate_worker_incarnation(%s, 'docker', %s, 'killed')",
            (holder, Jsonb({"container_id": "a" * 64})),
        ).fetchone() == (True,)
    with psycopg.connect(role_dsn("kdive_reconciler"), autocommit=True) as reconciler:
        assert reconciler.execute(
            "SELECT public.recover_investigation_build_use(%s, %s::text[], %s, %s, %s)",
            (use_id, ["project-a"], holder, "reconciler:test", "worker terminated"),
        ).fetchone() == (True,)
        reconciler.execute("DELETE FROM jobs WHERE id = %s", (job_id,))

    assert pg_conn.execute("SELECT count(*) FROM jobs WHERE id = %s", (job_id,)).fetchone() == (0,)
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (0,)
    assert pg_conn.execute(
        "SELECT job_id, holder_worker_id FROM investigation_build_use_recoveries WHERE use_id = %s",
        (use_id,),
    ).fetchone() == (job_id, holder)


def test_reconciler_role_generation_gc_honors_exact_use_pins(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The deployed reconciler DSN can reclaim only an unpinned exact generation."""
    holder = "docker:gc-role-path"
    _register(role_dsn, holder, b"g" * 32)
    pinned_investigation, eligible_investigation = uuid4(), uuid4()
    pinned_generation, eligible_generation = uuid4(), uuid4()
    pinned_job, pinned_use = uuid4(), uuid4()
    for investigation_id, project in (
        (pinned_investigation, "project-a"),
        (eligible_investigation, "project-b"),
    ):
        pg_conn.execute(
            "INSERT INTO investigations (id, principal, project, title, state) "
            "VALUES (%s, 'principal', %s, 'title', 'active')",
            (investigation_id, project),
        )
    for investigation_id, generation, digest, key in (
        (pinned_investigation, pinned_generation, "a" * 64, "builds/pinned/kernel"),
        (eligible_investigation, eligible_generation, "b" * 64, "builds/eligible/kernel"),
    ):
        pg_conn.execute(
            "INSERT INTO investigation_builds (investigation_id, generation, build_ref, "
            "content_digest, canonical_document, build_result, artifacts, target_kind, "
            "build_profile, expires_at) VALUES (%s, %s, %s, %s, '{}'::jsonb, '{}'::jsonb, "
            "%s, 'local-libvirt', '{}'::jsonb, now() - interval '1 second')",
            (
                investigation_id,
                generation,
                f"{digest}.{generation}",
                digest,
                Jsonb({"kernel": {"key": key, "version_id": f"v-{generation}"}}),
            ),
        )
    pg_conn.execute(
        "INSERT INTO jobs (id, kind, state, attempt, max_attempts, worker_id, "
        "lease_expires_at, authorizing, dedup_key) VALUES "
        "(%s, 'install', 'running', 1, 3, %s, now() + interval '5 minutes', "
        "'{}'::jsonb, %s)",
        (pinned_job, holder, f"gc-role-{pinned_job}"),
    )
    pg_conn.execute(
        "INSERT INTO investigation_build_uses (use_id, investigation_id, generation, job_id, "
        "attempt, holder_worker_id, lease_expires_at) VALUES "
        "(%s, %s, %s, %s, 1, %s, now() + interval '5 minutes')",
        (pinned_use, pinned_investigation, pinned_generation, pinned_job, holder),
    )

    async def exercise() -> list[str]:
        store = _RecordingGenerationStore()
        conn = await psycopg.AsyncConnection.connect(role_dsn("kdive_reconciler"), autocommit=True)
        try:
            assert await gc_expired_build_artifacts(conn, store, timedelta(days=30)) == 1
        finally:
            await conn.close()
        return store.deleted

    assert asyncio.run(exercise()) == [f"builds/eligible/kernel@v-{eligible_generation}"]
    assert pg_conn.execute(
        "SELECT generation FROM investigation_builds ORDER BY generation"
    ).fetchall() == [(pinned_generation,)]


@pytest.mark.parametrize(
    ("role", "operation", "allowed"),
    [
        ("kdive_worker", "direct_terminate", False),
        ("kdive_lifecycle_witness", "register", True),
        ("kdive_worker", "terminate_function", False),
        ("kdive_reconciler", "direct_delete_use", False),
        ("unprivileged", "register", False),
    ],
)
def test_worker_fence_role_matrix(
    role: str, operation: str, allowed: bool, role_dsn: RoleDsns
) -> None:
    """Only the witness can record a worker incarnation through its bounded API."""
    with psycopg.connect(role_dsn(role), autocommit=True) as role_conn:
        assert _login_operation_succeeds(role_conn, operation) is allowed


def test_worker_fence_roles_and_login_memberships_are_exact(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Runtime capabilities cannot log in or inherit escalation roles."""
    runtime_roles = {
        "kdive_server",
        "kdive_worker",
        "kdive_reconciler",
        "kdive_lifecycle_witness",
    }
    rows = pg_conn.execute(
        "SELECT rolname, rolcanlogin, rolinherit, rolsuper, rolcreaterole, rolcreatedb, "
        "rolreplication, rolbypassrls FROM pg_roles WHERE rolname = ANY(%s) ORDER BY rolname",
        (list(runtime_roles),),
    ).fetchall()
    assert {row[0] for row in rows} == runtime_roles
    assert all(row[1:] == (False, False, False, False, False, False, False) for row in rows)

    escalation_memberships = pg_conn.execute(
        "SELECT member_role.rolname, granted_role.rolname FROM pg_auth_members m "
        "JOIN pg_roles member_role ON member_role.oid = m.member "
        "JOIN pg_roles granted_role ON granted_role.oid = m.roleid "
        "WHERE member_role.rolname = ANY(%s)",
        (list(runtime_roles),),
    ).fetchall()
    assert escalation_memberships == []

    login_memberships = pg_conn.execute(
        "SELECT member_role.rolname, array_agg(granted_role.rolname ORDER BY granted_role.rolname) "
        "FROM pg_roles member_role "
        "LEFT JOIN pg_auth_members m ON m.member = member_role.oid "
        "LEFT JOIN pg_roles granted_role ON granted_role.oid = m.roleid "
        "WHERE member_role.rolname = ANY(%s) GROUP BY member_role.rolname",
        (list(role_dsn.logins.values()),),
    ).fetchall()
    expected = {
        login: ([role] if role != "unprivileged" else [None])
        for role, login in role_dsn.logins.items()
    }
    assert dict(login_memberships) == expected


def test_migration_upgrade_scrubs_residual_table_mutation_grants(
    residual_privilege_role_dsn: RoleDsns,
) -> None:
    """Compatible runtime roles lose explicit and default protected-table mutation grants."""
    tables = [
        "worker_incarnations",
        "investigation_build_uses",
        "investigation_build_use_recoveries",
    ]
    for role in residual_privilege_role_dsn.logins:
        with psycopg.connect(residual_privilege_role_dsn(role), autocommit=True) as runtime:
            for table in tables:
                for privilege in ("INSERT", "UPDATE", "DELETE"):
                    effective = runtime.execute(
                        "SELECT has_table_privilege(current_user, %s, %s)",
                        (table, privilege),
                    ).fetchone()
                    assert effective == (False,)

    denied_mutations: dict[str, LiteralString] = {
        "kdive_server": "DELETE FROM worker_incarnations",
        "kdive_worker": "DELETE FROM investigation_build_uses",
        "kdive_reconciler": "DELETE FROM investigation_build_use_recoveries",
        "kdive_lifecycle_witness": "UPDATE worker_incarnations SET state = 'terminated'",
    }
    for role, operation in denied_mutations.items():
        with (
            psycopg.connect(residual_privilege_role_dsn(role), autocommit=True) as runtime,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            runtime.execute(SQL(operation))


def test_runtime_roles_receive_data_access_without_crossing_fence_authority(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Runtime processes can use ordinary data while guarded evidence stays API-only."""
    ordinary_tables = {
        str(row[0])
        for row in pg_conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        ).fetchall()
    } - _PROTECTED_TABLES
    sequences = {
        str(row[0])
        for row in pg_conn.execute(
            "SELECT sequence_name FROM information_schema.sequences "
            "WHERE sequence_schema = 'public'"
        ).fetchall()
    }
    assert ordinary_tables == _ORDINARY_TABLES

    for role, login in role_dsn.logins.items():
        expected_by_operation = _EXPECTED_ROLE_TABLE_PRIVILEGES[role]
        for table in ordinary_tables | _PROTECTED_TABLES:
            for privilege in (
                "DELETE",
                "INSERT",
                "REFERENCES",
                "SELECT",
                "TRIGGER",
                "TRUNCATE",
                "UPDATE",
            ):
                effective = pg_conn.execute(
                    "SELECT has_table_privilege(%s, %s, %s)",
                    (login, f"public.{table}", privilege),
                ).fetchone()
                assert effective == (table in expected_by_operation.get(privilege, set()),), (
                    role,
                    table,
                    privilege,
                )
        for sequence in sequences:
            privileges = pg_conn.execute(
                "SELECT has_sequence_privilege(%s, %s, privilege) "
                "FROM unnest(%s::text[]) AS privilege ORDER BY privilege",
                (login, f"public.{sequence}", ["SELECT", "UPDATE", "USAGE"]),
            ).fetchall()
            assert privileges == [(False,)] * 3, (role, sequence)


@pytest.mark.parametrize("role", ["kdive_worker", "kdive_reconciler"])
def test_audit_insert_columns_and_defaults(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns, role: str
) -> None:
    writable = {
        row[0]
        for row in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'audit_log' "
            "AND has_column_privilege(%s, 'public.audit_log', column_name, 'INSERT')",
            (role_dsn.logins[role],),
        ).fetchall()
    }
    assert writable == {
        "principal",
        "agent_session",
        "project",
        "tool",
        "object_kind",
        "object_id",
        "transition",
        "args_digest",
    }
    with psycopg.connect(role_dsn(role), autocommit=True) as runtime:
        row = runtime.execute(
            "INSERT INTO public.audit_log "
            "(principal, agent_session, project, tool, object_kind, object_id, "
            "transition, args_digest) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            ("audit-test", "session", "project-a", "test.audit", "systems", uuid4(), "ready", "d"),
        ).fetchone()
        assert row is not None
        audit_id = row[0]
        assert isinstance(audit_id, UUID)
        readable = runtime.execute(
            "SELECT id FROM public.audit_log WHERE id = %s", (audit_id,)
        ).fetchone()
        assert readable == row
    stored = pg_conn.execute(
        "SELECT ts, reason FROM public.audit_log WHERE id = %s", (audit_id,)
    ).fetchone()
    assert stored is not None
    assert isinstance(stored[0], datetime)
    assert stored[1] is None


@pytest.mark.parametrize("role", ["kdive_worker", "kdive_reconciler"])
@pytest.mark.parametrize("column", ["id", "ts", "reason"])
def test_audit_insert_rejects_excluded_columns(role_dsn: RoleDsns, role: str, column: str) -> None:
    with (
        psycopg.connect(role_dsn(role), autocommit=True) as runtime,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        runtime.execute(
            SQL("INSERT INTO public.audit_log ({}) VALUES (DEFAULT)").format(Identifier(column))
        )


def test_worker_audit_record_path_has_exact_role_authority(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The worker can append through audit.record without broader audit-log authority."""
    worker_login = role_dsn.logins["kdive_worker"]
    columns = {
        str(row[0])
        for row in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'audit_log'"
        ).fetchall()
    }
    readable_columns = {
        column
        for column in columns
        if pg_conn.execute(
            "SELECT has_column_privilege(%s, 'public.audit_log', %s, 'SELECT')",
            (worker_login, column),
        ).fetchone()
        == (True,)
    }
    assert readable_columns == {"id"}

    event = audit.AuditEvent(
        tool="systems.provision",
        object_kind="systems",
        object_id=uuid4(),
        transition="provisioning->ready",
        args={"provider": "tcg"},
        project="project-a",
    )

    async def exercise_worker_path() -> UUID:
        async with await psycopg.AsyncConnection.connect(
            role_dsn("kdive_worker"), autocommit=True
        ) as worker:
            audit_id = await audit.record(worker, _operator_context(), event)
            row = await (
                await worker.execute(
                    "SELECT id FROM public.audit_log WHERE id = %s",
                    (audit_id,),
                )
            ).fetchone()
            assert row == (audit_id,)

            denied_operations: tuple[LiteralString, ...] = (
                "SELECT principal FROM public.audit_log WHERE id = %s",
                "UPDATE public.audit_log SET transition = 'changed' WHERE id = %s",
                "DELETE FROM public.audit_log WHERE id = %s",
            )
            for operation in denied_operations:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    await worker.execute(operation, (audit_id,))
            return audit_id

    audit_id = asyncio.run(exercise_worker_path())
    stored = pg_conn.execute(
        "SELECT principal, project, tool, object_kind, object_id, transition "
        "FROM public.audit_log WHERE id = %s",
        (audit_id,),
    ).fetchone()
    assert stored == (
        "operator-1",
        event.project,
        event.tool,
        event.object_kind,
        event.object_id,
        event.transition,
    )

    for role in ("kdive_lifecycle_witness", "unprivileged"):
        with (
            psycopg.connect(role_dsn(role), autocommit=True) as runtime,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            runtime.execute(
                "INSERT INTO public.audit_log "
                "(principal, project, tool, object_kind, object_id, transition, args_digest) "
                "VALUES ('denied', 'project-a', 'systems.provision', 'systems', %s, "
                "'provisioning->ready', 'd')",
                (uuid4(),),
            )


def test_reconciler_audit_record_system_path_has_exact_role_authority(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The reconciler appends through audit.record_system and can read back only the id."""
    readable_columns = {
        str(row[0])
        for row in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'audit_log' "
            "AND has_column_privilege(%s, 'public.audit_log', column_name, 'SELECT')",
            (role_dsn.logins["kdive_reconciler"],),
        ).fetchall()
    }
    assert readable_columns == {"id"}

    event = audit.AuditEvent(
        tool="reconciler.sweep_expired",
        object_kind="allocations",
        object_id=uuid4(),
        transition="active->expired",
        args={"allocation_id": "a"},
        project="project-a",
    )

    async def exercise_reconciler_path() -> UUID:
        async with await psycopg.AsyncConnection.connect(
            role_dsn("kdive_reconciler"), autocommit=True
        ) as reconciler:
            audit_id = await audit.record_system(
                reconciler, principal="system:reconciler", event=event
            )
            denied_operations: tuple[LiteralString, ...] = (
                "SELECT principal FROM public.audit_log WHERE id = %s",
                "UPDATE public.audit_log SET transition = 'changed' WHERE id = %s",
                "DELETE FROM public.audit_log WHERE id = %s",
            )
            for operation in denied_operations:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    await reconciler.execute(operation, (audit_id,))
            return audit_id

    audit_id = asyncio.run(exercise_reconciler_path())
    stored = pg_conn.execute(
        "SELECT principal, transition FROM public.audit_log WHERE id = %s", (audit_id,)
    ).fetchone()
    assert stored == ("system:reconciler", event.transition)


def test_worker_bootstrap_key_path_has_exact_role_authority(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The worker creates, reads, and deletes its key; unrelated runtimes cannot create one."""
    resource_id, allocation_id, system_id = uuid4(), uuid4(), uuid4()
    pg_conn.execute(
        "INSERT INTO resources (id, kind, pool, cost_class, status, host_uri) "
        "VALUES (%s, 'local-libvirt', 'default', 'standard', 'available', 'qemu:///system')",
        (resource_id,),
    )
    pg_conn.execute(
        "INSERT INTO allocations (id, resource_id, state, principal, project) "
        "VALUES (%s, %s, 'granted', 'principal', 'project')",
        (allocation_id, resource_id),
    )
    pg_conn.execute(
        "INSERT INTO systems (id, allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, %s, 'ready', '{}'::jsonb, 'principal', 'project')",
        (system_id, allocation_id),
    )

    for role in ("kdive_reconciler", "kdive_lifecycle_witness", "unprivileged"):
        with (
            psycopg.connect(role_dsn(role), autocommit=True) as runtime,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            runtime.execute(
                "INSERT INTO public.system_bootstrap_keys (system_id, private_key, public_key) "
                "VALUES (%s, 'private', 'ssh-ed25519 denied')",
                (system_id,),
            )

    async def exercise_worker_path() -> None:
        async with await psycopg.AsyncConnection.connect(
            role_dsn("kdive_worker"), autocommit=True
        ) as worker:
            public_key = await ensure_system_bootstrap_key(
                worker, system_id, secret_registry=SecretRegistry()
            )
            stored = await (
                await worker.execute(
                    "SELECT public_key FROM system_bootstrap_keys WHERE system_id = %s",
                    (system_id,),
                )
            ).fetchone()
            assert stored == (public_key,)

            await delete_system_bootstrap_key(worker, system_id)
            remaining = await (
                await worker.execute(
                    "SELECT count(*) FROM system_bootstrap_keys WHERE system_id = %s",
                    (system_id,),
                )
            ).fetchone()
            assert remaining == (0,)

    asyncio.run(exercise_worker_path())


@pytest.mark.parametrize(
    "operation",
    [
        "INSERT INTO jobs (kind, payload, state, max_attempts, authorizing, dedup_key) "
        "VALUES ('install', '{}'::jsonb, 'queued', 3, '{}'::jsonb, 'worker-bypass')",
        "UPDATE jobs SET state = 'running', worker_id = 'observed-current-worker'",
        "UPDATE jobs SET state = 'failed' WHERE state = 'running'",
        "DELETE FROM jobs",
    ],
)
def test_worker_role_cannot_mutate_jobs_directly(
    role_dsn: RoleDsns, operation: LiteralString
) -> None:
    """A worker login cannot bypass credential-gated job transitions with table DML."""
    with (
        psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        worker.execute(SQL(operation))


def test_worker_job_functions_fence_credential_holder_and_claim(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Guarded job writes derive the holder and match the claim number."""
    holder_a, holder_b = "docker:job-owner-a", "docker:job-owner-b"
    credential_a, credential_b = b"a" * 32, b"b" * 32
    _register(role_dsn, holder_a, credential_a)
    _register(role_dsn, holder_b, credential_b)

    _investigation, _generation, heartbeat_job = _seed_claim(pg_conn, holder=holder_a, attempt=1)
    _investigation, _generation, complete_job = _seed_claim(pg_conn, holder=holder_a, attempt=2)
    _investigation, _generation, requeue_job = _seed_claim(pg_conn, holder=holder_a, attempt=1)
    _investigation, _generation, fail_job = _seed_claim(pg_conn, holder=holder_a, attempt=3)

    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
        assert worker.execute(
            "SELECT public.heartbeat_worker_job(%s, %s, 1, interval '5 minutes')",
            (heartbeat_job, credential_a),
        ).fetchone() == (True,)
        assert worker.execute(
            "SELECT public.heartbeat_worker_job(%s, %s, 2, interval '5 minutes')",
            (heartbeat_job, credential_a),
        ).fetchone() == (False,)
        assert (
            worker.execute(
                "SELECT public.complete_worker_job(%s, %s, 2, 'result-a')",
                (complete_job, credential_b),
            ).fetchone()
            is None
        )
        completed = worker.execute(
            "SELECT state, result_ref FROM public.complete_worker_job(%s, %s, 2, 'result-a')",
            (complete_job, credential_a),
        ).fetchone()
        assert completed == ("succeeded", "result-a")
        requeued = worker.execute(
            "SELECT state, worker_id FROM public.fail_worker_job("
            "%s, %s, 1, 'infrastructure_failure', '{}'::jsonb, false)",
            (requeue_job, credential_a),
        ).fetchone()
        assert requeued == ("queued", None)
        failed = worker.execute(
            "SELECT state, error_category FROM public.fail_worker_job("
            "%s, %s, 3, 'build_failure', '{\"failure_message\":\"bounded\"}'::jsonb, false)",
            (fail_job, credential_a),
        ).fetchone()
        assert failed == ("failed", "build_failure")


@pytest.mark.parametrize(
    "lease",
    [
        "0 seconds",
        "-1 microsecond",
        "1 hour 1 microsecond",
        pytest.param("1000000 years", id="timestamp-overflow"),
        pytest.param("-1 year 360 days 30 minutes", id="calendar-expired"),
        pytest.param("1 year -360 days 30 minutes", id="calendar-over-limit"),
    ],
)
def test_worker_claim_rejects_out_of_contract_lease_without_state_change(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns, lease: str
) -> None:
    """Hostile worker SQL cannot claim with an expired or over-limit lease."""
    holder, credential = "docker:bounded-claim", b"c" * 32
    _register(role_dsn, holder, credential)
    job_id = _seed_queued_job(pg_conn)

    with (
        psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue, match="lease"),
    ):
        worker.execute(
            "SELECT * FROM public.claim_worker_job(%s, %s, %s::interval, %s::text[])",
            (holder, credential, lease, ["default"]),
        )

    assert pg_conn.execute(
        "SELECT state, attempt, worker_id, lease_expires_at, heartbeat_at FROM jobs WHERE id = %s",
        (job_id,),
    ).fetchone() == ("queued", 0, None, None, None)


@pytest.mark.parametrize(
    "lease",
    [
        "0 seconds",
        "-1 microsecond",
        "1 hour 1 microsecond",
        pytest.param("1000000 years", id="timestamp-overflow"),
        pytest.param("-1 year 360 days 30 minutes", id="calendar-expired"),
        pytest.param("1 year -360 days 30 minutes", id="calendar-over-limit"),
    ],
)
def test_worker_heartbeat_rejects_out_of_contract_lease_without_state_change(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns, lease: str
) -> None:
    """Hostile worker SQL cannot expire or overextend an owned running attempt."""
    holder, credential = "docker:bounded-heartbeat", b"h" * 32
    _register(role_dsn, holder, credential)
    _investigation, _generation, job_id = _seed_claim(pg_conn, holder=holder, attempt=1)
    before = pg_conn.execute(
        "SELECT state, attempt, worker_id, lease_expires_at, heartbeat_at FROM jobs WHERE id = %s",
        (job_id,),
    ).fetchone()

    with (
        psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue, match="lease"),
    ):
        worker.execute(
            "SELECT public.heartbeat_worker_job(%s, %s, 1, %s::interval)",
            (job_id, credential, lease),
        )

    assert (
        pg_conn.execute(
            "SELECT state, attempt, worker_id, lease_expires_at, heartbeat_at "
            "FROM jobs WHERE id = %s",
            (job_id,),
        ).fetchone()
        == before
    )


def test_worker_claim_and_heartbeat_accept_one_hour_lease_ceiling(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The one-hour lease ceiling is inclusive for current credential-bound paths."""
    holder, credential = "docker:max-valid-lease", b"m" * 32
    _register(role_dsn, holder, credential)
    job_id = _seed_queued_job(pg_conn)

    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
        claimed = worker.execute(
            "SELECT state, attempt FROM public.claim_worker_job("
            "%s, %s, interval '1 hour', %s::text[])",
            (holder, credential, ["default"]),
        ).fetchone()
        assert claimed == ("running", 1)
        assert worker.execute(
            "SELECT public.heartbeat_worker_job(%s, %s, 1, interval '1 hour')",
            (job_id, credential),
        ).fetchone() == (True,)


def test_worker_lease_uses_postgres_clock_at_each_function_invocation(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """A caller's older transaction timestamp cannot backdate claim or heartbeat leases."""
    holder, credential = "docker:invocation-clock", b"t" * 32
    _register(role_dsn, holder, credential)
    job_id = _seed_queued_job(pg_conn)

    with psycopg.connect(role_dsn("kdive_worker")) as worker:
        worker.execute("SELECT 1")  # establish a transaction timestamp before the boundary call
        claim_reference = worker.execute("SELECT clock_timestamp()").fetchone()
        assert claim_reference is not None
        claimed = worker.execute(
            "SELECT heartbeat_at FROM public.claim_worker_job("
            "%s, %s, interval '5 minutes', %s::text[])",
            (holder, credential, ["default"]),
        ).fetchone()
        assert claimed is not None
        assert claimed[0] >= claim_reference[0]

        heartbeat_reference = worker.execute("SELECT clock_timestamp()").fetchone()
        assert heartbeat_reference is not None
        assert worker.execute(
            "SELECT public.heartbeat_worker_job(%s, %s, 1, interval '5 minutes')",
            (job_id, credential),
        ).fetchone() == (True,)
        heartbeat = worker.execute(
            "SELECT heartbeat_at FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()
        assert heartbeat is not None
        assert heartbeat[0] >= heartbeat_reference[0]


def test_worker_claim_lease_clock_starts_after_incarnation_lock_contention(
    pg_conn: psycopg.Connection, postgres_url: str, role_dsn: RoleDsns
) -> None:
    """A blocked claim receives its short lease only after the incarnation lock is acquired."""
    holder, credential = "docker:contended-claim", b"l" * 32
    _register(role_dsn, holder, credential)
    job_id = _seed_queued_job(pg_conn)
    connected = Event()
    claimant_pid: list[int] = []

    def claim() -> tuple[UUID, object, object] | None:
        with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
            claimant_pid.append(worker.info.backend_pid)
            connected.set()
            return worker.execute(
                "SELECT id, heartbeat_at, lease_expires_at FROM public.claim_worker_job("
                "%s, %s, interval '200 milliseconds', %s::text[])",
                (holder, credential, ["default"]),
            ).fetchone()

    with (
        psycopg.connect(postgres_url) as blocker,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        blocker.execute(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('kdive:worker-incarnation:' || %s, 1803))",
            (holder,),
        )
        future = executor.submit(claim)
        try:
            assert connected.wait(timeout=DEFAULT_WAIT_TIMEOUT_S)
            wait_until_blocked_by(
                pg_conn,
                waiter_pid=claimant_pid[0],
                blocker_pid=blocker.info.backend_pid,
                future=future,
                expectation="claim did not block on the incarnation lock",
            )
            with pytest.raises(TimeoutError):
                future.result(timeout=0.4)
            held_until = pg_conn.execute("SELECT clock_timestamp()").fetchone()
            assert held_until is not None
        finally:
            blocker.commit()
        claimed = future.result(timeout=DEFAULT_WAIT_TIMEOUT_S)

    assert claimed is not None
    assert claimed[0] == job_id
    assert pg_conn.execute(
        "SELECT heartbeat_at >= %s, lease_expires_at > %s, "
        "lease_expires_at > heartbeat_at, "
        "lease_expires_at <= heartbeat_at + interval '200 milliseconds' "
        "FROM jobs WHERE id = %s",
        (held_until[0], held_until[0], job_id),
    ).fetchone() == (True, True, True, True)


def test_worker_heartbeat_lease_clock_starts_after_incarnation_and_job_lock_contention(
    pg_conn: psycopg.Connection, postgres_url: str, role_dsn: RoleDsns
) -> None:
    """A heartbeat starts its short lease after both ownership locks are acquired."""
    holder, credential = "docker:contended-heartbeat", b"n" * 32
    _register(role_dsn, holder, credential)
    _investigation, _generation, job_id = _seed_claim(pg_conn, holder=holder, attempt=1)
    connected = Event()
    heartbeat_pid: list[int] = []

    def heartbeat() -> bool:
        with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
            heartbeat_pid.append(worker.info.backend_pid)
            connected.set()
            row = worker.execute(
                "SELECT public.heartbeat_worker_job(%s, %s, 1, interval '200 milliseconds')",
                (job_id, credential),
            ).fetchone()
        assert row is not None
        return bool(row[0])

    with (
        psycopg.connect(postgres_url) as incarnation_blocker,
        psycopg.connect(postgres_url) as job_blocker,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        job_blocker.execute("SELECT 1 FROM jobs WHERE id = %s FOR UPDATE", (job_id,))
        incarnation_blocker.execute(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('kdive:worker-incarnation:' || %s, 1803))",
            (holder,),
        )
        future = executor.submit(heartbeat)
        try:
            assert connected.wait(timeout=DEFAULT_WAIT_TIMEOUT_S)
            wait_until_blocked_by(
                pg_conn,
                waiter_pid=heartbeat_pid[0],
                blocker_pid=incarnation_blocker.info.backend_pid,
                future=future,
                expectation="heartbeat did not block on the incarnation lock",
            )
            with pytest.raises(TimeoutError):
                future.result(timeout=0.4)
            incarnation_blocker.commit()

            wait_until_blocked_by(
                pg_conn,
                waiter_pid=heartbeat_pid[0],
                blocker_pid=job_blocker.info.backend_pid,
                future=future,
                expectation="heartbeat did not block on its exact running job row",
            )
            with pytest.raises(TimeoutError):
                future.result(timeout=0.4)
            held_until = pg_conn.execute("SELECT clock_timestamp()").fetchone()
            assert held_until is not None
        finally:
            incarnation_blocker.commit()
            job_blocker.commit()
        renewed = future.result(timeout=DEFAULT_WAIT_TIMEOUT_S)

    assert renewed is True
    assert pg_conn.execute(
        "SELECT heartbeat_at >= %s, lease_expires_at > %s, "
        "lease_expires_at > heartbeat_at, "
        "lease_expires_at <= heartbeat_at + interval '200 milliseconds' "
        "FROM jobs WHERE id = %s",
        (held_until[0], held_until[0], job_id),
    ).fetchone() == (True, True, True, True)


def test_worker_claimable_depth_preserves_outer_transaction_claim(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Worker telemetry counts through guarded aggregate access without rolling back its claim."""
    holder = "docker:claimable-depth"
    credential = SecretStr("claimable-depth-credential")
    credential_hash = hashlib.sha256(credential.get_secret_value().encode()).digest()
    _register(role_dsn, holder, credential_hash)
    job_id = _seed_queued_job(pg_conn)

    worker_login = role_dsn.logins["kdive_worker"]
    assert pg_conn.execute(
        "SELECT has_table_privilege(%s, 'public.capture_operations', 'SELECT')",
        (worker_login,),
    ).fetchone() == (False,)
    with (
        psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        worker.execute("SELECT count(*) FROM public.capture_operations")

    async def exercise() -> None:
        pool = AsyncConnectionPool(role_dsn("kdive_worker"), min_size=1, max_size=1, open=False)
        await pool.open()
        try:
            async with pool.connection() as conn:
                assert await queue.is_queue_paused(conn) is False
                claimed = await queue.dequeue(
                    conn,
                    holder,
                    incarnation_credential=credential,
                    accepted_lanes=("default",),
                )
                assert claimed is not None
                assert claimed.id == job_id
                assert await queue.count_claimable(conn, accepted_lanes=("default",)) == 0
        finally:
            await pool.close()

    asyncio.run(exercise())
    assert pg_conn.execute(
        "SELECT state, attempt, worker_id FROM public.jobs WHERE id = %s", (job_id,)
    ).fetchone() == ("running", 1, holder)


def test_worker_claimable_depth_function_authority_is_exact(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Only workers execute the aggregate, and its runtime guard survives an accidental grant."""
    signature = "count_claimable_worker_jobs(text[])"
    attributes = pg_conn.execute(
        "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = %s::regprocedure",
        (signature,),
    ).fetchone()
    assert attributes == (True, ['search_path=""'])
    for role, login in role_dsn.logins.items():
        privilege = pg_conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (login, signature),
        ).fetchone()
        assert privilege == (role == "kdive_worker",), role

    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
        for invalid_lanes in ([], [""], [None]):
            with pytest.raises(
                psycopg.errors.InvalidParameterValue,
                match="claimable-depth lanes are invalid",
            ):
                worker.execute(
                    "SELECT public.count_claimable_worker_jobs(%s::text[])",
                    (invalid_lanes,),
                )

    server_login = role_dsn.logins["kdive_server"]
    grant = SQL(
        "GRANT EXECUTE ON FUNCTION public.count_claimable_worker_jobs(text[]) TO {}"
    ).format(Identifier(server_login))
    revoke = SQL(
        "REVOKE EXECUTE ON FUNCTION public.count_claimable_worker_jobs(text[]) FROM {}"
    ).format(Identifier(server_login))
    pg_conn.execute(grant)
    try:
        with (
            psycopg.connect(role_dsn("kdive_server"), autocommit=True) as server,
            pytest.raises(
                psycopg.errors.InsufficientPrivilege,
                match="worker authority is required",
            ),
        ):
            server.execute(
                "SELECT public.count_claimable_worker_jobs(%s::text[])",
                (["default"],),
            )
    finally:
        pg_conn.execute(revoke)


def test_worker_job_function_execute_authority_is_exact(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Only the worker process role can invoke credential-bound job writes."""
    signatures = {
        "heartbeat_worker_job(uuid,bytea,integer,interval)",
        "complete_worker_job(uuid,bytea,integer,text)",
        "fail_worker_job(uuid,bytea,integer,text,jsonb,boolean)",
    }
    for signature in signatures:
        for role, login in role_dsn.logins.items():
            privilege = pg_conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (login, signature),
            ).fetchone()
            assert privilege == (role == "kdive_worker",), (role, signature)


def test_protected_runtime_function_and_column_authority_is_exact(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Diagnostics, recovery, and GC expose no more protected evidence than each role needs."""
    allowed = {
        "list_investigation_build_uses(text[],timestamptz,uuid,integer)": {"kdive_server"},
        "recover_investigation_build_use(uuid,text[],text,text,text)": {
            "kdive_server",
            "kdive_reconciler",
        },
    }
    for signature, allowed_roles in allowed.items():
        for role, login in role_dsn.logins.items():
            assert pg_conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (login, signature),
            ).fetchone() == (role in allowed_roles,), (role, signature)

    columns = {
        row[0]
        for row in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'investigation_build_uses'"
        ).fetchall()
    }
    for role, login in role_dsn.logins.items():
        for column in columns:
            expected = role == "kdive_reconciler" and column in {
                "investigation_id",
                "generation",
            }
            assert pg_conn.execute(
                "SELECT has_column_privilege(%s, 'investigation_build_uses', %s, 'SELECT')",
                (login, column),
            ).fetchone() == (expected,), (role, column)

    with psycopg.connect(role_dsn("kdive_server"), autocommit=True) as server:
        for invalid_limit in (0, 101):
            with pytest.raises(psycopg.errors.InvalidParameterValue, match="between 1 and 100"):
                server.execute(
                    "SELECT * FROM public.list_investigation_build_uses("
                    "%s::text[], NULL, NULL, %s)",
                    (["project-a"], invalid_limit),
                )
        with pytest.raises(psycopg.errors.InvalidParameterValue, match="boundary is incomplete"):
            server.execute(
                "SELECT * FROM public.list_investigation_build_uses(%s::text[], now(), NULL, 100)",
                (["project-a"],),
            )


def test_migration_upgrade_resets_guarded_function_matrix(
    pg_conn: psycopg.Connection, residual_privilege_role_dsn: RoleDsns
) -> None:
    """Default EXECUTE residue is removed before the intended guarded grants are restored."""
    allowed = {
        "register_worker_incarnation(text,text,jsonb,bytea,integer)": {"kdive_lifecycle_witness"},
        "authenticate_worker_incarnation(bytea)": {"kdive_worker"},
        "terminate_worker_incarnation(text,text,jsonb,text)": {"kdive_lifecycle_witness"},
        "acquire_investigation_build_use(uuid,uuid,uuid,uuid,integer,bytea)": {"kdive_worker"},
        "release_investigation_build_use(uuid,bytea)": {"kdive_worker"},
        "list_investigation_build_uses(text[],timestamptz,uuid,integer)": {"kdive_server"},
        "recover_investigation_build_use(uuid,text[],text,text,text)": {
            "kdive_server",
            "kdive_reconciler",
        },
        "claim_worker_job(text,bytea,interval,text[])": {"kdive_worker"},
        "count_claimable_worker_jobs(text[])": {"kdive_worker"},
        "register_kubernetes_worker_incarnation(text,jsonb,bytea,bytea,integer)": {
            "kdive_lifecycle_witness"
        },
        "create_capture_operation(bytea,uuid,integer,text,uuid,uuid,text,text)": {"kdive_worker"},
        "record_capture_operation_identity(bytea,uuid,text,text,integer,bigint)": {"kdive_worker"},
        "mark_capture_operation_running(bytea,uuid)": {"kdive_worker"},
        "request_capture_operation_cancel(bytea,uuid)": {"kdive_worker"},
        "acknowledge_capture_operation_exit(bytea,uuid,boolean,jsonb,text,integer)": {
            "kdive_worker"
        },
        "recover_capture_operation(bytea,uuid,boolean,jsonb,text,integer)": {"kdive_worker"},
        "capture_authenticated_worker(bytea)": set(),
        "capture_create_or_replay_operation("
        "text,uuid,integer,text,uuid,uuid,text,text,text)": set(),
        "capture_launch_abort_evidence_valid(capture_operations,jsonb)": set(),
        "capture_recovery_authorized(worker_incarnations,worker_incarnations)": set(),
        "capture_recovery_context(bytea,uuid)": set(),
        "capture_publication_operation(bytea,uuid,boolean,boolean)": set(),
        "begin_capture_publication(bytea,uuid,text)": {"kdive_worker"},
        "begin_cancel_capture_publication(bytea,uuid,text)": {"kdive_worker"},
        "record_capture_publication_version(bytea,uuid,text,text)": {"kdive_worker"},
        "record_capture_cleanup_version(bytea,uuid,text)": {"kdive_worker"},
        "commit_capture_published(bytea,uuid,jsonb,jsonb)": {"kdive_worker"},
        "commit_capture_discarded(bytea,uuid,text)": {"kdive_worker"},
        "record_capture_spool_disposed(bytea,uuid)": {"kdive_worker"},
        "read_kubernetes_credential_envelope(text,jsonb)": {"kdive_lifecycle_witness"},
        "acknowledge_kubernetes_credential_envelope(text,jsonb)": {"kdive_lifecycle_witness"},
    }
    for signature, allowed_roles in allowed.items():
        for canonical, login in residual_privilege_role_dsn.logins.items():
            privilege = pg_conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (login, signature),
            ).fetchone()
            assert privilege == (canonical in allowed_roles,)

    credential = b"u" * 32
    with psycopg.connect(
        residual_privilege_role_dsn("kdive_lifecycle_witness"), autocommit=True
    ) as witness:
        witness.execute(
            "SELECT public.register_worker_incarnation(%s, 'docker', %s, %s, 4)",
            (
                "docker:upgrade-authority",
                Jsonb({"container_id": "a" * 64}),
                credential,
            ),
        )
    with psycopg.connect(residual_privilege_role_dsn("kdive_worker"), autocommit=True) as worker:
        authenticated = worker.execute(
            "SELECT incarnation FROM public.authenticate_worker_incarnation(%s)", (credential,)
        ).fetchone()
    assert authenticated == ("docker:upgrade-authority",)
    with psycopg.connect(
        residual_privilege_role_dsn("kdive_reconciler"), autocommit=True
    ) as reconciler:
        recovered = reconciler.execute(
            "SELECT public.recover_investigation_build_use("
            "%s, ARRAY['project-a'], 'holder', 'actor', 'reason')",
            (uuid4(),),
        ).fetchone()
    assert recovered == (False,)


@pytest.mark.parametrize(
    "collision_kind",
    ["login", "membership"],
)
def test_preexisting_runtime_role_collision_fails_closed(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns, collision_kind: str
) -> None:
    """Migration refuses a matching global name with login or escalation capability."""
    assert role_dsn("kdive_worker")
    role_sql = (migrate.SCHEMA_DIR / "0104_worker_fence_roles.sql").read_bytes()
    escalation_role = f"kdive_escalation_{pg_conn.info.dbname[-12:]}"
    pg_conn.execute("BEGIN")
    try:
        if collision_kind == "login":
            pg_conn.execute("ALTER ROLE kdive_worker LOGIN")
        else:
            pg_conn.execute(SQL("CREATE ROLE {} NOLOGIN").format(Identifier(escalation_role)))
            pg_conn.execute(SQL("GRANT {} TO kdive_worker").format(Identifier(escalation_role)))
        with pytest.raises(psycopg.errors.RaiseException, match="incompatible attributes"):
            pg_conn.execute(role_sql)
    finally:
        pg_conn.execute("ROLLBACK")


def test_concurrent_exact_runtime_role_creation_is_idempotent(
    pg_conn: psycopg.Connection, postgres_url: str
) -> None:
    """A concurrent exact role winner is revalidated instead of failing migration."""
    migrate.apply_migrations(pg_conn)
    suffix = pg_conn.info.dbname[-10:].replace("-", "_")
    roles = {
        "kdive_server": f"kdive_race_server_{suffix}",
        "kdive_worker": f"kdive_race_worker_{suffix}",
        "kdive_reconciler": f"kdive_race_reconciler_{suffix}",
        "kdive_lifecycle_witness": f"kdive_race_witness_{suffix}",
    }
    role_sql = (migrate.SCHEMA_DIR / "0104_worker_fence_roles.sql").read_bytes()
    for canonical, isolated in roles.items():
        role_sql = role_sql.replace(canonical.encode(), isolated.encode())

    creator = psycopg.connect(postgres_url)
    contender = psycopg.connect(postgres_url, autocommit=True)
    # `pg_conn` holds the fixture lock for this whole body, so the join below holds it too.
    _bound_worker_statements(contender, _LOCKED_STATEMENT_TIMEOUT_MS)
    first_role = roles["kdive_server"]
    started = Event()

    def apply_role_migration() -> None:
        started.set()
        contender.execute(role_sql)

    try:
        creator.execute(
            SQL(
                "CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(Identifier(first_role))
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                future = executor.submit(apply_role_migration)
                assert started.wait(timeout=DEFAULT_WAIT_TIMEOUT_S)
                wait_until_blocked_by(
                    pg_conn,
                    waiter_pid=contender.info.backend_pid,
                    blocker_pid=creator.info.backend_pid,
                    future=future,
                    expectation="role migration did not block on concurrent exact role creation",
                )
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.5)
                creator.commit()
                # `pg_conn` holds the cluster-global fixture lock for this whole body, so
                # this wait is one of the ones bounded under that lock's 60s sibling ceiling.
                # No observer: `pg_conn` is on the worker database, not the maintenance
                # database the lock is taken on.
                _result_or_race_report(
                    future,
                    observer=None,
                    participants={"migration": future},
                    expectation="role migration did not finish once the creator committed",
                    timeout_s=_LOCK_HELD_STEP_TIMEOUT_S,
                )
            finally:
                # End `creator`'s transaction before the executor is joined, for the same
                # reason as the role-drop race below: `shutdown(wait=True)` would otherwise
                # join a migration thread still blocked on the role lock this transaction
                # holds, and this test holds the cluster-global fixture lock through
                # `pg_conn` for its whole body, so the deadlock would strand that lock too
                # (#2177). A rollback after the happy path's commit is a no-op.
                creator.rollback()
    finally:
        creator.rollback()
        contender.close()
        creator.close()
        for role in roles.values():
            if pg_conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                pg_conn.execute(SQL("DROP OWNED BY {}").format(Identifier(role)))
                pg_conn.execute(SQL("DROP ROLE {}").format(Identifier(role)))


def _bound_worker_statements(conn: psycopg.Connection, timeout_ms: int) -> None:
    """Cap statements on a connection a worker thread drives, so the executor join is bounded."""
    conn.execute(
        "SELECT set_config('statement_timeout', %s, false)",
        (f"{timeout_ms}ms",),
    )


def _future_states(futures: dict[str, Future[Any]]) -> str:
    """Each participant's outcome, for a timeout report."""
    states = []
    for name, future in futures.items():
        if not future.done():
            states.append(f"{name}=still running")
        elif (error := future.exception()) is not None:
            states.append(f"{name}=raised {error!r}")
        else:
            states.append(f"{name}=returned {future.result()!r}")
    return ", ".join(states)


def _role_lock_state(observer: psycopg.Connection) -> list[tuple[Any, ...]]:
    """Every backend holding or queued for the cluster-global role lock, for a timeout report.

    Ungranted rows are the queue this module's waits sit in, so a report that omits them
    cannot distinguish a genuine ordering regression from a backend still waiting its turn.

    Scoped to the observer's own database like its two sibling probes, because the same lock
    key is taken per-database by `migrate.apply_migrations`: unscoped, every other worker's
    routine migration lock would be reported as this queue.

    Never raises. This runs inside a failure handler that is already building the only report
    the caller will get, so a broken observer must not replace that report with its own error.
    """
    try:
        return observer.execute(
            "SELECT l.pid, l.granted, a.state, a.wait_event_type, a.wait_event, "
            "left(a.query, 120) FROM pg_locks AS l "
            "LEFT JOIN pg_stat_activity AS a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND l.database = ("
            "SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND l.classid = %s AND l.objid = %s AND l.objsubid = 2 "
            "ORDER BY l.granted DESC, l.pid",
            (migrate._LOCK_CLASS_MIGRATION, migrate._LOCK_OBJID),
        ).fetchall()
    except psycopg.Error as exc:
        return [("unavailable", repr(exc))]


def _lock_state_report(observer: psycopg.Connection) -> str:
    """The lock queue, labelled, for any failure report in this module."""
    return (
        "Cluster-global role lock (pid, granted, state, wait_event_type, wait_event, query): "
        f"{_role_lock_state(observer)}"
    )


def _result_or_race_report(
    future: Future[Any],
    *,
    observer: psycopg.Connection | None,
    participants: dict[str, Future[Any]],
    expectation: str,
    timeout_s: float = _ROLE_LOCK_QUEUE_TIMEOUT_S,
) -> Any:
    """Return `future`'s result, or report which side of the race was where when time ran out.

    `Future.result` raises a bare `TimeoutError` that names neither the expectation nor the
    state, which is what made #2177's gate failures unreadable.

    `observer` is omitted by a caller with no connection to the database the fixture lock is
    taken on; the participant states are still reported. Probing the wrong database would
    report an empty queue, which is worse than reporting none.
    """
    try:
        return future.result(timeout=timeout_s)
    except TimeoutError as exc:
        if future.done() and future.exception() is exc:
            # The participant itself raised `TimeoutError` and `result` re-raised it.
            # Reporting that as this wait expiring would name the wrong thing entirely.
            # Identity, not `done()`: a future that merely completed between the expiry and
            # this check still needs the report below, which will say it completed.
            raise
        raise AssertionError(
            f"{expectation}; nothing completed within {timeout_s}s. "
            f"{_race_state(observer, participants)}"
        ) from exc
    except psycopg.errors.QueryCanceled as exc:
        # A statement ceiling fired, so the participant was terminated server-side instead
        # of completing. That is one of this change's own backstops, and it deserves the
        # same report as the timeout above. A note rather than a new exception: two callers
        # match this through `pytest.raises`, and replacing the type would break them.
        exc.add_note(
            f"{expectation}; the participant hit its statement ceiling. "
            f"{_race_state(observer, participants)}"
        )
        raise


def _raise_participant_failure(
    future: Future[Any], observer: psycopg.Connection, *, expectation: str
) -> None:
    """Report a participant that raised on its way to an expected state; return if it did not.

    A bare `future.result()` re-raise loses the expectation and the lock queue, at exactly the
    point where the reader has neither — the same reason `wait_until_blocked_by` formats the
    participant's exception into its own message rather than propagating it.
    """
    error = future.exception()
    if error is None:
        return
    raise AssertionError(
        f"{expectation}; the participant raised before reaching that state: {error!r}. "
        f"{_lock_state_report(observer)}"
    ) from error


def _race_state(observer: psycopg.Connection | None, participants: dict[str, Future[Any]]) -> str:
    """Who was where, for any backstop's expiry report."""
    lock_state = "" if observer is None else f" {_lock_state_report(observer)}"
    return f"Participants: {_future_states(participants)}.{lock_state}"


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded-control", "fixture-lock"])
def test_cluster_global_role_lock_closes_validation_to_drop_window(
    postgres_url: str, *, guarded: bool
) -> None:
    """The control races; the fixture lock excludes the same cross-database role drop."""
    suffix = uuid4().hex[:10]
    migration_url, migration_db = db_conftest._provision_worker_db(
        postgres_url, dbname=f"kdive_role_migration_{suffix}"
    )
    drop_url, drop_db = db_conftest._provision_worker_db(
        postgres_url, dbname=f"kdive_role_drop_{suffix}"
    )
    roles = {
        "kdive_server": f"kdive_drop_server_{suffix}",
        "kdive_worker": f"kdive_drop_worker_{suffix}",
        "kdive_reconciler": f"kdive_drop_reconciler_{suffix}",
        "kdive_lifecycle_witness": f"kdive_drop_witness_{suffix}",
    }
    role_sql = (migrate.SCHEMA_DIR / "0104_worker_fence_roles.sql").read_bytes()
    for canonical, isolated in roles.items():
        role_sql = role_sql.replace(canonical.encode(), isolated.encode())
    pause_key = uuid4().int % (2**63 - 1)
    role_sql = role_sql.replace(
        b"        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', v_role);",
        (
            f"        PERFORM pg_advisory_xact_lock({pause_key});\n"
            "        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', v_role);"
        ).encode(),
        1,
    )
    try:
        with db_conftest._cluster_global_role_lock(postgres_url):
            for url in (migration_url, drop_url):
                with psycopg.connect(url, autocommit=True) as conn:
                    migrate.apply_migrations(conn)
        for role in roles.values():
            with psycopg.connect(migration_url, autocommit=True) as conn:
                conn.execute(
                    SQL(
                        "CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                        "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
                    ).format(Identifier(role))
                )

        blocker = psycopg.connect(migration_url)
        contender = psycopg.connect(migration_url, autocommit=True)
        dropper = psycopg.connect(drop_url, autocommit=True)
        # The guarded arm runs its worker statements under the fixture lock, so its ceiling
        # is what bounds how long a failure holds that lock; the control arm holds nothing.
        ceiling_ms = _LOCKED_STATEMENT_TIMEOUT_MS if guarded else _WORKER_STATEMENT_TIMEOUT_MS
        for worker_conn in (contender, dropper):
            _bound_worker_statements(worker_conn, ceiling_ms)
        observer = psycopg.connect(
            db_conftest._server_url_without_db(postgres_url), autocommit=True
        )
        try:
            blocker.execute("SELECT pg_advisory_xact_lock(%s)", (pause_key,))
            with ThreadPoolExecutor(max_workers=2) as executor:
                try:
                    drop_lock_pids: Queue[int] = Queue(maxsize=1)
                    migration_lock_pids: Queue[int] = Queue(maxsize=1)
                    migration_future = executor.submit(
                        _apply_role_sql,
                        migration_url,
                        contender,
                        role_sql,
                        guarded=guarded,
                        lock_backend_pids=migration_lock_pids,
                    )
                    solo = {"migration": migration_future}
                    if guarded:
                        # Queued behind the fixture lock and holding nothing yet, so the
                        # generous budget belongs here and only here. Everything after the
                        # grant runs while this test holds the lock.
                        _wait_for_cluster_role_lock(
                            observer,
                            migration_future,
                            backend_pid=_lock_backend_pid(
                                migration_lock_pids, observer, migration_future, solo, "migration"
                            ),
                            granted=True,
                            expectation="role migration never took the cluster-global fixture lock",
                            timeout_s=_ROLE_LOCK_QUEUE_TIMEOUT_S,
                        )
                    wait_until_blocked_by(
                        observer,
                        waiter_pid=contender.info.backend_pid,
                        blocker_pid=blocker.info.backend_pid,
                        future=migration_future,
                        expectation="role migration did not reach the pre-grant pause",
                        timeout_s=_LOCK_HELD_STEP_TIMEOUT_S,
                    )
                    drop_future = executor.submit(
                        _drop_role,
                        drop_url,
                        dropper,
                        roles["kdive_server"],
                        guarded=guarded,
                        lock_backend_pids=drop_lock_pids,
                    )
                    participants = {"migration": migration_future, "drop": drop_future}
                    if guarded:
                        _wait_for_cluster_role_lock(
                            observer,
                            drop_future,
                            backend_pid=_lock_backend_pid(
                                drop_lock_pids, observer, drop_future, participants, "drop"
                            ),
                            granted=False,
                            expectation="role drop did not queue for the fixture lock",
                            timeout_s=_LOCK_HELD_STEP_TIMEOUT_S,
                        )
                        blocker.commit()
                        _result_or_race_report(
                            migration_future,
                            observer=observer,
                            participants=participants,
                            expectation="role migration did not finish once the pause was released",
                            timeout_s=_LOCK_HELD_STEP_TIMEOUT_S,
                        )
                        with pytest.raises(psycopg.errors.DependentObjectsStillExist):
                            _result_or_race_report(
                                drop_future,
                                observer=observer,
                                participants=participants,
                                expectation=(
                                    "role drop did not reach its dependency failure once the "
                                    "migration released the fixture lock"
                                ),
                                timeout_s=_DROP_COMPLETION_TIMEOUT_S,
                            )
                    else:
                        _result_or_race_report(
                            drop_future,
                            observer=observer,
                            participants=participants,
                            expectation="unguarded role drop did not finish",
                        )
                        blocker.commit()
                        with pytest.raises(psycopg.errors.UndefinedObject):
                            _result_or_race_report(
                                migration_future,
                                observer=observer,
                                participants=participants,
                                expectation=(
                                    "unguarded role migration did not fail on the role the "
                                    "control dropped out from under it"
                                ),
                            )
                finally:
                    # Release the pause before `ThreadPoolExecutor.__exit__` joins the
                    # workers. That exit is `shutdown(wait=True)`, so a failure anywhere
                    # above would otherwise join a migration thread still blocked on this
                    # advisory lock — which only this thread can release. That is a
                    # permanent deadlock, and it strands the cluster-global role lock the
                    # migration holds, so every other xdist worker's `pg_conn` then errors
                    # for the rest of the run (#2177). A rollback after the happy path's
                    # commit is a no-op.
                    blocker.rollback()
        finally:
            blocker.rollback()
            observer.close()
            dropper.close()
            contender.close()
            blocker.close()
    finally:
        try:
            # Role cleanup takes the fixture lock and can raise on its own (a 60s acquisition
            # timeout, or a DDL failure). Sequenced plainly, that raise would skip both
            # database drops and strand `kdive_role_migration_*` / `kdive_role_drop_*` — which
            # outlive the run entirely on a `KDIVE_TEST_PG_URL` backend, since nothing sweeps
            # a database the way ADR-0551 sweeps a container.
            _drop_isolated_roles(postgres_url, migration_url, drop_url, roles.values())
        finally:
            db_conftest._drop_worker_db(postgres_url, drop_db)
            db_conftest._drop_worker_db(postgres_url, migration_db)


def _drop_isolated_roles(
    postgres_url: str, migration_url: str, drop_url: str, roles: Iterable[str]
) -> None:
    with (
        db_conftest._cluster_global_role_lock(postgres_url),
        psycopg.connect(migration_url, autocommit=True) as conn,
    ):
        for role in roles:
            if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                for url in (migration_url, drop_url):
                    with psycopg.connect(url, autocommit=True) as owner:
                        owner.execute(SQL("DROP OWNED BY {}").format(Identifier(role)))
                conn.execute(SQL("DROP ROLE {}").format(Identifier(role)))


def _apply_role_sql(
    url: str,
    conn: psycopg.Connection,
    role_sql: bytes,
    *,
    guarded: bool,
    lock_backend_pids: Queue[int],
) -> None:
    if guarded:
        with db_conftest._cluster_global_role_lock(url, _on_connect=lock_backend_pids.put):
            conn.execute(role_sql)
    else:
        conn.execute(role_sql)


def _drop_role(
    url: str,
    conn: psycopg.Connection,
    role: str,
    *,
    guarded: bool,
    lock_backend_pids: Queue[int],
) -> None:
    if guarded:
        with db_conftest._cluster_global_role_lock(url, _on_connect=lock_backend_pids.put):
            conn.execute(SQL("DROP ROLE {}").format(Identifier(role)))
    else:
        conn.execute(SQL("DROP ROLE {}").format(Identifier(role)))


def _lock_backend_pid(
    lock_backend_pids: Queue[int],
    observer: psycopg.Connection,
    future: Future[Any],
    participants: dict[str, Future[Any]],
    role: str,
) -> int:
    """The backend a participant takes the fixture lock on, once it has connected.

    Polls rather than blocking on the queue so a thread that died before publishing its pid is
    reported by its own exception, instead of by a "never connected" message after the whole
    budget has burned.
    """
    deadline = time.monotonic() + _LOCK_HELD_STEP_TIMEOUT_S
    while True:
        try:
            return lock_backend_pids.get(timeout=0.02)
        except Empty:
            pass
        if future.done():
            # One last look before reporting: the pid may have been published in the gap
            # between the poll above and the future completing.
            try:
                return lock_backend_pids.get_nowait()
            except Empty:
                pass
            _raise_participant_failure(
                future,
                observer,
                expectation=f"role {role} never published its lock backend pid",
            )
            raise AssertionError(f"role {role} finished without publishing its lock backend pid")
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"role {role} never connected to take the cluster-global fixture lock within "
                f"{_LOCK_HELD_STEP_TIMEOUT_S}s. {_race_state(observer, participants)}"
            )


def _wait_for_cluster_role_lock(
    observer: psycopg.Connection,
    future: Future[Any],
    *,
    backend_pid: int,
    granted: bool,
    expectation: str,
    timeout_s: float,
) -> None:
    """Poll until `backend_pid` holds the fixture lock, or is queued for it.

    Both are observable transitions rather than elapsed time, and both end early when the
    participant's future completes, so a thread that died on the way is reported by its own
    exception instead of by this wait expiring.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        row = observer.execute(
            "SELECT 1 FROM pg_locks AS l WHERE l.pid = %s AND l.locktype = 'advisory' "
            "AND l.database = ("
            "SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND l.classid = %s AND l.objid = %s AND l.objsubid = 2 "
            "AND l.granted = %s LIMIT 1",
            (backend_pid, migrate._LOCK_CLASS_MIGRATION, migrate._LOCK_OBJID, granted),
        ).fetchone()
        if row is not None:
            return
        if future.done():
            _raise_participant_failure(future, observer, expectation=expectation)
            raise AssertionError(f"{expectation}; it finished without ever reaching that state")
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{expectation}; pid {backend_pid} did not "
                f"{'hold' if granted else 'queue for'} the cluster-global fixture lock within "
                f"{timeout_s}s. {_lock_state_report(observer)}"
            )
        time.sleep(0.02)


def test_acquire_derives_exact_locked_job_claim(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """A supplied job and attempt are only accepted when the credential owns that claim."""
    holder_a, holder_b = "docker:holder-a", "docker:holder-b"
    credential_a = b"a" * 32
    _register(role_dsn, holder_a, credential_a)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder_b, attempt=2)

    use_id = uuid4()
    assert not _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        2,
        credential_a,
    )
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (0,)


def test_acquire_persists_attempt_and_lease_from_locked_claim(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The durable use copies claim facts from the locked jobs row."""
    holder, credential = "docker:exact-holder", b"e" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, attempt=3)
    lease = pg_conn.execute("SELECT lease_expires_at FROM jobs WHERE id = %s", (job_id,)).fetchone()
    assert lease is not None

    use_id = uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        3,
        credential,
    )
    row = pg_conn.execute(
        "SELECT job_id, attempt, holder_worker_id, lease_expires_at "
        "FROM investigation_build_uses WHERE use_id = %s",
        (use_id,),
    ).fetchone()
    assert row == (job_id, 3, holder, lease[0])


def test_acquire_refuses_generation_outside_claimed_run(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """A valid worker claim cannot pin a different Run's generation."""
    holder, credential = "docker:wrong-generation", b"g" * 32
    _register(role_dsn, holder, credential)
    _claimed_investigation, _claimed_generation, job_id = _seed_claim(pg_conn, holder=holder)
    other_investigation, other_generation, _other_job = _seed_claim(pg_conn, holder=holder)

    assert not _acquire(
        role_dsn,
        uuid4(),
        other_investigation,
        other_generation,
        job_id,
        1,
        credential,
    )


def test_acquire_refuses_claim_with_mismatched_authorizing_project(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """The job, Run, and Investigation must retain one authoritative project."""
    holder, credential = "docker:wrong-project", b"p" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, project="project-a")
    pg_conn.execute(
        "UPDATE jobs SET authorizing = %s WHERE id = %s",
        (Jsonb({"principal": "principal", "project": "project-b"}), job_id),
    )

    assert not _acquire(
        role_dsn,
        uuid4(),
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )


def test_reclaiming_generation_serializes_before_acquisition(
    pg_conn: psycopg.Connection, postgres_url: str, role_dsn: RoleDsns
) -> None:
    """Acquisition waits for the generation lock and then refuses reclaiming state."""
    holder, credential = "docker:reclaim-race", b"q" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder)
    use_id = uuid4()
    connected = Event()
    worker_pid: list[int] = []

    def acquire() -> bool:
        with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
            worker_pid.append(worker.info.backend_pid)
            connected.set()
            row = worker.execute(
                "SELECT public.acquire_investigation_build_use(%s, %s, %s, %s, %s, %s)",
                (use_id, investigation_id, generation, job_id, 1, credential),
            ).fetchone()
        assert row is not None
        return bool(row[0])

    with (
        psycopg.connect(postgres_url) as reclaim,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        reclaim.execute(
            "UPDATE investigation_builds SET state = 'reclaiming' "
            "WHERE investigation_id = %s AND generation = %s",
            (investigation_id, generation),
        )
        future = executor.submit(acquire)
        assert connected.wait(timeout=DEFAULT_WAIT_TIMEOUT_S)
        wait_until_blocked_by(
            pg_conn,
            waiter_pid=worker_pid[0],
            blocker_pid=reclaim.info.backend_pid,
            future=future,
            expectation="acquisition did not block on the reclaiming generation row",
        )
        with pytest.raises(TimeoutError):
            future.result(timeout=0.5)
        reclaim.commit()
        assert future.result(timeout=DEFAULT_WAIT_TIMEOUT_S) is False

    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (0,)


def test_acquire_refuses_replaced_attempt(pg_conn: psycopg.Connection, role_dsn: RoleDsns) -> None:
    """A stale provider cannot pin bytes after its job claim has been replaced."""
    holder, replacement = "docker:stale", "docker:replacement"
    credential = b"s" * 32
    _register(role_dsn, holder, credential)
    _register(role_dsn, replacement, b"t" * 32)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, attempt=1)
    pg_conn.execute(
        "UPDATE jobs SET worker_id = %s, attempt = 2 WHERE id = %s", (replacement, job_id)
    )

    assert not _acquire(
        role_dsn,
        uuid4(),
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )


def test_release_refuses_replaced_attempt(pg_conn: psycopg.Connection, role_dsn: RoleDsns) -> None:
    """A credential cannot release a use after the job advances to another attempt."""
    holder, credential = "docker:release-holder", b"r" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, attempt=1)
    use_id = uuid4()
    pg_conn.execute(
        "INSERT INTO investigation_build_uses (use_id, investigation_id, generation, job_id, "
        "attempt, holder_worker_id, lease_expires_at) VALUES "
        "(%s, %s, %s, %s, 1, %s, now() + interval '5 minutes')",
        (use_id, investigation_id, generation, job_id, holder),
    )
    pg_conn.execute("UPDATE jobs SET attempt = 2 WHERE id = %s", (job_id,))

    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
        released = worker.execute(
            "SELECT public.release_investigation_build_use(%s, %s)", (use_id, credential)
        ).fetchone()
    assert released == (False,)
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (1,)


def test_termination_serializes_before_acquisition(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Acquisition blocks on termination's incarnation lock and then observes terminal state."""
    holder, credential = "docker:termination-race", b"t" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(pg_conn, holder=holder, attempt=1)
    use_id = uuid4()
    started = Event()

    def acquire() -> bool:
        with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
            started.set()
            row = worker.execute(
                "SELECT public.acquire_investigation_build_use(%s, %s, %s, %s, %s, %s)",
                (use_id, investigation_id, generation, job_id, 1, credential),
            ).fetchone()
        assert row is not None
        return bool(row[0])

    with (
        psycopg.connect(role_dsn("kdive_lifecycle_witness")) as witness,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        assert witness.execute(
            "SELECT public.terminate_worker_incarnation(%s, 'docker', %s, 'killed')",
            (holder, Jsonb({"container_id": "a" * 64})),
        ).fetchone() == (True,)
        future = executor.submit(acquire)
        assert started.wait(timeout=DEFAULT_WAIT_TIMEOUT_S)
        with pytest.raises(TimeoutError):
            future.result(timeout=0.5)
        witness.commit()
        assert future.result(timeout=DEFAULT_WAIT_TIMEOUT_S) is False

    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (0,)


def test_recovery_joins_and_persists_authoritative_project(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """A holder mismatch cannot cross uses, and the database-derived project is permanent."""
    holder, credential = "docker:recover-holder", b"v" * 32
    _register(role_dsn, holder, credential)
    investigation_id, generation, job_id = _seed_claim(
        pg_conn, holder=holder, project="project-a", attempt=1
    )
    use_id = uuid4()
    assert _acquire(
        role_dsn,
        use_id,
        investigation_id,
        generation,
        job_id,
        1,
        credential,
    )
    with psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness:
        assert witness.execute(
            "SELECT public.terminate_worker_incarnation(%s, 'docker', %s, 'killed')",
            (holder, Jsonb({"container_id": "a" * 64})),
        ).fetchone() == (True,)

    with psycopg.connect(role_dsn("kdive_reconciler"), autocommit=True) as reconciler:
        foreign_scope = reconciler.execute(
            "SELECT public.recover_investigation_build_use(%s, %s::text[], %s, %s, %s)",
            (use_id, ["project-b"], holder, "reconciler:test", "worker terminated"),
        ).fetchone()
        holder_mismatch = reconciler.execute(
            "SELECT public.recover_investigation_build_use(%s, %s::text[], %s, %s, %s)",
            (
                use_id,
                ["project-a"],
                "docker:other-holder",
                "reconciler:test",
                "worker terminated",
            ),
        ).fetchone()
        recovered = reconciler.execute(
            "SELECT public.recover_investigation_build_use(%s, %s::text[], %s, %s, %s)",
            (use_id, ["project-a"], holder, "reconciler:test", "worker terminated"),
        ).fetchone()

    assert foreign_scope == (False,)
    assert holder_mismatch == (False,)
    assert recovered == (True,)
    assert pg_conn.execute(
        "SELECT project, investigation_id, generation FROM investigation_build_use_recoveries "
        "WHERE use_id = %s",
        (use_id,),
    ).fetchone() == ("project-a", investigation_id, generation)


def test_incarnation_identity_bound_is_bytes_at_table_and_function(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """A 512-codepoint multibyte identity cannot exceed the 512-byte persistence cap."""
    oversized_identity = "é" * 512
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
            "fence_protocol, credential_hash) VALUES (%s, 'docker', '{}'::jsonb, 4, %s)",
            (oversized_identity, b"i" * 32),
        )

    with (
        psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        witness.execute(
            "SELECT public.register_worker_incarnation(%s, 'docker', '{}'::jsonb, %s, 4)",
            (oversized_identity, b"j" * 32),
        )


def test_authority_binding_bound_is_serialized_bytes_at_table_and_function(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    """Both persistence paths reject a JSON object beyond the serialized byte cap."""
    oversized_binding = {"payload": "x" * _BINDING_MAX_BYTES}
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
            "fence_protocol, credential_hash) VALUES ('docker:large-direct', 'docker', %s, 4, %s)",
            (Jsonb(oversized_binding), b"b" * 32),
        )

    with (
        psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        witness.execute(
            "SELECT public.register_worker_incarnation(%s, 'docker', %s, %s, 4)",
            ("docker:large-function", Jsonb(oversized_binding), b"c" * 32),
        )


def test_kubernetes_envelope_is_exact_uid_bound_and_durably_cleared(
    role_dsn: RoleDsns,
) -> None:
    """Only the lifecycle authority can read/ack a pending exact Pod envelope."""
    holder = "kubernetes:kdive:kdive-worker-0:uid-1"
    binding = {
        "namespace": "kdive",
        "name": "kdive-worker-0",
        "uid": "uid-1",
    }
    envelope = b"controller-key-encrypted-envelope"
    with psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness:
        assert witness.execute(
            "SELECT public.register_kubernetes_worker_incarnation(%s, %s, %s, %s, 4)",
            (holder, Jsonb(binding), b"e" * 32, envelope),
        ).fetchone() == (True,)
        assert witness.execute(
            "SELECT public.register_kubernetes_worker_incarnation(%s, %s, %s, %s, 4)",
            (holder, Jsonb(binding), b"f" * 32, b"replacement-envelope"),
        ).fetchone() == (True,)
        assert witness.execute(
            "SELECT public.read_kubernetes_credential_envelope(%s, %s)",
            (holder, Jsonb(binding)),
        ).fetchone() == (envelope,)
        assert witness.execute(
            "SELECT public.acknowledge_kubernetes_credential_envelope(%s, %s)",
            (holder, Jsonb(binding)),
        ).fetchone() == (True,)
        assert witness.execute(
            "SELECT public.acknowledge_kubernetes_credential_envelope(%s, %s)",
            (holder, Jsonb(binding)),
        ).fetchone() == (True,)
        assert witness.execute(
            "SELECT public.read_kubernetes_credential_envelope(%s, %s)",
            (holder, Jsonb(binding)),
        ).fetchone() == (None,)

    with (
        psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        worker.execute(
            "SELECT public.read_kubernetes_credential_envelope(%s, %s)",
            (holder, Jsonb(binding)),
        )


def test_kubernetes_registration_requires_a_bounded_matching_uid_binding(
    role_dsn: RoleDsns,
) -> None:
    with (
        psycopg.connect(role_dsn("kdive_lifecycle_witness"), autocommit=True) as witness,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        witness.execute(
            "SELECT public.register_kubernetes_worker_incarnation(%s, %s, %s, %s, 4)",
            (
                "kubernetes:kdive:kdive-worker-0:uid-1",
                Jsonb({"namespace": "kdive", "name": "kdive-worker-0", "uid": "uid-2"}),
                b"e" * 32,
                b"controller-key-encrypted-envelope",
            ),
        )


@pytest.mark.parametrize("provider_fails", [False, True])
def test_cancelled_install_releases_only_after_provider_settles(
    pg_conn: psycopg.Connection,
    role_dsn: RoleDsns,
    provider_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Actual cancel and LOGIN roles retain bytes until the real provider thread exits."""
    holder = "docker:cancel-settlement"
    secret = "cancel-settlement-credential"  # pragma: allowlist secret — synthetic test credential
    _register(role_dsn, holder, hashlib.sha256(secret.encode()).digest())
    investigation, generation, job_id = _seed_claim(pg_conn, holder=holder)
    pg_conn.execute(
        "UPDATE jobs SET authorizing = authorizing || '{\"agent_session\": null}'::jsonb "
        "WHERE id = %s",
        (job_id,),
    )
    row = pg_conn.execute(
        "SELECT id FROM runs WHERE investigation_id = %s", (investigation,)
    ).fetchone()
    assert row is not None
    run_id = row[0]
    entered, finish, exited = Event(), Event(), Event()
    release_results: list[bool] = []
    real_release = runs_install.release_build_use

    async def observed_release(
        conn: psycopg.AsyncConnection, use_id: UUID | None, *, incarnation_credential: SecretStr
    ) -> bool:
        assert exited.is_set(), "release invoked before provider thread exited"
        result = await real_release(conn, use_id, incarnation_credential=incarnation_credential)
        release_results.append(result)
        return result

    monkeypatch.setattr(runs_install, "release_build_use", observed_release)

    class BlockingInstaller:
        def install(self, request: InstallRequest) -> None:
            entered.set()
            try:
                assert finish.wait(DEFAULT_WAIT_TIMEOUT_S), "provider was not unblocked"
                if provider_fails:
                    raise RuntimeError("provider failure after cancellation")
            finally:
                exited.set()

    def pin_count() -> int:
        row = pg_conn.execute(
            "SELECT count(*) FROM investigation_build_uses WHERE job_id = %s", (job_id,)
        ).fetchone()
        assert row is not None
        return row[0]

    async def exercise() -> None:
        async with (
            await psycopg.AsyncConnection.connect(
                role_dsn("kdive_worker"), autocommit=True
            ) as worker,
            AsyncConnectionPool(
                role_dsn("kdive_server"), min_size=1, max_size=1, open=False
            ) as server,
        ):
            await server.wait()
            task = asyncio.create_task(
                runs_install._run_install_step(
                    worker,
                    run_id,
                    BlockingInstaller(),
                    InstallRequest(
                        system_id=uuid4(), run_id=run_id, kernel_ref="kernel", cmdline=""
                    ),
                    job_id=job_id,
                    attempt=1,
                    incarnation_credential=SecretStr(secret),
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, DEFAULT_WAIT_TIMEOUT_S)
                assert pin_count() == 1
                ctx = RequestContext(
                    principal="principal",
                    agent_session="session",
                    projects=("project-a",),
                    roles={"project-a": Role.CONTRIBUTOR},
                )
                response = await cancel_job(server, ctx, str(job_id))
                assert response.status == "canceled"
                assert pg_conn.execute(
                    "SELECT state, worker_id, attempt FROM jobs WHERE id = %s", (job_id,)
                ).fetchone() == ("canceled", holder, 1)
                repeated = await cancel_job(server, ctx, str(job_id))
                assert repeated.status == "error"
                assert repeated.data["current_status"] == "canceled"
                for _ in range(2):
                    task.cancel()
                    # A scheduled loop turn delivers cancellation while the thread stays blocked.
                    await asyncio.sleep(0)
                    assert not task.done()
                    assert not exited.is_set()
                    assert pin_count() == 1
                finish.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), DEFAULT_WAIT_TIMEOUT_S)
                assert exited.is_set()
                assert pin_count() == 0
                assert release_results == [True]
            finally:
                finish.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "fence", ["attempt", "holder", "terminated", "credential", "failed", "succeeded"]
)
def test_canceled_release_preserves_other_fences(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns, fence: str
) -> None:
    holder, credential = "docker:canceled-fence", b"c" * 32
    _register(role_dsn, holder, credential)
    investigation, generation, job_id = _seed_claim(pg_conn, holder=holder)
    use_id = uuid4()
    assert _acquire(role_dsn, use_id, investigation, generation, job_id, 1, credential)
    pg_conn.execute("UPDATE jobs SET state = 'canceled' WHERE id = %s", (job_id,))
    if fence == "attempt":
        pg_conn.execute("UPDATE jobs SET attempt = 2 WHERE id = %s", (job_id,))
    elif fence == "holder":
        pg_conn.execute("UPDATE jobs SET worker_id = 'replacement' WHERE id = %s", (job_id,))
    elif fence == "terminated":
        pg_conn.execute(
            "UPDATE worker_incarnations SET state = 'terminated', terminated_at = now(), "
            "outcome = 'killed' WHERE incarnation = %s",
            (holder,),
        )
    elif fence == "credential":
        _register(role_dsn, "docker:other-owner", b"o" * 32)
        credential = b"o" * 32
    else:
        pg_conn.execute("UPDATE jobs SET state = %s WHERE id = %s", (fence, job_id))
    with psycopg.connect(role_dsn("kdive_worker"), autocommit=True) as worker:
        assert worker.execute(
            "SELECT public.release_investigation_build_use(%s, %s)", (use_id, credential)
        ).fetchone() == (False,)
    assert pg_conn.execute(
        "SELECT count(*) FROM investigation_build_uses WHERE use_id = %s", (use_id,)
    ).fetchone() == (1,)


def test_settled_release_preserves_function_authority(
    pg_conn: psycopg.Connection, role_dsn: RoleDsns
) -> None:
    row = pg_conn.execute(
        "SELECT prosecdef, proconfig FROM pg_proc "
        "WHERE oid = 'release_investigation_build_use(uuid,bytea)'::regprocedure"
    ).fetchone()
    assert row == (True, ['search_path=""'])
    for role in role_dsn.logins:
        with psycopg.connect(role_dsn(role), autocommit=True) as login:
            if role == "kdive_worker":
                assert login.execute(
                    "SELECT public.release_investigation_build_use(%s, %s)",
                    (uuid4(), b"x" * 32),
                ).fetchone() == (False,)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    login.execute(
                        "SELECT public.release_investigation_build_use(%s, %s)",
                        (uuid4(), b"x" * 32),
                    )
