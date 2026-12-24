"""Migration 0122 external-boot authority fences (ADR-0584)."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from kdive.domain.external_boot_activation import ExternalBootReleaseEvidenceV1
from tests.db.external_boot_authority_support import (
    _ACKNOWLEDGE_SIGNATURE,
    _ALLOCATE_SIGNATURE,
    _COMMIT_SIGNATURE,
    _EVIDENCE_DIGEST,
    _JOURNAL,
    _OBSERVED_AT,
    _PLAN,
    _QUIESCENCE,
    _allocate,
    _Allocated,
    _apply_through,
    _apply_version,
    _AuthorityCase,
    _prepare_purpose_state,
    _RoleDsns,
    _seed_case,
)
from tests.db_waits import wait_until_blocked_by


def _acknowledge(
    provider: psycopg.Connection,
    case: _AuthorityCase,
    authority: _Allocated,
    *,
    journal_digest: str = _JOURNAL,
    quiescence_digest: str = _QUIESCENCE,
    generation: int | None = None,
    operation_digest: str | None = None,
    plan_identity: str = _PLAN,
    job_id: UUID | None = None,
    worker_incarnation: str | None = None,
    operation_identity: str | None = None,
    journal_sequence: int = 1,
    authority_id: UUID | None = None,
) -> str:
    row = provider.execute(
        "SELECT status, journal_sequence, journal_digest, positive_quiescence_digest, "
        "acknowledged_at FROM acknowledge_external_boot_authority("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            authority_id or authority.authority_id,
            generation or authority.generation,
            case.allocation_id,
            case.activation_id,
            case.run_id,
            case.system_id,
            plan_identity,
            job_id or case.job_id,
            case.attempt,
            case.purpose,
            case.provider_kind,
            case.authority_instance,
            worker_incarnation or case.worker_id,
            case.operation,
            operation_identity or case.operation_identity,
            operation_digest or authority.operation_digest,
            journal_sequence,
            journal_digest,
            quiescence_digest,
        ),
    ).fetchone()
    assert row is not None
    if row[0] == "applied":
        assert row[1:] == (1, journal_digest, quiescence_digest, row[4])
        assert row[4] is not None
    else:
        assert row[1:] == (None, None, None, None)
    return row[0]


def _commit(
    worker: psycopg.Connection,
    case: _AuthorityCase,
    authority: _Allocated,
    result: Mapping[str, object],
    *,
    run_id: UUID | None = None,
    generation: int | None = None,
    operation_digest: str | None = None,
    journal_digest: str = _JOURNAL,
    credential: bytes | None = None,
    job_id: UUID | None = None,
    authority_id: UUID | None = None,
    plan_identity: str = _PLAN,
    operation_identity: str | None = None,
    journal_sequence: int = 1,
    admitted_operation: str | None = None,
) -> tuple[str, str | None]:
    row = worker.execute(
        "SELECT status, job_state FROM commit_external_boot_authority_result("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            credential or case.credential,
            job_id or case.job_id,
            case.attempt,
            authority_id or authority.authority_id,
            generation or authority.generation,
            case.activation_id,
            run_id or case.run_id,
            case.system_id,
            plan_identity,
            case.purpose,
            case.provider_kind,
            case.authority_instance,
            operation_identity or case.operation_identity,
            operation_digest or authority.operation_digest,
            journal_sequence,
            journal_digest,
            admitted_operation or result.get("operation", case.operation),
            Jsonb(result),
        ),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def _terminal_evidence(case: _AuthorityCase, outcome: str) -> dict[str, object]:
    return {
        "schema": "external-boot-terminal-evidence-v1",
        "activation_id": str(case.activation_id),
        "system_id": str(case.system_id),
        "outcome": outcome,
        "composite_state": _EVIDENCE_DIGEST,
        "objects": [],
        "observed_at": _OBSERVED_AT,
    }


def _release_evidence(case: _AuthorityCase) -> dict[str, object]:
    return {
        "schema": "external-boot-release-evidence-v1",
        "activation_id": str(case.activation_id),
        "system_id": str(case.system_id),
        "store_identity": {"ref": "store"},
        "owner_key": {"ref": "owner"},
        "reserved_bytes": 4096,
        "enumeration_complete": True,
        "objects": [],
        "verified_at": _OBSERVED_AT,
    }


def _seed_release(conn: psycopg.Connection, case: _AuthorityCase) -> None:
    conn.execute(
        "INSERT INTO external_boot_reservation_releases "
        "(activation_id, store_identity, owner_key, reserved_bytes, release_identity, "
        "release_evidence) VALUES (%s, 'store', 'owner', 4096, %s, %s)",
        (case.activation_id, _EVIDENCE_DIGEST, Jsonb(_release_evidence(case))),
    )


def _open_mutation_obligation(conn: psycopg.Connection, case: _AuthorityCase) -> str:
    """Open one real module mutation obligation owned by the authority's System."""
    nonce = uuid4().hex
    conn.execute(
        "INSERT INTO remote_module_attempt_obligations (system_id, run_id, operation_nonce) "
        "VALUES (%s, %s, %s)",
        (case.system_id, case.run_id, nonce),
    )
    return nonce


def _mutation_discharge(
    conn: psycopg.Connection, case: _AuthorityCase, nonce: str
) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT mutation_discharged_at, mutation_discharge_reason, reap_discharged_at "
        "FROM remote_module_attempt_obligations "
        "WHERE system_id=%s AND run_id=%s AND operation_nonce=%s",
        (case.system_id, case.run_id, nonce),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _begin_recovery_attempt(
    conn: psycopg.Connection, case: _AuthorityCase, authority: _Allocated
) -> UUID:
    attempt_id = uuid4()
    conn.execute(
        "INSERT INTO external_boot_recovery_attempts "
        "(activation_id, attempt_number, attempt_id, authority_generation, recovery_basis, "
        "recovery_readiness_deadline, state) "
        "VALUES (%s, 1, %s, %s, 'recovery_point', now(), 'recovering')",
        (case.activation_id, attempt_id, authority.generation),
    )
    conn.execute(
        "UPDATE external_boot_activations SET state='recovering', current_attempt_id=%s "
        "WHERE id=%s",
        (attempt_id, case.activation_id),
    )
    return attempt_id


def _result_state_snapshot(
    conn: psycopg.Connection, case: _AuthorityCase, authority: _Allocated
) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT e.state, e.terminal_evidence, e.activation_readiness_deadline, "
        "e.current_attempt_id, e.cleanup_complete, e.cleanup_evidence, "
        "e.teardown_evidence, s.state, j.state, j.result_ref, j.error_category, "
        "j.failure_context, r.state, r.failure_category, a.state, a.retired_at, "
        "(SELECT jsonb_agg(jsonb_build_object("
        "'attempt_id', ra.attempt_id, 'state', ra.state, "
        "'conflict_evidence', ra.conflict_evidence, "
        "'terminal_evidence', ra.terminal_evidence) ORDER BY ra.attempt_number) "
        "FROM external_boot_recovery_attempts AS ra WHERE ra.activation_id=e.id), "
        "(SELECT count(*) FROM external_boot_reservations WHERE activation_id=e.id), "
        "(SELECT count(*) FROM external_boot_reservation_releases WHERE activation_id=e.id), "
        "(SELECT count(*) FROM external_boot_authority_audit WHERE authority_id=%s) "
        "FROM external_boot_activations AS e "
        "JOIN systems AS s ON s.id=e.system_id "
        "JOIN jobs AS j ON j.id=%s "
        "JOIN runs AS r ON r.id=%s "
        "JOIN external_boot_authorities AS a ON a.id=%s WHERE e.id=%s",
        (
            authority.authority_id,
            case.job_id,
            case.run_id,
            authority.authority_id,
            case.activation_id,
        ),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _durable_surface_snapshot(
    conn: psycopg.Connection, _case: _AuthorityCase
) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT "
        "(SELECT jsonb_agg(to_jsonb(al) ORDER BY al.id) FROM allocations AS al), "
        "(SELECT jsonb_agg(to_jsonb(s) ORDER BY s.id) FROM systems AS s), "
        "(SELECT jsonb_agg(to_jsonb(rn) ORDER BY rn.id) FROM runs AS rn), "
        "(SELECT jsonb_agg(to_jsonb(e) ORDER BY e.id) FROM external_boot_activations AS e), "
        "(SELECT jsonb_agg(to_jsonb(ra) ORDER BY ra.attempt_number) "
        "FROM external_boot_recovery_attempts AS ra), "
        "(SELECT jsonb_agg(to_jsonb(r) ORDER BY r.activation_id) "
        "FROM external_boot_reservations AS r), "
        "(SELECT jsonb_agg(to_jsonb(rr) ORDER BY rr.activation_id) "
        "FROM external_boot_reservation_releases AS rr), "
        "(SELECT jsonb_agg(to_jsonb(j) ORDER BY j.id) FROM jobs AS j), "
        "(SELECT jsonb_agg(to_jsonb(a) ORDER BY a.generation) "
        "FROM external_boot_authorities AS a), "
        "(SELECT jsonb_agg(to_jsonb(ack) ORDER BY ack.generation) "
        "FROM external_boot_authority_acknowledgements AS ack), "
        "(SELECT jsonb_agg(to_jsonb(c) ORDER BY c.system_id) "
        "FROM external_boot_authority_counters AS c), "
        "(SELECT jsonb_agg(to_jsonb(audit) ORDER BY audit.id) "
        "FROM external_boot_authority_audit AS audit), "
        "(SELECT jsonb_agg(to_jsonb(rs) ORDER BY rs.id) FROM run_steps AS rs)",
    ).fetchone()
    assert row is not None
    return tuple(row)


@pytest.mark.parametrize(
    "mismatch",
    [
        "system_allocation",
        "run",
        "activation",
        "attempt",
        "purpose",
        "provider",
        "authority_instance",
        "plan",
        "job",
        "worker_credential",
        "operation_identity",
    ],
)
def test_allocation_cross_binding_mismatch_changes_no_durable_surface(
    migrated_url: str, authority_role_dsns: _RoleDsns, mismatch: str
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="m")
        other = _seed_case(conn, worker_suffix="n")
        before = _durable_surface_snapshot(conn, case)
    changed = {
        "system_allocation": replace(case, system_id=other.system_id),
        "run": replace(case, run_id=other.run_id),
        "activation": replace(case, activation_id=other.activation_id),
        "attempt": replace(case, attempt=case.attempt + 1),
        "purpose": replace(case, purpose="recover"),
        "provider": replace(case, provider_kind="remote-libvirt"),
        "authority_instance": replace(case, authority_instance=other.authority_instance),
        "plan": case,
        "job": replace(case, job_id=other.job_id),
        "worker_credential": replace(case, credential=other.credential),
        "operation_identity": replace(case, operation_identity=other.operation_identity),
    }[mismatch]
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        row = worker.execute(
            "SELECT status FROM allocate_external_boot_authority(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                changed.credential,
                changed.job_id,
                changed.attempt,
                changed.activation_id,
                changed.run_id,
                changed.system_id,
                "sha256:" + "e" * 64 if mismatch == "plan" else _PLAN,
                changed.purpose,
                changed.provider_kind,
                changed.authority_instance,
                changed.operation_identity,
            ),
        ).fetchone()
        assert row == ("superseded",)
    with psycopg.connect(migrated_url) as conn:
        assert _durable_surface_snapshot(conn, case) == before


