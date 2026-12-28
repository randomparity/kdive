"""A worker may only record and publish the core of its own capture (#3943, migration 0229)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kdive.domain.capacity.state import SystemState
from tests.reconciler.conftest import connect, seed_run, seed_system
from tests.support.effects import hold_system, release_hold

INSERT = (
    "INSERT INTO vmcore_capture_executions "
    "(id, run_id, job_id, job_attempt, method, raw_key, redacted_key, change_id, state, legacy) "
    "VALUES (%(id)s, %(run_id)s, %(job_id)s, %(job_attempt)s, %(method)s, %(raw_key)s, "
    "%(redacted_key)s, %(change_id)s, %(state)s, %(legacy)s)"
)
PUBLISH = (
    "UPDATE vmcore_capture_executions SET state = 'published', published_at = now(), "
    "captured_at = now(), raw_version_id = 'v1', redacted_version_id = 'v2' "
)


async def _begun_capture(conn: psycopg.AsyncConnection[Any]) -> dict[str, Any]:
    """Seed a running capture job with its open change; return the row that it may add."""
    system = await seed_system(conn, system_state=SystemState.CRASHED)
    run = await seed_run(conn, system)
    change, _worker = await hold_system(conn, system, operation="capture_vmcore")
    cursor = await conn.execute(
        "UPDATE jobs SET state = 'running', attempt = 1, "
        "lease_expires_at = now() + interval '5 minutes', payload = %s "
        "WHERE id = (SELECT job_id FROM effects WHERE id = %s) RETURNING id",
        (Jsonb({"run_id": str(run), "method": "host_dump"}), change),
    )
    job = await cursor.fetchone()
    assert job is not None
    return _row(run_id=run, job_id=job[0], change_id=change)


def _row(**values: Any) -> dict[str, Any]:
    execution = uuid4()
    return {
        "id": execution,
        "job_attempt": 1,
        "method": "host_dump",
        "raw_key": f"raw-{execution}",
        "redacted_key": f"redacted-{execution}",
        "state": "capturing",
        "legacy": False,
        **values,
    }


async def _state(conn: psycopg.AsyncConnection[Any], execution: UUID) -> str | None:
    cursor = await conn.execute(
        "SELECT state FROM vmcore_capture_executions WHERE id = %s", (execution,)
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]


def test_a_worker_records_and_publishes_its_capture_once(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            await connect(authority_role_dsns("kdive_worker")) as worker,
        ):
            row = await _begun_capture(conn)
            await worker.execute(INSERT, row)
            await worker.execute(PUBLISH + "WHERE id = %(id)s", row)
            assert await _state(conn, row["id"]) == "published"
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await worker.execute(PUBLISH + "WHERE id = %(id)s", row)

    asyncio.run(drive())


@pytest.mark.parametrize(
    "wrong",
    [
        {"change_id": None},
        {"job_attempt": 2},
        {"method": "kdump"},
        {"state": "retiring"},
        {"legacy": True},
        "another run",
        "another job",
        "closed change",
        "ended job",
    ],
    ids=str,
)
def test_a_worker_cannot_record_another_pair(
    migrated_url: str, authority_role_dsns: Callable[[str], str], wrong: dict[str, Any] | str
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            await connect(authority_role_dsns("kdive_worker")) as worker,
        ):
            row = await _begun_capture(conn)
            if isinstance(wrong, dict):
                row |= wrong
            elif wrong == "closed change":
                await release_hold(conn, row["change_id"])
            elif wrong == "ended job":
                await conn.execute(
                    "UPDATE jobs SET state = 'canceled' WHERE id = %s", (row["job_id"],)
                )
            else:
                other = await _begun_capture(conn)
                column = "run_id" if wrong == "another run" else "job_id"
                row[column] = other[column]
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await worker.execute(INSERT, row)
            assert await _state(conn, row["id"]) is None

    asyncio.run(drive())


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE vmcore_capture_executions SET state = 'retiring' ",
        "UPDATE vmcore_capture_executions SET raw_key = 'other' ",
        PUBLISH.replace("SET ", "SET raw_key = 'other', "),
        PUBLISH.replace("SET ", "SET change_id = NULL, "),
    ],
)
def test_a_worker_cannot_change_a_recorded_pair(
    migrated_url: str, authority_role_dsns: Callable[[str], str], change: str
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            await connect(authority_role_dsns("kdive_worker")) as worker,
        ):
            row = await _begun_capture(conn)
            await conn.execute(INSERT, row)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await worker.execute(change + "WHERE id = %(id)s", row)  # ty: ignore[invalid-argument-type]
            assert await _state(conn, row["id"]) == "capturing"

    asyncio.run(drive())


@pytest.mark.parametrize("role", ["kdive_server", "kdive_reconciler"])
def test_the_other_roles_retire_a_pair(
    migrated_url: str, authority_role_dsns: Callable[[str], str], role: str
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            await connect(authority_role_dsns(role)) as other,
        ):
            row = await _begun_capture(conn)
            await conn.execute(INSERT, row)
            await conn.execute(PUBLISH + "WHERE id = %(id)s", row)
            for change in (
                "state = 'retiring'",
                "retry_at = now()",
                "state = 'retired', raw_tombstone_version_id = 't', "
                "redacted_tombstone_version_id = 't'",
            ):
                await other.execute(
                    f"UPDATE vmcore_capture_executions SET {change} WHERE id = %(id)s",  # noqa: S608
                    row,
                )
            assert await _state(conn, row["id"]) == "retired"

    asyncio.run(drive())


def test_the_owner_imports_an_older_pair(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn, system_state=SystemState.CRASHED)
            run = await seed_run(conn, system)
            row = _row(run_id=run, job_id=None, job_attempt=None, change_id=None, legacy=True)
            await conn.execute(INSERT, row)
            assert await _state(conn, row["id"]) == "capturing"

    asyncio.run(drive())
