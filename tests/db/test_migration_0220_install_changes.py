"""Migration 0220 moves a running install from its step to its recorded change (#3942)."""

from __future__ import annotations

import hashlib
from uuid import uuid4

import psycopg
import pytest

from kdive.db import migrate

_STEPS = {("build", "succeeded"), ("boot", "running")}


def _seed_run(conn: psycopg.Connection, install: str) -> None:
    """Seed a Run with a build that an install of an older version keeps."""
    investigation, generation, run, job, holder = (uuid4() for _ in range(5))
    digest = "d" * 64
    conn.execute(
        "INSERT INTO investigations (id, principal, project, title, state) "
        "VALUES (%s, 'p', 'proj', 't', 'active')",
        (investigation,),
    )
    conn.execute(
        "INSERT INTO investigation_builds (investigation_id, generation, build_ref, "
        "content_digest, canonical_document, build_result, artifacts, target_kind, build_profile, "
        "expires_at) VALUES (%s, %s, %s, %s, '{}', '{}', '{}', 'local-libvirt', '{}', now())",
        (investigation, generation, f"{digest}.{generation}", digest),
    )
    conn.execute(
        "INSERT INTO runs (id, investigation_id, target_kind, state, build_profile, principal, "
        "project) VALUES (%s, %s, 'local-libvirt', 'succeeded', '{}', 'p', 'proj')",
        (run, investigation),
    )
    for step, state in (*_STEPS, ("install", install)):
        conn.execute(
            "INSERT INTO run_steps (run_id, step, state) VALUES (%s, %s, %s)", (run, step, state)
        )
    conn.execute(
        "INSERT INTO jobs (id, kind, state, max_attempts, payload, authorizing, dedup_key) "
        "VALUES (%s, 'install', 'queued', 3, '{}', '{}', %s)",
        (job, str(job)),
    )
    conn.execute(
        "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
        "fence_protocol, credential_hash) VALUES (%s, 'docker', '{}', 4, %s)",
        (str(holder), hashlib.sha256(holder.bytes).digest()),
    )
    conn.execute(
        "INSERT INTO investigation_build_uses (use_id, investigation_id, generation, job_id, "
        "attempt, holder_worker_id, lease_expires_at) VALUES (%s, %s, %s, %s, 1, %s, now())",
        (uuid4(), investigation, generation, job, str(holder)),
    )


@pytest.mark.parametrize(("before", "kept"), [("running", False), ("succeeded", True)])
def test_existing_rows(
    pg_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, before: str, kept: bool
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0220"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)
    _seed_run(pg_conn, before)
    logged: list[str | None] = []
    pg_conn.add_notice_handler(lambda notice: logged.append(notice.message_primary))
    pg_conn.execute("SET client_min_messages = log")
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0220"

    steps = set(pg_conn.execute("SELECT step, state FROM run_steps").fetchall())
    assert steps == _STEPS | ({("install", before)} if kept else set())
    removed = 0 if kept else 1
    assert f"migration 0220 removed {removed} install steps that were marked as running" in logged
    uses = pg_conn.execute("SELECT count(*) FROM investigation_build_uses").fetchone()
    assert uses == (1,), "a build that an older worker may still read lost its protection"
    # A worker of an older version cannot start an install from a reusable build any more.
    assert pg_conn.execute(
        "SELECT to_regproc('public.acquire_investigation_build_use'), "
        "to_regproc('public.release_investigation_build_use')"
    ).fetchone() == (None, None)
