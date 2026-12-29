"""Which debug tools record a change of the System, on the fake provider (#3989)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from fastmcp import Client, FastMCP
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import DebugSessionState
from kdive.domain.catalog.resources import ResourceKind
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
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.debug.gdb import FaultInjectDebugEngine
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.services.debug.changes import DebugChanges
from tests.mcp.debug.session_support import pool as open_pool
from tests.mcp.debug.session_support import request_context, seed_live_session
from tests.support.effects import add_service_run, hold_system

_MODULES = (breakpoints, execution, memory, modules, stack, threads, watchpoints)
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
        self, pool: AsyncConnectionPool, session: str, client: Client, owner: DebugRuntimeResolver
    ) -> None:
        self.pool, self.session, self.client, self.owner = pool, session, client, owner

    async def call(self, tool: str) -> ToolResponse:
        arguments = {"session_id": self.session, **_TOOLS[tool][0]}
        result = await self.client.call_tool(tool, arguments, raise_on_error=False)
        assert result.structured_content is not None, result
        return ToolResponse.model_validate(result.structured_content)

    async def changes(self) -> list[tuple[Any, ...]]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute("SELECT operation, result FROM effects ORDER BY begun_at")
            rows = await cursor.fetchall()
        return [row for row in rows if row[0].startswith("debug_")]


@asynccontextmanager
async def _world(url: str) -> AsyncGenerator[_World]:
    async with open_pool(url) as pool:
        session = await seed_live_session(pool, state=DebugSessionState.LIVE, accel="kvm")
        async with pool.connection() as conn:
            _run, credential = await add_service_run(conn, "server")
            # The seeded allocation is not in use yet, which a debug session never sees.
            await conn.execute("UPDATE allocations SET state = 'active'")
            await conn.execute("UPDATE resources SET kind = 'fault-inject'")
            cursor = await conn.execute("SELECT id, domain_name FROM systems")
            row = await cursor.fetchone()
        assert row is not None
        inventory = FaultInjectInventory()
        inventory.record(row[0], row[1])
        provider = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
        owner = DebugRuntimeResolver(
            ProviderResolver({ResourceKind.FAULT_INJECT: provider}),
            changes=DebugChanges(pool, credential),
        )
        app: FastMCP = FastMCP(name="t")
        registrar.register(app, pool, owner)
        async with Client(app) as client:
            yield _World(pool, session, client, owner)


def _run(url: str, drive: Callable[[_World], Awaitable[None]]) -> None:
    async def run() -> None:
        async with asyncio.timeout(60), _world(url) as world:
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