@pytest.mark.parametrize(
    "mismatch",
    [
        "system",
        "allocation",
        "run",
        "activation",
        "attempt",
        "purpose",
        "provider",
        "authority_instance",
        "operation",
        "plan",
        "job",
        "authority",
        "worker_incarnation",
        "operation_identity",
        "operation_digest",
        "generation",
        "journal_sequence",
        "journal_digest",
        "positive_quiescence",
    ],
)
def test_acknowledgement_cross_binding_mismatch_changes_no_durable_surface(
    migrated_url: str, authority_role_dsns: _RoleDsns, mismatch: str
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="o")
        other = _seed_case(conn, worker_suffix="p")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    changed = {
        "system": replace(case, system_id=other.system_id),
        "allocation": replace(case, allocation_id=other.allocation_id),
        "run": replace(case, run_id=other.run_id),
        "activation": replace(case, activation_id=other.activation_id),
        "attempt": replace(case, attempt=case.attempt + 1),
        "purpose": replace(case, purpose="recover"),
        "provider": replace(case, provider_kind="remote-libvirt"),
        "authority_instance": replace(case, authority_instance=other.authority_instance),
        "operation": replace(case, operation="recover"),
        "plan": case,
        "job": case,
        "authority": case,
        "worker_incarnation": case,
        "operation_identity": case,
        "operation_digest": case,
        "generation": case,
        "journal_sequence": case,
        "journal_digest": case,
        "positive_quiescence": case,
    }[mismatch]
    if mismatch in {"journal_sequence", "journal_digest", "positive_quiescence"}:
        with psycopg.connect(
            authority_role_dsns("kdive_provider_authority"), autocommit=True
        ) as host:
            assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        before = _durable_surface_snapshot(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert (
            _acknowledge(
                host,
                changed,
                authority,
                generation=authority.generation + 1 if mismatch == "generation" else None,
                operation_digest=(_EVIDENCE_DIGEST if mismatch == "operation_digest" else None),
                plan_identity="sha256:" + "e" * 64 if mismatch == "plan" else _PLAN,
                job_id=other.job_id if mismatch == "job" else None,
                authority_id=other.job_id if mismatch == "authority" else None,
                worker_incarnation=(other.worker_id if mismatch == "worker_incarnation" else None),
                operation_identity=(
                    other.operation_identity if mismatch == "operation_identity" else None
                ),
                journal_sequence=2 if mismatch == "journal_sequence" else 1,
                journal_digest=_EVIDENCE_DIGEST if mismatch == "journal_digest" else _JOURNAL,
                quiescence_digest=(
                    _EVIDENCE_DIGEST if mismatch == "positive_quiescence" else _QUIESCENCE
                ),
            )
            == "superseded"
        )
    with psycopg.connect(migrated_url) as conn:
        assert _durable_surface_snapshot(conn, case) == before


@pytest.mark.parametrize(
    "mismatch",
    [
        "system",
        "run",
        "activation",
        "attempt",
        "purpose",
        "provider",
        "authority_instance",
        "operation",
        "plan",
        "job",
        "authority",
        "worker_credential",
        "operation_identity",
        "operation_digest",
        "generation",
        "journal_sequence",
        "journal_digest",
    ],
)
def test_result_cross_binding_mismatch_only_terminalizes_authenticated_job(
    migrated_url: str, authority_role_dsns: _RoleDsns, mismatch: str
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="q")
        other = _seed_case(conn, worker_suffix="r")
        conn.execute(
            "UPDATE external_boot_activations SET state='activating', "
            "activation_readiness_deadline=now() WHERE id=%s",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    changed = {
        "system": replace(case, system_id=other.system_id),
        "run": replace(case, run_id=other.run_id),
        "activation": replace(case, activation_id=other.activation_id),
        "attempt": replace(case, attempt=case.attempt + 1),
        "purpose": replace(case, purpose="recover"),
        "provider": replace(case, provider_kind="remote-libvirt"),
        "authority_instance": replace(case, authority_instance=other.authority_instance),
        "operation": case,
        "plan": case,
        "job": case,
        "authority": case,
        "worker_credential": case,
        "operation_identity": case,
        "operation_digest": case,
        "generation": case,
        "journal_sequence": case,
        "journal_digest": case,
    }[mismatch]
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "recover" if mismatch == "operation" else "activate",
        "result_ref": _EVIDENCE_DIGEST,
        "evidence": _terminal_evidence(case, "active"),
        "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
    }
    with psycopg.connect(migrated_url) as conn:
        before = _durable_surface_snapshot(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        expected_status = (
            "observed_identity_stale"
            if mismatch in {"system", "run", "activation", "plan"}
            else "authority_superseded"
            if mismatch
            in {
                "purpose",
                "provider",
                "authority_instance",
                "operation",
                "operation_identity",
                "operation_digest",
                "generation",
                "journal_sequence",
                "journal_digest",
            }
            else "superseded"
        )
        expected_job_state = "failed" if expected_status != "superseded" else None
        assert _commit(
            worker,
            changed,
            authority,
            result,
            generation=authority.generation + 1 if mismatch == "generation" else None,
            operation_digest=_EVIDENCE_DIGEST if mismatch == "operation_digest" else None,
            journal_digest=_EVIDENCE_DIGEST if mismatch == "journal_digest" else _JOURNAL,
            credential=other.credential if mismatch == "worker_credential" else None,
            job_id=other.job_id if mismatch == "job" else None,
            authority_id=other.job_id if mismatch == "authority" else None,
            plan_identity="sha256:" + "e" * 64 if mismatch == "plan" else _PLAN,
            operation_identity=(
                other.operation_identity if mismatch == "operation_identity" else None
            ),
            journal_sequence=2 if mismatch == "journal_sequence" else 1,
        ) == (expected_status, expected_job_state)
    with psycopg.connect(migrated_url) as conn:
        after = _durable_surface_snapshot(conn, case)
        if expected_status == "superseded":
            assert after == before
        else:
            assert conn.execute(
                "SELECT state, error_category FROM jobs WHERE id=%s", (case.job_id,)
            ).fetchone() == ("failed", "stale_handle")
            assert conn.execute(
                "SELECT state, retired_at IS NOT NULL FROM external_boot_authorities WHERE id=%s",
                (authority.authority_id,),
            ).fetchone() == ("retired", True)
            assert conn.execute(
                "SELECT outcome FROM external_boot_authority_audit "
                "WHERE authority_id=%s AND outcome='result_failed'",
                (authority.authority_id,),
            ).fetchone() == ("result_failed",)


def test_migration_creates_authority_tables_and_exact_role_grants(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
                "AND table_name LIKE 'external_boot_authorit%'"
            ).fetchall()
        }
        assert tables == {
            "external_boot_authority_counters",
            "external_boot_authorities",
            "external_boot_authority_acknowledgements",
            "external_boot_authority_audit",
            "external_boot_authority_journal_heads",
        }
        allowed = {
            _ALLOCATE_SIGNATURE: {"kdive_worker"},
            _ACKNOWLEDGE_SIGNATURE: {"kdive_provider_authority"},
            _COMMIT_SIGNATURE: {"kdive_worker"},
        }
        for signature, roles in allowed.items():
            for role, login in authority_role_dsns.logins.items():
                assert conn.execute(
                    "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (login, signature)
                ).fetchone() == (role in roles,)
        for role in ("kdive_worker", "kdive_reconciler", "kdive_provider_authority"):
            login = authority_role_dsns.logins[role]
            assert conn.execute(
                "SELECT has_table_privilege(%s, 'external_boot_authorities', 'UPDATE')", (login,)
            ).fetchone() == (False,)


def test_concurrent_allocations_are_strictly_ordered_per_system(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        first = _seed_case(conn, worker_suffix="d")
        second_job = uuid4()
        second_identity = f"operation-e-{uuid4()}"
        marker = conn.execute(
            "SELECT payload->'external_boot_authority_v1' FROM jobs WHERE id = %s",
            (first.job_id,),
        ).fetchone()
        assert marker is not None
        second_marker = dict(marker[0])
        second_marker["operation_identity"] = second_identity
        conn.execute(
            "INSERT INTO jobs (id, kind, payload, state, attempt, max_attempts, worker_id, "
            "lease_expires_at, heartbeat_at, authorizing, dedup_key) VALUES "
            "(%s, 'boot', %s, 'running', 1, 3, %s, now() + interval '5 minutes', now(), %s, %s)",
            (
                second_job,
                Jsonb({"external_boot_authority_v1": second_marker}),
                first.worker_id,
                Jsonb({"principal": "p", "project": "proj"}),
                str(second_job),
            ),
        )
    second = replace(first, job_id=second_job, operation_identity=second_identity)

    def allocate(case: _AuthorityCase) -> _Allocated:
        with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
            return _allocate(worker, case)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(allocate, case) for case in (first, second)]
        generations = sorted(future.result().generation for future in futures)
    assert generations == [1, 2]
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT state, count(*) FROM external_boot_authorities "
            "WHERE system_id = %s GROUP BY state ORDER BY state",
            (first.system_id,),
        ).fetchall() == [("allocating", 1), ("superseded", 1)]


def test_upgrade_counter_starts_above_existing_activation_and_recovery_generations(
    pg_conn: psycopg.Connection,
) -> None:
    _apply_through(pg_conn, "0121")
    case = _seed_case(pg_conn, worker_suffix="u", legacy_recovery_point=True)
    pg_conn.execute(
        "UPDATE external_boot_activations SET authority_generation=17 WHERE id=%s",
        (case.activation_id,),
    )
    pg_conn.execute(
        "INSERT INTO external_boot_recovery_attempts "
        "(activation_id, attempt_number, attempt_id, authority_generation, recovery_basis, "
        "recovery_readiness_deadline, state) "
        "VALUES (%s, 1, %s, 23, 'recovery_point', now(), 'recovering')",
        (case.activation_id, uuid4()),
    )

    _apply_version(pg_conn, "0122")

    authority = _allocate(pg_conn, case)
    assert authority.generation == 24
    assert pg_conn.execute(
        "SELECT last_generation FROM external_boot_authority_counters WHERE system_id=%s",
        (case.system_id,),
    ).fetchone() == (24,)


