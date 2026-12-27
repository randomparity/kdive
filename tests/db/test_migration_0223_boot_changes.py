"""Migration 0223 moves a running boot from its step to its recorded change (#3942)."""

from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest

from kdive.db import migrate


@pytest.mark.parametrize(("before", "kept"), [("running", False), ("succeeded", True)])
def test_existing_boot_steps(
    pg_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, before: str, kept: bool
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0223"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    investigation, run = uuid4(), uuid4()
    pg_conn.execute(
        "INSERT INTO investigations (id, principal, project, title, state) "
        "VALUES (%s, 'p', 'proj', 't', 'active')",
        (investigation,),
    )
    pg_conn.execute(
        "INSERT INTO runs (id, investigation_id, target_kind, state, build_profile, principal, "
        "project) VALUES (%s, %s, 'local-libvirt', 'succeeded', '{}', 'p', 'proj')",
        (run, investigation),
    )
    steps = {("install", "succeeded"), ("boot", before)}
    for step, state in steps:
        pg_conn.execute(
            "INSERT INTO run_steps (run_id, step, state) VALUES (%s, %s, %s)", (run, step, state)
        )
    logged: list[str | None] = []
    pg_conn.add_notice_handler(lambda notice: logged.append(notice.message_primary))
    pg_conn.execute("SET client_min_messages = log")
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0223"

    left = set(pg_conn.execute("SELECT step, state FROM run_steps").fetchall())
    assert left == (steps if kept else {("install", "succeeded")})
    removed = 0 if kept else 1
    assert f"migration 0223 removed {removed} boot steps that were marked as running" in logged
