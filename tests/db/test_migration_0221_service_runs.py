"""Migration 0221 keeps the changes that an older version recorded (#3989)."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from kdive.db import migrate
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import end_incarnation, hold_system, release_hold


def test_open_and_closed_changes_stay_as_they_were(
    pg_conn: psycopg.Connection, postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = [migration for migration in migrate.discover_migrations() if migration.version < "0221"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: older)
        migrate.apply_migrations(pg_conn)

    async def seed() -> None:
        async with await connect(postgres_url) as conn:
            for operation in ("provision", "teardown", "authorize_ssh_key", "install"):
                await hold_system(conn, await seed_system(conn), operation=operation)
            change, _worker = await hold_system(conn, await seed_system(conn))
            await release_hold(conn, change, result="partial")
            change, worker = await hold_system(conn, await seed_system(conn))
            await conn.execute(
                "UPDATE effects SET returned_at = now(), closed_at = now(), closed_by = 'worker', "
                "result = 'completed' WHERE id = %s",
                (change,),
            )
            await end_incarnation(conn, worker)

    asyncio.run(seed())
    before = pg_conn.execute("SELECT * FROM effects ORDER BY id").fetchall()
    proofs = "SELECT id, (effect_proofs(id)).* FROM effects ORDER BY id"
    proved = pg_conn.execute(proofs).fetchall()
    pg_conn.commit()

    assert migrate.apply_migrations(pg_conn)[0] == "0221"

    after = pg_conn.execute("SELECT * FROM effects ORDER BY id").fetchall()
    new = (None,) * 4  # the run, and the caller of 0233
    assert after == [(*row, *new) for row in before] and len(after) == 6
    assert pg_conn.execute(proofs).fetchall() == proved
