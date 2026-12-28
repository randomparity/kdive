"""Migration 0228 ends the captures that had begun (#3943)."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from kdive.db import migrate
from kdive.domain.capacity.state import SystemState
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import save_crash_request


@pytest.mark.parametrize(
    ("kind", "before", "attempt", "after"),
    [
        ("capture_vmcore", "running", 1, "failed"),
        ("capture_vmcore", "queued", 1, "failed"),
        ("capture_vmcore", "queued", 0, "queued"),
        ("capture_vmcore", "succeeded", 1, "succeeded"),
        ("capture_vmcore", "canceled", 1, "canceled"),
        ("teardown", "running", 1, "running"),
    ],
)
def test_existing_capture_jobs(
    pg_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    before: str,
    attempt: int,
    after: str,
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0228"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key) "
        "VALUES (%s, '{}', %s, %s, 3, '{}', 'job')",
        (kind, before, attempt),
    )
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0228"

    row = pg_conn.execute(
        "SELECT state, error_category, failure_context->>'failure_detail_reason' FROM jobs"
    ).fetchone()
    interrupted = (after, "infrastructure_failure", "capture_not_repeated")
    assert row == (interrupted if after != before else (before, None, None))


def test_a_system_has_one_seen_crash(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn, system_state=SystemState.CRASHING)
            await save_crash_request(conn, system, "first")
            await save_crash_request(conn, system, "second")
            with pytest.raises(psycopg.errors.UniqueViolation):
                await conn.execute("UPDATE guest_crashes SET seen_at = now()")

    asyncio.run(drive())