def test_allocation_release_wins_before_a_waiting_authority_can_mint(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="w")
    connected = Event()
    allocator_pid: list[int] = []

    def allocate() -> tuple[str] | None:
        with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
            allocator_pid.append(worker.info.backend_pid)
            connected.set()
            return worker.execute(
                "SELECT status FROM allocate_external_boot_authority("
                "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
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

    with (
        psycopg.connect(migrated_url) as releasing,
        psycopg.connect(migrated_url, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        releasing.execute(
            "UPDATE allocations SET state='releasing' WHERE id=%s", (case.allocation_id,)
        )
        future = executor.submit(allocate)
        assert connected.wait(timeout=5)
        wait_until_blocked_by(
            observer,
            waiter_pid=allocator_pid[0],
            blocker_pid=releasing.info.backend_pid,
            future=future,
            expectation="authority allocation did not wait for the releasing Allocation row",
        )
        releasing.commit()
        assert future.result(timeout=5) == ("superseded",)
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute("SELECT count(*) FROM external_boot_authorities").fetchone() == (0,)


def test_result_waits_for_allocation_release_and_terminalizes_superseded_authority(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="v")
        conn.execute(
            "UPDATE external_boot_activations SET state='activating', "
            "activation_readiness_deadline=now() WHERE id=%s",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "activate",
        "result_ref": _EVIDENCE_DIGEST,
        "evidence": _terminal_evidence(case, "active"),
        "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
    }
    connected = Event()
    committer_pid: list[int] = []

    def commit() -> tuple[str, str | None]:
        with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
            committer_pid.append(worker.info.backend_pid)
            connected.set()
            return _commit(worker, case, authority, result)

    with psycopg.connect(migrated_url) as conn:
        before = list(_result_state_snapshot(conn, case, authority))
    with (
        psycopg.connect(migrated_url) as releasing,
        psycopg.connect(migrated_url, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        releasing.execute(
            "UPDATE allocations SET state='releasing' WHERE id=%s", (case.allocation_id,)
        )
        future = executor.submit(commit)
        assert connected.wait(timeout=5)
        wait_until_blocked_by(
            observer,
            waiter_pid=committer_pid[0],
            blocker_pid=releasing.info.backend_pid,
            future=future,
            expectation="result commit did not wait for the releasing Allocation",
        )
        releasing.commit()
        assert future.result(timeout=5) == ("authority_superseded", "failed")
    with psycopg.connect(migrated_url) as conn:
        after = _result_state_snapshot(conn, case, authority)
        assert after[:8] == tuple(before[:8])
        assert after[8:12] == (
            "failed",
            None,
            "stale_handle",
            {
                "phase": "commit",
                "reason": "authority_superseded",
                "next_action": "jobs.get",
            },
        )
        assert after[12:14] == tuple(before[12:14])
        assert after[14] == "retired"
        assert after[15] is not None
        assert after[16:19] == tuple(before[16:19])
        assert isinstance(before[19], int)
        assert after[19] == before[19] + 1


def test_acknowledgement_waits_for_allocation_release_and_writes_nothing(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="k")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    connected = Event()
    acknowledger_pid: list[int] = []

    def acknowledge() -> str:
        with psycopg.connect(
            authority_role_dsns("kdive_provider_authority"), autocommit=True
        ) as host:
            acknowledger_pid.append(host.info.backend_pid)
            connected.set()
            return _acknowledge(host, case, authority)

    with psycopg.connect(migrated_url) as conn:
        before = conn.execute(
            "SELECT a.state, a.acknowledged_at, "
            "(SELECT count(*) FROM external_boot_authority_acknowledgements "
            "WHERE authority_id=%s), "
            "(SELECT count(*) FROM external_boot_authority_audit WHERE authority_id=%s) "
            "FROM external_boot_authorities AS a WHERE a.id=%s",
            (authority.authority_id, authority.authority_id, authority.authority_id),
        ).fetchone()
    with (
        psycopg.connect(migrated_url) as releasing,
        psycopg.connect(migrated_url, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        releasing.execute(
            "UPDATE allocations SET state='releasing' WHERE id=%s", (case.allocation_id,)
        )
        future = executor.submit(acknowledge)
        assert connected.wait(timeout=5)
        wait_until_blocked_by(
            observer,
            waiter_pid=acknowledger_pid[0],
            blocker_pid=releasing.info.backend_pid,
            future=future,
            expectation="authority acknowledgement did not wait for Allocation release",
        )
        releasing.commit()
        assert future.result(timeout=5) == "superseded"
    with psycopg.connect(migrated_url) as conn:
        assert (
            conn.execute(
                "SELECT a.state, a.acknowledged_at, "
                "(SELECT count(*) FROM external_boot_authority_acknowledgements "
                "WHERE authority_id=%s), "
                "(SELECT count(*) FROM external_boot_authority_audit WHERE authority_id=%s) "
                "FROM external_boot_authorities AS a WHERE a.id=%s",
                (authority.authority_id, authority.authority_id, authority.authority_id),
            ).fetchone()
            == before
        )


def test_allocation_after_retirement_links_the_prior_generation(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="n")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        first = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, first) == "applied"
    with psycopg.connect(migrated_url) as conn:
        conn.execute(
            "UPDATE external_boot_authorities SET state='retired', retired_at=now() WHERE id=%s",
            (first.authority_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        second = _allocate(worker, case)
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT prior_generation FROM external_boot_authority_audit WHERE authority_id=%s "
            "AND outcome='takeover_allocated'",
            (second.authority_id,),
        ).fetchone() == (first.generation,)


def test_resolve_conflict_allocation_rejects_non_succeeded_run_without_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="resolve-conflict", worker_suffix="i")
        _prepare_purpose_state(conn, case, "resolve-conflict")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        first = _allocate(worker, case)
    with psycopg.connect(migrated_url) as conn:
        conn.execute("UPDATE runs SET state='failed' WHERE id=%s", (case.run_id,))
        before = conn.execute(
            "SELECT c.last_generation, a.state, "
            "(SELECT count(*) FROM external_boot_authority_audit WHERE system_id=%s) "
            "FROM external_boot_authority_counters AS c "
            "JOIN external_boot_authorities AS a ON a.id=%s WHERE c.system_id=%s",
            (case.system_id, first.authority_id, case.system_id),
        ).fetchone()
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        row = worker.execute(
            "SELECT status FROM allocate_external_boot_authority(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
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
        assert row == ("superseded",)
    with psycopg.connect(migrated_url) as conn:
        assert (
            conn.execute(
                "SELECT c.last_generation, a.state, "
                "(SELECT count(*) FROM external_boot_authority_audit WHERE system_id=%s) "
                "FROM external_boot_authority_counters AS c "
                "JOIN external_boot_authorities AS a ON a.id=%s WHERE c.system_id=%s",
                (case.system_id, first.authority_id, case.system_id),
            ).fetchone()
            == before
        )


@pytest.mark.parametrize("system_state", ["ready", "crashed"])
def test_teardown_allocation_admits_supported_nonterminal_system_state(
    migrated_url: str, authority_role_dsns: _RoleDsns, system_state: str
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="teardown", worker_suffix="j")
        conn.execute("UPDATE systems SET state=%s WHERE id=%s", (system_state, case.system_id))
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT a.state, c.last_generation, s.state "
            "FROM external_boot_authorities AS a "
            "JOIN external_boot_authority_counters AS c ON c.system_id=a.system_id "
            "JOIN systems AS s ON s.id=a.system_id WHERE a.id=%s",
            (authority.authority_id,),
        ).fetchone() == ("allocating", authority.generation, system_state)
        assert conn.execute(
            "SELECT count(*) FROM external_boot_authorities WHERE system_id=%s",
            (case.system_id,),
        ).fetchone() == (1,)


def test_resolve_conflict_acknowledgement_cannot_mutate_lifecycle_before_result(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="resolve-conflict", worker_suffix="o")
        _prepare_purpose_state(conn, case, "resolve-conflict")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(migrated_url) as conn:
        before = conn.execute(
            "SELECT e.state, ra.state, ra.authority_generation, ra.conflict_evidence, "
            "ra.resolution_operation, ra.resolution_identity, ra.acknowledged_composite_state "
            "FROM external_boot_activations AS e "
            "JOIN external_boot_recovery_attempts AS ra "
            "ON ra.activation_id=e.id AND ra.attempt_id=e.current_attempt_id WHERE e.id=%s",
            (case.activation_id,),
        ).fetchone()
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        assert (
            conn.execute(
                "SELECT e.state, ra.state, ra.authority_generation, ra.conflict_evidence, "
                "ra.resolution_operation, ra.resolution_identity, ra.acknowledged_composite_state "
                "FROM external_boot_activations AS e "
                "JOIN external_boot_recovery_attempts AS ra "
                "ON ra.activation_id=e.id AND ra.attempt_id=e.current_attempt_id WHERE e.id=%s",
                (case.activation_id,),
            ).fetchone()
            == before
        )


def test_resolve_conflict_failure_applies_after_evidence_only_acknowledgement(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="resolve-conflict", operation="fail", worker_suffix="f")
        _prepare_purpose_state(conn, case, "resolve-conflict")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "fail",
                "error_category": "transport_conflict",
                "failure_context": {"phase": "provider-call"},
                "terminal": False,
            },
        ) == ("applied", "queued")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT e.state, ra.state, j.state, a.state "
            "FROM external_boot_activations AS e "
            "JOIN external_boot_recovery_attempts AS ra "
            "ON ra.activation_id=e.id AND ra.attempt_id=e.current_attempt_id "
            "JOIN jobs AS j ON j.id=%s "
            "JOIN external_boot_authorities AS a ON a.id=%s WHERE e.id=%s",
            (case.job_id, authority.authority_id, case.activation_id),
        ).fetchone() == ("recovery_conflict", "conflict", "queued", "retired")


@pytest.mark.parametrize(
    ("purpose", "worker_suffix"),
    [
        ("activate", "p"),
        ("recover", "q"),
        ("resolve-conflict", "r"),
        ("release", "s"),
        ("teardown", "t"),
    ],
)
def test_every_purpose_maps_to_its_exact_running_job_kind(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    purpose: str,
    worker_suffix: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose=purpose, worker_suffix=worker_suffix)
        _prepare_purpose_state(conn, case, purpose)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _allocate(worker, case).generation == 1


@pytest.mark.parametrize("purpose", ["activate", "recover"])
def test_succeeded_run_can_allocate_and_commit_activation_or_recovery(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    purpose: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose=purpose, worker_suffix="h")
        _prepare_purpose_state(conn, case, purpose)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    if purpose == "activate":
        with psycopg.connect(migrated_url) as conn:
            conn.execute(
                "UPDATE external_boot_activations "
                "SET state='activating', activation_readiness_deadline=now() WHERE id=%s",
                (case.activation_id,),
            )
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "activate",
            "result_ref": _EVIDENCE_DIGEST,
            "evidence": _terminal_evidence(case, "active"),
            "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
        }
    else:
        attempt_id = uuid4()
        with psycopg.connect(migrated_url) as conn:
            conn.execute(
                "INSERT INTO external_boot_recovery_attempts "
                "(activation_id, attempt_number, attempt_id, authority_generation, "
                "recovery_basis, recovery_readiness_deadline, state) "
                "VALUES (%s, 1, %s, %s, 'recovery_point', now(), 'recovering')",
                (case.activation_id, attempt_id, authority.generation),
            )
            conn.execute(
                "UPDATE external_boot_activations "
                "SET state='recovering', current_attempt_id=%s WHERE id=%s",
                (attempt_id, case.activation_id),
            )
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "recover",
            "result_ref": _EVIDENCE_DIGEST,
            "evidence": _terminal_evidence(case, "recovered"),
        }

    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as observer:
        readiness = observer.execute(
            "SELECT state,result FROM run_steps WHERE run_id=%s AND step='boot'", (case.run_id,)
        ).fetchone()
    assert readiness == (
        ("succeeded", {"system_id": str(case.system_id), "boot_outcome": "ready"})
        if purpose == "activate"
        else None
    )


@pytest.mark.parametrize("purpose", ["activate", "recover"])
def test_non_succeeded_run_cannot_allocate_activation_or_recovery(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    purpose: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose=purpose, worker_suffix="i")
        _prepare_purpose_state(conn, case, purpose)
        conn.execute("UPDATE runs SET state='running' WHERE id=%s", (case.run_id,))
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        row = worker.execute(
            "SELECT status FROM allocate_external_boot_authority(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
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
    assert row == ("superseded",)
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute("SELECT count(*) FROM external_boot_authorities").fetchone() == (0,)


@pytest.mark.parametrize("purpose", ["activate", "recover"])
def test_non_succeeded_run_supersedes_activation_or_recovery_commit_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    purpose: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose=purpose, worker_suffix="j")
        _prepare_purpose_state(conn, case, purpose)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    if purpose == "activate":
        with psycopg.connect(migrated_url) as conn:
            conn.execute(
                "UPDATE external_boot_activations "
                "SET state='activating', activation_readiness_deadline=now() WHERE id=%s",
                (case.activation_id,),
            )
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "activate",
            "result_ref": _EVIDENCE_DIGEST,
            "evidence": _terminal_evidence(case, "active"),
            "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
        }
    else:
        attempt_id = uuid4()
        with psycopg.connect(migrated_url) as conn:
            conn.execute(
                "INSERT INTO external_boot_recovery_attempts "
                "(activation_id, attempt_number, attempt_id, authority_generation, "
                "recovery_basis, recovery_readiness_deadline, state) "
                "VALUES (%s, 1, %s, %s, 'recovery_point', now(), 'recovering')",
                (case.activation_id, attempt_id, authority.generation),
            )
            conn.execute(
                "UPDATE external_boot_activations "
                "SET state='recovering', current_attempt_id=%s WHERE id=%s",
                (attempt_id, case.activation_id),
            )
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "recover",
            "result_ref": _EVIDENCE_DIGEST,
            "evidence": _terminal_evidence(case, "recovered"),
        }

    with psycopg.connect(migrated_url) as conn:
        conn.execute("UPDATE runs SET state='running' WHERE id=%s", (case.run_id,))
        before = _result_state_snapshot(conn, case, authority)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("superseded", None)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_later_run_cannot_reuse_an_earlier_activation_binding(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="u")
        investigation_id = conn.execute(
            "SELECT investigation_id FROM runs WHERE id=%s", (case.run_id,)
        ).fetchone()
        assert investigation_id is not None
        later_run_id = uuid4()
        conn.execute(
            "INSERT INTO runs (id, investigation_id, system_id, target_kind, state, "
            "build_profile, principal, project) VALUES "
            "(%s, %s, %s, 'local-libvirt', 'succeeded', '{}'::jsonb, 'p', 'proj')",
            (later_run_id, investigation_id[0], case.system_id),
        )
        conn.execute(
            "UPDATE jobs SET payload=jsonb_set(payload, "
            "'{external_boot_authority_v1,run_id}', to_jsonb(%s::text)) WHERE id=%s",
            (str(later_run_id), case.job_id),
        )
    later = replace(case, run_id=later_run_id)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        row = worker.execute(
            "SELECT status FROM allocate_external_boot_authority(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                later.credential,
                later.job_id,
                later.attempt,
                later.activation_id,
                later.run_id,
                later.system_id,
                _PLAN,
                later.purpose,
                later.provider_kind,
                later.authority_instance,
                later.operation_identity,
            ),
        ).fetchone()
    assert row == ("superseded",)
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute("SELECT count(*) FROM external_boot_authorities").fetchone() == (0,)


