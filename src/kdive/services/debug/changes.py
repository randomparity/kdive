"""Record the debugger calls of this server that change a guest (#3989, ADR 0902).

The change is saved before the call and closed after it, so it holds the System only during the
call: not for the session, and not while the guest runs after ``debug.continue`` without a wait. No
call is repeated. If gdb stops answering, the change stays open until the provider has proved that
the call can do nothing more.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Literal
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
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.services.debug.sessions import ENDS_PROCESS, RESTARTS_GUEST, restarted_since
from kdive.services.effects import (
    Effect,
    EffectOperation,
    EffectResult,
    begin_for_service,
    own_service_run,
    require_free,
    settle_service_change,
)
from kdive.services.runs.guest_kernel import WITHOUT_GUEST, guest_unknown
from kdive.services.systems.reclaim import guest_is_leaving

_log = logging.getLogger(__name__)

_SAVE_TIMEOUT_S = 5.0

type GuestExecution = Literal["running", "halted", "unknown"]


class Leave(StrEnum):
    """How gdb leaves the guest when its session ends."""

    RESUME = "resume"
    HALTED = "halted"  # the System is paused, and gdb was only a visitor
    UNTOUCHED = "untouched"  # nobody may rely on this guest any more


@dataclass(frozen=True, slots=True)
class DebugRequest:
    """What a user asked for, as the audit entry of the call names it."""

    principal: str
    agent_session: str | None
    tool: str
    transition: str
    args: Mapping[str, object] = field(default_factory=dict)

    def event(self, session: DebugSession, outcome: str = "") -> audit.AuditEvent:
        """Return the entry for ``session``. Without ``outcome`` the call has succeeded."""
        return audit.AuditEvent(
            tool=self.tool,
            object_kind="debug_sessions",
            object_id=session.id,
            transition=f"{self.transition}:{outcome}" if outcome else self.transition,
            args={"session_id": str(session.id), "run_id": str(session.run_id), **self.args},
            project=session.project,
        )


@dataclass(frozen=True, slots=True)
class _Call:
    """A debugger call on the guest. ``request`` is ``None`` if the server makes it by itself."""

    session: DebugSession
    request: DebugRequest | None


type _Checked = tuple[System, DebugRequest | None]


@dataclass(frozen=True, slots=True)
class _End:
    """How a change ended. ``proof`` is still to be asked for: it returns what is not proved yet.

    ``failed`` is about a completed call to which gdb answered with an error.
    """

    system_id: UUID
    result: EffectResult
    of: _Call
    proof: Callable[[], str | None] | None = None
    failed: bool = False

    async def save_entry(self, conn: AsyncConnection, change_id: UUID) -> None:
        """Save the audit entry of the call if a user asked for it."""
        request = self.of.request
        if request is None:
            return
        outcome: str = self.result.value
        if self.result is EffectResult.COMPLETED:
            outcome = "failed" if self.failed else ""
        await audit.record_change(
            conn,
            principal=request.principal,
            agent_session=request.agent_session,
            event=request.event(self.of.session, outcome),
            change_id=change_id,
        )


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
        request: DebugRequest,
        failed: Callable[[T], bool] = lambda _answer: False,
    ) -> T:
        """Save the change, run the blocking ``call`` in a thread and close the change.

        The caller is saved with the change, and the audit entry with its end, whatever the result
        is and also if the end is saved only later. ``failed`` says whether an answer is an error.

        Raises:
            SystemHeld: Another change to the System is unfinished.
            CategorizedError: The call was refused and not made, or it failed.
        """
        record = self.require_recordable(runtime)

        async def check(conn: AsyncConnection, system_id: UUID) -> _Checked:
            own_run = await self.own_run(conn, runtime)
            return await _require_same_guest(conn, session.id, system_id, own_run), request

        begun = await self._begin(runtime, session.id, operation, check)
        assert begun is not None  # the check refuses, or returns the System
        return await self._call(record, runtime, *begun, call, failed)

    async def leave(
        self,
        runtime: ProviderRuntime,
        session_id: UUID,
        let_go: Callable[[Leave], None],
        ctx: RequestContext | None,
    ) -> GuestExecution:
        """Let gdb leave the guest of a session by the blocking ``let_go``, as a recorded change.

        The change names the user who ended the session. If nobody did, it names ``ctx``, whose call
        needs this, or no one if the server does it by itself.

        Nothing is recorded, and ``let_go`` is not called, where the guest is to stay untouched. The
        caller then kills gdb, which sends nothing.

        Raises:
            SystemHeld: A change to the System is unfinished, so gdb must stay.
            CategorizedError: The change could not be saved, and gdb stays.
        """
        record, how = self.require_recordable(runtime), Leave.UNTOUCHED

        async def check(conn: AsyncConnection, system_id: UUID) -> _Checked | None:
            nonlocal how
            await require_free(conn, system_id)
            system = await SYSTEMS.get(conn, system_id)
            how = Leave.UNTOUCHED if system is None else await _leave(conn, session_id, system)
            if system is None or how is Leave.UNTOUCHED:
                return None
            return system, await _detach_request(conn, session_id, system, ctx)

        operation = EffectOperation.DEBUG_DETACH
        try:
            begun = await self._begin(runtime, session_id, operation, check)
            if begun is None:
                return "unknown"
            await self._call(record, runtime, *begun, lambda: let_go(how))
        except CategorizedError as exc:
            if exc.details.get("code") not in ("system_gone", "transport_stall"):
                raise
            return "unknown"
        return "halted" if how is Leave.HALTED else "running"

    async def _call[T](
        self,
        record: MakeRecorded,
        runtime: ProviderRuntime,
        effect: Effect,
        of: _Call,
        call: Callable[[], T],
        failed: Callable[[T], bool] = lambda _answer: False,
    ) -> T:
        target = ChangeTarget(effect.system_id, effect.domain_name)
        try:
            answer = await asyncio.to_thread(lambda: record(effect.call, target, call))
        except DebuggerStalled as stall:
            unproved = await self._end(effect.id, _end_of_stalled(stall, runtime, effect, of))
            if unproved:
                raise CategorizedError(
                    f"{stall}. The System stays held, because the call may still act: {unproved}",
                    category=stall.category,
                    details=stall.details,
                ) from stall
            raise
        except Exception:
            # An error of gdb does not say how far the call got.
            await self._end(effect.id, _End(effect.system_id, EffectResult.PARTIAL, of))
            raise
        end = _End(effect.system_id, EffectResult.COMPLETED, of, failed=failed(answer))
        await self._end(effect.id, end)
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

    async def own_run(self, conn: AsyncConnection, runtime: ProviderRuntime) -> UUID:
        """Return this start of the server, to which a new gdb session belongs.

        Raises:
            CategorizedError: The calls of such a session would be refused.
        """
        self.require_recordable(runtime)
        assert self._credential is not None  # checked by the line above
        run = None
        with suppress(psycopg.errors.InsufficientPrivilege):
            run = await own_service_run(conn, self._credential)
        if run is None:
            raise _refusal(
                "the database refuses the recorded start of this server; ask the host operator to "
                "check that the database login of the server has the role kdive_server, and to "
                "restart the server",
                "service_run_refused",
            )
        return run

    async def _begin(
        self,
        runtime: ProviderRuntime,
        session_id: UUID,
        operation: EffectOperation,
        check: Callable[[AsyncConnection, UUID], Awaitable[_Checked | None]],
    ) -> tuple[Effect, _Call] | None:
        """Save the change if ``check`` returns the System, which it reads under the lock."""
        credential, recovery = self._credential, runtime.change_recovery
        assert credential is not None and recovery is not None  # the caller has checked
        change_id, system_id, of = uuid4(), None, None
        try:
            async with self._pool.connection() as conn:
                session = await DEBUG_SESSIONS.get(conn, session_id)
                run = None if session is None else await RUNS.get(conn, session.run_id)
                system_id = None if run is None else run.system_id
                if session is None or system_id is None:
                    raise _refusal("the System of this session is gone", "system_gone")
                async with (
                    conn.transaction(),
                    advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
                ):
                    checked = await check(conn, system_id)
                    if checked is None:
                        return None
                    system, request = checked
                    of = _Call(session, request)
                    effect = await begin_for_service(
                        conn,
                        change_id,
                        system_id,
                        runtime.system_handle(system_id, system.domain_name),
                        operation,
                        local_endpoint=recovery.local_endpoint,
                        credential=credential,
                        requested_by=None if request is None else request.principal,
                        requested_agent_session=(
                            None if request is None else request.agent_session
                        ),
                        debug_session=session_id,
                    )
                    return effect, of
        except psycopg.Error as exc:
            if system_id is not None and of is not None:
                # The database may have saved the change before the reply was lost.
                await self._end(change_id, _End(system_id, EffectResult.NOTHING, of))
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
            async with (
                asyncio.timeout(_SAVE_TIMEOUT_S),
                self._pool.connection() as conn,
                conn.transaction(),
            ):
                closed = await settle_service_change(
                    conn, change_id, end.system_id, end.result, credential=self._credential
                )
                # Not closed here: it was before, with its entry, or this start has ended.
                if closed:
                    await end.save_entry(conn, change_id)
        except Exception as exc:  # noqa: BLE001 - one change must not stop the sweep for the others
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


def _end_of_stalled(
    stall: DebuggerStalled, runtime: ProviderRuntime, effect: Effect, of: _Call
) -> _End:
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
    return _End(effect.system_id, result, of, proof)


async def _require_same_guest(
    conn: AsyncConnection, session_id: UUID, system_id: UUID, own_run: UUID
) -> System:
    """Return the System if the session still belongs to its guest. The caller holds the lock."""
    await require_free(conn, system_id)
    session = await DEBUG_SESSIONS.get(conn, session_id)
    if session is None or session.state is not DebugSessionState.LIVE:
        raise _refusal("this debug session has ended", "not_live")
    if session.service_run != own_run:
        raise _refusal(
            "the server was restarted after this session had started, and its gdb is gone; end "
            "it and start a new session",
            "session_outdated",
        )
    system = await SYSTEMS.get(conn, system_id)
    if system is None or system.state not in (SystemState.READY, SystemState.PAUSED):
        raise _refusal("the System of this session is not ready", "system_not_ready")
    if await guest_is_leaving(conn, system):
        raise _refusal("the System of this session is about to be torn down", "system_not_ready")
    unknown = await guest_unknown(conn, system_id)
    if unknown is not None:
        raise unknown.error()
    if await restarted_since(conn, session_id, RESTARTS_GUEST):
        raise _refusal(
            "a kernel was installed, or the guest was restarted, crashed or replaced, after this "
            "session had started; end it and start a new session",
            "session_outdated",
        )
    return system


async def _detach_request(
    conn: AsyncConnection, session_id: UUID, system: System, ctx: RequestContext | None
) -> DebugRequest | None:
    """Return who ended the session, from its audit entry, or else the user whose call needs it.

    The sweep can be faster than the call of the user who ended the session.
    """
    cursor = await conn.execute(
        "SELECT principal, agent_session FROM audit_log "
        "WHERE tool = 'debug.end_session' AND object_kind = 'debug_sessions' AND object_id = %s "
        "AND change_id IS NULL ORDER BY ts LIMIT 1",
        (session_id,),
    )
    user: tuple[str, str | None] | None = await cursor.fetchone()
    # A user whose session needs the port of another project's gdb is not named in that project.
    if user is None and ctx is not None and system.project in ctx.projects:
        user = ctx.principal, ctx.agent_session
    if user is None:
        return None
    principal, agent_session = user
    return DebugRequest(principal, agent_session, "debug.end_session", "detach")


async def _leave(conn: AsyncConnection, session_id: UUID, system: System) -> Leave:
    """Say how gdb may leave. The caller holds the lock, and no change is unfinished."""
    if (
        system.state in WITHOUT_GUEST
        or system.state is SystemState.RESTORING
        or await guest_is_leaving(conn, system)
        or await guest_unknown(conn, system.id) is not None
        or await restarted_since(conn, session_id, ENDS_PROCESS)
    ):
        return Leave.UNTOUCHED
    return Leave.HALTED if system.state is SystemState.PAUSED else Leave.RESUME


def _refusal(detail: str, code: str) -> CategorizedError:
    return CategorizedError(
        detail, category=ErrorCategory.CONFIGURATION_ERROR, details={"code": code}
    )
