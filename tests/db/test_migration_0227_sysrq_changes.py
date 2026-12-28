"""Migration 0227 ends the SysRq commands that had begun before the upgrade (#3989)."""

from __future__ import annotations

import psycopg
import pytest

from kdive.db import migrate


@pytest.mark.parametrize(
    ("kind", "before", "attempt", "after"),
    [
        ("diagnostic_sysrq", "running", 1, "failed"),
        ("diagnostic_sysrq", "queued", 1, "failed"),
        ("diagnostic_sysrq", "queued", 0, "queued"),
        ("diagnostic_sysrq", "succeeded", 1, "succeeded"),
        ("diagnostic_sysrq", "canceled", 1, "canceled"),
        ("boot", "running", 1, "running"),
    ],
)
def test_existing_sysrq_jobs(
    pg_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    before: str,
    attempt: int,
    after: str,
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0227"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key) "
        "VALUES (%s, '{}', %s, %s, 3, '{}', 'job')",
        (kind, before, attempt),
    )
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0227"

    row = pg_conn.execute(
        "SELECT state, error_category, failure_context->>'failure_detail_reason' FROM jobs"
    ).fetchone()
    interrupted = (after, "infrastructure_failure", "sysrq_not_repeated")
    assert row == (interrupted if after != before else (before, None, None))
