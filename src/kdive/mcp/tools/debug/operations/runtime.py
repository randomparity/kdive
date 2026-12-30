"""The Debug-plane gdb-MI tools — `debug.set_breakpoint/.clear/.list`, `.read_memory`,
`.read_registers`, `.resolve_symbol`, `.continue`, `.interrupt`, `.backtrace`, `.read_frame`,
`.disassemble`, `.set_watchpoint/.list_watchpoints/.clear_watchpoint`,
`.list_modules/.load_module_symbols`
(ADR-0034, ADR-0248, ADR-0275, ADR-0276, ADR-0277, ADR-0278).

These extend the `debug.*` session lifecycle tools registered by ``sessions.py``. A `live`
`DebugSession` records an open single-attach gdbstub transport; the first Debug-plane op for
a session lazily spawns a gdb/MI engine over the session's RSP endpoint, cached in a
process-scoped
:class:`DebugEngineRuntime` (registry + per-session ``asyncio.Lock`` table + the
``live_vm``-gated attach seam). Every op is gated (contributor + project + ``live`` state), takes
the per-session lock, attaches-or-reuses, and runs the blocking engine call via
``asyncio.to_thread`` so a long `continue` never stalls the event loop.

Textual transcript/record output is redacted by the engine before persistence/response; raw
`read_memory` bytes are returned **verbatim** under the 4096 cap (rendered as hex in
``data["memory_hex"]``) — the cap is the memory control, redaction is the transcript-text
control, and they are independent (ADR-0034 §3/§6).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import shutil
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID
from weakref import WeakValueDictionary

import psycopg
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

import kdive.config as config
from kdive.config.core_settings import DEBUG_DIR
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import DebugSession
from kdive.log import bind_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import held_refusal
from kdive.mcp.tools.debug.sessions.context import (
    resolve_debug_session_context,
)
from kdive.mcp.tools.debug.sessions.registry import GdbMiSessionRegistry
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.ports.debug import (
    AttachSeam,
    DebuggerStalled,
    GdbMiAttachFailure,
    GdbMiAttachment,
    GdbMiEngine,
    gdb_answered,
)
from kdive.providers.ports.lifecycle import TransportHandleData
from kdive.providers.shared.debug_common.gdbmi.core.engine import (
    HALT_BOUND_SEC,
    RESUME_HOLD_BOUND_SEC,
)
from kdive.providers.shared.debug_common.gdbmi.core.execution import inferior_running
from kdive.providers.shared.debug_common.gdbmi.policy.capabilities import (
    DebugCapability,
    supports,
)
from kdive.providers.shared.debug_common.gdbmi.policy.debuginfo import close_attachment
from kdive.security.audit import record as save_entry
from kdive.security.authz.context import RequestContext
from kdive.serialization import JsonValue
from kdive.services.debug.changes import DebugChanges, DebugRequest, GuestExecution, Leave
from kdive.services.effects import EffectOperation, SystemHeld
from kdive.services.runs.guest_kernel import GUEST_UNKNOWN, KernelRefusal

_EngineOp = Callable[[GdbMiEngine, GdbMiAttachment], ToolResponse]

_log = logging.getLogger(__name__)

_CONNECT = "-target-select"

# How long a stop waits until gdb has left all guests. The units allow 90 seconds for the whole
# stop. systemd then kills what is left, and the reconciler decides about its changes.
_SHUTDOWN_S = 60.0

# Next actions for engine failures an agent recovers from without new input (#3244): a running
# guest is halted or waited on; a session whose gdb stalled is ended.
_RECOVERY_ACTIONS: dict[str, tuple[str, ...]] = {
    "inferior_running": ("debug.interrupt", "debug.continue"),
    "transport_stall": ("debug.end_session", "debug.start_session"),
    "debugger_lost": ("debug.end_session", "debug.start_session"),
    "interrupt_refused": ("debug.end_session",),
    "session_outdated": ("debug.end_session", "debug.start_session"),
    "system_not_ready": ("systems.get", "debug.end_session"),
}


@dataclass(frozen=True)
class _OpAudit:
    """The attribution to record for one Debug-plane op (ADR-0006/0028)."""

    tool: str
    transition: str
    args: Mapping[str, object]


@dataclass(frozen=True)
class CapabilityRequirement:
    """A debug capability an op needs, and the refusal to return without it (ADR-0712)."""

    capability: DebugCapability
    code: str
    detail: str
    next_actions: tuple[str, ...]
    data: Mapping[str, JsonValue] = field(default_factory=dict)
    # For an op that learns only from gdb whether the refusal applies: without the capability,
    # run this op instead, which gets the refusal to return.
    instead: Callable[[ToolResponse], _EngineOp] | None = None


# The Debug-plane ops that write an audit_log row: state-mutating engine ops
# (breakpoints/watchpoints/continue/interrupt/symbol-load, and the session-wide CPU selection of
# ADR-0819) and the sensitive raw-memory read.
# Bounded pure reads (list_*, read_registers, resolve_symbol, backtrace, read_frame,
# disassemble) are not audited — the session attach/detach rows plus the per-session transcript
# already attribute them. If such a read attaches gdb, the attach is.
_AUDITED_OPS: frozenset[str] = frozenset(
    {
        "debug.read_memory",
        "debug.set_breakpoint",
        "debug.clear_breakpoint",
        "debug.set_watchpoint",
        "debug.clear_watchpoint",
        "debug.continue",
        "debug.interrupt",
        "debug.advance",
        "debug.load_module_symbols",
        "debug.select_thread",
    }
)


# The Debug-plane ops that change the guest, so each call is recorded as a change of its System. An
# attach is recorded too, whichever op needs it. Symbols and the selected CPU exist only in gdb.
_ATTACH = "debug.attach"
_RECORDED_OPS: Mapping[str, EffectOperation] = {
    _ATTACH: EffectOperation.DEBUG_ATTACH,
    "debug.set_breakpoint": EffectOperation.DEBUG_BREAKPOINT,
    "debug.clear_breakpoint": EffectOperation.DEBUG_BREAKPOINT,
    "debug.set_watchpoint": EffectOperation.DEBUG_WATCHPOINT,
    "debug.clear_watchpoint": EffectOperation.DEBUG_WATCHPOINT,
    "debug.continue": EffectOperation.DEBUG_CONTINUE,
    "debug.interrupt": EffectOperation.DEBUG_INTERRUPT,
    "debug.advance": EffectOperation.DEBUG_STEP,
}


def _op_audit(tool: str, transition: str | None = None, /, **args: object) -> _OpAudit | None:
    """Return the audit descriptor for an audited ``tool``, or None to skip auditing.

    ``transition`` defaults to the bare op name (``tool`` sans the ``debug.`` prefix); ``args``
    are the op parameters recorded for ``args_digest`` correlation (never raw memory bytes).

    A tool that folds several distinct operations behind one name passes an explicit
    ``transition`` so the audit trail keeps one row per operation rather than collapsing them:
    ``debug.advance`` records ``advance:into`` / ``advance:over`` / ``advance:instruction`` /
    ``advance:out`` (ADR-0463 §3). It is positional-only so it can never collide with an audited
    op parameter in ``args``.
    """
    if tool not in _AUDITED_OPS:
        return None
    return _OpAudit(tool=tool, transition=transition or tool.removeprefix("debug."), args=args)


def with_halt_bounds[F: Callable[..., object]](func: F) -> F:
    """Interpolate the enforced halt and wait bounds into a wrapper docstring (#3244)."""
    if func.__doc__ is None:
        raise AssertionError("a debug wrapper that states halt bounds must have a docstring")
    func.__doc__ = func.__doc__.format(
        halt_s=f"{HALT_BOUND_SEC:g}",
        continue_hold_s=f"{RESUME_HOLD_BOUND_SEC:g}",
    )
    return func


def _gdbmi_maturity() -> dict[str, object]:
    """Return the shared implemented maturity for the gdb-MI tools (ADR-0175)."""
    return _docmeta.maturity_meta("implemented")


def _default_transcript_dir() -> Path:
    # Configurable (KDIVE_DEBUG_DIR) so a deployment points it at the run-artifact tree and
    # tests at a temp dir; the registry default mirrors the other planes' /var/lib/kdive/* roots.
    return Path(config.require(DEBUG_DIR))


async def _finish_task[T](task: asyncio.Future[T]) -> T:
    """Return only once ``task`` has finished; absorb each cancel until then, then re-raise it."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        with suppress(BaseException):
            task.result()  # Retrieve a task error the cancel supersedes, so it is not unlogged.
        raise asyncio.CancelledError
    return task.result()


class _Record(Protocol):
    async def __call__[T](
        self,
        session: DebugSession,
        operation: EffectOperation,
        call: Callable[[], T],
        request: DebugRequest,
        failed: Callable[[T], bool],
    ) -> T: ...


type _LeaveGuest = Callable[
    [UUID, Callable[[Leave], None], RequestContext | None], Awaitable[GuestExecution]
]


def _cleanup_pending() -> CategorizedError:
    return CategorizedError(
        "debug attachment cleanup is pending",
        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        details={"reason": "debug_cleanup_pending"},
    )


class ReapFailure(Exception):
    """Local cleanup failed after gdb had left the guest in the state ``guest``."""

    def __init__(self, guest: GuestExecution | None) -> None:
        super().__init__("debug attachment cleanup failed")
        self.guest = guest


# The engine calls that change nothing in the guest. Every other one needs a request to record it.
_READS = frozenset(
    {
        "backtrace",
        "disassemble",
        "list_breakpoints",
        "list_modules",
        "list_threads",
        "list_watchpoints",
        "load_module_symbols",
        "read_frame",
        "read_memory",
        "read_registers",
        "read_thread_id",
        "resolve_symbol",
        "select_thread",
    }
)


class _ReadsOnly:
    """An engine that refuses each call that may change the guest, before gdb gets it."""

    def __init__(self, engine: GdbMiEngine) -> None:
        self._engine = engine

    def __getattr__(self, name: str) -> object:
        if name not in _READS:
            raise CategorizedError(
                "the debugger call was not made, because nothing asked to record what it changes",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"reason": "change_not_recorded", "call": name},
            )
        return getattr(self._engine, name)


class DebugEngineRuntime:
    """Process-scoped holder for the lazy gdb-MI engines + per-session locks (ADR-0034 §4a).

    Owns the in-process :class:`GdbMiSessionRegistry`, a per-session ``asyncio.Lock`` table (the
    get-or-create guarded by a plain :class:`threading.Lock`), and the injected
    :class:`AttachSeam`, session cleanup eligibility and close bookkeeping (ADR-0862).
    Instances are shared by Debug-plane handlers and `end_session` through the provider resolver.
    ``record`` makes a call that changes the guest as a recorded change of its System, and ``leave``
    does so when gdb leaves the guest.
    """

    def __init__(
        self,
        *,
        engine: GdbMiEngine,
        attach: AttachSeam,
        transcript_dir: Path | None = None,
        record: _Record,
        leave: _LeaveGuest,
    ) -> None:
        self._record = record
        self._leave = leave
        self._engine = engine
        self._attach = attach
        self._transcript_dir = (
            transcript_dir if transcript_dir is not None else _default_transcript_dir()
        )
        self._registry = GdbMiSessionRegistry()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._closing = False
        self._pending_roots: dict[str, Path] = {}
        # Sessions whose gdb stalled. They stay here, because a stall is rare and an ID is small.
        self._lost: set[str] = set()
        self._active: dict[asyncio.Task[ToolResponse], str] = {}
        self._locks_guard = threading.Lock()

    @property
    def engine(self) -> GdbMiEngine:
        return self._engine

    def lock_for(self, session_id: str) -> asyncio.Lock:
        with self._locks_guard:
            return self._locks.setdefault(session_id, asyncio.Lock())

    async def end(
        self, session_id: str, ctx: RequestContext | None = None
    ) -> GuestExecution | None:
        """Let gdb leave the guest of a session, end gdb and remove its symbol files.

        The caller holds the session's lock, and ``ctx`` is the user whose call needs this, if any.
        Returns ``None`` if no gdb was attached.

        Raises:
            SystemHeld: Another change holds the System, so gdb stays attached.
            CategorizedError: The change could not be saved, so gdb stays attached.
            ReapFailure: gdb has left the guest, and the rest is tried again by the sweep.
        """
        return await _finish_task(asyncio.create_task(self._end(session_id, ctx)))

    async def _end(self, session_id: str, ctx: RequestContext | None) -> GuestExecution | None:
        guest = await self._leave_guest(session_id, ctx)
        try:
            await asyncio.to_thread(self.reap, session_id)
        except Exception as exc:
            raise ReapFailure(guest) from exc
        return guest

    async def _leave_guest(
        self, session_id: str, ctx: RequestContext | None
    ) -> GuestExecution | None:
        if session_id in self._lost:
            return "unknown"
        attachment = self._registry.get(session_id)
        if attachment is None or attachment.failed or attachment.cleanup_pending:
            return None

        def let_go(how: Leave) -> None:
            try:
                if how is Leave.HALTED:
                    self._engine.interrupt(attachment)
                else:
                    self._engine.detach(attachment)
            except Exception as exc:
                # Even after an answer: the guest may run with breakpoints, or stay halted.
                raise self._lose(session_id, exc, reached_guest=True) from exc

        return await self._leave(UUID(session_id), let_go, ctx)

    def reap(self, session_id: str) -> None:
        """Kill the session's gdb and remove its symbol files (no-op if never attached).

        This sends nothing to the guest. Blocking, so call it off the event loop. After an error the
        owner stays registered for a retry.
        """
        root = self._pending_roots.get(session_id)
        if root is not None:
            with suppress(FileNotFoundError):
                shutil.rmtree(root)
            self._pending_roots.pop(session_id)
        attachment = self._registry.get(session_id)
        if attachment is not None:
            close_attachment(attachment)
            self._registry.reap(session_id)

    def _refuse_if_closing(self) -> None:
        if self._closing:
            raise CategorizedError(
                "debug runtime is shutting down", category=ErrorCategory.INFRASTRUCTURE_FAILURE
            )

    def attach_or_reuse(self, session: DebugSession) -> GdbMiAttachment:
        session_id = str(session.id)
        self._refuse_if_closing()
        existing = self._registry.get(session_id)
        if session_id in self._pending_roots or (existing is not None and existing.cleanup_pending):
            try:
                self.reap(session_id)
            except Exception as exc:
                raise _cleanup_pending() from exc
            existing = None
        if existing is not None:
            return existing
        endpoint = TransportHandleData.decode(session.transport_handle or "")
        try:
            attachment = self._attach(
                host=endpoint.host,
                port=endpoint.port,
                run_id=str(session.run_id),
                transcript_path=self._transcript_dir / f"{session_id}.jsonl",
            )
        except GdbMiAttachFailure as failure:
            if failure.attachment is None:
                assert failure.staging_dir is not None
                self._pending_roots[session_id] = failure.staging_dir
            else:
                failure.attachment.cleanup_pending = True
                self._registry.register(session_id, failure.attachment)
            raise _cleanup_pending() from failure
        self._registry.register(session_id, attachment)
        return attachment

    async def run(
        self,
        session: DebugSession,
        op: _EngineOp,
        ctx: RequestContext,
        *,
        while_running: bool = False,
        request: DebugRequest | None = None,
    ) -> ToolResponse:
        """Attach if needed and run ``op`` for the user ``ctx``.

        ``request`` describes an ``op`` that changes the guest, which is recorded with its caller.
        """
        self._refuse_if_closing()
        task = asyncio.create_task(self._attach_and_run(session, op, ctx, while_running, request))
        self._active[task] = str(session.id)
        try:
            return await _finish_task(task)
        finally:
            del self._active[task]

    async def _attach_and_run(
        self,
        session: DebugSession,
        op: _EngineOp,
        ctx: RequestContext,
        while_running: bool,
        request: DebugRequest | None,
    ) -> ToolResponse:
        if str(session.id) in self._lost:
            raise CategorizedError(
                "gdb stopped answering in this session and was ended, and its breakpoints are "
                "lost; end this session and start a new one",
                category=ErrorCategory.DEBUG_ATTACH_FAILURE,
                details={"code": "debugger_lost"},
            )
        attachment = self._registry.get(str(session.id))
        if attachment is None or attachment.cleanup_pending:
            await self._end_predecessors(session, ctx)
            attachment = await self._call(
                session,
                DebugRequest(ctx.principal, ctx.agent_session, _ATTACH, "attach"),
                lambda: self.attach_or_reuse(session),
                attaching=True,
            )
        else:
            # In a thread, as an attach does it: a shutdown that starts meanwhile refuses the call.
            await asyncio.to_thread(self._refuse_if_closing)
        if attachment.execution == "running" and not while_running:
            raise inferior_running()
        engine = cast(GdbMiEngine, _ReadsOnly(self._engine)) if request is None else self._engine
        return await self._call(
            session,
            request,
            lambda: op(engine, attachment),
            failed=lambda answer: answer.error_category is not None,
        )

    async def _end_predecessors(self, session: DebugSession, ctx: RequestContext) -> None:
        """Let the gdb of an ended session leave the port, which serves one connection at a time.

        Without this the attach would get no answer until the sweep has ended that gdb.
        """
        endpoint = TransportHandleData.decode(session.transport_handle or "")
        for other in self._registry.ids():
            attachment = self._registry.get(other)
            if (
                other != str(session.id)
                and attachment is not None
                and (attachment.rsp_host, attachment.rsp_port) == (endpoint.host, endpoint.port)
            ):
                if attachment.cleanup_pending:
                    raise _cleanup_pending()  # the sweep tries again
                try:
                    async with self.lock_for(other):
                        await self._end(other, ctx)
                except ReapFailure as exc:
                    raise _cleanup_pending() from exc

    async def _call[T](
        self,
        session: DebugSession,
        request: DebugRequest | None,
        call: Callable[[], T],
        *,
        attaching: bool = False,
        failed: Callable[[T], bool] = lambda _answer: False,
    ) -> T:
        watched = functools.partial(self._end_if_stalled, str(session.id), call, attaching)
        if request is None:
            return await asyncio.to_thread(watched)
        operation = _RECORDED_OPS[request.tool]
        return await self._record(session, operation, watched, request, failed)

    def _end_if_stalled[T](self, session_id: str, call: Callable[[], T], attaching: bool) -> T:
        """Make the blocking ``call``. If gdb does not answer, kill it and refuse later calls."""
        try:
            return call()
        except Exception as exc:
            failure = exc.__cause__ if isinstance(exc.__cause__, GdbMiAttachFailure) else None
            cause = exc if failure is None else failure.cause
            if gdb_answered(cause) or (
                attaching and (failure is None or failure.attachment is None)
            ):
                raise  # or gdb was not even started
            command = _CONNECT
            if isinstance(cause, CategorizedError):
                command = str(cause.details.get("command", _CONNECT))
            reached_guest = not attaching or command.startswith(_CONNECT)
            raise self._lose(session_id, cause, reached_guest=reached_guest) from exc

    def _lose(
        self, session_id: str, cause: BaseException, *, reached_guest: bool
    ) -> DebuggerStalled:
        """Kill the gdb of a failed call, and return the error that says so."""
        self._lost.add(session_id)
        end_gdb = functools.partial(self._end_gdb, session_id, self._registry.get(session_id))
        end_gdb()
        if not isinstance(cause, CategorizedError):
            cause = CategorizedError(
                f"the call of gdb failed ({type(cause).__name__})",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            )
        return DebuggerStalled(cause, reached_guest=reached_guest, end_gdb=end_gdb)

    def _end_gdb(self, session_id: str, attachment: GdbMiAttachment | None) -> bool:
        """Kill the gdb of a failed call and say whether it is gone.

        The sweep leaves gdb alone while the System is held, so whoever holds it calls this again.
        """
        if attachment is None or attachment.controller_exited:
            return True
        attachment.failed = True
        try:
            close_attachment(attachment)
            self._registry.reap(session_id)
        except Exception as exc:
            _log.warning(
                "debug session %s: its gdb was not cleaned up (%s)", session_id, type(exc).__name__
            )
        return attachment.controller_exited

    def owned_session_ids(self) -> tuple[str, ...]:
        """Snapshot attachment and pending-root ownership without exposing their containers."""
        return tuple(set(self._registry.ids()) | self._pending_roots.keys())

    async def sweep_once(self, pool: AsyncConnectionPool) -> None:
        """End gdb where its session has ended. On a held System it waits for a later pass."""
        for sid in self.owned_session_ids():
            try:
                async with self.lock_for(sid):
                    attachment = self._registry.get(sid)
                    if attachment is None and sid not in self._pending_roots:
                        continue
                    if attachment is not None:
                        state = None
                        try:
                            state = await _session_state(pool, sid)
                        except Exception:
                            if not attachment.cleanup_pending:
                                raise
                        if state == "held" or (state == "live" and not attachment.cleanup_pending):
                            continue
                    await self.end(sid)
            except Exception as exc:
                _log.warning(
                    "debug cleanup pending for %s (%s); retry debug.end_session after recovery",
                    sid,
                    type(exc).__name__,
                )

    async def shut_down(self) -> None:
        """End every gdb. The lock of a session makes only its own end wait for its call."""
        sessions = {*self.owned_session_ids(), *self._active.values()}  # one may only attach now
        await asyncio.gather(*map(self._end_at_shutdown, sessions))

    async def _end_at_shutdown(self, session_id: str) -> None:
        async with self.lock_for(session_id):
            try:
                await self.end(session_id)
            except Exception as exc:
                _log.warning(
                    "debug session %s: gdb is killed, and the guest stays as it is (%s)",
                    session_id,
                    type(exc).__name__,
                )
                with suppress(Exception):  # systemd ends what is left
                    await asyncio.to_thread(self.reap, session_id)

    def begin_close(self) -> None:
        """Reject new admission before the resolver waits for any active engine work."""
        self._closing = True


async def _session_state(pool: AsyncConnectionPool, session_id: str) -> str | None:
    """Return the session's saved state, or ``held`` while a change holds its System."""
    async with asyncio.timeout(5.0), pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT CASE WHEN e.id IS NULL THEN d.state ELSE 'held' END "
            "FROM debug_sessions d JOIN runs r ON r.id = d.run_id "
            "LEFT JOIN effects e ON e.system_id = r.system_id AND e.closed_at IS NULL "
            "WHERE d.id = %s",
            (UUID(session_id),),
        )
        row = await cur.fetchone()
    return None if row is None else row[0]


