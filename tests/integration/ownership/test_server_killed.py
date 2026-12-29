"""A server is killed around the commit of a request, and the client asks again (#3945).

A trigger stops the server in the last write of its transaction, or in the ``COMMIT`` itself. Then
nothing may be left of the request in the first case, and all of it in the second, but the client
was told neither. It repeats the request with the same key.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import LiteralString
from uuid import UUID

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.mcp.responses import ToolResponse
from tests.db_waits import wait_until_any_backend_waiting
from tests.integration.conftest import open_pool
from tests.integration.ownership.converted import _resolver, kill_service
from tests.integration.ownership.metered import Dsns, empty_host, provision, request
from tests.integration.ownership.workers import SPAWN

_KEY = "the-same-request"
COMMITTED = pytest.mark.parametrize("committed", [False, True], ids=["in-a-write", "in-the-commit"])
type _Ask = Callable[[AsyncConnectionPool, str], Awaitable[ToolResponse]]


async def _ask_for_allocation(pool: AsyncConnectionPool, resource: str) -> ToolResponse:
    return await request(pool, UUID(resource), key=_KEY)


async def _ask_for_system(pool: AsyncConnectionPool, allocation: str) -> ToolResponse:
    return await provision(pool, _resolver({}, {}, {}, delayed=False), allocation, key=_KEY)


def _server(dsn: str, ask: _Ask, target: str) -> None:
    os.setsid()  # as systemd does for a service
    asyncio.run(_answer(dsn, ask, target))


async def _answer(dsn: str, ask: _Ask, target: str) -> ToolResponse:
    async with open_pool(dsn) as pool:
        return await ask(pool, target)


@asynccontextmanager
async def _stopped(
    url: str, table: LiteralString, *, committed: bool
) -> AsyncGenerator[psycopg.AsyncConnection]:
    """Stop whoever inserts into ``table``, and at the end wait until they are done.

    Yield the connection that holds them.
    """
    timing: LiteralString = "DEFERRED" if committed else "IMMEDIATE"
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute(
            "CREATE FUNCTION stop_here() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN PERFORM pg_advisory_xact_lock(3945); RETURN NULL; END $$"
        )
        await conn.execute(
            f"CREATE CONSTRAINT TRIGGER stop_here AFTER INSERT ON {table} "
            f"DEFERRABLE INITIALLY {timing} FOR EACH ROW EXECUTE FUNCTION stop_here()"
        )
        await conn.execute("SELECT pg_advisory_lock(3945)")
        try:
            yield conn
        finally:
            await conn.execute("SELECT pg_advisory_unlock(3945)")
            # It needs the table for itself, so it waits for the transaction that was stopped.
            await conn.execute("DROP FUNCTION stop_here CASCADE")


async def _kill_server(
    url: str, dsn: str, ask: _Ask, target: str, table: LiteralString, *, committed: bool
) -> None:
    """Kill a server that is saving the answer to ``ask``, and let the database finish."""
    async with _stopped(url, table, committed=committed) as conn:
        child = SPAWN.Process(target=_server, args=(dsn, ask, target))
        child.start()
        try:
            await wait_until_any_backend_waiting(conn, locktype="advisory", timeout_s=30)
            cursor = await conn.execute(
                "SELECT query FROM pg_stat_activity "
                "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
            ((query,),) = await cursor.fetchall()
            assert (query == "COMMIT") == committed, query
            kill_service(child)
        finally:
            if child.is_alive():
                child.kill()
            child.join(10)
            child.close()


async def _rows(conn: psycopg.AsyncConnection, table: LiteralString) -> int:
    row = await (await conn.execute("SELECT count(*) FROM " + table)).fetchone()
    assert row is not None
    return row[0]


async def _counts(url: str, tables: tuple[LiteralString, ...]) -> set[int]:
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        return {await _rows(conn, table) for table in tables}


@COMMITTED
def test_a_server_killed_while_it_grants_an_allocation(
    migrated_url: str, authority_role_dsns: Dsns, committed: bool
) -> None:
    """The project has one Allocation and one charge, however often it asks."""
    saved = (
        "allocations",
        "ledger",
        "idempotency_keys",
        "audit_log",
        "budgets WHERE spent_kcu > 0",
    )

    async def run() -> None:
        dsn = authority_role_dsns("kdive_server")
        async with (
            open_pool(migrated_url) as pool,
            await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as owner,
        ):
            resource = str(await empty_host(pool, owner))
            await owner.execute("TRUNCATE audit_log")
            ask = _ask_for_allocation
            await _kill_server(migrated_url, dsn, ask, resource, "audit_log", committed=committed)
            assert await _counts(migrated_url, saved) == {int(committed)}
            first = await _answer(dsn, ask, resource)
            assert first.status == "granted", first
            assert (await _answer(dsn, ask, resource)).object_id == first.object_id
            assert await _counts(migrated_url, saved) == {1}
            rows = await (await owner.execute("SELECT id, state FROM allocations")).fetchall()
            assert rows == [(UUID(first.object_id), "granted")]

    asyncio.run(run())


@COMMITTED
def test_a_server_killed_while_it_accepts_a_provision(
    migrated_url: str, authority_role_dsns: Dsns, committed: bool
) -> None:
    """The Allocation has one System and one job to build it, however often the client asks."""
    saved = ("systems", "jobs", "idempotency_keys", "allocations WHERE state = 'active'")

    async def run() -> None:
        dsn = authority_role_dsns("kdive_server")
        async with (
            open_pool(migrated_url) as pool,
            await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as owner,
        ):
            granted = await request(pool, await empty_host(pool, owner))
            assert granted.status == "granted", granted
            ask, allocation = _ask_for_system, granted.object_id
            await _kill_server(
                migrated_url, dsn, ask, allocation, "idempotency_keys", committed=committed
            )
            assert await _counts(migrated_url, saved) == {int(committed)}
            first = await _answer(dsn, ask, allocation)
            assert first.status == "queued", first
            again = await _answer(dsn, ask, allocation)
            assert (again.object_id, again.data["system_id"]) == (
                first.object_id,
                first.data["system_id"],
            )
            assert await _counts(migrated_url, saved) == {1}
            rows = await (
                await owner.execute(
                    "SELECT id, kind, state, payload->>'system_id' FROM jobs WHERE "
                    "payload->>'system_id' = (SELECT id::text FROM systems)"
                )
            ).fetchall()
            assert rows == [(UUID(first.object_id), "provision", "queued", first.data["system_id"])]

    asyncio.run(run())
