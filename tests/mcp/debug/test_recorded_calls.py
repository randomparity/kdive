"""Which debug tools record a change of the System, on the fake provider (#3989)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, LiteralString
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from fastmcp import Client, FastMCP
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import DebugSessionState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations import (
    breakpoints,
    execution,
    memory,
    modules,
    registrar,
    runtime,
    stack,
    threads,
    watchpoints,
)
from kdive.mcp.tools.debug.operations.runtime import DebugRuntimeResolver
from kdive.mcp.tools.debug.sessions.lifecycle import DebugSessionHandlers
from kdive.mcp.tools.ops.audit.audit import ProjectAuditQuery, query_project
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.transport_reset import NullResetter
from kdive.providers.fault_inject.debug.gdb import FaultInjectDebugEngine
from kdive.providers.ports.debug import GdbMiAttachment
from kdive.providers.ports.lifecycle import TransportHandleData
from kdive.reconciler.repairs.allocations import sweep_expired_allocations
from kdive.reconciler.repairs.debug_sessions import repair_dead_sessions
from kdive.reconciler.repairs.effects import recover_unfinished_effects
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, RoleDenied
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug import lifecycle as debug_lifecycle
from kdive.services.debug.changes import DebugChanges, _End
from tests.mcp.debug.session_support import (
    live_profile,
    recorded_server,
    request_context,
    seed_live_session,
)
from tests.mcp.debug.session_support import pool as open_pool
from tests.support.effects import BOOT_1, hold_system, release_hold

_MODULES = (breakpoints, execution, memory, modules, stack, threads, watchpoints)
_GUEST = "guest_execution"
_KIND = (ResourceKind.FAULT_INJECT, None)
# Every debug tool of a session, and what it records once gdb is attached.
_TOOLS: dict[str, tuple[dict[str, Any], str | None]] = {
    "debug.set_breakpoint": ({"location": "panic"}, "debug_breakpoint"),
    "debug.clear_breakpoint": ({"number": "1"}, "debug_breakpoint"),
    "debug.set_watchpoint": ({"symbol": "jiffies", "byte_count": 8}, "debug_watchpoint"),
    "debug.clear_watchpoint": ({"number": "1"}, "debug_watchpoint"),
    "debug.continue": ({}, "debug_continue"),
    "debug.interrupt": ({}, "debug_interrupt"),
    "debug.advance": ({"mode": "into"}, "debug_step"),
    "debug.list_breakpoints": ({}, None),
    "debug.list_watchpoints": ({}, None),
    "debug.read_memory": ({"address": 4096, "byte_count": 4}, None),
    "debug.read_registers": ({"registers": ["rip"]}, None),
    "debug.resolve_symbol": ({"name": "panic"}, None),
    "debug.backtrace": ({}, None),
    "debug.read_frame": ({"level": 0}, None),
    "debug.disassemble": ({}, None),
    "debug.list_threads": ({}, None),
    "debug.select_thread": ({"thread_id": "1"}, None),
    "debug.list_modules": ({}, None),
    "debug.load_module_symbols": ({"module": "fault_inject_demo"}, None),
}


class _World:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        session: str,
        client: Client,
        resolver: ProviderResolver,
        owner: DebugRuntimeResolver,
    ) -> None:
        self.pool, self.session, self.client = pool, session, client
        self.resolver, self.owner = resolver, owner

    async def call(self, tool: str, **extra: Any) -> ToolResponse:
        arguments = {"session_id": self.session, **_TOOLS[tool][0], **extra}
        result = await self.client.call_tool(tool, arguments, raise_on_error=False)
        assert result.structured_content is not None, result
        return ToolResponse.model_validate(result.structured_content)

    async def changes(self) -> list[tuple[Any, ...]]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute("SELECT operation, result FROM effects ORDER BY begun_at")
            rows = await cursor.fetchall()
        return [row for row in rows if row[0].startswith("debug_")]


@asynccontextmanager
async def _world(url: str, profile: dict[str, Any] | None = None) -> AsyncGenerator[_World]:
    async with open_pool(url) as pool:
        session = await seed_live_session(
            pool, state=DebugSessionState.LIVE, profile=profile, accel="kvm"
        )
        resolver, owner = await recorded_server(pool)
        app: FastMCP = FastMCP(name="t")
        registrar.register(app, pool, owner)
        async with Client(app) as client:
            yield _World(pool, session, client, resolver, owner)


def _run(
    url: str,
    drive: Callable[[_World], Awaitable[None]],
    profile: dict[str, Any] | None = None,
) -> None:
    async def run() -> None:
        async with asyncio.timeout(60), _world(url, profile) as world:
            await drive(world)

    patches = [patch.object(module, "current_context", request_context) for module in _MODULES]
    for item in patches:
        item.start()
    try:
        asyncio.run(run())
    finally:
        for item in patches:
            item.stop()


def test_the_table_names_every_tool_of_the_plane(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        assert {tool.name for tool in await world.client.list_tools()} == set(_TOOLS)

    _run(migrated_url, drive)


@pytest.mark.parametrize("tool", list(_TOOLS))
def test_a_tool_records_what_it_changes(migrated_url: str, tool: str) -> None:
    async def drive(world: _World) -> None:
        operation = _TOOLS[tool][1]
        once = [] if operation is None else [(operation, "completed")]
        first = await world.call(tool)
        assert first.error_category is None, first
        assert await world.changes() == [("debug_attach", "completed"), *once]
        await world.call(tool)
        assert await world.changes() == [("debug_attach", "completed"), *once, *once]

    _run(migrated_url, drive)


@pytest.mark.parametrize("tool", [tool for tool, (_, change) in _TOOLS.items() if change])
def test_a_change_that_nothing_asked_to_record_is_refused_before_gdb(
    migrated_url: str, tool: str
) -> None:
    async def drive(world: _World) -> None:
        assert (await world.call("debug.list_threads")).error_category is None
        name = tool.removeprefix("debug.")
        name = {"continue": "continue_", "advance": "step"}.get(name, name)
        with (
            patch.object(FaultInjectDebugEngine, name, autospec=True) as gdb,
            patch.object(runtime, "_AUDITED_OPS", runtime._AUDITED_OPS - {tool}),
        ):
            refused = await world.call(tool)
        assert refused.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE.value, refused
        assert refused.data["reason"] == "change_not_recorded"
        gdb.assert_not_called()
        assert await world.changes() == [("debug_attach", "completed")]
        assert _entries(migrated_url) == []

        assert (await world.call(tool)).error_category is None
        assert await world.changes() == [
            ("debug_attach", "completed"),
            (_TOOLS[tool][1], "completed"),
        ]

    _run(migrated_url, drive)


_AUDITED = [tool for tool in _TOOLS if runtime._op_audit(tool) is not None]


@asynccontextmanager
async def _losing_the_database(url: str) -> AsyncGenerator[None]:
    """End all database sessions of the server as soon as gdb has carried out a call."""
    call = runtime.DebugEngineRuntime._end_if_stalled

    def losing(self: Any, session: str, op: Any, attaching: bool) -> Any:
        answer = call(self, session, op, attaching)
        if attaching:
            return answer
        with psycopg.connect(url) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        return answer

    with patch.object(runtime.DebugEngineRuntime, "_end_if_stalled", losing):
        yield


def _entries(url: str) -> list[tuple[Any, ...]]:
    """Return the entries of the calls. An attach has its own, which is tested on its own."""
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT tool, principal, agent_session, project, object_kind, object_id::text, "
            "transition, args_digest FROM audit_log WHERE tool <> 'debug.attach' ORDER BY ts"
        ).fetchall()


async def _save(world: _World) -> None:
    """Sweep until the pool has replaced its dead connections and nothing is left to save."""
    changes = world.owner._changes
    for _ in range(8):
        await changes.save_unsaved()
    assert not changes._unsaved


@pytest.mark.parametrize("tool", _AUDITED)
def test_an_audited_call_leaves_one_entry(migrated_url: str, tool: str) -> None:
    async def drive(world: _World) -> None:
        assert (await world.call(tool)).error_category is None
        await _save(world)
        (entry,) = _entries(migrated_url)
        assert entry[:6] == (tool, "user-1", "s", "proj", "debug_sessions", world.session)

    _run(migrated_url, drive)


@pytest.mark.parametrize("tool", [tool for tool in _AUDITED if _TOOLS[tool][1] is not None])
def test_a_lost_database_does_not_lose_the_entry_of_a_change(migrated_url: str, tool: str) -> None:
    """The entry that is saved later is the same as that of an undisturbed call."""

    async def drive(world: _World) -> None:
        await world.call(tool)
        (usual,) = _entries(migrated_url)
        async with _losing_the_database(migrated_url):
            answer = await world.call(tool)
        assert answer.error_category is None, answer
        assert _entries(migrated_url) == [usual]
        await _save(world)
        assert (await world.changes())[-1] == (_TOOLS[tool][1], "completed")
        assert _entries(migrated_url) == [usual, usual]

    _run(migrated_url, drive)


def test_an_entry_that_can_never_be_saved_holds_the_system_until_the_server_ends(
    migrated_url: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def refused(_end: _End, conn: psycopg.AsyncConnection, _change: UUID) -> None:
        await conn.execute("SELECT 1 / 0")

    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        with patch.object(_End, "save_entry", refused):
            assert (await world.call("debug.set_breakpoint")).error_category is None
            changes = world.owner._changes
            for tries in range(1, 4):
                logged = [
                    line for line in caplog.messages if "was not saved (DivisionByZero)" in line
                ]
                assert len(logged) == tries and "stays held" in logged[-1]
                assert (await world.changes())[-1] == ("debug_breakpoint", None)
                await changes.save_unsaved()
        held = await world.call("debug.interrupt")
        assert held.data["reason"] == "system_held" and "user-1" not in held.model_dump_json()

        await _set(world, "SELECT record_service_end(id) FROM service_runs")
        boot = tmp_path / "boot_id"
        boot.write_text(BOOT_1)
        for _ in range(2):
            async with world.pool.connection() as conn:
                await recover_unfinished_effects(conn, world.resolver, boot_id_path=boot)
            await changes.save_unsaved()
        assert _callers(migrated_url)[1:] == [
            ("debug_breakpoint", "completed", "user-1", "s", world.session)
            + (["system:reconciler for user-1: held->recovered:completed"],)
        ]

    _run(migrated_url, drive)


@pytest.mark.parametrize("tool", [tool for tool in _AUDITED if _TOOLS[tool][1] is None])
def test_a_call_that_changes_no_guest_gives_no_result_without_its_entry(
    migrated_url: str, tool: str
) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        async with _losing_the_database(migrated_url):
            answer = await world.call(tool)
        assert answer.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE.value
        assert answer.data == {"reason": "audit_not_saved"}
        assert _entries(migrated_url) == []

    _run(migrated_url, drive)


def _callers(url: str) -> list[tuple[Any, ...]]:
    """Return each change of the debugger with its caller, its session and its audit entries."""
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT operation, result, requested_by, requested_agent_session, debug_session::text, "
            "ARRAY(SELECT concat(principal, ' for ' || on_behalf_of, ': ', transition) "
            "FROM audit_log WHERE change_id = effects.id ORDER BY ts) "
            "FROM effects WHERE operation LIKE 'debug_%' ORDER BY begun_at"
        ).fetchall()


def _member(name: str) -> RequestContext:
    """Return another member of the project than the one who started the session."""
    return replace(request_context(), principal=name, agent_session=f"{name}-agent")


async def _call_as(world: _World, name: str, tool: str, call: Callable[[], ToolResponse]) -> Any:
    return await runtime.run_engine_op_with_resolver(
        world.pool,
        _member(name),
        world.session,
        world.owner,
        lambda _engine, _attachment: call(),
        audit=runtime._op_audit(tool),
    )


@pytest.mark.parametrize(
    ("error", "result", "transition"),
    [
        (None, "completed", "set_breakpoint:failed"),
        ({}, "partial", "set_breakpoint:partial"),
        ({"code": "transport_stall"}, "unknown", "set_breakpoint:unknown"),
    ],
)
def test_a_call_that_fails_leaves_one_entry_with_its_caller_and_result(
    migrated_url: str, error: dict[str, object] | None, result: str, transition: str
) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        failed = ToolResponse.failure(world.session, ErrorCategory.CONFIGURATION_ERROR)

        def call() -> ToolResponse:
            if error is None:
                return failed
            raise CategorizedError("no", category=ErrorCategory.DEBUG_ATTACH_FAILURE, details=error)

        answer = await _call_as(world, "second", "debug.set_breakpoint", call)
        assert answer.error_category is not None
        await _save(world)
        change = ("debug_breakpoint", result, "second", "second-agent", world.session)
        assert _callers(migrated_url)[1:] == [(*change, [f"second: {transition}"])]
        await _expect_the_usual_answer(world, transition)

    _run(migrated_url, drive)


async def _expect_the_usual_answer(world: _World, transition: str) -> None:
    """Expect that who may read the entries, and what of them, is as for every other tool."""
    query = ProjectAuditQuery(scope="project", project="proj", transition=transition)
    for role in (Role.VIEWER, Role.OPERATOR):
        with pytest.raises(RoleDenied):
            await query_project(world.pool, request_context(role), request=query)
    found = await query_project(world.pool, request_context(Role.ADMIN), request=query)
    (item,) = found.items
    assert set(item.data) == {
        "ts",
        "principal",
        "agent_session",
        "project",
        "tool",
        "object_kind",
        "object_id",
        "transition",
    }


def test_a_server_that_ends_during_a_call_leaves_the_caller_and_one_entry(
    migrated_url: str, tmp_path: Path
) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        entered, release = threading.Event(), threading.Event()

        def slow() -> ToolResponse:
            entered.set()
            assert release.wait(30)
            return ToolResponse.success(world.session, "done")

        call = asyncio.create_task(_call_as(world, "second", "debug.set_breakpoint", slow))
        change = ("second", "second-agent", world.session)
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            assert _callers(migrated_url)[1:] == [("debug_breakpoint", None, *change, [])]
            await _set(world, "SELECT record_service_end(id) FROM service_runs")
        finally:
            release.set()
        await call
        boot = tmp_path / "boot_id"
        boot.write_text(BOOT_1)
        for _ in range(2):
            async with world.pool.connection() as conn:
                await recover_unfinished_effects(conn, world.resolver, boot_id_path=boot)
            await _save(world)
        entry = "system:reconciler for second: held->recovered:completed"
        assert _callers(migrated_url)[1:] == [("debug_breakpoint", "completed", *change, [entry])]

    _run(migrated_url, drive)


def test_a_sweep_that_comes_first_names_the_user_who_ended_the_session(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        (engine,) = world.owner._runtimes.values()
        async with engine.lock_for(world.session):  # as during a call that only reads
            sweep = asyncio.create_task(world.owner.sweep_once(world.pool))
            await asyncio.sleep(0.2)
            end = _handlers(world).end_session(world.pool, _member("second"), world.session)
            ending = asyncio.create_task(end)
            async with world.pool.connection() as conn:
                await conn.set_autocommit(True)
                query = "SELECT 1 FROM debug_sessions WHERE state = 'detached'"
                while await (await conn.execute(query)).fetchone() is None:
                    await asyncio.sleep(0.01)
        assert (await ending).status == "detached" and _GUEST not in (await ending).data
        await sweep
        detach = ("debug_detach", "completed", "second", "second-agent", world.session)
        assert _callers(migrated_url)[1:] == [(*detach, ["second: detach"])]

    _run(migrated_url, drive)


def test_only_the_first_user_who_ends_a_session_is_named(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        (engine,) = world.owner._runtimes.values()
        with patch.object(engine, "end", side_effect=OSError):  # gdb stays for now
            for name in ("second", "third"):
                await _handlers(world).end_session(world.pool, _member(name), world.session)
        ended, world.session = world.session, (await _start(world)).object_id
        attachment = engine._registry.get(ended)
        assert attachment is not None
        port = TransportHandleData(
            kind="gdbstub", host=attachment.rsp_host, port=attachment.rsp_port
        )
        async with world.pool.connection() as conn:
            query = "UPDATE debug_sessions SET transport_handle = %s WHERE state = 'live'"
            await conn.execute(query, (port.encode(),))
        await world.call("debug.list_threads")
        detach = ("debug_detach", "completed", "second", "second-agent", ended)
        assert _callers(migrated_url)[1] == (*detach, ["second: detach"])

    _run(migrated_url, drive)


def test_a_later_end_of_a_session_that_no_user_ended_is_named(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        await _set(world, "UPDATE debug_sessions SET state = 'detached'")
        await _handlers(world).end_session(world.pool, _member("second"), world.session)
        detach = ("debug_detach", "completed", "second", "second-agent", world.session)
        assert _callers(migrated_url)[1:] == [(*detach, ["second: detach"])]

    _run(migrated_url, drive)


def test_an_end_that_fails_does_not_name_its_user_later(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        with (
            patch.object(debug_lifecycle.audit, "record", side_effect=OSError),
            pytest.raises(OSError),
        ):
            await _end(world)
        await _set(world, "UPDATE debug_sessions SET state = 'detached'")
        await world.owner.sweep_once(world.pool)
        assert _callers(migrated_url)[1][2:] == (None, None, world.session, [])

    _run(migrated_url, drive)


def test_an_attach_and_a_detach_name_the_user_whose_call_caused_them(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await _call_as(
            world, "second", "debug.list_threads", lambda: ToolResponse.success("s", "live")
        )
        await _handlers(world).end_session(world.pool, _member("third"), world.session)
        assert _callers(migrated_url) == [
            ("debug_attach", "completed", "second", "second-agent", world.session)
            + (["second: attach"],),
            ("debug_detach", "completed", "third", "third-agent", world.session)
            + (["third: detach"],),
        ]
        with psycopg.connect(migrated_url) as conn:
            entries = conn.execute(
                "SELECT principal, change_id IS NULL FROM audit_log "
                "WHERE tool = 'debug.end_session' ORDER BY ts"
            ).fetchall()
        # The end of the session has its own entry, which is not about the guest.
        assert sorted(entries) == [("third", False), ("third", True)]

    _run(migrated_url, drive)


def test_an_audited_read_that_fails_leaves_no_entry(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        failed = ToolResponse.failure(world.session, ErrorCategory.CONFIGURATION_ERROR)
        assert await _call_as(world, "second", "debug.read_memory", lambda: failed) is failed
        assert _entries(migrated_url) == []

    _run(migrated_url, drive)


def test_a_call_that_is_refused_because_the_guest_runs_records_nothing(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        with patch.object(runtime.GdbMiSessionRegistry, "get") as get:
            get.return_value.execution, get.return_value.cleanup_pending = "running", False
            refused = await world.call("debug.set_breakpoint")
        assert refused.data["code"] == "inferior_running"
        assert await world.changes() == [("debug_attach", "completed")]

    _run(migrated_url, drive)


def test_a_change_that_begins_after_the_first_check_refuses_the_call(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        begin = DebugChanges._begin

        async def late(self: DebugChanges, *args: Any) -> Any:
            async with world.pool.connection() as conn:
                cursor = await conn.execute("SELECT id FROM systems")
                row = await cursor.fetchone()
                assert row is not None
                await hold_system(conn, UUID(str(row[0])))
            return await begin(self, *args)

        with patch.object(DebugChanges, "_begin", late):
            refused = await world.call("debug.set_breakpoint")
        assert refused.data["reason"] == "system_held" and refused.data["recovery"]
        assert await world.changes() == [("debug_attach", "completed")]

    _run(migrated_url, drive)


def test_a_caller_that_leaves_does_not_end_the_change_early(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        entered, release = threading.Event(), threading.Event()

        def slow(*_args: Any) -> ToolResponse:
            entered.set()
            assert release.wait(30)
            return ToolResponse.success(world.session, "done")

        # Canceling a client call does not reach the tool, so this cancels the call in the server.
        call = asyncio.create_task(
            runtime.run_engine_op_with_resolver(
                world.pool,
                request_context(),
                world.session,
                world.owner,
                slow,
                audit=runtime._op_audit("debug.set_breakpoint"),
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            for _ in range(2):
                call.cancel()
                await asyncio.wait((call,), timeout=0.2)
            assert not call.done()
            assert (await world.changes())[-1] == ("debug_breakpoint", None)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert (await world.changes())[-1] == ("debug_breakpoint", "completed")
        assert [entry[:2] for entry in _entries(migrated_url)] == [
            ("debug.set_breakpoint", "user-1")
        ]

    _run(migrated_url, drive)


def test_a_second_call_of_the_session_waits_for_the_first(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        entered, release = threading.Event(), threading.Event()
        set_breakpoint = FaultInjectDebugEngine.set_breakpoint

        def slow(self: FaultInjectDebugEngine, *args: Any) -> Any:
            entered.set()
            assert release.wait(30)
            return set_breakpoint(self, *args)

        with patch.object(FaultInjectDebugEngine, "set_breakpoint", slow):
            first = asyncio.create_task(world.call("debug.set_breakpoint"))
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                second = asyncio.create_task(world.call("debug.interrupt"))
                await asyncio.wait((second,), timeout=0.5)
                assert not second.done()
            finally:
                release.set()
            assert (await first).error_category is None
            assert (await second).error_category is None
        assert (await world.changes())[-2:] == [
            ("debug_breakpoint", "completed"),
            ("debug_interrupt", "completed"),
        ]

    _run(migrated_url, drive)


def test_the_sweep_and_shutdown_save_what_was_not_saved(migrated_url: str, tmp_path: Path) -> None:
    async def run() -> None:
        async with asyncio.timeout(20), open_pool(migrated_url) as pool:
            changes = DebugChanges(pool, None)
            owner = DebugRuntimeResolver(
                ProviderResolver({}), changes=changes, transcript_dir=tmp_path
            )
            with patch.object(changes, "save_unsaved") as save:
                async with owner.lifespan(pool):
                    while not save.await_count:
                        await asyncio.sleep(0.01)
                    swept = save.await_count
                assert save.await_count == swept + 1

    asyncio.run(run())


async def _set(world: _World, statement: LiteralString) -> None:
    async with world.pool.connection() as conn:
        await conn.execute(statement)


def _handlers(world: _World) -> DebugSessionHandlers:
    return DebugSessionHandlers.from_resolver(
        world.resolver, runtime_resolver=world.owner, secret_registry=SecretRegistry()
    )


async def _start(world: _World, transport: str = "gdbstub") -> ToolResponse:
    async with world.pool.connection() as conn:
        row = await (await conn.execute("SELECT id FROM runs")).fetchone()
    assert row is not None
    return await _handlers(world).start_session(
        world.pool, request_context(), run_id=str(row[0]), transport=transport
    )


async def _end(world: _World) -> ToolResponse:
    return await _handlers(world).end_session(world.pool, request_context(), world.session)


def _attachment(world: _World) -> GdbMiAttachment:
    (engine,) = world.owner._runtimes.values()
    attachment = engine._registry.get(world.session)
    assert attachment is not None
    return attachment


@pytest.mark.parametrize(
    ("state", "guest"), [("ready", "running"), ("paused", "halted"), ("torn_down", "unknown")]
)
def test_the_end_of_a_session_is_recorded_once(migrated_url: str, state: str, guest: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        attachment = _attachment(world)
        async with world.pool.connection() as conn:
            await conn.execute("UPDATE systems SET state = %s", (state,))
        answers = await asyncio.gather(_end(world), _end(world))
        assert [answer.status for answer in answers] == ["detached"] * 2
        told = [answer.data["guest_execution"] for answer in answers if answer.data.get(_GUEST)]
        assert told == [guest] and attachment.controller_exited and not attachment.failed
        detached = [] if guest == "unknown" else [("debug_detach", "completed")]
        assert await world.changes() == [("debug_attach", "completed"), *detached]

    _run(migrated_url, drive)


def test_a_session_without_gdb_ends_without_a_change(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        ended = await _end(world)
        assert ended.status == "detached" and _GUEST not in ended.data
        assert await world.changes() == []

    _run(migrated_url, drive)


@pytest.mark.parametrize("held", [False, True])
def test_a_shutdown_ends_every_gdb_and_leaves_a_held_guest_alone(
    migrated_url: str, held: bool
) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        attachment = _attachment(world)
        if held:
            async with world.pool.connection() as conn:
                row = await (await conn.execute("SELECT id FROM systems")).fetchone()
                assert row is not None
                await hold_system(conn, UUID(str(row[0])))
        async with world.owner.lifespan(world.pool):
            pass
        assert attachment.controller_exited
        detached = [] if held else [("debug_detach", "completed")]
        assert await world.changes() == [("debug_attach", "completed"), *detached]
        by_nobody = [("debug_detach", "completed", None, None, world.session, [])]
        assert _callers(migrated_url)[1:] == ([] if held else by_nobody)

    _run(migrated_url, drive)


def test_a_shutdown_does_not_wait_longer_than_its_limit(
    migrated_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    release = threading.Event()

    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        with (
            patch.object(FaultInjectDebugEngine, "detach", lambda *_: release.wait(30)),
            patch.object(runtime, "_SHUTDOWN_S", 0.2),
        ):
            async with asyncio.timeout(10), world.owner.lifespan(world.pool):
                pass
            assert (await world.changes())[-1] == ("debug_detach", None)
            release.set()
            while (await world.changes())[-1] != ("debug_detach", "completed"):
                await asyncio.sleep(0.01)

    try:
        _run(migrated_url, drive)
    finally:
        release.set()
    assert "not every gdb has left its guest in time" in caplog.text


def test_a_detached_session_is_ended_by_the_sweep_as_a_recorded_change(migrated_url: str) -> None:
    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        attachment = _attachment(world)
        await world.owner.sweep_once(world.pool)
        assert not attachment.controller_exited
        await _set(world, "UPDATE debug_sessions SET state = 'detached'")
        await world.owner.sweep_once(world.pool)
        assert attachment.controller_exited
        assert await world.changes() == [
            ("debug_attach", "completed"),
            ("debug_detach", "completed"),
        ]
        assert _callers(migrated_url)[1][2:] == (None, None, world.session, [])

    _run(migrated_url, drive)


def test_the_end_of_the_lease_ends_a_forgotten_session(migrated_url: str) -> None:
    """The guest is destroyed then, so gdb is killed and sends nothing to it."""

    async def drive(world: _World) -> None:
        await world.call("debug.list_threads")
        attachment = _attachment(world)
        await _set(world, "UPDATE debug_sessions SET created_at = now() - interval '3 hours'")
        await _set(
            world,
            "UPDATE effects SET begun_at = begun_at - interval '4 hours', "
            "closed_at = closed_at - interval '4 hours' WHERE operation = 'install'",
        )

        async def reconcile() -> None:
            async with world.pool.connection() as conn:
                await conn.set_autocommit(True)
                await sweep_expired_allocations(conn)
                await repair_dead_sessions(conn, timedelta(minutes=2), NullResetter())
                await conn.set_autocommit(False)
            await world.owner.sweep_once(world.pool)

        await reconcile()
        assert not attachment.controller_exited
        await _set(world, "UPDATE allocations SET lease_expiry = now() - interval '1 second'")
        await reconcile()
        async with world.pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT s.id, a.state FROM systems s JOIN allocations a ON a.id = allocation_id"
                )
            ).fetchone()
            assert row is not None and row[1] == "expired"
            # The worker tears the System down, as for every System without a lease.
            change, _worker = await hold_system(conn, UUID(str(row[0])))
            await release_hold(conn, change, result="completed")
            await conn.execute("UPDATE systems SET state = 'torn_down'")
        await reconcile()
        assert attachment.controller_exited and not world.owner._runtimes[_KIND].owned_session_ids()
        assert await world.changes() == [("debug_attach", "completed")]
        assert (await world.call("debug.list_threads")).data["code"] == "not_live"

    _run(migrated_url, drive)


@pytest.mark.parametrize("transport", ["gdbstub", "drgn-live"])
def test_only_a_new_gdb_session_belongs_to_the_start_of_the_server(
    migrated_url: str, transport: str
) -> None:
    async def drive(world: _World) -> None:
        await _end(world)
        started = await _start(world, transport)
        assert started.status == "live", started
        async with world.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT d.service_run IS NOT DISTINCT FROM s.id, d.service_run IS NULL "
                "FROM debug_sessions d, service_runs s WHERE d.state = 'live'"
            )
            gdb = transport == "gdbstub"
            assert await cursor.fetchall() == [(gdb, not gdb)]
        if gdb:
            world.session = started.object_id
            assert (await world.call("debug.set_breakpoint")).error_category is None

    _run(migrated_url, drive)


@pytest.mark.parametrize("kill_fails", [False, True])
def test_a_new_session_waits_until_the_gdb_of_the_old_one_has_left(
    migrated_url: str, kill_fails: bool
) -> None:
    """The port serves one connection, so the attach would get no answer before."""

    async def drive(world: _World) -> None:
        await _end(world)  # the seeded session names a port that the fake does not use
        world.session = (await _start(world)).object_id
        await world.call("debug.list_threads")
        old = _attachment(world)
        await _set(world, "UPDATE debug_sessions SET state = 'detached'")
        ended, world.session = world.session, (await _start(world)).object_id
        if kill_fails:
            with patch.object(old.controller, "kill", side_effect=OSError):
                for _ in range(2):
                    refused = await world.call("debug.list_threads")
                    assert refused.data["reason"] == "debug_cleanup_pending"
            await world.owner.sweep_once(world.pool)
        assert (await world.call("debug.set_breakpoint")).error_category is None
        assert old.controller_exited and not _attachment(world).cleanup_pending
        assert [operation for operation, _result in await world.changes()] == [
            "debug_attach",
            "debug_detach",
            "debug_attach",
            "debug_breakpoint",
        ]
        # The gdb of the old session left because of a call for the new one.
        assert _callers(migrated_url)[1][2:] == ("user-1", "s", ended, ["user-1: detach"])

    _run(migrated_url, drive)


@pytest.mark.parametrize(
    "tool",
    ["debug.list_modules", "debug.load_module_symbols", "debug.read_memory", "debug.disassemble"],
)
def test_a_platform_refusal_records_nothing(migrated_url: str, tool: str) -> None:
    async def drive(world: _World) -> None:
        # The table's disassemble arguments name no target.
        extra = {"address": 4096} if tool == "debug.disassemble" else {}
        refused = await world.call(tool, **extra)
        assert refused.error_category == ErrorCategory.NOT_IMPLEMENTED.value, refused
        assert await world.changes() == []
        assert _entries(migrated_url) == []

    _run(migrated_url, drive, live_profile("ppc64le"))