class DebugRuntimeResolver:
    """Provider-aware cache of per-provider debug engine runtimes."""

    def __init__(
        self,
        resolver: ProviderResolver,
        *,
        changes: DebugChanges,
        transcript_dir: Path | None = None,
    ) -> None:
        self._resolver = resolver
        self._changes = changes
        self._transcript_dir = transcript_dir
        self._closing = False
        self._runtimes: dict[tuple[ResourceKind, str | None], DebugEngineRuntime] = {}
        self._guard = threading.Lock()

    async def runtime_for_session(
        self, pool: AsyncConnectionPool, session_id: UUID
    ) -> DebugEngineRuntime | ToolResponse:
        async with pool.connection() as conn:
            try:
                binding = await self._resolver.binding_for_session(
                    conn, session_id, invocation=ProviderInvocation.synchronous()
                )
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(str(session_id), exc)
        return self.runtime_for_binding(binding, object_id=str(session_id))

    def runtime_for_binding(
        self, binding: ProviderBinding, *, object_id: str | None = None
    ) -> DebugEngineRuntime | ToolResponse:
        debug = binding.runtime.debug
        if debug is None:
            return ToolResponse.failure(
                object_id or binding.kind.value,
                ErrorCategory.DEBUG_ATTACH_FAILURE,
                data={"reason": "provider_debug_unavailable"},
            )
        with self._guard:
            if self._closing:
                return ToolResponse.failure(
                    object_id or binding.kind.value,
                    ErrorCategory.INFRASTRUCTURE_FAILURE,
                    detail="debug runtime is shutting down",
                )
            runtime = self._runtimes.get(binding.cache_key)
            if runtime is None:
                runtime = DebugEngineRuntime(
                    engine=debug.engine,
                    attach=debug.attach_seam,
                    transcript_dir=self._transcript_dir,
                    record=functools.partial(self._changes.make, binding.runtime),
                    leave=functools.partial(self._changes.leave, binding.runtime),
                )
                self._runtimes[binding.cache_key] = runtime
            return runtime

    async def own_run(
        self, conn: AsyncConnection, runtime: ProviderRuntime
    ) -> UUID | CategorizedError:
        """Return the start of this server that a new gdb session belongs to, or its refusal."""
        try:
            return await self._changes.own_run(conn, runtime)
        except CategorizedError as exc:
            return exc

    async def sweep_once(self, pool: AsyncConnectionPool) -> None:
        with self._guard:
            runtimes = tuple(self._runtimes.values())
        await self._changes.save_unsaved()
        for runtime in runtimes:
            await runtime.sweep_once(pool)

    async def _shut_down(
        self, runtimes: tuple[DebugEngineRuntime, ...], sweep: asyncio.Task[None]
    ) -> None:
        await asyncio.gather(*(runtime.shut_down() for runtime in runtimes))
        await asyncio.wait((sweep,))
        await self._changes.save_unsaved(shutdown=True)

    @asynccontextmanager
    async def lifespan(
        self, pool: AsyncConnectionPool, stop: asyncio.Event | None = None
    ) -> AsyncGenerator[None]:
        """Sweep until ``stop`` is set or the context ends, then end every gdb.

        The server sets ``stop`` at the stop signal. The context ends only once the running calls
        have returned, and that is too late for the guests that nobody uses.
        """
        stopped = asyncio.Event() if stop is None else stop

        async def sweep() -> None:
            while not stopped.is_set():
                await self.sweep_once(pool)
                with suppress(TimeoutError):
                    await asyncio.wait_for(stopped.wait(), timeout=30.0)

        async def shut_down() -> None:
            await stopped.wait()
            with self._guard:
                self._closing = True
                runtimes = tuple(self._runtimes.values())
                for runtime in runtimes:
                    runtime.begin_close()
            ending = asyncio.create_task(self._shut_down(runtimes, sweeping))
            _done, late = await asyncio.wait((ending,), timeout=_SHUTDOWN_S)
            if late:
                _log.warning("debug shutdown: not every gdb has left its guest in time")

        sweeping = asyncio.create_task(sweep())
        ending = asyncio.create_task(shut_down())
        try:
            yield
        finally:
            stopped.set()
            await _finish_task(ending)


