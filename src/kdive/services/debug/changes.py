"""Record the debugger calls of this server that change a guest (#3989, ADR 0902).

The change is saved before the call and closed after it, so it holds the System only during the
call: not for the session, and not while the guest runs after ``debug.continue`` without a wait. No
call is repeated. If gdb stops answering, the change stays open until the provider has proved that
the call can do nothing more.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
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
from kdive.providers.core.runtime import MakeRecorded, ProviderRuntime
from kdive.providers.ports.debug import DebuggerStalled
from kdive.providers.ports.work_status import ChangeTarget, WorkState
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


@dataclass(frozen=True, slots=True)
class _End:
    """How a change ended. ``proof`` is still to be asked for: it returns what is not proved yet."""

    system_id: UUID
    result: EffectResult
    proof: Callable[[], str | None] | None = None


class DebugChanges:
    """Save and close the changes that the debugger of this server makes.

    ``credential`` names this start of the server, or is ``None`` where no witness recorded it.
    """

    def __init__(self, pool: AsyncConnectionPool, credential: SecretStr | None) -> None:
        self._pool = pool
        self._credential = credential
        # What is not proved yet, or what the database did not confirm.
        self._unsaved: dict[UUID, _End] = {}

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
        record = self.require_recordable(runtime)
        effect = await self._begin(runtime, session, operation)
        target = ChangeTarget(effect.system_id, effect.domain_name)
        try:
            answer = await asyncio.to_thread(lambda: record(effect.call, target, call))
        except DebuggerStalled as stall:
            unproved = await self._end(effect.id, _end_of_stalled(stall, runtime, effect))
            if unproved:
                raise CategorizedError(
                    f"{stall}. The System stays held, because the call may still act: {unproved}",
                    category=stall.category,
                    details=stall.details,
                ) from stall
            raise
        except Exception:
            # An error of gdb does not say how far the call got.
            await self._end(effect.id, _End(effect.system_id, EffectResult.PARTIAL))
            raise
        await self._end(effect.id, _End(effect.system_id, EffectResult.COMPLETED))
        return answer

    def require_recordable(self, runtime: ProviderRuntime) -> MakeRecorded:
        """Return what makes a recorded call, or refuse a call that could not be recorded."""
        record = None if runtime.debug is None else runtime.debug.make_recorded
        if record is None or runtime.change_recovery is None:
            raise _refusal(
                "the provider of this System cannot yet report whether an interrupted debugger "
                "call has ended",
                "provider_change_not_recoverable",
            )
        if self._credential is None:
            raise _refusal(
                "the debugger needs a server whose starts are recorded, and this one is not; ask "
                "the host operator to run the server as a systemd service",
                "service_run_missing",
            )
        return record

    async def save_unsaved(self, *, shutdown: bool = False) -> None:
        """Try again to close each open change whose call has returned.

        At ``shutdown`` nothing more is proved: the reconciler does it once the server has ended.
        """
        changes = [
            change_id
            for change_id, end in self._unsaved.items()
            if end.proof is None or not shutdown
        ]
        # At the same time, so that a lost database delays a shutdown by one timeout only.
        await asyncio.gather(*map(self._save, changes))

    async def _begin(
        self, runtime: ProviderRuntime, session: DebugSession, operation: EffectOperation
    ) -> Effect:
        credential, recovery = self._credential, runtime.change_recovery
        assert credential is not None and recovery is not None  # the caller has checked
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
                await self._end(change_id, _End(system_id, EffectResult.NOTHING))
            raise CategorizedError(
                "the database did not confirm the change, so the debugger was not called; "
                "try again",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"reason": "change_not_saved"},
            ) from exc

    async def _end(self, change_id: UUID, end: _End) -> str | None:
        """Close the change, or keep it for later. Returns what is not proved yet."""
        self._unsaved[change_id] = end
        return await self._save(change_id)

    async def _save(self, change_id: UUID) -> str | None:
        end = self._unsaved.get(change_id)
        if end is None or self._credential is None:
            return None
        if end.proof is not None:
            try:
                unproved = await asyncio.to_thread(end.proof)
            except Exception as exc:  # noqa: BLE001 - it must stop neither the sweep nor a shutdown
                unproved = f"the check failed ({type(exc).__name__})"
            if unproved:
                _log.warning(
                    "system %s stays held by debugger change %s: %s",
                    end.system_id,
                    change_id,
                    unproved,
                )
                return unproved
            end = self._unsaved[change_id] = replace(end, proof=None)
        try:
            async with asyncio.timeout(_SAVE_TIMEOUT_S), self._pool.connection() as conn:
                await settle_service_change(
                    conn, change_id, end.system_id, end.result, credential=self._credential
                )
        except (psycopg.Error, OSError) as exc:  # a timeout is an OSError
            _log.warning(
                "the end of debugger change %s was not saved (%s); it is tried again, and system "
                "%s stays held until then",
                change_id,
                type(exc).__name__,
                end.system_id,
            )
            return None
        self._unsaved.pop(change_id, None)
        return None


def _end_of_stalled(stall: DebuggerStalled, runtime: ProviderRuntime, effect: Effect) -> _End:
    """Say how the call of a gdb that did not answer ends, and what has to be proved before."""

    def proof() -> str | None:
        if not stall.end_gdb():
            return "the gdb process could not be ended"
        if not stall.reached_guest:
            return None
        target = ChangeTarget(effect.system_id, effect.domain_name)
        answer = runtime.check_work(effect.call, target)
        if answer.state is WorkState.FINISHED:
            return None
        return answer.detail or "the provider cannot say that it is done with the call"

    result = EffectResult.UNKNOWN if stall.reached_guest else EffectResult.PARTIAL
    return _End(effect.system_id, result, proof)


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
