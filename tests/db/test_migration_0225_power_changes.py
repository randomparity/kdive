"""Migration 0225 ends the cycles and resets that an upgrade interrupted (#3989)."""

from __future__ import annotations

import psycopg
import pytest

from kdive.db import migrate


@pytest.mark.parametrize(
    ("action", "before", "after"),
    [
        ("cycle", "running", "failed"),
        ("reset", "running", "failed"),
        ("reset", "queued", "queued"),
        ("reset", "succeeded", "succeeded"),
        ("on", "running", "running"),
        ("off", "running", "running"),
        ("resume", "running", "running"),
    ],
)
def test_existing_power_jobs(
    pg_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    before: str,
    after: str,
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0225"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key) "
        "VALUES ('power', jsonb_build_object('action', %s::text), %s, 1, 3, '{}', 'power')",
        (action, before),
    )
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0225"

    row = pg_conn.execute(
        "SELECT state, error_category, failure_context->>'failure_detail_reason' FROM jobs"
    ).fetchone()
    interrupted = (after, "infrastructure_failure", "power_not_repeated")
    assert row == (interrupted if after != before else (before, None, None))