_RuntimeLookup = Callable[[DebugSession], Awaitable[DebugEngineRuntime | ToolResponse]]


def _op_failure(session_id: str, exc: CategorizedError) -> ToolResponse:
    """Map an engine ``CategorizedError`` onto a failure envelope (with its ``code`` if any)."""
    category = exc.category
    if category is ErrorCategory.MISSING_DEPENDENCY:
        category = ErrorCategory.DEBUG_ATTACH_FAILURE
    code = exc.details.get("code")
    actions = _RECOVERY_ACTIONS.get(code) if isinstance(code, str) else None
    if exc.details.get("reason") == "debug_cleanup_pending":
        actions = ("debug.end_session", "debug.get_session")
    if (reason := exc.details.get("reason")) in GUEST_UNKNOWN:
        actions = tuple(KernelRefusal(reason).next_actions)
    return ToolResponse.failure_from_error(
        session_id,
        exc,
        category=category,
        suggested_next_actions=list(actions) if actions is not None else None,
    )


async def run_to_completion[T](call: Callable[[], T]) -> T:
    """Run blocking ``call`` off the event loop and return only once it has finished.

    Await it while holding the per-session lock. A cancelled caller would otherwise leave
    ``async with`` while the thread still drives gdb, letting the next op write the same gdb/MI
    stream (#3244). ``asyncio.wait`` never cancels the task, so every cancel is absorbed until
    the thread finishes, then re-raised.
    """
    return await _finish_task(asyncio.ensure_future(asyncio.to_thread(call)))


