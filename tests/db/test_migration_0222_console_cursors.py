"""Migration 0222 starts a new generation for Systems with parts from an older version (#3989)."""

from __future__ import annotations

import asyncio
from uuid import UUID

import psycopg
import pytest
from psycopg.sql import SQL, Identifier

from kdive.db import migrate
from tests.reconciler.conftest import connect, seed_system


def test_old_parts_and_queued_jobs_carry_over(
    pg_conn: psycopg.Connection, postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0222"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)

    async def seed() -> tuple[UUID, UUID]:
        async with await connect(postgres_url) as conn:
            local, remote = await seed_system(conn), await seed_system(conn)
            for system, name in (
                (local, "local/systems/{}/console-part-2-000001"),
                (local, "local/systems/{}/console-part-10-000000"),
                (local, "local/systems/{}/console-boot"),
                (remote, "remote-libvirt/systems/{}/console-part-0-000004"),
            ):
                await conn.execute(
                    "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                    "retention_class) VALUES ('systems', %s, %s, 'e', 'redacted', 'console')",
                    (system, name.format(system)),
                )
            await conn.execute(
                "INSERT INTO jobs (kind, payload, state, max_attempts, authorizing, dedup_key) "
                "VALUES ('console_rotate', jsonb_build_object('system_id', %s::text, 'boot_id', "
                "'x'), 'queued', 1, '{}', 'rotate')",
                (str(local),),
            )
            return local, remote

    local, _remote = asyncio.run(seed())
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0222"

    assert pg_conn.execute("SELECT * FROM console_cursors").fetchall() == [
        (local, 0, b"", 0, 10, "before-0222")
    ]
    assert pg_conn.execute("SELECT payload FROM jobs").fetchall() == [({"system_id": str(local)},)]


@pytest.mark.parametrize("role", ["kdive_server", "kdive_reconciler", "kdive_lifecycle_witness"])
def test_only_the_worker_may_read_the_held_back_text(migrated_url: str, role: str) -> None:
    with psycopg.connect(migrated_url) as conn:
        conn.execute(SQL("SET ROLE {}").format(Identifier(role)))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT held_back FROM console_cursors")
