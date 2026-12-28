"""Record the debugger calls of this server that change a guest (#3989, ADR 0902).

The change is saved before the call and closed after it, so it holds the System only during the
call: not for the session, and not while the guest runs after ``debug.continue`` without a wait. No
call is repeated.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import LiteralString
from uuid import UUID, uuid4

import psycopg
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import DEBUG_SESSIONS, RUNS, SYSTEMS
from kdive.domain.capacity.state import DebugSessionState, SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import DebugSession, System
from kdive.providers.core.runtime import ChangeRecovery, ProviderRuntime
from kdive.providers.ports.work_status import ChangeTarget
from kdive.services.effects import (
    Effect,
    EffectOperation,
    EffectResult,
    begin_for_service,
    require_free,
    settle_service_change,
)
from kdive.services.runs.guest_kernel import guest_unknown
from kdive.services.systems.reclaim import guest_is_leaving

_log = logging.getLogger(__name__)

_SAVE_TIMEOUT_S = 5.0

# These replace or restart the guest, so the session's gdb is no longer attached to it. One that had
# begun before the session counts too if it ended later. The caller sees that none is unfinished.
_RESTARTED: LiteralString = (
    "SELECT 1 FROM effects e JOIN debug_sessions d ON d.id = %s "
    "WHERE e.system_id = %s AND e.closed_at > d.created_at "
    "AND e.operation IN ('provision', 'teardown', 'boot', 'power_on', 'power_off', 'power_cycle', "
    "'power_reset', 'force_crash') AND e.result IS DISTINCT FROM 'nothing' LIMIT 1"
)


class DebugChanges:
    """Save and close the changes that the debugger of this server makes.

    ``credential`` names this start of the server, or is ``None`` where no witness recorded it.
    """

    def __init__(self, pool: AsyncConnectionPool, credential: SecretStr | None) -> None:
        self._pool = pool
        self._credential = credential
        # What the database did not confirm: the System and the result of each change.
        self._unsaved: dict[UUID, tuple[UUID, EffectResult]] = {}

    async def make[T](
        self,
        runtime: ProviderRuntime,
        session: DebugSession,
        operation: EffectOperation,
        call: Callable[[], T],
    ) -> T:
        """Save the change, run the blocking ``call`` in a thread and close the change.

        Raises:
            SystemHeld: Another change to the System is unfinished.
            CategorizedError: The call was refused and not made, or it failed.
        """
        record = None if runtime.debug is None else runtime.debug.make_recorded
        if record is None:
            return await asyncio.to_thread(call)
        effect = await self._begin(runtime, session, operation)
        target = ChangeTarget(effect.system_id, effect.domain_name)
        try:
            answer = await asyncio.to_thread(lambda: record(effect.call, target, call))
        except Exception:
            # An error of gdb does not say how far the call got.
            await self._end(effect.id, effect.system_id, EffectResult.PARTIAL)
            raise
        await self._end(effect.id, effect.system_id, EffectResult.COMPLETED)
        return answer

    async def save_unsaved(self) -> None:
        """Try again to close each change whose end the database did not confirm."""
        # At the same time, so that a lost database delays a shutdown by one timeout only.
        await asyncio.gather(*map(self._save, tuple(self._unsaved)))

    async def _begin(
        self, runtime: ProviderRuntime, session: DebugSession, operation: EffectOperation
    ) -> Effect:
        credential, recovery = _require_recordable(self._credential, runtime.change_recovery)
        change_id, system_id = uuid4(), None
        try:
            async with self._pool.connection() as conn:
                run = await RUNS.get(conn, session.run_id)
                system_id = None if run is None else run.system_id
                if system_id is None:
                    raise _refusal("the System of this session is gone", "system_gone")
                async with (
                    conn.transaction(),
                    advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
                ):
                    system = await _require_same_guest(conn, session.id, system_id)
                    return await begin_for_service(
                        conn,
                        change_id,
                        system_id,
                        runtime.system_handle(system_id, system.domain_name),
                        operation,
                        local_endpoint=recovery.local_endpoint,
                        credential=credential,
                    )
        except psycopg.Error as exc:
            if system_id is not None:
                # The database may have saved the change before the reply was lost.
                await self._end(change_id, system_id, EffectResult.NOTHING)
            raise CategorizedError(
                "the database did not confirm the change, so the debugger was not called; "
                "try again",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"reason": "change_not_saved"},
            ) from exc

    async def _end(self, change_id: UUID, system_id: UUID, result: EffectResult) -> None:
        self._unsaved[change_id] = (system_id, result)
        await self._save(change_id)

    async def _save(self, change_id: UUID) -> None:
        unsaved = self._unsaved.get(change_id)
        if unsaved is None or self._credential is None:
            return
        try:
            async with asyncio.timeout(_SAVE_TIMEOUT_S), self._pool.connection() as conn:
                await settle_service_change(conn, change_id, *unsaved, credential=self._credential)
        except (psycopg.Error, OSError) as exc:  # a timeout is an OSError
            _log.warning(
                "the end of debugger change %s was not saved (%s); it is tried again, and system "
                "%s stays held until then",
                change_id,
                type(exc).__name__,
                unsaved[0],
            )
            return
        self._unsaved.pop(change_id, None)


def _require_recordable(
    credential: SecretStr | None, recovery: ChangeRecovery | None
) -> tuple[SecretStr, ChangeRecovery]:
    """Refuse a call whose end nobody could prove if this server were lost during it."""
    if credential is None:
        raise _refusal(
            "the debugger needs a server whose starts are recorded, and this one is not; ask the "
            "host operator to run the server as a systemd service",
            "service_run_missing",
        )
    if recovery is None:
        raise _refusal(
            "the provider of this System cannot yet report whether an interrupted debugger call "
            "has ended",
            "provider_change_not_recoverable",
        )
    return credential, recovery


async def _require_same_guest(conn: AsyncConnection, session_id: UUID, system_id: UUID) -> System:
    """Return the System if the session still belongs to its guest. The caller holds the lock."""
    await require_free(conn, system_id)
    session = await DEBUG_SESSIONS.get(conn, session_id)
    if session is None or session.state is not DebugSessionState.LIVE:
        raise _refusal("this debug session has ended", "not_live")
    system = await SYSTEMS.get(conn, system_id)
    if system is None or system.state not in (SystemState.READY, SystemState.PAUSED):
        raise _refusal("the System of this session is not ready", "system_not_ready")
    if await guest_is_leaving(conn, system):
        raise _refusal("the System of this session is about to be torn down", "system_not_ready")
    unknown = await guest_unknown(conn, system_id)
    if unknown is not None:
        raise unknown.error()
    if await (await conn.execute(_RESTARTED, (session_id, system_id))).fetchone() is not None:
        raise _refusal(
            "the guest was restarted, crashed or replaced after this session had started; end it "
            "and start a new session",
            "session_outdated",
        )
    return system


def _refusal(detail: str, code: str) -> CategorizedError:
    return CategorizedError(
        detail, category=ErrorCategory.CONFIGURATION_ERROR, details={"code": code}
    )