async def _live_session(
    pool: AsyncConnectionPool, ctx: RequestContext, session_id: str, *, held_ok: bool = False
) -> DebugSession | ToolResponse:
    """UUID-parse, load, project/role-gate, and require ``live`` state (ADR-0034 §5a codes).

    Also refuses while an unfinished change holds the System (#3940), unless ``held_ok``.
    """
    async with pool.connection() as conn:
        resolved = await resolve_debug_session_context(
            conn, ctx, session_id, require_live=True, include_system=True
        )
        if isinstance(resolved, ToolResponse):
            return resolved
        held = None
        if resolved.system_id is not None and not held_ok:
            held = await held_refusal(conn, session_id, resolved.system_id)
    return resolved.session if held is None else held


async def run_engine_op_with_runtime(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    session_id: str,
    runtime: DebugEngineRuntime,
    op: _EngineOp,
    *,
    audit: _OpAudit | None = None,
    while_running: bool = False,
) -> ToolResponse:
    """Run a Debug-plane op against an already constructed engine runtime."""

    async def _runtime_for_session(_session: DebugSession) -> DebugEngineRuntime:
        return runtime

    return await _run_engine_op(
        pool, ctx, session_id, _runtime_for_session, op, audit=audit, while_running=while_running
    )


async def run_engine_op_with_resolver(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    session_id: str,
    runtime_resolver: DebugRuntimeResolver,
    op: _EngineOp,
    *,
    audit: _OpAudit | None = None,
    requires: CapabilityRequirement | None = None,
    while_running: bool = False,
) -> ToolResponse:
    """Run a Debug-plane op after resolving the session's provider debug runtime.

    ``while_running`` admits the op while a background continue has the guest running; every
    other op is refused with ``inferior_running`` before it sends a gdb/MI command (#3244).
    """

    async def _runtime_for_session(session: DebugSession) -> DebugEngineRuntime | ToolResponse:
        return await runtime_resolver.runtime_for_session(pool, session.id)

    return await _run_engine_op(
        pool,
        ctx,
        session_id,
        _runtime_for_session,
        op,
        audit=audit,
        requires=requires,
        while_running=while_running,
    )


