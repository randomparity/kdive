"""Migration 0226 ends the crash jobs that had begun, and calls no System crashed (#3989)."""

from __future__ import annotations

import psycopg
import pytest

from kdive.db import migrate


@pytest.mark.parametrize(
    ("kind", "before", "attempt", "after"),
    [
        ("force_crash", "running", 1, "failed"),
        ("force_crash", "queued", 1, "failed"),
        ("force_crash", "queued", 0, "queued"),
        ("force_crash", "succeeded", 1, "succeeded"),
        ("teardown", "running", 1, "running"),
    ],
)
def test_existing_crash_jobs(
    pg_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    before: str,
    attempt: int,
    after: str,
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0226"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key) "
        "VALUES (%s, '{}', %s, %s, 3, '{}', 'job')",
        (kind, before, attempt),
    )
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0226"

    row = pg_conn.execute(
        "SELECT state, error_category, failure_context->>'failure_detail_reason', "
        "(SELECT count(*) FROM guest_crashes) FROM jobs"
    ).fetchone()
    interrupted = (after, "infrastructure_failure", "crash_not_repeated", 0)
    assert row == (interrupted if after != before else (before, None, None, 0))
