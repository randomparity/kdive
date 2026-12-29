"""A worker may only record and publish the core of its own capture (#3943, 0229 and 0231)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.db import migrate
from kdive.domain.capacity.state import SystemState
from kdive.domain.capture import CaptureMethod
from tests.reconciler.conftest import connect, seed_run, seed_system
from tests.support.effects import hold_system, release_hold

INSERT = (
    "INSERT INTO vmcore_capture_executions "
    "(id, run_id, job_id, job_attempt, method, raw_key, redacted_key, change_id, state, legacy, "
    "retry_at, raw_sha256, redacted_sha256) "
    "VALUES (%(id)s, %(run_id)s, %(job_id)s, %(job_attempt)s, %(method)s, %(raw_key)s, "
    "%(redacted_key)s, %(change_id)s, %(state)s, %(legacy)s, %(retry_at)s, "
    "%(raw_sha256)s, %(redacted_sha256)s)"
)
PUBLISH = (
    "UPDATE vmcore_capture_executions SET state = 'published', published_at = now(), "
    "captured_at = now(), raw_version_id = 'v1', redacted_version_id = 'v2', "
    "raw_sha256 = 'd1', redacted_sha256 = 'd2' "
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
    row: dict[str, Any] = {
        "id": uuid4(),
        "job_attempt": 1,
        "method": "host_dump",
        "state": "capturing",
        "legacy": False,
        "retry_at": None,
        "raw_sha256": None,
        "redacted_sha256": None,
        **values,
    }
    raw, redacted = vmcore_keys("local", row["run_id"], CaptureMethod(row["method"]), row["id"])
    return {"raw_key": raw, "redacted_key": redacted, **row}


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
            await release_hold(conn, row["change_id"], result="completed")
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
        {"retry_at": "now"},
        {"raw_sha256": "early"},
        {"redacted_sha256": "early"},
        {"raw_key": "local/runs/other/raw", "redacted_key": "local/runs/other/raw-redacted"},
        {"redacted_key": "local/runs/other/vmcore-redacted"},
        "another run",
        "another job",
        "closed change",
        "ended job",
        "earlier claim",
        "another change",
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
                keep = {"id", "run_id", "job_id", "change_id"}
                row = _row(**{key: row[key] for key in keep} | wrong)
            elif wrong == "closed change":
                await release_hold(conn, row["change_id"])
            elif wrong == "ended job":
                await conn.execute(
                    "UPDATE jobs SET state = 'canceled' WHERE id = %s", (row["job_id"],)
                )
            elif wrong == "earlier claim":
                await conn.execute("UPDATE jobs SET claim_number = claim_number + 1")
            elif wrong == "another change":
                await conn.execute("UPDATE effects SET operation = 'boot'")
            else:
                other = await _begun_capture(conn)
                column = "run_id" if wrong == "another run" else "job_id"
                ids = {key: row[key] for key in ("run_id", "job_id", "change_id")}
                row = _row(**ids | {column: other[column]})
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
        PUBLISH.replace("raw_sha256 = 'd1'", "raw_sha256 = NULL"),
        PUBLISH.replace("redacted_sha256 = 'd2'", "redacted_sha256 = NULL"),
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
            await release_hold(conn, row["change_id"], result="completed")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await worker.execute(change + "WHERE id = %(id)s", row)  # ty: ignore[invalid-argument-type]
            assert await _state(conn, row["id"]) == "capturing"

    asyncio.run(drive())


@pytest.mark.parametrize("left", ["open", "partial", "ended job"])
def test_a_worker_cannot_publish_what_a_capture_left_behind(
    migrated_url: str, authority_role_dsns: Callable[[str], str], left: str
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            await connect(authority_role_dsns("kdive_worker")) as worker,
        ):
            row = await _begun_capture(conn)
            await worker.execute(INSERT, row)
            if left != "open":
                result = "partial" if left == "partial" else "completed"
                await release_hold(conn, row["change_id"], result=result)
            if left == "ended job":
                await conn.execute("UPDATE jobs SET state = 'failed'")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await worker.execute(PUBLISH + "WHERE id = %(id)s", row)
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
    """The owner is no superuser, and is a member of both roles because it created them."""

    async def drive() -> None:
        owner = f"owner_{uuid4().hex}"
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn, system_state=SystemState.CRASHED)
            run = await seed_run(conn, system)
            row = _row(run_id=run, job_id=None, job_attempt=None, change_id=None, legacy=True)
            await conn.execute(
                sql.SQL("CREATE ROLE {} IN ROLE kdive_worker, kdive_reconciler").format(
                    sql.Identifier(owner)
                )
            )
            try:
                await conn.execute(
                    sql.SQL("SET SESSION AUTHORIZATION {}").format(sql.Identifier(owner))
                )
                await conn.execute(INSERT, row)
                await conn.execute("RESET SESSION AUTHORIZATION")
                assert await _state(conn, row["id"]) == "capturing"
            finally:
                await conn.execute("RESET SESSION AUTHORIZATION")
                await conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(owner)))

    asyncio.run(drive())


def test_an_upgrade_to_0231_keeps_cores_and_a_running_capture(
    pg_conn: psycopg.Connection[Any], postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = [found for found in migrate.discover_migrations() if found.version < "0231"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    insert = INSERT.replace(", raw_sha256, redacted_sha256", "")
    insert = insert.replace(", %(raw_sha256)s, %(redacted_sha256)s", "")
    publish = PUBLISH.replace(", raw_sha256 = 'd1', redacted_sha256 = 'd2'", "")
    assert "sha256" not in insert + publish

    async def seed() -> tuple[dict[str, Any], dict[str, Any]]:
        async with await connect(postgres_url) as conn:
            published, running = await _begun_capture(conn), await _begun_capture(conn)
            for row in (published, running):
                await conn.execute(insert, row)
            await conn.execute(publish + "WHERE id = %(id)s", published)
            await release_hold(conn, running["change_id"], result="completed")
        return published, running

    published, running = asyncio.run(seed())
    assert "0231" in migrate.apply_migrations(pg_conn)

    async def go_on() -> None:
        async with await connect(postgres_url) as conn:
            await conn.execute("SET SESSION AUTHORIZATION kdive_worker")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await conn.execute(publish + "WHERE id = %(id)s", running)
            await conn.execute(PUBLISH + "WHERE id = %(id)s", running)
            await conn.execute("SET SESSION AUTHORIZATION kdive_reconciler")
            await conn.execute(
                "UPDATE vmcore_capture_executions SET state = 'retiring' WHERE id = %(id)s",
                published,
            )
            cursor = await conn.execute(
                "SELECT id, state, raw_sha256, redacted_sha256 FROM vmcore_capture_executions"
            )
            assert set(await cursor.fetchall()) == {
                (published["id"], "retiring", None, None),
                (running["id"], "published", "d1", "d2"),
            }

    asyncio.run(go_on())