async def _run_engine_op(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    session_id: str,
    runtime_for_session: _RuntimeLookup,
    op: _EngineOp,
    *,
    audit: _OpAudit | None = None,
    requires: CapabilityRequirement | None = None,
    while_running: bool = False,
) -> ToolResponse:
    """Gate the session, take the per-session lock, attach-or-reuse, and run ``op`` off-loop.

    The blocking engine work (attach + ``op``) is dispatched via ``asyncio.to_thread`` under the
    per-session ``asyncio.Lock`` so a long `continue` never stalls the event loop and only one
    op ever attaches/drives a given engine (ADR-0034 §4a/§4b).

    When ``audit`` is set, one ``audit_log`` row attributes the op to the caller against the session
    (ADR-0006). For an op that changes the guest, it is saved with the end of the recorded change
    and names its result (ADR 0902). Any other audited op has a row only if it succeeds, and is
    refused its result if the row cannot be saved. A gate failure writes nothing.

    When ``requires`` is set and the session's System lacks that capability, the refusal returns
    before the runtime lookup, so no gdb/MI command reaches the target (ADR-0712). With
    ``requires.instead``, that op runs in place of ``op``: gdb attaches, and the op returns the
    refusal itself when what gdb tells it calls for one.

    The session is re-gated after the lock is taken: an op queued behind ``end_session``'s reap
    gets the not-live refusal instead of attaching a new gdb to a detached session (#3244).
    """
    with bind_context(principal=ctx.principal):
        # The hold may be a call of this session, which the lock below waits for.
        gated = await _live_session(pool, ctx, session_id, held_ok=True)
        if isinstance(gated, ToolResponse):
            return gated
        session = gated
        if requires is not None:
            refusal = await _capability_refusal(pool, session, requires)
            if refusal is not None:
                if requires.instead is None:
                    return refusal
                op = requires.instead(refusal)
        resolved_runtime = await runtime_for_session(session)
        if isinstance(resolved_runtime, ToolResponse):
            return resolved_runtime
        key = str(session.id)
        request = (
            None
            if audit is None
            else DebugRequest(
                ctx.principal, ctx.agent_session, audit.tool, audit.transition, audit.args
            )
        )
        recorded = request is not None and request.tool in _RECORDED_OPS
        async with resolved_runtime.lock_for(key):
            regated = await _live_session(pool, ctx, key)
            if isinstance(regated, ToolResponse):
                return regated
            try:
                result = await resolved_runtime.run(
                    regated,
                    op,
                    ctx,
                    while_running=while_running,
                    request=request if recorded else None,
                )
            except SystemHeld as exc:
                held = await _live_session(pool, ctx, key)
                return held if isinstance(held, ToolResponse) else _op_failure(session_id, exc)
            except CategorizedError as exc:
                return _op_failure(session_id, exc)
        if request is not None and not recorded and result.error_category is None:
            try:
                async with pool.connection() as conn, conn.transaction():
                    await save_entry(conn, ctx, request.event(session))
            except psycopg.Error as exc:
                _log.warning(
                    "an audit entry of session %s was not saved (%s)", key, type(exc).__name__
                )
                return _op_failure(session_id, _entry_not_saved())
        return result


