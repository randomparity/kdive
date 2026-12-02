"""Real authority-role lifecycle operations shared by database migration tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.mcp.tools.lifecycle.systems.admin import teardown_system
from kdive.providers.system_authority.protocol import (
    AuthoritySystemJournalPhase,
    AuthoritySystemMutationRequestV1,
    AuthoritySystemObservationV1,
    AuthoritySystemPreactivationAbsentV1,
    AuthoritySystemTakeoverRequestV1,
    canonical_system_authority_bytes,
    make_authority_system_record,
    system_authority_digest,
)
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role
from tests.db.external_boot_authority_support import _RoleDsns

_CLAIM = "SELECT id FROM claim_worker_job(%s,%s,interval '1 minute',ARRAY['default'])"

_BOOTSTRAP_IDENTITY = "sha256:" + hashlib.sha256(b"ssh-ed25519 YWFhYQ== kdive-system").hexdigest()

_ADMIN = RequestContext("p", "discharge", ("proj",), {"proj": Role.ADMIN})

_CONTRIBUTOR = RequestContext("p", "discharge", ("proj",), {"proj": Role.CONTRIBUTOR})


def _advance(
    authority: psycopg.Connection,
    worker: str,
    request: AuthoritySystemTakeoverRequestV1 | AuthoritySystemMutationRequestV1,
    head: tuple[int, str],
    phase: AuthoritySystemJournalPhase,
    *,
    receipt: bytes | None = None,
    observation: AuthoritySystemObservationV1 | None = None,
    outcome: str | None = None,
) -> tuple[int, str]:
    sequence, digest = head
    record = make_authority_system_record(
        request,
        sequence=sequence + 1,
        previous_digest=digest,
        phase=phase,
        observation=observation,
        outcome=outcome,
    )
    row = authority.execute(
        "SELECT * FROM advance_authority_system_journal_head(%s,%s,%s,%s,%s,%s,%s)",
        (
            worker,
            request.authority_id,
            request.generation,
            sequence,
            digest,
            Jsonb(record.model_dump(mode="json", by_alias=True)),
            receipt,
        ),
    ).fetchone()
    assert row is not None and row[0] == "advanced", row
    return int(row[1]), str(row[2])


def _take_over(
    role_dsns: _RoleDsns,
    case: dict[str, Any],
    job_id: UUID,
    job_attempt: int,
    marker: dict[str, Any],
    head: tuple[int, str],
) -> tuple[AuthoritySystemTakeoverRequestV1, tuple[int, str]]:
    """Allocate, journal and acknowledge one genuine authority attempt for a claimed job."""
    request_id = uuid4()
    with psycopg.connect(role_dsns("kdive_worker"), autocommit=True) as worker:
        allocated = worker.execute(
            "SELECT * FROM allocate_authority_system_attempt(%s,%s,%s,%s)",
            (case["credential"], job_id, job_attempt, request_id),
        ).fetchone()
    assert allocated is not None and allocated[0] == "allocated", allocated
    request = AuthoritySystemTakeoverRequestV1.model_validate_json(
        json.dumps(
            {
                **marker,
                "schema": "authority-system-attempt-v1",
                "authority_id": allocated[1],
                "generation": allocated[2],
                "attempt_id": request_id,
                "operation_digest": allocated[3],
                "bootstrap_identity": _BOOTSTRAP_IDENTITY,
            },
            default=str,
        )
    )
    with psycopg.connect(role_dsns("kdive_provider_authority"), autocommit=True) as authority:
        head = _advance(
            authority,
            case["worker"],
            request,
            head,
            AuthoritySystemJournalPhase.WATERMARK_INSTALLED,
        )
        head = _advance(
            authority,
            case["worker"],
            request,
            head,
            AuthoritySystemJournalPhase.TAKEOVER_ACKNOWLEDGED,
        )
    with psycopg.connect(role_dsns("kdive_worker"), autocommit=True) as worker:
        ack = worker.execute(
            "SELECT * FROM acknowledge_authority_system_attempt(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                case["credential"],
                job_id,
                job_attempt,
                request.authority_id,
                request.generation,
                request_id,
                head[0],
                head[1],
                "sha256:" + "d" * 64,
            ),
        ).fetchone()
    assert ack is not None and ack[0] == "acknowledged", ack
    return request, head


def _queue_teardown(pool_dsn: str, system_id: UUID) -> None:
    async def run() -> None:
        async with AsyncConnectionPool(pool_dsn, min_size=1, max_size=1, open=False) as pool:
            response = await teardown_system(pool, _ADMIN, str(system_id))
        assert response.status == "queued", response

    asyncio.run(run())


def _publish_absence(
    migrated_url: str, role_dsns: _RoleDsns, case: dict[str, Any]
) -> dict[str, Any]:
    """Run the supported teardown through a genuine preactivation-absence receipt."""
    _queue_teardown(role_dsns("kdive_server"), case["system_id"])
    with psycopg.connect(role_dsns("kdive_worker"), autocommit=True) as worker:
        claimed = worker.execute(_CLAIM, (case["worker"], case["credential"])).fetchone()
    with psycopg.connect(migrated_url) as admin:
        teardown = admin.execute(
            "SELECT id,attempt,payload->'authority_system_v1' FROM jobs WHERE dedup_key=%s",
            (f"{case['system_id']}:teardown",),
        ).fetchone()
    assert teardown is not None and claimed == (teardown[0],)
    request, head = _take_over(role_dsns, case, teardown[0], teardown[1], teardown[2], case["head"])
    mutation = AuthoritySystemMutationRequestV1.model_validate(
        request.model_dump(mode="python", by_alias=True)
    )
    proof = AuthoritySystemPreactivationAbsentV1.model_validate(
        {
            **mutation.model_dump(mode="python", by_alias=True, exclude={"schema_"}),
            "disposition": "preactivation-absent",
            "intent_identity": "sha256:" + "f" * 64,
            "domain_absent": True,
            "root_storage_absent": True,
            "baseline_absent": True,
            "private_intent_absent": True,
            "quarantine_retained": False,
            "completed_at": datetime(2026, 10, 12, tzinfo=UTC),
        }
    )
    receipt = canonical_system_authority_bytes(proof)
    with psycopg.connect(role_dsns("kdive_provider_authority"), autocommit=True) as authority:
        head = _advance(
            authority, case["worker"], mutation, head, AuthoritySystemJournalPhase.ADMITTED
        )
        head = _advance(
            authority,
            case["worker"],
            mutation,
            head,
            AuthoritySystemJournalPhase.TERMINAL,
            receipt=receipt,
            observation=AuthoritySystemObservationV1(
                category="absent", composite_state=system_authority_digest(proof)
            ),
            outcome="preactivation-absent",
        )
    return {
        "job_id": teardown[0],
        "job_attempt": teardown[1],
        "request": request,
        "head": head,
        "receipt": receipt,
        "receipt_digest": system_authority_digest(proof),
    }


def _finalize_by_worker(role_dsns: _RoleDsns, case: dict[str, Any], absence: dict[str, Any]):
    with psycopg.connect(role_dsns("kdive_worker"), autocommit=True) as worker:
        return worker.execute(
            "SELECT * FROM finalize_authority_system_attempt(%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                case["credential"],
                absence["job_id"],
                absence["job_attempt"],
                absence["request"].authority_id,
                absence["request"].generation,
                absence["head"][0],
                absence["head"][1],
                absence["receipt"],
            ),
        ).fetchone()


def _release(server_dsn: str, allocation_id: object, ctx: RequestContext = _CONTRIBUTOR) -> Any:
    async def run() -> Any:
        async with AsyncConnectionPool(server_dsn, min_size=1, max_size=1, open=False) as pool:
            return await release_allocation(pool, ctx, str(allocation_id))

    return asyncio.run(run())