def test_authority_binding_is_immutable_and_digest_is_database_minted(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="f")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    assert authority.operation_digest.startswith("sha256:")
    assert len(authority.operation_digest) == 71
    with (
        psycopg.connect(migrated_url) as conn,
        pytest.raises(psycopg.errors.RaiseException, match="immutable"),
    ):
        conn.execute(
            "UPDATE external_boot_authorities SET operation_identity = 'replacement' WHERE id = %s",
            (authority.authority_id,),
        )


def test_acknowledgement_replay_and_delayed_takeover_are_fenced(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="g")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        first = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, first) == "applied"
        assert _acknowledge(host, case, first) == "applied"

    with psycopg.connect(migrated_url) as conn:
        conn.execute(
            "UPDATE jobs SET state = 'running', attempt = attempt + 1 WHERE id = %s",
            (case.job_id,),
        )
    successor_case = replace(case, attempt=case.attempt + 1)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        second = _allocate(worker, successor_case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, first) == "superseded"
        assert _acknowledge(host, successor_case, second) == "applied"
        assert _acknowledge(host, successor_case, second, journal_digest="sha256:" + "d" * 64) == (
            "superseded"
        )
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT journal_sequence, journal_digest, positive_quiescence_digest "
            "FROM external_boot_authority_acknowledgements WHERE authority_id = %s",
            (second.authority_id,),
        ).fetchone() == (1, _JOURNAL, _QUIESCENCE)


def test_acknowledgement_requires_bounded_positive_quiescence_before_writing(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="h")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with (
        psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _acknowledge(host, case, authority, quiescence_digest="unproven")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM external_boot_authority_acknowledgements"
        ).fetchone() == (0,)


def test_cross_binding_commit_terminalizes_authenticated_job_without_activation_write(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="i")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {"schema": "external-boot-authority-result-v1", "operation": "activate"},
            run_id=uuid4(),
        ) == ("observed_identity_stale", "failed")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute("SELECT state FROM jobs WHERE id = %s", (case.job_id,)).fetchone() == (
            "failed",
        )
        assert conn.execute(
            "SELECT count(*) FROM external_boot_authority_audit WHERE outcome LIKE 'result_%'"
        ).fetchone() == (0,)


def test_cleanup_job_and_audit_commit_atomically(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="release", operation="cleanup", worker_suffix="j")
        conn.execute(
            "UPDATE external_boot_activations SET state = 'abandoned', materialization = NULL, "
            "recovery_point = NULL, terminal_evidence = %s WHERE id = %s",
            (
                Jsonb(
                    {
                        "schema": "external-boot-terminal-evidence-v1",
                        "activation_id": str(case.activation_id),
                        "system_id": str(case.system_id),
                        "outcome": "abandoned",
                    }
                ),
                case.activation_id,
            ),
        )
        _seed_release(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    evidence = {
        "schema": "external-boot-cleanup-evidence-v1",
        "activation_id": str(case.activation_id),
        "system_id": str(case.system_id),
        "release_identity": _EVIDENCE_DIGEST,
        "mode": "ordinary",
        "teardown_identity": None,
        "completed_at": _OBSERVED_AT,
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "cleanup",
                "result_ref": _EVIDENCE_DIGEST,
                "evidence": evidence,
            },
        ) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT cleanup_complete, cleanup_evidence FROM external_boot_activations WHERE id=%s",
            (case.activation_id,),
        ).fetchone() == (True, evidence)
        assert conn.execute(
            "SELECT state, result_ref FROM jobs WHERE id = %s", (case.job_id,)
        ).fetchone() == ("succeeded", _EVIDENCE_DIGEST)
        assert conn.execute(
            "SELECT count(*) FROM external_boot_authority_audit "
            "WHERE authority_id = %s AND outcome = 'result_committed'",
            (authority.authority_id,),
        ).fetchone() == (1,)


def test_semantically_incomplete_lifecycle_evidence_is_rejected_before_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="release", operation="cleanup", worker_suffix="x")
        conn.execute(
            "UPDATE external_boot_activations SET state='abandoned', materialization=NULL, "
            "recovery_point=NULL, terminal_evidence=%s WHERE id=%s",
            (Jsonb(_terminal_evidence(case, "abandoned")), case.activation_id),
        )
        _seed_release(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "cleanup",
                "evidence": {
                    "schema": "external-boot-cleanup-evidence-v1",
                    "activation_id": str(case.activation_id),
                    "system_id": str(case.system_id),
                    "mode": "ordinary",
                },
            },
        )
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT cleanup_complete FROM external_boot_activations WHERE id=%s",
            (case.activation_id,),
        ).fetchone() == (False,)
        assert conn.execute("SELECT state FROM jobs WHERE id=%s", (case.job_id,)).fetchone() == (
            "running",
        )
        assert conn.execute(
            "SELECT count(*) FROM external_boot_authority_audit "
            "WHERE authority_id=%s AND outcome LIKE 'result_%%'",
            (authority.authority_id,),
        ).fetchone() == (0,)


