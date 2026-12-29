"""Make a recorded call of the debugger from a real server process, and lose that server."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import (
    _RECORDED_OPS,
    DebugRuntimeResolver,
    _op_audit,
    run_engine_op_with_resolver,
)
from kdive.mcp.tools.debug.sessions.lifecycle import DebugSessionHandlers
from kdive.providers.ports.lifecycle import TransportHandleData
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug.changes import DebugChanges
from kdive.services.effects import EffectOperation, own_service_run
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, _resolver, recorded
from tests.integration.ownership.service_runs import ServiceProcess, service_process
from tests.reconciler.conftest import seed_debug_session
from tests.support.effects import add_service_run

# An attach has no tool of its own.
TOOLS = {
    operation: tool
    for tool, operation in _RECORDED_OPS.items()
    if operation is not EffectOperation.DEBUG_ATTACH
}


async def debug(
    dsn: str, credential: SecretStr, session: UUID, resolver: Any, call: EffectOperation
) -> ToolResponse:
    """Make one debugger call as the first of a server, so that it attaches before.

    The end of the session is the call ``debug_detach``. An end that could not be saved is saved
    later, as the server's periodic sweep does.
    """
    # With one connection, a loss of all sessions is over after one failed attempt.
    async with AsyncConnectionPool(dsn, min_size=1, max_size=1, open=False) as pool:
        # Reading the registers changes nothing, so only its attach is recorded.
        tool = TOOLS.get(call, "debug.read_registers")
        async with pool.connection() as conn:  # as if this server had started the session
            await conn.execute(
                "UPDATE debug_sessions SET service_run = %s, state = 'live' WHERE id = %s",
                (await own_service_run(conn, credential), session),
            )
        changes = DebugChanges(pool, credential)
        runtimes = DebugRuntimeResolver(resolver, changes=changes)
        answer = await run_engine_op_with_resolver(
            pool,
            request_context(),
            str(session),
            runtimes,
            lambda _engine, _attachment: ToolResponse.success(str(session), "done"),
            audit=_op_audit(tool),
        )
        if call is EffectOperation.DEBUG_DETACH:
            handlers = DebugSessionHandlers.from_resolver(
                resolver, runtime_resolver=runtimes, secret_registry=SecretRegistry()
            )
            answer = await handlers.end_session(pool, request_context(), str(session))
        await changes.save_unsaved()
        return answer


def _child(
    dsn: str,
    credential: str,
    _system: UUID,
    domains: Any,
    guests: Any,
    accepted: Any,
    session: UUID,
    call: EffectOperation,
) -> None:
    os.setsid()  # as systemd does for a service, so that a kill also ends what it started
    resolver = _resolver(domains, guests, accepted, delayed=True)
    asyncio.run(debug(dsn, SecretStr(credential), session, resolver, call))


def stalled_child(
    dsn: str,
    credential: str,
    _system: UUID,
    domains: Any,
    guests: Any,
    accepted: Any,
    session: UUID,
) -> None:
    """A server whose gdb does not answer the attach, and which then runs on."""
    os.setsid()
    resolver = _resolver(domains, guests, accepted, delayed=False, stalls=True)
    call = debug(dsn, SecretStr(credential), session, resolver, EffectOperation.DEBUG_ATTACH)
    assert asyncio.run(call).data["code"] == "transport_stall"
    time.sleep(60)


async def add_session(world: Scene) -> UUID:
    handle = TransportHandleData(kind="gdbstub", host="127.0.0.1", port=1234).encode()
    session = await seed_debug_session(
        world.owner, UUID(world.job.payload["run_id"]), transport_handle=handle
    )
    await world.owner.execute(
        "UPDATE debug_sessions SET created_at = clock_timestamp() WHERE id = %s", (session,)
    )
    return session


@asynccontextmanager
async def server_in(world: Scene, call: EffectOperation) -> AsyncGenerator[ServiceProcess]:
    """Start a server and wait until it makes ``call``."""
    async with service_process(world, "server", _child, await add_session(world), call) as process:
        if call is not EffectOperation.DEBUG_ATTACH:
            world.end_call()  # the attach
            await world.called()
        yield process


async def call_again(world: Scene) -> ToolResponse:
    """Make a call for the same session from another start of the server."""
    (session,) = await world.rows("SELECT id FROM debug_sessions")
    _run, credential = await add_service_run(world.owner, "server")
    return await debug(
        world.dsn("kdive_server"),
        credential,
        session["id"],
        world.resolver(),
        EffectOperation.DEBUG_BREAKPOINT,
    )


async def expect_caller(world: Scene) -> None:
    """Expect the caller and session of the last change, and one entry of the reconciler."""
    ctx = request_context()
    (session,) = await world.rows("SELECT id FROM debug_sessions")
    change = (await world.rows("SELECT * FROM effects ORDER BY begun_at"))[-1]
    assert (change["requested_by"], change["requested_agent_session"], change["debug_session"]) == (
        ctx.principal,
        ctx.agent_session,
        session["id"],
    )
    entries = await world.rows(
        "SELECT principal, on_behalf_of FROM audit_log WHERE change_id = %s", change["id"]
    )
    assert entries == [{"principal": "system:reconciler", "on_behalf_of": ctx.principal}]


async def lose_server(world: Scene, call: EffectOperation, *, job: str = "queued") -> None:
    """End a call of a lost server so that nobody can tell what it did."""
    async with server_in(world, call) as server:
        server.kill()
        world.end_call(steps=0)
        world.accepted.clear()  # the provider kept no record
        await server.witness_end()
        await world.reconcile()
        await world.held(job=job)
        await world.reboot()
        await world.reconcile()
    assert (await recorded(world))[-1] == (call.value, "unknown")
    await expect_caller(world)
    refused = await call_again(world)
    assert refused.data["reason"] == "debugger_result_unknown"
    assert refused.suggested_next_actions[:2] == ["runs.boot", "control.power"]
