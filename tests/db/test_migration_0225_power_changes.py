"""Migration 0225 ends the cycles and resets that had begun before the upgrade (#3989)."""

from __future__ import annotations

import psycopg
import pytest

from kdive.db import migrate


@pytest.mark.parametrize(
    ("action", "before", "attempt", "after"),
    [
        ("cycle", "running", 1, "failed"),
        ("reset", "running", 1, "failed"),
        ("cycle", "queued", 1, "failed"),
        ("reset", "queued", 1, "failed"),
        ("reset", "queued", 0, "queued"),
        ("reset", "succeeded", 1, "succeeded"),
        ("on", "running", 1, "running"),
        ("off", "queued", 1, "queued"),
        ("resume", "running", 1, "running"),
    ],
)
def test_existing_power_jobs(
    pg_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    before: str,
    attempt: int,
    after: str,
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0225"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key) "
        "VALUES ('power', jsonb_build_object('action', %s::text), %s, %s, 3, '{}', 'power')",
        (action, before, attempt),
    )
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0225"

    row = pg_conn.execute(
        "SELECT state, error_category, failure_context->>'failure_detail_reason' FROM jobs"
    ).fetchone()
    interrupted = (after, "infrastructure_failure", "power_not_repeated")
    assert row == (interrupted if after != before else (before, None, None))