@pytest.mark.parametrize(
    ("location", "field"),
    [
        pytest.param("result", "credential", id="credential-at-result-root"),
        pytest.param("evidence", "provider_secret", id="provider-secret-in-evidence"),
        pytest.param("object", "command", id="command-in-nested-object"),
        pytest.param("object", "path", id="path-in-nested-object"),
        pytest.param("object", "raw_definition", id="raw-definition-in-nested-object"),
        pytest.param("object", "unexpected", id="unknown-nested-object-field"),
        pytest.param("result", "unexpected", id="unknown-result-field"),
        pytest.param("evidence", "unexpected", id="unknown-evidence-field"),
        pytest.param("failure_context", "credential", id="credential-in-failure-context"),
        pytest.param("failure_context", "provider_secret", id="provider-secret-in-failure-context"),
        pytest.param("failure_context", "command", id="command-in-failure-context"),
        pytest.param("failure_context", "path", id="path-in-failure-context"),
        pytest.param("failure_context", "raw_definition", id="definition-in-failure-context"),
    ],
)
def test_unexpected_or_forbidden_result_content_is_rejected_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    location: str,
    field: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(
            conn,
            operation="fail" if location == "failure_context" else None,
            worker_suffix="u",
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    result: dict[str, object]
    if location == "failure_context":
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "fail",
            "error_category": "infrastructure_failure",
            "failure_context": {field: "forbidden"},
            "terminal": True,
        }
    else:
        evidence = _terminal_evidence(case, "active")
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "activate",
            "result_ref": "activate-result",
            "evidence": evidence,
            "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
        }
        if location == "result":
            result[field] = "forbidden"
        elif location == "evidence":
            evidence[field] = "forbidden"
        else:
            evidence["objects"] = [{"ref": "objects/a", field: "forbidden"}]

    with psycopg.connect(migrated_url) as conn:
        before = conn.execute(
            "SELECT e.state, e.terminal_evidence, e.activation_readiness_deadline, "
            "e.cleanup_complete, e.cleanup_evidence, e.teardown_evidence, j.state, "
            "j.result_ref, j.error_category, j.failure_context, r.state, r.failure_category, "
            "a.state, a.retired_at, (SELECT count(*) FROM external_boot_authority_audit "
            "WHERE authority_id=%s) FROM external_boot_activations AS e "
            "JOIN jobs AS j ON j.id=%s JOIN runs AS r ON r.id=%s "
            "JOIN external_boot_authorities AS a ON a.id=%s WHERE e.id=%s",
            (
                authority.authority_id,
                case.job_id,
                case.run_id,
                authority.authority_id,
                case.activation_id,
            ),
        ).fetchone()
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        after = conn.execute(
            "SELECT e.state, e.terminal_evidence, e.activation_readiness_deadline, "
            "e.cleanup_complete, e.cleanup_evidence, e.teardown_evidence, j.state, "
            "j.result_ref, j.error_category, j.failure_context, r.state, r.failure_category, "
            "a.state, a.retired_at, (SELECT count(*) FROM external_boot_authority_audit "
            "WHERE authority_id=%s) FROM external_boot_activations AS e "
            "JOIN jobs AS j ON j.id=%s JOIN runs AS r ON r.id=%s "
            "JOIN external_boot_authorities AS a ON a.id=%s WHERE e.id=%s",
            (
                authority.authority_id,
                case.job_id,
                case.run_id,
                authority.authority_id,
                case.activation_id,
            ),
        ).fetchone()
    assert after == before


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("object_ref", id="untyped-provider-object-reference"),
        pytest.param("observed_at", id="noncanonical-observation-timestamp"),
        pytest.param("failure_context", id="untyped-failure-context-value"),
    ],
)
def test_untyped_result_scalars_are_rejected_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    location: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(
            conn,
            operation="fail" if location == "failure_context" else None,
            worker_suffix="s",
        )
        if location != "failure_context":
            conn.execute(
                "UPDATE external_boot_activations "
                "SET state='activating', activation_readiness_deadline=now() WHERE id=%s",
                (case.activation_id,),
            )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    if location == "failure_context":
        result: dict[str, object] = {
            "schema": "external-boot-authority-result-v1",
            "operation": "fail",
            "error_category": "infrastructure_failure",
            "failure_context": {"phase": "../../provider-secret"},
            "terminal": False,
        }
    else:
        evidence = _terminal_evidence(case, "active")
        result = {
            "schema": "external-boot-authority-result-v1",
            "operation": "activate",
            "result_ref": _EVIDENCE_DIGEST,
            "evidence": evidence,
            "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
        }
        if location == "object_ref":
            evidence["objects"] = [{"ref": "../../provider-secret"}]
        else:
            evidence["observed_at"] = "../../provider-secret"

    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_unrecognized_release_object_reference_is_rejected_without_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="release", worker_suffix="r")
        _prepare_purpose_state(conn, case, "release")
        conn.execute(
            "INSERT INTO external_boot_reservations "
            "(activation_id, store_identity, owner_key, reserved_bytes, state, ready_at) "
            "VALUES (%s, 'store', 'owner', 4096, 'ready', now())",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    evidence = _release_evidence(case)
    evidence["objects"] = [{"object": {"ref": "../../provider-secret"}, "absent": True}]
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "release",
        "result_ref": _EVIDENCE_DIGEST,
        "release_identity": _EVIDENCE_DIGEST,
        "evidence": evidence,
    }
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


@pytest.mark.parametrize(
    "invalid_shape",
    [
        pytest.param("reserved-bytes-string", id="reserved-bytes-string"),
        pytest.param("enumeration-complete-string", id="enumeration-complete-string"),
        pytest.param("store-reference-integer", id="store-reference-integer"),
        pytest.param("owner-reference-boolean", id="owner-reference-boolean"),
        pytest.param("absent-string", id="absent-string"),
        pytest.param("object-reference-integer", id="object-reference-integer"),
        pytest.param("duplicate-objects", id="duplicate-objects"),
        pytest.param("unordered-objects", id="unordered-objects"),
    ],
)
def test_release_evidence_requires_exact_types_and_canonical_objects_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    invalid_shape: str,
) -> None:
    first = {"object": {"ref": "owner"}, "absent": True}
    second = {"object": {"ref": "store"}, "absent": True}
    store_identity = "1" if invalid_shape == "store-reference-integer" else "store"
    owner_key = "true" if invalid_shape == "owner-reference-boolean" else "owner"
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="release", worker_suffix="v")
        _prepare_purpose_state(conn, case, "release")
        conn.execute(
            "INSERT INTO external_boot_reservations "
            "(activation_id, store_identity, owner_key, reserved_bytes, state, ready_at) "
            "VALUES (%s, %s, %s, 4096, 'ready', now())",
            (case.activation_id, store_identity, owner_key),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    evidence = _release_evidence(case)
    evidence["store_identity"] = {"ref": store_identity}
    evidence["owner_key"] = {"ref": owner_key}
    if invalid_shape == "reserved-bytes-string":
        evidence["reserved_bytes"] = "4096"
    elif invalid_shape == "enumeration-complete-string":
        evidence["enumeration_complete"] = "true"
    elif invalid_shape == "store-reference-integer":
        evidence["store_identity"] = {"ref": 1}
    elif invalid_shape == "owner-reference-boolean":
        evidence["owner_key"] = {"ref": True}
    elif invalid_shape == "absent-string":
        evidence["objects"] = [{"object": {"ref": "owner"}, "absent": "true"}]
    elif invalid_shape == "object-reference-integer":
        evidence["objects"] = [{"object": {"ref": 1}, "absent": True}]
    elif invalid_shape == "duplicate-objects":
        evidence["objects"] = [first, first]
    else:
        evidence["objects"] = [second, first]
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "release",
        "result_ref": _EVIDENCE_DIGEST,
        "release_identity": _EVIDENCE_DIGEST,
        "evidence": evidence,
    }
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_canonical_release_evidence_round_trips_through_application_model(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="release", worker_suffix="w")
        _prepare_purpose_state(conn, case, "release")
        conn.execute(
            "INSERT INTO external_boot_reservations "
            "(activation_id, store_identity, owner_key, reserved_bytes, state, ready_at) "
            "VALUES (%s, 'store', 'owner', 4096, 'ready', now())",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    evidence = _release_evidence(case)
    evidence["objects"] = [
        {"object": {"ref": "owner"}, "absent": True},
        {"object": {"ref": "store"}, "absent": True},
    ]
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "release",
                "result_ref": _EVIDENCE_DIGEST,
                "release_identity": _EVIDENCE_DIGEST,
                "evidence": evidence,
            },
        ) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as conn:
        row = conn.execute(
            "SELECT release_evidence FROM external_boot_reservation_releases "
            "WHERE activation_id=%s",
            (case.activation_id,),
        ).fetchone()
    assert row is not None
    restored = ExternalBootReleaseEvidenceV1.model_validate(row[0])
    assert [item.object.ref for item in restored.objects] == ["owner", "store"]
    assert restored.reserved_bytes == 4096
    assert restored.enumeration_complete is True


def test_database_known_provider_reference_can_be_committed(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    provider_ref = "objects/kernel"
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="k")
        conn.execute(
            "UPDATE external_boot_activations SET state='activating', "
            "activation_readiness_deadline=now(), "
            "materialization=jsonb_set(materialization, '{artifacts}', %s) WHERE id=%s",
            (Jsonb({"kernel": {"ref": provider_ref}}), case.activation_id),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "activate",
        "result_ref": _EVIDENCE_DIGEST,
        "evidence": {
            **_terminal_evidence(case, "active"),
            "objects": [{"ref": provider_ref}],
        },
        "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("applied", "succeeded")


@pytest.mark.parametrize("field", ["error_category", "failure_context", "terminal"])
@pytest.mark.parametrize("value_kind", ["missing", "null"])
def test_failure_result_requires_nonnull_fields_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    field: str,
    value_kind: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, operation="fail", worker_suffix="q")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result: dict[str, object] = {
        "schema": "external-boot-authority-result-v1",
        "operation": "fail",
        "error_category": "infrastructure_failure",
        "failure_context": {"phase": "provider-call"},
        "terminal": False,
    }
    if value_kind == "missing":
        del result[field]
    else:
        result[field] = None
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


@pytest.mark.parametrize("value_kind", ["missing", "null"])
def test_allocation_rejects_marker_without_an_operation_before_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    value_kind: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="m")
        if value_kind == "missing":
            conn.execute(
                "UPDATE jobs SET payload=payload #- "
                "'{external_boot_authority_v1,operation}' WHERE id=%s",
                (case.job_id,),
            )
        else:
            conn.execute(
                "UPDATE jobs SET payload=jsonb_set(payload, "
                "'{external_boot_authority_v1,operation}', 'null'::jsonb) WHERE id=%s",
                (case.job_id,),
            )
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        worker.execute(
            "SELECT status FROM allocate_external_boot_authority(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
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
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute("SELECT count(*) FROM external_boot_authorities").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM external_boot_authority_audit").fetchone() == (0,)


@pytest.mark.parametrize("value_kind", ["missing", "null"])
def test_result_requires_nonnull_operation_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    value_kind: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="o")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result: dict[str, object] = {
        "schema": "external-boot-authority-result-v1",
        "operation": "activate",
    }
    if value_kind == "missing":
        del result["operation"]
    else:
        result["operation"] = None
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