async def _target_platform(
    pool: AsyncConnectionPool, session: DebugSession
) -> tuple[str | None, str | None]:
    """Return the ``(arch, accel)`` of the System the session's Run is bound to."""
    async with pool.connection() as conn:
        run = await RUNS.get(conn, session.run_id)
        system_id = None if run is None else run.system_id
        system = None if system_id is None else await SYSTEMS.get(conn, system_id)
    if system is None:
        return None, None
    arch = system.provisioning_profile.get("arch")
    return (arch if isinstance(arch, str) else None), system.accel


async def _capability_refusal(
    pool: AsyncConnectionPool, session: DebugSession, requires: CapabilityRequirement
) -> ToolResponse | None:
    arch, accel = await _target_platform(pool, session)
    if supports(arch, accel, requires.capability):
        return None
    return ToolResponse.failure(
        str(session.id),
        ErrorCategory.NOT_IMPLEMENTED,
        detail=requires.detail,
        suggested_next_actions=list(requires.next_actions),
        data={"code": requires.code, "arch": arch, "accel": accel, **requires.data},
    )


def _entry_not_saved() -> CategorizedError:
    return CategorizedError(
        "the call was made, but its audit entry could not be saved, so its result is withheld; "
        "it is safe to repeat, because it only read from the guest (the first call of a session "
        "also attaches gdb, which halts the guest)",
        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        details={"reason": "audit_not_saved"},
    )
