"""The forced crash of a guest, and whether it was seen (#3989, ADR 0902).

A row in ``guest_crashes`` is saved with the recorded change that should crash the guest. Its ID is
the ID of that change. A System becomes ``crashed`` only together with ``seen_at``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import class_row, dict_row

from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job
from kdive.security import audit
from kdive.services.debug.detach import detach_audit_event, detach_system_debug_sessions


@dataclass(frozen=True, slots=True)
class GuestCrash:
    id: UUID
    domain_name: str
    mark: str


async def save_request(conn: AsyncConnection, change_id: UUID, system_id: UUID, mark: str) -> None:
    """Save the crash that ``change_id`` asks for. The caller holds the transaction."""
    await conn.execute(
        "INSERT INTO guest_crashes (id, system_id, mark) VALUES (%s, %s, %s)",
        (change_id, system_id, mark),
    )


async def last_request(conn: AsyncConnection, system_id: UUID) -> GuestCrash | None:
    """Return the latest crash that was asked for and not seen, for a ``crashing`` System."""
    async with conn.transaction(), conn.cursor(row_factory=class_row(GuestCrash)) as cur:
        await cur.execute(
            "SELECT c.id, e.domain_name, c.mark FROM guest_crashes c JOIN effects e USING (id) "
            "WHERE c.system_id = %s AND c.seen_at IS NULL ORDER BY e.begun_at DESC, e.id DESC "
            "LIMIT 1",
            (system_id,),
        )
        return await cur.fetchone()


async def crash_begun_at(conn: AsyncConnection, system_id: UUID) -> datetime | None:
    """Return when the call that was seen to crash the guest began, by the database clock."""
    async with conn.transaction():
        cursor = await conn.execute(
            "SELECT e.begun_at FROM guest_crashes c JOIN effects e USING (id) "
            "WHERE c.system_id = %s AND c.seen_at IS NOT NULL",
            (system_id,),
        )
        row = await cursor.fetchone()
    return None if row is None else row[0]


async def active_crash_job(conn: AsyncConnection, system_id: UUID) -> Job | None:
    """Return the job that crashes the guest and is waiting or running, if there is one."""
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM jobs WHERE kind = 'force_crash' AND payload->>'system_id' = %s "
            "AND state IN ('queued', 'running') ORDER BY created_at LIMIT 1",
            (str(system_id),),
        )
        row = await cur.fetchone()
    return None if row is None else Job.model_validate(row)


async def save_seen(
    conn: AsyncConnection,
    system: System,
    crash: GuestCrash,
    record: Callable[[audit.AuditEvent], Awaitable[object]],
) -> None:
    """Drive ``crashing -> crashed`` and end the debug sessions of the guest.

    The caller holds the System lock and its transaction, and has read ``system`` under them.
    """
    await conn.execute(
        "UPDATE guest_crashes SET seen_at = clock_timestamp() WHERE id = %s", (crash.id,)
    )
    await SYSTEMS.update_state(conn, system.id, SystemState.CRASHED)
    await record(crash_audit_event(system, "crashing->crashed"))
    for session_id, old_state in await detach_system_debug_sessions(conn, system):
        await record(detach_audit_event(system, session_id, old_state))


def crash_audit_event(system: System, transition: str) -> audit.AuditEvent:
    return audit.AuditEvent(
        tool="control.force_crash",
        object_kind="systems",
        object_id=system.id,
        transition=transition,
        args={"system_id": str(system.id)},
        project=system.project,
    )
