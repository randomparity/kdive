"""Neutral read helpers for DebugSession recovery context."""

from __future__ import annotations

from collections.abc import Sequence
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from kdive.domain.capacity.state import DebugSessionState

# A session still holds the single-attach transport while `attach`/`live`; once `detached`
# it occupies nothing. The active set is what a recovering agent needs to end or operate.
ACTIVE_SESSION_STATES: tuple[DebugSessionState, ...] = (
    DebugSessionState.ATTACH,
    DebugSessionState.LIVE,
)

_ACTIVE_BY_RUN_SQL: LiteralString = (
    "SELECT s.id FROM debug_sessions s WHERE s.run_id = %s AND s.state = ANY(%s) ORDER BY s.id"
)
_ACTIVE_BY_SYSTEM_SQL: LiteralString = (
    "SELECT s.id FROM debug_sessions s JOIN runs r ON r.id = s.run_id "
    "WHERE r.system_id = %s AND s.state = ANY(%s) ORDER BY s.id"
)

# Whether one of the changes %(restarts)s ended after the session ``d`` had started. One that had
# begun before the session counts too. The caller sees that no change of the System is unfinished.
RESTARTED_SQL: LiteralString = (
    "EXISTS (SELECT 1 FROM effects e JOIN runs r ON r.system_id = e.system_id "
    "WHERE r.id = d.run_id AND e.closed_at > d.created_at AND e.operation = ANY(%(restarts)s) "
    "AND e.result IS DISTINCT FROM 'nothing')"
)
# These end the process that ran the guest, and gdb's connection with it. An install does so if it
# writes modules into the disk; its record does not say whether it did.
ENDS_PROCESS: tuple[str, ...] = ("provision", "teardown", "install", "boot", "power_off")
# After any of these the session is no longer about the guest that it was started for.
RESTARTS_GUEST: tuple[str, ...] = (
    *ENDS_PROCESS,
    "power_on",
    "power_cycle",
    "power_reset",
    "force_crash",
)


async def restarted_since(conn: AsyncConnection, session_id: UUID, restarts: Sequence[str]) -> bool:
    """Say whether one of the changes ``restarts`` ended after the session had started."""
    cursor = await conn.execute(
        f"SELECT 1 FROM debug_sessions d WHERE d.id = %(session)s AND {RESTARTED_SQL}",
        {"session": session_id, "restarts": list(restarts)},
    )
    return await cursor.fetchone() is not None


async def active_session_ids_for_run(conn: AsyncConnection, run_id: UUID) -> list[str]:
    return await _active_session_ids(conn, _ACTIVE_BY_RUN_SQL, run_id)


async def active_session_ids_for_system(conn: AsyncConnection, system_id: UUID) -> list[str]:
    return await _active_session_ids(conn, _ACTIVE_BY_SYSTEM_SQL, system_id)


async def _active_session_ids(
    conn: AsyncConnection, query: LiteralString, value: UUID
) -> list[str]:
    async with conn.cursor() as cur:
        await cur.execute(query, (value, [state.value for state in ACTIVE_SESSION_STATES]))
        rows = await cur.fetchall()
    return [str(row[0]) for row in rows]