@pytest.mark.parametrize("value_kind", ["missing", "null"])
def test_release_result_requires_nonnull_identity_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    value_kind: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="release", worker_suffix="i")
        _prepare_purpose_state(conn, case, "release")
        conn.execute(
            "INSERT INTO external_boot_reservations "
            "(activation_id, store_identity, owner_key, reserved_bytes, state, ready_at) "
            "VALUES (%s, 'store', 'owner', 4096, 'ready', now())",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result: dict[str, object] = {
        "schema": "external-boot-authority-result-v1",
        "operation": "release",
        "result_ref": _EVIDENCE_DIGEST,
        "release_identity": _EVIDENCE_DIGEST,
        "evidence": _release_evidence(case),
    }
    if value_kind == "missing":
        del result["release_identity"]
    else:
        result["release_identity"] = None
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


@pytest.mark.parametrize("value_kind", ["missing", "null"])
def test_recovery_attempt_requires_nonnull_basis_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    value_kind: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(
            conn,
            purpose="recover",
            operation="recovery-attempt",
            worker_suffix="e",
        )
        _prepare_purpose_state(conn, case, "recover")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result: dict[str, object] = {
        "schema": "external-boot-authority-result-v1",
        "operation": "recovery-attempt",
        "attempt_id": str(uuid4()),
        "recovery_basis": "recovery_point",
        "deadline": "2026-08-29T00:05:00+00:00",
    }
    if value_kind == "missing":
        del result["recovery_basis"]
    else:
        result["recovery_basis"] = None
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_prepared_activation_replays_an_activate_result(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="a")
        conn.execute(
            "UPDATE external_boot_activations "
            "SET state='activating', activation_readiness_deadline=now() WHERE id=%s",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        conn.execute(
            "UPDATE external_boot_activations "
            "SET state='prepared', activation_readiness_deadline=NULL WHERE id=%s",
            (case.activation_id,),
        )
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "activate",
        "result_ref": _EVIDENCE_DIGEST,
        "evidence": _terminal_evidence(case, "active"),
        "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT state FROM external_boot_activations WHERE id=%s", (case.activation_id,)
        ).fetchone() == ("active",)


def test_concurrent_system_transition_supersedes_waiting_result_without_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="x")
        conn.execute(
            "UPDATE external_boot_activations "
            "SET state='activating', activation_readiness_deadline=now() WHERE id=%s",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "activate",
        "result_ref": _EVIDENCE_DIGEST,
        "evidence": _terminal_evidence(case, "active"),
        "activation_readiness_deadline": "2026-08-29T00:05:00+00:00",
    }
    connected = Event()
    committer_pid: list[int] = []

    def commit() -> tuple[str, str | None]:
        with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
            committer_pid.append(worker.info.backend_pid)
            connected.set()
            return _commit(worker, case, authority, result)

    with psycopg.connect(migrated_url) as conn:
        before = list(_result_state_snapshot(conn, case, authority))
    before[7] = "failed"
    with (
        psycopg.connect(migrated_url) as advancing,
        psycopg.connect(migrated_url, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        advancing.execute("UPDATE systems SET state='failed' WHERE id=%s", (case.system_id,))
        future = executor.submit(commit)
        assert connected.wait(timeout=5)
        wait_until_blocked_by(
            observer,
            waiter_pid=committer_pid[0],
            blocker_pid=advancing.info.backend_pid,
            future=future,
            expectation="result commit did not wait for the concurrent System transition",
        )
        advancing.commit()
        assert future.result(timeout=5) == ("superseded", None)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == tuple(before)


def test_stale_recovery_attempt_source_state_is_superseded_without_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="recover", worker_suffix="b")
        _prepare_purpose_state(conn, case, "recover")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    attempt_id = uuid4()
    conflict_evidence = {
        "schema": "external-boot-conflict-evidence-v1",
        "activation_id": str(case.activation_id),
    }
    with psycopg.connect(migrated_url) as conn:
        conn.execute(
            "INSERT INTO external_boot_recovery_attempts "
            "(activation_id, attempt_number, attempt_id, authority_generation, recovery_basis, "
            "recovery_readiness_deadline, state) "
            "VALUES (%s, 1, %s, %s, 'recovery_point', now(), 'recovering')",
            (case.activation_id, attempt_id, authority.generation),
        )
        conn.execute(
            "UPDATE external_boot_activations "
            "SET state='recovering', current_attempt_id=%s WHERE id=%s",
            (attempt_id, case.activation_id),
        )
        conn.execute(
            "UPDATE external_boot_recovery_attempts "
            "SET state='conflict', conflict_evidence=%s "
            "WHERE activation_id=%s AND attempt_id=%s",
            (Jsonb(conflict_evidence), case.activation_id, attempt_id),
        )
        conn.execute(
            "UPDATE external_boot_activations SET state='recovery_conflict' WHERE id=%s",
            (case.activation_id,),
        )
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "recover",
        "result_ref": _EVIDENCE_DIGEST,
        "evidence": _terminal_evidence(case, "recovered"),
    }
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("superseded", None)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_stale_teardown_system_state_is_superseded_without_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="teardown", worker_suffix="c")
        _seed_release(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        conn.execute("UPDATE systems SET state='torn_down' WHERE id=%s", (case.system_id,))
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "teardown",
        "result_ref": _EVIDENCE_DIGEST,
        "teardown_evidence": {
            "schema": "external-boot-teardown-evidence-v1",
            "system_id": str(case.system_id),
            "system_state": "torn_down",
            "observed_at": _OBSERVED_AT,
        },
        "cleanup_evidence": {
            "schema": "external-boot-cleanup-evidence-v1",
            "activation_id": str(case.activation_id),
            "system_id": str(case.system_id),
            "release_identity": _EVIDENCE_DIGEST,
            "mode": "system_teardown",
            "teardown_identity": _EVIDENCE_DIGEST,
            "completed_at": _OBSERVED_AT,
        },
    }
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("superseded", None)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_recovery_attempt_creation_uses_locked_generation_and_next_sequence(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="recover", operation="recovery-attempt", worker_suffix="y")
        _prepare_purpose_state(conn, case, "recover")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    attempt_id = uuid4()
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "recovery-attempt",
                "attempt_id": str(attempt_id),
                "recovery_basis": "recovery_point",
                "deadline": "2026-08-29T00:05:00+00:00",
            },
        ) == ("applied", "running")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT attempt_number, attempt_id, authority_generation, state "
            "FROM external_boot_recovery_attempts WHERE activation_id=%s",
            (case.activation_id,),
        ).fetchone() == (1, attempt_id, authority.generation, "recovering")
        assert conn.execute(
            "SELECT state, current_attempt_id FROM external_boot_activations WHERE id=%s",
            (case.activation_id,),
        ).fetchone() == ("recovering", attempt_id)


def test_malformed_recovery_deadline_is_a_bounded_input_error_without_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="recover", operation="recovery-attempt", worker_suffix="z")
        _prepare_purpose_state(conn, case, "recover")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "recovery-attempt",
                "attempt_id": str(uuid4()),
                "recovery_basis": "recovery_point",
                "deadline": "not-a-timestamp",
            },
        )
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM external_boot_recovery_attempts WHERE activation_id=%s",
            (case.activation_id,),
        ).fetchone() == (0,)
        assert conn.execute("SELECT state FROM jobs WHERE id=%s", (case.job_id,)).fetchone() == (
            "running",
        )


def test_retry_failure_requeues_job_and_audits_in_one_commit(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, operation="fail", worker_suffix="v")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "fail",
                "error_category": "infrastructure_failure",
                "failure_context": {"phase": "provider-call"},
                "terminal": False,
            },
        ) == ("applied", "queued")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT state, worker_id, error_category, failure_context FROM jobs WHERE id=%s",
            (case.job_id,),
        ).fetchone() == ("queued", None, None, {})
        assert conn.execute(
            "SELECT outcome FROM external_boot_authority_audit "
            "WHERE authority_id=%s ORDER BY created_at DESC LIMIT 1",
            (authority.authority_id,),
        ).fetchone() == ("result_requeued",)


@pytest.mark.parametrize(
    ("mutation", "missing"),
    [
        ({"schema": "wrong"}, None),
        ({"schema": None}, None),
        ({"extra": True}, None),
        ({"expected_cmdline": 1}, None),
        ({"observed_cmdline": None}, None),
        ({"first_differing_byte": "0"}, None),
        ({"first_differing_byte": True}, None),
        ({"first_differing_byte": None}, None),
        ({"first_differing_byte": 0.5}, None),
        ({"first_differing_byte": -1}, None),
        ({"first_differing_byte": 2049}, None),
        ({"expected_cmdline": "x" * 8193}, None),
        ({"observed_cmdline": "é" * 4097}, None),
        ({}, "schema"),
        ({}, "expected_cmdline"),
        ({}, "observed_cmdline"),
        ({}, "first_differing_byte"),
    ],
)
def test_cmdline_failure_diagnostic_is_closed_and_bounded(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    mutation: dict[str, object],
    missing: str | None,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, operation="fail", worker_suffix="z")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    diagnostic: dict[str, object] = {
        "schema": "external-boot-cmdline-mismatch-v1",
        "expected_cmdline": "root=UUID=x",
        "observed_cmdline": "root=UUID=y",
        "first_differing_byte": 10,
        **mutation,
    }
    if missing is not None:
        del diagnostic[missing]
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "fail",
        "error_category": "readiness_failure",
        "failure_context": {"phase": "commit", "cmdline_mismatch": diagnostic},
        "terminal": True,
        "recovery_readiness_deadline": "2026-09-04T00:05:00Z",
    }
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)


@pytest.mark.parametrize("offset", [0, 2048])
def test_cmdline_failure_diagnostic_commits_and_legacy_context_remains_valid(
    migrated_url: str, authority_role_dsns: _RoleDsns, offset: int
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, operation="fail", worker_suffix="y")
        conn.execute(
            "UPDATE external_boot_activations SET state='activating', "
            "activation_readiness_deadline='2026-09-04T00:01:00Z' WHERE id=%s",
            (case.activation_id,),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    context = {
        "phase": "commit",
        "cmdline_mismatch": {
            "schema": "external-boot-cmdline-mismatch-v1",
            "expected_cmdline": "x" * 8192,
            "observed_cmdline": "é" * 4096,
            "first_differing_byte": offset,
        },
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "fail",
                "error_category": "readiness_failure",
                "failure_context": context,
                "terminal": True,
                "recovery_readiness_deadline": "2026-09-04T00:05:00Z",
            },
        ) == ("applied", "failed")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT failure_context FROM jobs WHERE id=%s", (case.job_id,)
        ).fetchone() == (context,)


def test_failure_authenticates_admitted_operation_separately_from_fail_result(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, operation="activate", worker_suffix="w")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "fail",
                "error_category": "infrastructure_failure",
                "failure_context": {"phase": "provider-call"},
                "terminal": False,
            },
            admitted_operation="activate",
        ) == ("applied", "queued")


@pytest.mark.parametrize("release_identity_kind", ["missing", "null"])
def test_teardown_requires_existing_release_and_present_identity_without_writes(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    release_identity_kind: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="teardown", worker_suffix="x")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"

    cleanup: dict[str, object] = {
        "schema": "external-boot-cleanup-evidence-v1",
        "activation_id": str(case.activation_id),
        "system_id": str(case.system_id),
        "mode": "system_teardown",
        "teardown_identity": _EVIDENCE_DIGEST,
        "completed_at": _OBSERVED_AT,
    }
    if release_identity_kind == "null":
        cleanup["release_identity"] = None
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "teardown",
        "result_ref": _EVIDENCE_DIGEST,
        "teardown_evidence": {
            "schema": "external-boot-teardown-evidence-v1",
            "system_id": str(case.system_id),
            "system_state": "torn_down",
            "observed_at": _OBSERVED_AT,
        },
        "cleanup_evidence": cleanup,
    }
    with psycopg.connect(migrated_url) as conn:
        before = _result_state_snapshot(conn, case, authority)
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.InvalidParameterValue),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        assert _result_state_snapshot(conn, case, authority) == before


