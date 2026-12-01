"""Real PostgreSQL role calls for the late provision quarantine and takeover (#3796)."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kdive.providers.system_authority.protocol import (
    GENESIS_DIGEST,
    AuthoritySystemObservationV1,
    AuthoritySystemRetainedQuarantineV1,
    AuthoritySystemTakeoverRequestV1,
    canonical_system_authority_bytes,
    make_authority_system_record,
)
from kdive.providers.system_authority.protocol import (
    AuthoritySystemJournalPhase as Phase,
)
from tests.db.authority_system_support import _seed_direct_authority_case
from tests.db.external_boot_authority_support import _apply_through, _apply_version, _RoleDsns
from tests.db.test_migration_0171_authority_system_discharge import (
    _advance,
    _finalize_by_worker,
    _publish_absence,
    _queue_teardown,
    _release,
    _take_over,
)

_PHASES = (Phase.WATERMARK_INSTALLED, Phase.TAKEOVER_SUPERSEDED, Phase.TAKEOVER_ACKNOWLEDGED)
_REPAIR = "SELECT repair_terminal_authority_system_attempts(20)"
_RESOLVE = "SELECT authority_id FROM resolve_allocating_authority_system_attempt(%s,%s,%s)"


def _allocate_successor(
    admin: psycopg.Connection,
    roles: _RoleDsns,
    case: dict[str, Any],
    predecessor: AuthoritySystemTakeoverRequestV1,
    attempt: int,
) -> AuthoritySystemTakeoverRequestV1:
    admin.execute(
        "UPDATE jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=%s", (case["job_id"],)
    )
    admin.commit()
    with psycopg.connect(roles("kdive_worker"), autocommit=True) as worker:
        claim = worker.execute(
            "SELECT id, attempt FROM claim_worker_job(%s,%s,interval '5 minutes',ARRAY['default'])",
            (case["worker"], case["credential"]),
        ).fetchone()
        assert claim == (case["job_id"], attempt)
        request_id = uuid4()
        allocated = worker.execute(
            "SELECT * FROM allocate_authority_system_attempt(%s,%s,%s,%s)",
            (case["credential"], case["job_id"], attempt, request_id),
        ).fetchone()
    assert allocated is not None and allocated[:1] == ("allocated",)
    return AuthoritySystemTakeoverRequestV1.model_validate_json(
        json.dumps(
            {
                **predecessor.model_dump(mode="json", by_alias=True),
                "authority_id": str(allocated[1]),
                "generation": allocated[2],
                "operation_digest": allocated[3],
                "attempt_id": str(request_id),
            }
        )
    )


def _late_receipt(
    admin: psycopg.Connection, roles: _RoleDsns, *, mismatch: str = ""
) -> tuple[dict[str, Any], AuthoritySystemTakeoverRequestV1, tuple[int, str]]:
    case: dict[str, Any] = _seed_direct_authority_case(
        admin, operation="provision", ownership_state="provisioning"
    )
    marker = case["marker"]
    marker["operation_identity"] += ' , : "é\\'
    admin.execute(
        "UPDATE jobs SET payload=%s WHERE id=%s",
        (Jsonb({"authority_system_v1": marker}), case["job_id"]),
    )
    admin.commit()
    predecessor, head = _take_over(roles, case, case["job_id"], 1, marker, (0, GENESIS_DIGEST))
    successor = _allocate_successor(admin, roles, case, predecessor, 2)
    if mismatch == "skipped-generation":
        successor = _allocate_successor(admin, roles, case, predecessor, 3)
    proof = AuthoritySystemRetainedQuarantineV1.model_validate(
        {
            **predecessor.model_dump(by_alias=True, exclude={"schema_"}),
            "operation_identity": "unrelated"
            if mismatch == "receipt-binding"
            else predecessor.operation_identity,
            "disposition": "retained-quarantine",
            "observation_digest": "sha256:" + "a" * 64,
        }
    )
    receipt = canonical_system_authority_bytes(proof)
    if mismatch == "noncanonical-receipt":
        receipt += b" "
    elif mismatch == "fractional-generation":
        receipt = receipt.replace(b'"generation":1,', b'"generation":1.0,')
    digest = hashlib.sha256(b"kdive-authority-system-proof-v1\x00" + receipt).hexdigest()
    obs = AuthoritySystemObservationV1(category="partial", composite_state="sha256:" + digest)
    with psycopg.connect(roles("kdive_provider_authority"), autocommit=True) as authority:
        for phase in (Phase.ADMITTED, Phase.MUTATION_STARTED, Phase.PROVIDER_RETURNED):
            head = _advance(authority, case["worker"], predecessor, head, phase)
        head = _advance(
            authority, case["worker"], predecessor, head, Phase.OBSERVED, observation=obs
        )
        head = _advance(
            authority,
            case["worker"],
            predecessor,
            head,
            Phase.TERMINAL,
            observation=obs,
            receipt=receipt,
            outcome="retained-quarantine",
        )
    assert head[0] == 7
    return case, successor, head


def test_preallocated_successor_cannot_pass_terminal_receipt(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    with psycopg.connect(migrated_url) as admin:
        case, candidate, head = _late_receipt(admin, authority_role_dsns)
    args = (case["worker"], candidate.authority_id, candidate.generation)
    record = make_authority_system_record(
        candidate, sequence=8, previous_digest=head[1], phase=Phase.WATERMARK_INSTALLED
    )
    with psycopg.connect(authority_role_dsns("kdive_provider_authority")) as authority:
        resolved = authority.execute(_RESOLVE, args).fetchone()
        advanced = authority.execute(
            "SELECT status FROM advance_authority_system_journal_head(%s,%s,%s,%s,%s,%s,NULL)",
            (*args, *head, Jsonb(record.model_dump(mode="json", by_alias=True))),
        ).fetchone()
    assert (resolved, advanced) == (None, ("superseded",))


def _exhaust_teardown(admin: psycopg.Connection, roles: _RoleDsns, case: dict[str, Any]) -> None:
    _queue_teardown(roles("kdive_server"), case["system_id"])
    with psycopg.connect(roles("kdive_worker"), autocommit=True) as worker:
        for attempt in (1, 2, 3):
            claimed = worker.execute(
                "SELECT id,attempt,kind FROM claim_worker_job(%s,%s,interval '5 minutes',"
                "ARRAY['default'])",
                (case["worker"], case["credential"]),
            ).fetchone()
            assert claimed is not None and claimed[1:] == (attempt, "teardown")
            assert worker.execute(
                "SELECT status FROM allocate_authority_system_attempt(%s,%s,%s,%s)",
                (case["credential"], claimed[0], attempt, uuid4()),
            ).fetchone() == ("busy",)
            admin.execute(
                "UPDATE jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=%s",
                (claimed[0],),
            )
    admin.execute(
        "UPDATE jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=%s", (case["job_id"],)
    )


def _evidence(admin: psycopg.Connection, system_id: object) -> tuple[Any, ...]:
    row = admin.execute(
        "SELECT o.journal_record,o.journal_sequence,o.journal_digest,a.receipt_bytes,"
        "a.receipt_digest,a.terminal_head_digest,a.terminal_head_sequence,a.receipt_at "
        "FROM authority_system_ownership o JOIN authority_system_attempts a "
        "ON a.id=o.current_attempt_id WHERE o.system_id=%s",
        (system_id,),
    ).fetchone()
    assert row is not None
    return row


def test_legacy_chain_repairs_before_normal_absence_and_release(
    pg_conn: psycopg.Connection, postgres_url: str, authority_role_logins: dict[str, str]
) -> None:
    _apply_through(pg_conn, "0206")
    roles = _RoleDsns(dict(pg_conn.info.get_parameters()), authority_role_logins)
    case, candidate, head = _late_receipt(pg_conn, roles)
    with psycopg.connect(roles("kdive_provider_authority"), autocommit=True) as authority:
        for phase in _PHASES:
            head = _advance(authority, case["worker"], candidate, head, phase)
    assert head[0] == 10
    _exhaust_teardown(pg_conn, roles, case)
    evidence = _evidence(pg_conn, case["system_id"])
    with psycopg.connect(roles("kdive_reconciler"), autocommit=True) as reconciler:
        assert reconciler.execute(_REPAIR).fetchone() == (0,)
        _apply_version(pg_conn, "0207")
        assert reconciler.execute(_REPAIR).fetchone() == (1,)
        provision_state = (
            "SELECT a.state, j.state, a.consumed_at FROM authority_system_attempts AS a "
            "JOIN jobs AS j ON j.id=a.job_id WHERE a.system_id=%s AND a.job_id=%s "
            "AND a.generation=1"
        )
        provision_key = (case["system_id"], case["job_id"])
        repaired = pg_conn.execute(provision_state, provision_key).fetchone()
        assert repaired is not None
        assert repaired[:2] == ("superseded", "canceled")
        assert repaired[2] is not None
        assert reconciler.execute(_REPAIR).fetchone() == (0,)
        assert pg_conn.execute(provision_state, provision_key).fetchone() == repaired
    assert _evidence(pg_conn, case["system_id"]) == evidence
    assert _release(roles("kdive_server"), case["allocation_id"]).status == "error"
    case["head"] = head
    absence = _publish_absence(postgres_url, roles, case)
    assert _finalize_by_worker(roles, case, absence) == ("applied", "succeeded", "torn_down")
    assert _release(roles("kdive_server"), case["allocation_id"]).status == "released"


@pytest.mark.parametrize("prefix_length", [1, 2])
def test_upgrade_refuses_partial_confirmed_takeover(
    pg_conn: psycopg.Connection, authority_role_logins: dict[str, str], prefix_length: int
) -> None:
    _apply_through(pg_conn, "0206")
    roles = _RoleDsns(dict(pg_conn.info.get_parameters()), authority_role_logins)
    case, candidate, head = _late_receipt(pg_conn, roles)
    with psycopg.connect(roles("kdive_provider_authority"), autocommit=True) as authority:
        for phase in _PHASES[:prefix_length]:
            head = _advance(authority, case["worker"], candidate, head, phase)
    evidence = _evidence(pg_conn, case["system_id"])
    with pytest.raises(psycopg.errors.RaiseException, match="partial confirmed authority takeover"):
        _apply_version(pg_conn, "0207")
    assert _evidence(pg_conn, case["system_id"]) == evidence


@pytest.mark.parametrize(
    "mismatch",
    [
        "alternate-suffix",
        "receipt-binding",
        "no-teardown",
        "skipped-generation",
        "noncanonical-receipt",
        "fractional-generation",
    ],
)
def test_repair_refuses_unrelated_evidence(
    pg_conn: psycopg.Connection, authority_role_logins: dict[str, str], mismatch: str
) -> None:
    _apply_through(pg_conn, "0206")
    roles = _RoleDsns(dict(pg_conn.info.get_parameters()), authority_role_logins)
    case, candidate, head = _late_receipt(pg_conn, roles, mismatch=mismatch)
    middle = (
        Phase.WATERMARK_INSTALLED if mismatch == "alternate-suffix" else Phase.TAKEOVER_SUPERSEDED
    )
    with psycopg.connect(roles("kdive_provider_authority"), autocommit=True) as authority:
        for phase in (_PHASES[0], middle, _PHASES[-1]):
            head = _advance(authority, case["worker"], candidate, head, phase)
    if mismatch != "no-teardown":
        _queue_teardown(roles("kdive_server"), case["system_id"])
    pg_conn.execute(
        "UPDATE jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=%s", (case["job_id"],)
    )
    evidence = _evidence(pg_conn, case["system_id"])
    _apply_version(pg_conn, "0207")
    with psycopg.connect(roles("kdive_reconciler")) as reconciler:
        assert reconciler.execute(_REPAIR).fetchone() == (0,)
    assert _evidence(pg_conn, case["system_id"]) == evidence
    states = pg_conn.execute(
        "SELECT state,consumed_at FROM authority_system_attempts WHERE system_id=%s "
        "ORDER BY generation",
        (case["system_id"],),
    ).fetchall()
    obsolete = [("superseded", None)] if mismatch == "skipped-generation" else []
    assert states == [("terminal", None), *obsolete, ("allocating", None)]


@pytest.mark.parametrize(
    "function",
    [
        "authority_system_canonical_scalar_object(jsonb)",
        "authority_system_quarantine_takeover_matches(authority_system_ownership,authority_system_attempts)",
    ],
)
def test_runtime_roles_cannot_execute_private_proof_functions(
    migrated_url: str, function: str
) -> None:
    with psycopg.connect(migrated_url) as admin:
        executable = admin.execute(
            "SELECT rolname FROM pg_roles WHERE starts_with(rolname,'kdive_') AND "
            "has_function_privilege(oid,%s,'EXECUTE')",
            (function,),
        ).fetchall()
    assert executable == []
