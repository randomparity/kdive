"""Transport-neutral debug session lifecycle persistence."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import LiteralString, NamedTuple
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import DEBUG_SESSIONS, SYSTEMS
from kdive.domain.capacity.state import DebugSessionState, SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import DebugSession, Run, System
from kdive.domain.lifecycle.run_steps import RUN_STEP_SUCCEEDED
from kdive.providers.ports.handles import TransportHandle
from kdive.providers.ports.lifecycle import Connector, DebugTransportKind
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.serialization import JsonValue
from kdive.services.external_boot import ExternalBootOperation, check_external_boot_admission
from kdive.services.runs.guest_kernel import kernel_refusal

_log = logging.getLogger("kdive.services.debug.lifecycle")

BOOT_FIRST_DETAIL = "run has no successful boot; boot it before starting a live session"
_BOOT_RESULT_SQL: LiteralString = (
    "SELECT result, created_at FROM run_steps WHERE run_id = %s AND step = 'boot' AND state = %s"
)
_OCCUPIED_SQL: LiteralString = (
    "SELECT 1 FROM debug_sessions s "
    "JOIN runs r ON r.id = s.run_id "
    "WHERE r.system_id = %s AND s.transport = %s AND s.state = ANY(%s) LIMIT 1"
)
_OCCUPIED_STATES: tuple[str, ...] = (
    DebugSessionState.ATTACH.value,
    DebugSessionState.LIVE.value,
)


@dataclass(frozen=True, slots=True)
class DebugSessionRejected:
    """Transport-neutral lifecycle rejection for MCP rendering."""

    object_id: str
    category: ErrorCategory
    detail: str | None = None
    suggested_next_actions: list[str] = field(default_factory=list)
    data: dict[str, JsonValue] = field(default_factory=dict)


class SucceededBoot(NamedTuple):
    """The saved result of one boot. ``saved_at`` tells two boots with equal results apart."""

    result: dict[str, JsonValue]
    saved_at: datetime


@dataclass(frozen=True, slots=True)
class AttachRequest:
    """A prepared attach whose provider transport has not been persisted yet."""

    run: Run
    system: System
    session_id: UUID
    transport: DebugTransportKind
    connector: Connector
    #: The boot whose outcome was checked before the transport was opened.
    checked_boot: SucceededBoot | None
    missing_debuginfo: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class AttachAdmitted:
    """A persisted live DebugSession."""

    session_id: UUID
    project: str
    missing_debuginfo: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class DetachedSession:
    """A detached DebugSession."""

    session_id: UUID
    project: str


async def system_occupied(
    conn: AsyncConnection, system_id: UUID, transport: DebugTransportKind
) -> bool:
    """Return whether ``system_id`` already has an active session for ``transport``."""
    async with conn.cursor() as cur:
        await cur.execute(_OCCUPIED_SQL, (system_id, transport, list(_OCCUPIED_STATES)))
        return await cur.fetchone() is not None


async def succeeded_boot(conn: AsyncConnection, run_id: UUID) -> SucceededBoot | None:
    """Return the succeeded ``boot`` step of the Run, or ``None`` without one."""
    async with conn.cursor() as cur:
        await cur.execute(_BOOT_RESULT_SQL, (run_id, RUN_STEP_SUCCEEDED))
        row = await cur.fetchone()
    if row is None:
        return None
    return SucceededBoot(row[0] if isinstance(row[0], dict) else {}, row[1])


async def _boot_refusal(
    conn: AsyncConnection, request: AttachRequest
) -> DebugSessionRejected | None:
    """Refuse a Run whose kernel is not in the guest, or that was booted again since the attach."""
    run_id = request.run.id
    boot = await succeeded_boot(conn, run_id)
    refusal = await kernel_refusal(conn, run_id)
    if refusal is not None:
        detail, next_actions, reason = refusal.detail, refusal.next_actions, refusal.value
    elif boot is None:
        detail, next_actions, reason = BOOT_FIRST_DETAIL, ["runs.boot", "runs.get"], "boot_first"
    elif boot != request.checked_boot:
        # The transport and the outcome that was checked are of the older boot.
        detail = "the guest was booted again while the session was opened; start the session again"
        next_actions, reason = ["debug.start_session"], "booted_again"
    else:
        return None
    return DebugSessionRejected(
        object_id=str(run_id),
        category=ErrorCategory.CONFIGURATION_ERROR,
        detail=detail,
        suggested_next_actions=next_actions,
        data={"reason": reason},
    )


async def _database_time(conn: AsyncConnection) -> datetime:
    """Read the clock that recorded changes use, so that a session can be compared with them."""
    row = await (await conn.execute("SELECT clock_timestamp()")).fetchone()
    assert row is not None
    return row[0]


async def insert_session_locked(
    conn: AsyncConnection,
    ctx: RequestContext,
    request: AttachRequest,
    handle: TransportHandle,
) -> AttachAdmitted | DebugSessionRejected:
    """Re-check conflict, ready and booted kernel under the System lock; insert, drive `-> live`."""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, request.system.id):
        current = await SYSTEMS.get(conn, request.system.id)
        # PAUSED is admitted (ADR-0378): the only inspection path for a start_paused-restored
        # suspended guest is a gdbstub session; every other non-READY state is refused.
        if current is None or current.state not in (SystemState.READY, SystemState.PAUSED):
            await close_transport(request.connector, str(handle))
            status = current.state.value if current else "torn_down"
            return DebugSessionRejected(
                object_id=str(request.run.id),
                category=ErrorCategory.CONFIGURATION_ERROR,
                data={"current_status": status},
            )
        if await system_occupied(conn, request.system.id, request.transport):
            await close_transport(request.connector, str(handle))
            return DebugSessionRejected(
                object_id=str(request.run.id), category=ErrorCategory.TRANSPORT_CONFLICT
            )
        await check_external_boot_admission(
            conn,
            request.system.id,
            ExternalBootOperation.DEBUG_ATTACH,
            project=request.run.project,
            run_id=request.run.id,
        )
        rejected = await _boot_refusal(conn, request)
        if rejected is not None:
            await close_transport(request.connector, str(handle))
            return rejected
        now = await _database_time(conn)
        session = await DEBUG_SESSIONS.insert(
            conn,
            DebugSession(
                id=request.session_id,
                created_at=now,
                updated_at=now,
                principal=ctx.principal,
                agent_session=ctx.agent_session,
                project=request.run.project,
                run_id=request.run.id,
                state=DebugSessionState.ATTACH,
                transport=request.transport,
                transport_handle=str(handle),
                worker_heartbeat_at=now,
            ),
        )
        await audit.record(
            conn,
            ctx,
            audit.AuditEvent(
                tool="debug.start_session",
                object_kind="debug_sessions",
                object_id=session.id,
                transition="->attach",
                args={"run_id": str(request.run.id)},
                project=request.run.project,
            ),
        )
        await DEBUG_SESSIONS.update_state(conn, session.id, DebugSessionState.LIVE)
        await audit.record(
            conn,
            ctx,
            audit.AuditEvent(
                tool="debug.start_session",
                object_kind="debug_sessions",
                object_id=session.id,
                transition="attach->live",
                args={"run_id": str(request.run.id)},
                project=request.run.project,
            ),
        )
    return AttachAdmitted(
        session_id=session.id,
        project=request.run.project,
        missing_debuginfo=request.missing_debuginfo,
    )


async def detach_locked(
    conn: AsyncConnection,
    ctx: RequestContext,
    session_id: UUID,
    system_id: UUID,
    connector: Connector,
) -> DetachedSession | DebugSessionRejected:
    """Detach one live/attach DebugSession under the per-System lock."""
    select_q: LiteralString = (
        "SELECT state, transport_handle, project FROM debug_sessions WHERE id = %s FOR UPDATE"
    )
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(select_q, (session_id,))
            row = await cur.fetchone()
        if row is None:
            return DebugSessionRejected(
                object_id=str(session_id), category=ErrorCategory.CONFIGURATION_ERROR
            )
        try:
            state = DebugSessionState(row["state"])
        except ValueError as exc:
            raise CategorizedError(
                f"debug session has an unrecognized state {row['state']!r}",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"session_id": str(session_id)},
            ) from exc
        if state is DebugSessionState.DETACHED:
            return DetachedSession(session_id=session_id, project=row["project"])
        # Guards the detach itself, after the already-detached no-op returns: a terminal session
        # has no attachment left to reverse, so an activation must not un-idempotent a retry.
        # No `run_id`: `DEBUG_DETACH` carries no owning-Run fence, because the release refuses on
        # any live session of the System whichever Run owns it. See
        # docs/debt/0006-external-boot-detach-departs-from-adr-0583.md
        await check_external_boot_admission(
            conn, system_id, ExternalBootOperation.DEBUG_DETACH, project=row["project"]
        )
        await close_transport(connector, row["transport_handle"])
        await DEBUG_SESSIONS.update_state(conn, session_id, DebugSessionState.DETACHED)
        await audit.record(
            conn,
            ctx,
            audit.AuditEvent(
                tool="debug.end_session",
                object_kind="debug_sessions",
                object_id=session_id,
                transition=f"{row['state']}->detached",
                args={"session_id": str(session_id)},
                project=row["project"],
            ),
        )
    return DetachedSession(session_id=session_id, project=row["project"])


async def close_transport(connector: Connector, handle: str | None) -> None:
    """Close the transport best-effort; a missing/failing close never blocks detach."""
    if handle is None:
        return
    try:
        await asyncio.to_thread(connector.close_transport, TransportHandle(handle))
    except Exception:
        _log.warning(
            "debug transport close failed; continuing detach",
            extra={"handle": handle},
            exc_info=True,
        )