def test_teardown_is_terminal_only_inside_current_authority_commit(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="teardown", worker_suffix="k")
        _seed_release(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(migrated_url) as conn:
        system = conn.execute(
            "SELECT state FROM systems WHERE id = %s", (case.system_id,)
        ).fetchone()
        assert system == ("failed",)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    teardown = {
        "schema": "external-boot-teardown-evidence-v1",
        "system_id": str(case.system_id),
        "system_state": "torn_down",
        "observed_at": _OBSERVED_AT,
    }
    cleanup = {
        "schema": "external-boot-cleanup-evidence-v1",
        "activation_id": str(case.activation_id),
        "system_id": str(case.system_id),
        "release_identity": _EVIDENCE_DIGEST,
        "mode": "system_teardown",
        "teardown_identity": _EVIDENCE_DIGEST,
        "completed_at": _OBSERVED_AT,
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "teardown",
                "result_ref": _EVIDENCE_DIGEST,
                "teardown_evidence": teardown,
                "cleanup_evidence": cleanup,
            },
        ) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as conn:
        system = conn.execute(
            "SELECT state FROM systems WHERE id = %s", (case.system_id,)
        ).fetchone()
        assert system == ("torn_down",)
        assert conn.execute(
            "SELECT cleanup_complete, teardown_evidence FROM external_boot_activations WHERE id=%s",
            (case.activation_id,),
        ).fetchone() == (True, teardown)


def test_worker_authority_teardown_discharges_mutation_obligations(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """The SECURITY DEFINER terminal commit writes despite worker table privileges."""
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="teardown", worker_suffix="d")
        _seed_release(conn, case)
        nonce = _open_mutation_obligation(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "teardown",
        "result_ref": _EVIDENCE_DIGEST,
        "teardown_evidence": {
            "schema": "external-boot-teardown-evidence-v1",
            "system_id": str(case.system_id),
            "system_state": "torn_down",
            "observed_at": _OBSERVED_AT,
        },
        "cleanup_evidence": {
            "schema": "external-boot-cleanup-evidence-v1",
            "activation_id": str(case.activation_id),
            "system_id": str(case.system_id),
            "release_identity": _EVIDENCE_DIGEST,
            "mode": "system_teardown",
            "teardown_identity": _EVIDENCE_DIGEST,
            "completed_at": _OBSERVED_AT,
        },
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, result) == ("applied", "succeeded")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            worker.execute(
                "UPDATE remote_module_attempt_obligations SET mutation_discharged_at=now() "
                "WHERE system_id=%s",
                (case.system_id,),
            )
    with psycopg.connect(migrated_url) as conn:
        discharged_at, reason, reap_discharged_at = _mutation_discharge(conn, case, nonce)
        assert discharged_at is not None
        assert reason == "terminal_escape"
        assert reap_discharged_at is None


def test_worker_authority_terminal_recovery_failure_discharges_mutations(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="recover", operation="fail", worker_suffix="f")
        _prepare_purpose_state(conn, case, "recover")
        nonce = _open_mutation_obligation(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        _begin_recovery_attempt(conn, case, authority)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "fail",
                "error_category": "readiness_failure",
                "failure_context": {"phase": "observation"},
                "terminal": True,
            },
        ) == ("applied", "failed")
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(
            "SELECT state FROM external_boot_activations WHERE id=%s", (case.activation_id,)
        ).fetchone() == ("recovery_failed",)
        discharged_at, reason, reap_discharged_at = _mutation_discharge(conn, case, nonce)
        assert discharged_at is not None
        assert reason == "terminal_escape"
        assert reap_discharged_at is None


def test_worker_authority_successful_recovery_retains_mutation_obligation(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """A recover result is restoration, not a terminal escape."""
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="recover", worker_suffix="r")
        _prepare_purpose_state(conn, case, "recover")
        nonce = _open_mutation_obligation(conn, case)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        _begin_recovery_attempt(conn, case, authority)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(
            worker,
            case,
            authority,
            {
                "schema": "external-boot-authority-result-v1",
                "operation": "recover",
                "result_ref": _EVIDENCE_DIGEST,
                "evidence": _terminal_evidence(case, "recovered"),
            },
        ) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as conn:
        assert _mutation_discharge(conn, case, nonce) == (None, None, None)


def test_authority_teardown_rolls_back_discharge_with_terminal_transition(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """A post-discharge database fault cannot leave a torn-down System half committed."""
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, purpose="teardown", worker_suffix="e")
        _seed_release(conn, case)
        nonce = _open_mutation_obligation(conn, case)
        conn.execute(
            "CREATE FUNCTION test_terminal_discharge_fault() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'test terminal discharge fault'; END $$"
        )
        conn.execute(
            "CREATE TRIGGER test_terminal_discharge_fault BEFORE UPDATE "
            "ON remote_module_attempt_obligations FOR EACH ROW "
            "EXECUTE FUNCTION test_terminal_discharge_fault()"
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    result = {
        "schema": "external-boot-authority-result-v1",
        "operation": "teardown",
        "result_ref": _EVIDENCE_DIGEST,
        "teardown_evidence": {
            "schema": "external-boot-teardown-evidence-v1",
            "system_id": str(case.system_id),
            "system_state": "torn_down",
            "observed_at": _OBSERVED_AT,
        },
        "cleanup_evidence": {
            "schema": "external-boot-cleanup-evidence-v1",
            "activation_id": str(case.activation_id),
            "system_id": str(case.system_id),
            "release_identity": _EVIDENCE_DIGEST,
            "mode": "system_teardown",
            "teardown_identity": _EVIDENCE_DIGEST,
            "completed_at": _OBSERVED_AT,
        },
    }
    with (
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
        pytest.raises(psycopg.errors.RaiseException, match="test terminal discharge fault"),
    ):
        _commit(worker, case, authority, result)
    with psycopg.connect(migrated_url) as conn:
        state = conn.execute("SELECT state FROM systems WHERE id=%s", (case.system_id,)).fetchone()
        assert state == ("failed",)
        assert conn.execute(
            "SELECT cleanup_complete FROM external_boot_activations WHERE id=%s",
            (case.activation_id,),
        ).fetchone() == (False,)
        assert _mutation_discharge(conn, case, nonce) == (None, None, None)
        conn.execute(
            "DROP TRIGGER test_terminal_discharge_fault ON remote_module_attempt_obligations"
        )
        conn.execute("DROP FUNCTION test_terminal_discharge_fault()")


def test_recycled_boot_job_refuses_its_earlier_holder(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """A Run's boot jobs share one row, so a late result must not finish the later claim (#3940)."""
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn)
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    query = "SELECT to_jsonb(j) FROM jobs AS j WHERE id = %s"
    with psycopg.connect(migrated_url) as conn:
        conn.execute(
            "UPDATE external_boot_authorities SET state = 'superseded', superseded_at = now()"
        )
        # The same worker holds the recycled job, again at attempt 1.
        conn.execute("UPDATE jobs SET claim_number = claim_number + 1")
        before = conn.execute(query, (case.job_id,)).fetchone()
    failure = {
        "schema": "external-boot-authority-result-v1",
        "operation": "fail",
        "error_category": "infrastructure_failure",
        "failure_context": {},
        "terminal": True,
    }
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, case, authority, failure, admitted_operation="activate") == (
            "superseded",
            None,
        )
    with psycopg.connect(migrated_url) as conn:
        assert conn.execute(query, (case.job_id,)).fetchone() == before


