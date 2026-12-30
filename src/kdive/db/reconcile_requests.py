"""Requests for one reconcile pass, from the server to the reconciler (ADR-0785 amendment).

The server adds a row and reads it. The reconciler takes the open rows before a pass starts and
writes that pass's report to exactly those rows, so a result is always of a pass that started
after the request was committed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

#: A request older than this is removed; no caller waits that long.
RETENTION = timedelta(days=1)


async def add(conn: AsyncConnection, request_id: UUID) -> None:
    await conn.execute("INSERT INTO reconcile_requests (id) VALUES (%s)", (request_id,))


async def finished_report(conn: AsyncConnection, request_id: UUID) -> tuple[object] | None:
    """The stored report as a 1-tuple, or ``None`` while no pass has answered the request."""
    cur = await conn.execute(
        "SELECT report FROM reconcile_requests WHERE id = %s AND finished_at IS NOT NULL",
        (request_id,),
    )
    row = await cur.fetchone()
    return None if row is None else (row[0],)


async def open_ids(conn: AsyncConnection) -> list[UUID]:
    cur = await conn.execute("SELECT id FROM reconcile_requests WHERE finished_at IS NULL")
    return [row[0] for row in await cur.fetchall()]


async def delete_old(conn: AsyncConnection) -> None:
    await conn.execute(
        "DELETE FROM reconcile_requests WHERE requested_at < now() - %s", (RETENTION,)
    )


async def finish(conn: AsyncConnection, ids: Sequence[UUID], report: Mapping[str, object]) -> None:
    """Write ``report`` to those of ``ids`` that no other reconciler has answered."""
    await conn.execute(
        "UPDATE reconcile_requests SET finished_at = clock_timestamp(), report = %s "
        "WHERE id = ANY(%s) AND finished_at IS NULL",
        (Jsonb(dict(report)), list(ids)),
    )
