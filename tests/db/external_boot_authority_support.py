"""Shared fixtures for external-boot authority migration tests (ADR-0584)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from kdive.db import migrate
from tests.conftest import _RoleDsns as _RoleDsns  # noqa: F401

_PLAN = "sha256:" + "a" * 64
_JOURNAL = "sha256:" + "b" * 64
_QUIESCENCE = "sha256:" + "c" * 64
_EVIDENCE_DIGEST = "sha256:" + "d" * 64
_OBSERVED_AT = "2026-08-29T00:00:00Z"
_ALLOCATE_SIGNATURE = (
    "allocate_external_boot_authority(bytea,uuid,integer,uuid,uuid,uuid,text,text,text,text,text)"
)
_ACKNOWLEDGE_SIGNATURE = (
    "acknowledge_external_boot_authority(uuid,bigint,uuid,uuid,uuid,uuid,text,uuid,integer,"
    "text,text,text,text,text,text,text,bigint,text,text)"
)
_COMMIT_SIGNATURE = (
    "commit_external_boot_authority_result(bytea,uuid,integer,uuid,bigint,uuid,uuid,uuid,"
    "text,text,text,text,text,text,bigint,text,text,jsonb)"
)


@dataclass(frozen=True, slots=True)
class _AuthorityCase:
    allocation_id: UUID
    system_id: UUID
    run_id: UUID
    activation_id: UUID
    job_id: UUID
    attempt: int
    worker_id: str
    credential: bytes
    purpose: str
    provider_kind: str
    authority_instance: str
    operation: str
    operation_identity: str


@dataclass(frozen=True, slots=True)
class _Allocated:
    authority_id: UUID
    generation: int
    operation_digest: str


def _apply_through(conn: psycopg.Connection, version: str) -> None:
    for migration in migrate.discover_migrations():
        if migration.version <= version:
            conn.execute(migration.sql.encode())


def _apply_version(conn: psycopg.Connection, version: str) -> None:
    migration = next(item for item in migrate.discover_migrations() if item.version == version)
    conn.execute(migration.sql.encode())


def _activation_evidence(system_id: UUID, run_id: UUID, activation_id: UUID) -> tuple[Jsonb, Jsonb]:
    ownership = {"system_id": str(system_id), "run_id": str(run_id)}
    return (
        Jsonb(
            {
                "schema": "external-boot-materialization-v1",
                "ownership": ownership,
                "plan_identity": _PLAN,
            }
        ),
        Jsonb(
            {
                "schema": "external-boot-recovery-v1",
                "binding": {
                    **ownership,
                    "activation_id": str(activation_id),
                },
                "plan_identity": _PLAN,
            }
        ),
    )


def _prepare_purpose_state(conn: psycopg.Connection, case: _AuthorityCase, purpose: str) -> None:
    terminal = Jsonb(
        {
            "schema": "external-boot-terminal-evidence-v1",
            "activation_id": str(case.activation_id),
            "system_id": str(case.system_id),
            "outcome": "active" if purpose == "recover" else "abandoned",
        }
    )
    if purpose == "recover":
        conn.execute(
            "UPDATE external_boot_activations SET state='active', terminal_evidence=%s, "
            "activation_readiness_deadline=now() WHERE id=%s",
            (terminal, case.activation_id),
        )
    elif purpose == "resolve-conflict":
        attempt_id = uuid4()
        conn.execute(
            "INSERT INTO external_boot_recovery_attempts "
            "(activation_id, attempt_number, attempt_id, authority_generation, recovery_basis, "
            "recovery_readiness_deadline, state, conflict_evidence) "
            "VALUES (%s, 1, %s, 1, 'recovery_point', now(), 'conflict', %s)",
            (
                case.activation_id,
                attempt_id,
                Jsonb(
                    {
                        "schema": "external-boot-conflict-evidence-v1",
                        "activation_id": str(case.activation_id),
                    }
                ),
            ),
        )
        conn.execute(
            "UPDATE external_boot_activations "
            "SET state='recovery_conflict', current_attempt_id=%s WHERE id=%s",
            (attempt_id, case.activation_id),
        )
    elif purpose == "release":
        conn.execute(
            "UPDATE external_boot_activations SET state='abandoned', materialization=NULL, "
            "recovery_point=NULL, terminal_evidence=%s WHERE id=%s",
            (terminal, case.activation_id),
        )


def _seed_case(
    conn: psycopg.Connection,
    *,
    purpose: str = "activate",
    operation: str | None = None,
    worker_protocol: int = 4,
    worker_suffix: str = "a",
    legacy_recovery_point: bool = False,
    provider_kind: str = "local-libvirt",
) -> _AuthorityCase:
    resource_id, allocation_id, system_id = uuid4(), uuid4(), uuid4()
    investigation_id, run_id, activation_id, job_id = uuid4(), uuid4(), uuid4(), uuid4()
    worker_id = f"docker:external-authority-{worker_suffix}-{uuid4()}"
    credential = worker_suffix.encode() * 32
    authority_instance = f"authority-{worker_suffix}"
    operation = operation or purpose
    operation_identity = f"operation-{worker_suffix}-{uuid4()}"
    job_kind = "teardown" if purpose == "teardown" else "boot"

    conn.execute(
        "INSERT INTO resources (id, kind, pool, cost_class, status, host_uri) "
        "VALUES (%s, %s, 'default', 'standard', 'available', %s)",
        (
            resource_id,
            provider_kind,
            "qemu+tls://host/system" if provider_kind == "remote-libvirt" else "qemu:///system",
        ),
    )
    conn.execute(
        "INSERT INTO allocations (id, resource_id, state, principal, project) "
        "VALUES (%s, %s, 'active', 'p', 'proj')",
        (allocation_id, resource_id),
    )
    conn.execute(
        "INSERT INTO systems (id, allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, %s, %s, '{}'::jsonb, 'p', 'proj')",
        (system_id, allocation_id, "failed" if purpose == "teardown" else "ready"),
    )
    conn.execute(
        "INSERT INTO investigations (id, principal, project, title, state) "
        "VALUES (%s, 'p', 'proj', 't', 'active')",
        (investigation_id,),
    )
    conn.execute(
        "INSERT INTO runs (id, investigation_id, system_id, target_kind, state, build_profile, "
        "principal, project) VALUES (%s, %s, %s, %s, %s, '{}'::jsonb, 'p', 'proj')",
        (
            run_id,
            investigation_id,
            system_id,
            provider_kind,
            "failed" if purpose == "teardown" else "succeeded",
        ),
    )
    materialization, recovery_point = _activation_evidence(system_id, run_id, activation_id)
    if legacy_recovery_point:
        recovery_point = Jsonb(
            {
                "schema": "external-boot-recovery-v1",
                "ownership": {"system_id": str(system_id), "run_id": str(run_id)},
                "plan_identity": _PLAN,
            }
        )
    if purpose == "teardown":
        attempt_id = uuid4()
        conn.execute(
            "INSERT INTO external_boot_activations "
            "(id, system_id, run_id, plan_identity, operation_owner_id, authority_generation, "
            "state, materialization, pre_recovery_evidence, current_attempt_id) VALUES "
            "(%s, %s, %s, %s, %s, 1, 'recovery_failed', %s, %s, %s)",
            (
                activation_id,
                system_id,
                run_id,
                _PLAN,
                uuid4(),
                materialization,
                Jsonb(
                    {
                        "schema": "external-boot-pre-recovery-evidence-v1",
                        "activation_id": str(activation_id),
                        "system_id": str(system_id),
                        "run_id": str(run_id),
                        "plan_identity": _PLAN,
                    }
                ),
                attempt_id,
            ),
        )
        conn.execute(
            "INSERT INTO external_boot_recovery_attempts "
            "(activation_id, attempt_number, attempt_id, authority_generation, recovery_basis, "
            "state, terminal_evidence) VALUES (%s, 1, %s, 1, 'pre_recovery', 'failed', %s)",
            (
                activation_id,
                attempt_id,
                Jsonb(
                    {
                        "schema": "external-boot-terminal-evidence-v1",
                        "activation_id": str(activation_id),
                        "outcome": "recovery_failed",
                    }
                ),
            ),
        )
    else:
        conn.execute(
            "INSERT INTO external_boot_activations "
            "(id, system_id, run_id, plan_identity, operation_owner_id, authority_generation, "
            "state, materialization, recovery_point) "
            "VALUES (%s, %s, %s, %s, %s, 1, 'prepared', %s, %s)",
            (activation_id, system_id, run_id, _PLAN, uuid4(), materialization, recovery_point),
        )
    if worker_protocol < 4:
        conn.execute(
            "ALTER TABLE worker_incarnations DISABLE TRIGGER "
            "worker_incarnations_capture_protocol_floor"
        )
    try:
        conn.execute(
            "INSERT INTO worker_incarnations "
            "(incarnation, authority_kind, authority_binding, credential_hash, fence_protocol) "
            "VALUES (%s, 'docker', '{}'::jsonb, %s, %s)",
            (worker_id, credential, worker_protocol),
        )
    finally:
        if worker_protocol < 4:
            conn.execute(
                "ALTER TABLE worker_incarnations ENABLE TRIGGER "
                "worker_incarnations_capture_protocol_floor"
            )
    marker = {
        "activation_id": str(activation_id),
        "run_id": str(run_id),
        "system_id": str(system_id),
        "plan_identity": _PLAN,
        "purpose": purpose,
        "provider_kind": provider_kind,
        "authority_instance": authority_instance,
        "operation": operation,
        "operation_identity": operation_identity,
    }
    if worker_protocol < 4:
        conn.execute("ALTER TABLE jobs DISABLE TRIGGER jobs_current_worker_fence_protocol")
    try:
        conn.execute(
            "INSERT INTO jobs (id, kind, payload, state, attempt, max_attempts, worker_id, "
            "lease_expires_at, heartbeat_at, authorizing, dedup_key) VALUES "
            "(%s, %s, %s, 'running', 1, 3, %s, now() + interval '5 minutes', now(), %s, %s)",
            (
                job_id,
                job_kind,
                Jsonb({"external_boot_authority_v1": marker}),
                worker_id,
                Jsonb({"principal": "p", "project": "proj"}),
                f"external-authority-{job_id}",
            ),
        )
        if conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'jobs' AND column_name = 'claim_number'"
        ).fetchone():
            conn.execute("UPDATE jobs SET claim_number = attempt WHERE id = %s", (job_id,))
    finally:
        if worker_protocol < 4:
            conn.execute("ALTER TABLE jobs ENABLE TRIGGER jobs_current_worker_fence_protocol")
    return _AuthorityCase(
        allocation_id=allocation_id,
        system_id=system_id,
        run_id=run_id,
        activation_id=activation_id,
        job_id=job_id,
        attempt=1,
        worker_id=worker_id,
        credential=credential,
        purpose=purpose,
        provider_kind=provider_kind,
        authority_instance=authority_instance,
        operation=operation,
        operation_identity=operation_identity,
    )


def _set_real_state(conn: psycopg.Connection, case: _AuthorityCase, activation: str) -> None:
    """Move the legacy failed-System teardown seed to a live System with a pre-active activation."""
    conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (case.system_id,))
    conn.execute("UPDATE runs SET state = 'succeeded' WHERE id = %s", (case.run_id,))
    conn.execute(
        "UPDATE external_boot_activations SET state = %s, current_attempt_id = NULL, "
        "pre_recovery_evidence = NULL, terminal_evidence = NULL, recovery_point = %s, "
        "activation_readiness_deadline = CASE WHEN %s = 'activating' "
        "THEN now() + interval '5 minutes' END WHERE id = %s",
        (
            activation,
            Jsonb(
                {
                    "schema": "external-boot-recovery-v1",
                    "binding": {
                        "system_id": str(case.system_id),
                        "run_id": str(case.run_id),
                        "activation_id": str(case.activation_id),
                    },
                    "plan_identity": _PLAN,
                }
            ),
            activation,
            case.activation_id,
        ),
    )
    conn.execute(
        "INSERT INTO external_boot_reservations "
        "(activation_id, store_identity, owner_key, reserved_bytes, state, ready_at) "
        "VALUES (%s, 'store/private', 'owner/private', 4096, 'ready', now())",
        (case.activation_id,),
    )


def _allocate(worker: psycopg.Connection, case: _AuthorityCase) -> _Allocated:
    row = worker.execute(
        "SELECT status, authority_id, generation, operation_digest "
        "FROM allocate_external_boot_authority(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            case.credential,
            case.job_id,
            case.attempt,
            case.activation_id,
            case.run_id,
            case.system_id,
            _PLAN,
            case.purpose,
            case.provider_kind,
            case.authority_instance,
            case.operation_identity,
        ),
    ).fetchone()
    assert row is not None and row[0] == "allocated"
    return _Allocated(authority_id=row[1], generation=row[2], operation_digest=row[3])


def _acknowledge(conn: psycopg.Connection, case: _AuthorityCase, authority: _Allocated) -> None:
    conn.execute(
        "UPDATE external_boot_authorities SET state = 'current', acknowledged_at = now() "
        "WHERE id = %s",
        (authority.authority_id,),
    )
    conn.execute(
        "INSERT INTO external_boot_authority_acknowledgements "
        "(authority_id, system_id, generation, authority_instance, operation_identity, "
        "operation_digest, journal_sequence, journal_digest, positive_quiescence_digest) "
        "VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s)",
        (
            authority.authority_id,
            case.system_id,
            authority.generation,
            case.authority_instance,
            case.operation_identity,
            authority.operation_digest,
            _JOURNAL,
            _QUIESCENCE,
        ),
    )


def _case(migrated_url: str, suffix: str) -> _AuthorityCase:
    with psycopg.connect(migrated_url) as seed:
        case = _seed_case(seed, purpose="teardown", worker_suffix=suffix)
        _set_real_state(seed, case, "prepared")
    return case


def _attempt(
    migrated_url: str, role_dsns: _RoleDsns, case: _AuthorityCase, attempt: int
) -> tuple[_AuthorityCase, _Allocated]:
    """Claim ``attempt`` for the seeded job, then allocate and acknowledge its authority."""
    claimed = replace(case, attempt=attempt)
    if attempt > 1:
        with psycopg.connect(migrated_url) as seed:
            seed.execute(
                "UPDATE jobs SET state = 'running', attempt = %s, claim_number = %s, "
                "worker_id = %s, "
                "lease_expires_at = now() + interval '5 minutes', heartbeat_at = now() "
                "WHERE id = %s",
                (attempt, attempt, case.worker_id, case.job_id),
            )
    with psycopg.connect(role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, claimed)
    with psycopg.connect(migrated_url) as seed:
        _acknowledge(seed, claimed, authority)
    return claimed, authority


def _fail(
    role_dsns: _RoleDsns,
    case: _AuthorityCase,
    authority: _Allocated,
    context: Mapping[str, object],
    category: str = "infrastructure_failure",
    *,
    terminal: bool = False,
) -> tuple[str, str | None]:
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "fail",
        "error_category": category,
        "failure_context": context,
        "terminal": terminal,
    }
    with psycopg.connect(role_dsns("kdive_worker"), autocommit=True) as worker:
        row = worker.execute(
            "SELECT status, job_state FROM commit_external_boot_authority_result("
            "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                case.credential,
                case.job_id,
                case.attempt,
                authority.authority_id,
                authority.generation,
                case.activation_id,
                case.run_id,
                case.system_id,
                _PLAN,
                case.purpose,
                case.provider_kind,
                case.authority_instance,
                case.operation_identity,
                authority.operation_digest,
                1,
                _JOURNAL,
                "teardown",
                Jsonb(result),
            ),
        ).fetchone()
    assert row is not None
    return row[0], row[1]