def test_protocol_three_and_generic_external_job_paths_remain_denied(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        old = _seed_case(conn, worker_protocol=3, worker_suffix="l")
        current = _seed_case(conn, worker_suffix="m")
        ordinary_job = uuid4()
        conn.execute(
            "INSERT INTO jobs (id, kind, state, attempt, claim_number, max_attempts, worker_id, "
            "payload, authorizing, dedup_key) VALUES "
            "(%s, 'boot', 'running', 1, 1, 3, %s, '{}'::jsonb, '{}'::jsonb, %s)",
            (ordinary_job, current.worker_id, str(ordinary_job)),
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert (
            worker.execute(
                "SELECT incarnation FROM authenticate_worker_incarnation(%s)", (old.credential,)
            ).fetchone()
            is None
        )
        assert worker.execute(
            "SELECT state FROM complete_worker_job(%s, %s, 1, 'ordinary')",
            (ordinary_job, current.credential),
        ).fetchone() == ("succeeded",)
        assert (
            worker.execute(
                "SELECT state FROM complete_worker_job(%s, %s, 1, 'forbidden')",
                (current.job_id, current.credential),
            ).fetchone()
            is None
        )
        assert (
            worker.execute(
                "SELECT state FROM complete_worker_job(%s, %s, 1, 'forbidden')",
                (old.job_id, old.credential),
            ).fetchone()
            is None
        )


def test_no_external_boot_readiness_switch_exists(migrated_url: str) -> None:
    """0122 installs no function that flips authority-marked work on.

    0122 also made marked jobs unclaimable. Migration
    ``0127_reopen_external_boot_claim_lane.sql`` reverses that half deliberately (#2201),
    so the claim behaviour is asserted in
    ``tests/db/test_migration_0127_reopen_external_boot_claim_lane.py``. The generic
    finalization half stays fenced, and that same module asserts it for both
    ``complete_worker_job`` and ``fail_worker_job``, on the definition text and
    behaviourally. ``test_protocol_three_and_generic_external_job_paths_remain_denied``
    above covers ``complete_worker_job`` only.
    """
    with psycopg.connect(migrated_url) as conn:
        functions = conn.execute(
            "SELECT proname FROM pg_proc JOIN pg_namespace n ON n.oid=pronamespace "
            "WHERE n.nspname='public' AND proname LIKE '%external_boot%enable%'"
        ).fetchall()
        assert functions == []


def test_audit_rows_exclude_credentials_provider_secrets_and_free_text(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as conn:
        case = _seed_case(conn, worker_suffix="o")
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(authority_role_dsns("kdive_provider_authority"), autocommit=True) as host:
        assert _acknowledge(host, case, authority) == "applied"
    with psycopg.connect(migrated_url) as conn:
        columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='external_boot_authority_audit'"
            ).fetchall()
        }
        assert not columns & {
            "credential",
            "credential_hash",
            "provider_definition",
            "provider_secret",
            "command",
            "path",
            "message",
            "details",
        }
        serialized = conn.execute(
            "SELECT row_to_json(a)::text FROM external_boot_authority_audit AS a "
            "WHERE authority_id=%s ORDER BY created_at",
            (authority.authority_id,),
        ).fetchall()
        assert serialized
        assert case.credential.hex() not in "".join(row[0] for row in serialized)


def _activation_commit_case(
    migrated_url: str, dsns: _RoleDsns, *, worker_suffix: str = "b"
) -> tuple[_AuthorityCase, _Allocated, dict[str, object]]:
    with psycopg.connect(migrated_url) as seed:
        case = _seed_case(seed, worker_suffix=worker_suffix)
        seed.execute(
            "UPDATE external_boot_activations SET state='activating', "
            "activation_readiness_deadline=now() WHERE id=%s",
            (case.activation_id,),
        )
    with psycopg.connect(dsns("kdive_worker"), autocommit=True) as worker:
        authority = _allocate(worker, case)
    with psycopg.connect(dsns("kdive_provider_authority"), autocommit=True) as provider:
        assert _acknowledge(provider, case, authority) == "applied"
    return (
        case,
        authority,
        {
            "schema": "external-boot-authority-result-v1",
            "operation": "activate",
            "result_ref": _EVIDENCE_DIGEST,
            "evidence": _terminal_evidence(case, "active"),
            "activation_readiness_deadline": "2026-08-29T00:05:00Z",
        },
    )


def test_activation_commit_publishes_readiness_with_its_terminal_writes(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    case, authority, result = _activation_commit_case(migrated_url, authority_role_dsns)
    with (
        psycopg.connect(migrated_url, autocommit=True) as observer,
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
    ):
        before = _result_state_snapshot(observer, case, authority)
        with worker.transaction():
            assert _commit(worker, case, authority, result) == ("applied", "succeeded")
            assert _result_state_snapshot(observer, case, authority) == before
            assert (
                observer.execute(
                    "SELECT state, result FROM run_steps WHERE run_id=%s AND step='boot'",
                    (case.run_id,),
                ).fetchone()
                is None
            )
        assert observer.execute(
            "SELECT state, result FROM run_steps WHERE run_id=%s AND step='boot'",
            (case.run_id,),
        ).fetchone() == (
            "succeeded",
            {"system_id": str(case.system_id), "boot_outcome": "ready"},
        )
        assert observer.execute(
            "SELECT e.state, j.state, a.state FROM external_boot_activations e "
            "JOIN jobs j ON j.id=%s JOIN external_boot_authorities a ON a.id=%s WHERE e.id=%s",
            (case.job_id, authority.authority_id, case.activation_id),
        ).fetchone() == ("active", "succeeded", "retired")
        assert observer.execute(
            "SELECT count(*) FROM external_boot_authority_audit "
            "WHERE authority_id=%s AND outcome='result_committed'",
            (authority.authority_id,),
        ).fetchone() == (1,)


@pytest.mark.parametrize("failure_table", ["run_steps", "external_boot_authority_audit"])
def test_activation_publication_rolls_back_early_and_late_insert_failures(
    migrated_url: str, authority_role_dsns: _RoleDsns, failure_table: str
) -> None:
    case, authority, result = _activation_commit_case(migrated_url, authority_role_dsns)
    function = "test_reject_activation_publication_" + uuid4().hex
    trigger = "test_activation_publication_" + uuid4().hex
    with (
        psycopg.connect(migrated_url, autocommit=True) as observer,
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
    ):
        observer.execute(
            sql.SQL(
                "CREATE FUNCTION public.{}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN IF NEW.run_id={} THEN "
                "RAISE EXCEPTION 'injected activation publication failure'; "
                "END IF; RETURN NEW; END $$"
            ).format(sql.Identifier(function), sql.Literal(case.run_id))
        )
        try:
            observer.execute(
                sql.SQL(
                    "CREATE TRIGGER {} BEFORE INSERT ON public.{} "
                    "FOR EACH ROW EXECUTE FUNCTION public.{}()"
                ).format(
                    sql.Identifier(trigger), sql.Identifier(failure_table), sql.Identifier(function)
                )
            )
            before = _durable_surface_snapshot(observer, case)
            with pytest.raises(
                psycopg.errors.RaiseException, match="injected activation publication failure"
            ):
                _commit(worker, case, authority, result)
            assert _durable_surface_snapshot(observer, case) == before
        finally:
            observer.execute(
                sql.SQL("DROP TRIGGER IF EXISTS {} ON public.{}").format(
                    sql.Identifier(trigger), sql.Identifier(failure_table)
                )
            )
            observer.execute(sql.SQL("DROP FUNCTION public.{}()").format(sql.Identifier(function)))


@pytest.mark.parametrize("existing", ["same-system", "foreign-system", "running-step"])
def test_activation_publication_preserves_existing_boot_evidence(
    migrated_url: str, authority_role_dsns: _RoleDsns, existing: str
) -> None:
    case, authority, result = _activation_commit_case(migrated_url, authority_role_dsns)
    old_result = {
        "system_id": str(uuid4() if existing == "foreign-system" else case.system_id),
        "boot_outcome": "ready",
    }
    with psycopg.connect(migrated_url, autocommit=True) as observer:
        observer.execute(
            "INSERT INTO run_steps (run_id,step,state,result) VALUES (%s,'boot',%s,%s)",
            (
                case.run_id,
                "running" if existing == "running-step" else "succeeded",
                Jsonb(old_result),
            ),
        )
        before = observer.execute(
            "SELECT to_jsonb(rs) FROM run_steps rs WHERE run_id=%s AND step='boot'",
            (case.run_id,),
        ).fetchone()
        assert before is not None and isinstance(before[0], dict)
        assert before[0]["result"] == old_result
        with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
            assert _commit(worker, case, authority, result) == ("applied", "succeeded")
        assert (
            observer.execute(
                "SELECT to_jsonb(rs) FROM run_steps rs WHERE run_id=%s AND step='boot'",
                (case.run_id,),
            ).fetchone()
            == before
        )


def test_retired_activation_replay_cannot_restore_deleted_readiness(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    case, authority, result = _activation_commit_case(migrated_url, authority_role_dsns)
    with (
        psycopg.connect(migrated_url, autocommit=True) as observer,
        psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker,
    ):
        assert _commit(worker, case, authority, result) == ("applied", "succeeded")
        committed = _durable_surface_snapshot(observer, case)
        assert _commit(worker, case, authority, result)[0] == "superseded"
        assert _durable_surface_snapshot(observer, case) == committed
        with observer.transaction():
            for scope, identifier in (("system", case.system_id), ("run", case.run_id)):
                observer.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 2125))",
                    (f"kdive:{scope}:{identifier}",),
                )
            observer.execute(
                "DELETE FROM run_steps WHERE run_id=%s AND step='boot'", (case.run_id,)
            )
        without_readiness = _durable_surface_snapshot(observer, case)
        assert _commit(worker, case, authority, result)[0] == "superseded"
        assert _durable_surface_snapshot(observer, case) == without_readiness
        assert (
            observer.execute(
                "SELECT 1 FROM run_steps WHERE run_id=%s AND step='boot'", (case.run_id,)
            ).fetchone()
            is None
        )
    fresh, fresh_authority, fresh_result = _activation_commit_case(
        migrated_url, authority_role_dsns, worker_suffix="c"
    )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert _commit(worker, fresh, fresh_authority, fresh_result) == ("applied", "succeeded")
    with psycopg.connect(migrated_url) as observer:
        assert observer.execute(
            "SELECT result FROM run_steps WHERE run_id=%s AND step='boot'", (fresh.run_id,)
        ).fetchone() == ({"system_id": str(fresh.system_id), "boot_outcome": "ready"},)


@pytest.mark.parametrize("operation", ["deadline", "fail"])
def test_non_activate_authority_result_does_not_publish_readiness(
    migrated_url: str, authority_role_dsns: _RoleDsns, operation: str
) -> None:
    case, authority, _result = _activation_commit_case(migrated_url, authority_role_dsns)
    payload: dict[str, object] = {
        "schema": "external-boot-authority-result-v1",
        "operation": operation,
    }
    if operation == "deadline":
        with psycopg.connect(migrated_url) as observer:
            row = observer.execute(
                "SELECT activation_readiness_deadline FROM external_boot_activations WHERE id=%s",
                (case.activation_id,),
            ).fetchone()
        assert row is not None
        payload["deadline"] = row[0].isoformat()
    else:
        payload.update(
            error_category="infrastructure_failure",
            failure_context={"phase": "provider-call"},
            terminal=False,
        )
    with psycopg.connect(authority_role_dsns("kdive_worker"), autocommit=True) as worker:
        assert (
            _commit(worker, case, authority, payload, admitted_operation="activate")[0] == "applied"
        )
    with psycopg.connect(migrated_url) as observer:
        assert (
            observer.execute(
                "SELECT 1 FROM run_steps WHERE run_id=%s AND step='boot'", (case.run_id,)
            ).fetchone()
            is None
        )


def _commit_function_definition(conn: psycopg.Connection) -> str:
    row = conn.execute(
        "SELECT pg_get_functiondef(%s::regprocedure)", (_COMMIT_SIGNATURE,)
    ).fetchone()
    assert row is not None
    return row[0]


def test_readiness_migration_preserves_existing_function_security_and_amendments(
    pg_conn: psycopg.Connection,
) -> None:
    _apply_through(pg_conn, "0203")
    metadata_query = (
        "SELECT proowner,prosecdef,proconfig,proacl,proargtypes,prorettype,proargnames "
        "FROM pg_proc WHERE oid=%s::regprocedure"
    )
    before = pg_conn.execute(metadata_query, (_COMMIT_SIGNATURE,)).fetchone()
    definition = _commit_function_definition(pg_conn)
    assert "w.fence_protocol = 4" in definition
    assert "public.external_boot_install_refusal_is_valid" in definition
    _apply_version(pg_conn, "0204")
    assert pg_conn.execute(metadata_query, (_COMMIT_SIGNATURE,)).fetchone() == before
    updated = _commit_function_definition(pg_conn)
    assert "w.fence_protocol = 4" in updated
    assert "public.external_boot_install_refusal_is_valid" in updated
    assert "SECURITY DEFINER" in updated and "SET search_path TO ''" in updated


@pytest.mark.parametrize("seam_shape", ["missing", "duplicated"])
def test_readiness_migration_rejects_changed_commit_shape_without_replacing_it(
    pg_conn: psycopg.Connection, seam_shape: str
) -> None:
    _apply_through(pg_conn, "0203")
    seam = """        UPDATE public.external_boot_activations
        SET state = 'active', terminal_evidence = v_evidence,
            activation_readiness_deadline = v_deadline
        WHERE id = p_activation_id;
    ELSIF v_operation IN ('recover', 'resolve-conflict') THEN"""
    definition = _commit_function_definition(pg_conn)
    assert definition.count(seam) == 1
    if seam_shape == "missing":
        changed = definition.replace(
            seam,
            seam.replace(
                "WHERE id = p_activation_id;", "WHERE id = p_activation_id /* changed */;"
            ),
        )
    else:
        changed = definition.replace(seam, "/* " + seam + " */\n" + seam)
    pg_conn.execute(changed.encode())
    installed = _commit_function_definition(pg_conn)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="activation commit shape changed"),
        pg_conn.transaction(),
    ):
        _apply_version(pg_conn, "0204")
    assert _commit_function_definition(pg_conn) == installed
