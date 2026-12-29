"""The debugger of a server that is lost during a call, on the fake provider (#3989, ADR 0902).

The server process is real and makes the call as the debug tools do. There is no case for a canceled
job, because a debugger call has none.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.domain.operations.jobs import JobKind, PowerAction
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import (
    _RECORDED_OPS,
    DebugRuntimeResolver,
    _op_audit,
    run_engine_op_with_resolver,
)
from kdive.mcp.tools.debug.sessions.lifecycle import DebugSessionHandlers
from kdive.providers.ports.lifecycle import TransportHandleData
from kdive.reconciler.repairs import effects as recovery
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug.changes import DebugChanges
from kdive.services.effects import EffectOperation, own_service_run
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, _resolver, request_power, run_scene
from tests.integration.ownership.current_install import (
    first,
    job_row,
    request_boot,
    request_install,
    run_installed,
)
from tests.integration.ownership.service_runs import ServiceProcess, service_process
from tests.reconciler.conftest import seed_debug_session
from tests.support.effects import add_service_run

type _Dsns = Callable[[str], str]

_TOOLS = {operation: tool for tool, operation in _RECORDED_OPS.items()}
_CALLS = [EffectOperation.DEBUG_ATTACH, *_TOOLS, EffectOperation.DEBUG_DETACH]
CALLS = pytest.mark.parametrize("call", _CALLS)


async def _debug(
    dsn: str, credential: SecretStr, session: UUID, resolver: Any, call: EffectOperation
) -> ToolResponse:
    """Make one debugger call as the first of a server, so that it attaches before.

    The end of the session is the call ``debug_detach``.
    """
    async with AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False) as pool:
        # Reading the registers changes nothing, so only its attach is recorded.
        tool = _TOOLS.get(call, "debug.read_registers")
        async with pool.connection() as conn:  # as if this server had started the session
            await conn.execute(
                "UPDATE debug_sessions SET service_run = %s, state = 'live' WHERE id = %s",
                (await own_service_run(conn, credential), session),
            )
        runtimes = DebugRuntimeResolver(resolver, changes=DebugChanges(pool, credential))
        answer = await run_engine_op_with_resolver(
            pool,
            request_context(),
            str(session),
            runtimes,
            lambda _engine, _attachment: ToolResponse.success(str(session), "done"),
            audit=_op_audit(tool),
        )
        if call is not EffectOperation.DEBUG_DETACH:
            return answer
        handlers = DebugSessionHandlers.from_resolver(
            resolver, runtime_resolver=runtimes, secret_registry=SecretRegistry()
        )
        return await handlers.end_session(pool, request_context(), str(session))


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
    asyncio.run(_debug(dsn, SecretStr(credential), session, resolver, call))


def _stalled_child(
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
    call = _debug(dsn, SecretStr(credential), session, resolver, EffectOperation.DEBUG_ATTACH)
    assert asyncio.run(call).data["code"] == "transport_stall"
    time.sleep(60)


async def _session(world: Scene) -> UUID:
    handle = TransportHandleData(kind="gdbstub", host="127.0.0.1", port=1234).encode()
    session = await seed_debug_session(
        world.owner, UUID(world.job.payload["run_id"]), transport_handle=handle
    )
    await world.owner.execute(
        "UPDATE debug_sessions SET created_at = clock_timestamp() WHERE id = %s", (session,)
    )
    return session


@asynccontextmanager
async def _server_in(world: Scene, call: EffectOperation) -> AsyncGenerator[ServiceProcess]:
    """Start a server and wait until it makes ``call``."""
    async with service_process(world, "server", _child, await _session(world), call) as process:
        if call is not EffectOperation.DEBUG_ATTACH:
            world.end_call()  # the attach
            await world.called()
        yield process


async def _call_again(world: Scene) -> ToolResponse:
    """Make a call for the same session from another start of the server."""
    (session,) = await world.rows("SELECT id FROM debug_sessions")
    _run, credential = await add_service_run(world.owner, "server")
    return await _debug(
        world.dsn("kdive_server"),
        credential,
        session["id"],
        world.resolver(),
        EffectOperation.DEBUG_BREAKPOINT,
    )


async def _operations(world: Scene) -> list[tuple[str, str | None]]:
    rows = await world.rows("SELECT operation, result FROM effects ORDER BY begun_at")
    return [(row["operation"], row["result"]) for row in rows]


def _before(call: EffectOperation) -> list[tuple[str, str | None]]:
    return [] if call is EffectOperation.DEBUG_ATTACH else [("debug_attach", "completed")]


def _drive(url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]]) -> None:
    run_scene(url, dsns, JobKind.INSTALL, drive)


@CALLS
@pytest.mark.parametrize(("steps", "result"), [(None, "completed"), (0, "nothing")])
def test_a_killed_servers_call_holds_the_system_until_it_has_ended(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    call: EffectOperation,
    steps: int | None,
    result: str,
) -> None:
    """The call outlives its server, so other work waits for both proofs.

    It then goes on only if no gdb was attached any more when the server was lost.
    """
    gdb_gone = (call, result) in (
        (EffectOperation.DEBUG_ATTACH, "nothing"),
        (EffectOperation.DEBUG_DETACH, "completed"),
    )

    async def drive(world: Scene) -> None:
        async with _server_in(world, call) as server:
            assert await _operations(world) == [*_before(call), (call.value, None)]
            server.kill()
            await world.reconcile()
            await world.held(job="queued")
            assert (await _call_again(world)).data["reason"] == "system_held"

            await server.witness_end()
            await world.reconcile()
            await world.held(job="queued")

            world.end_call(steps=steps)
            await world.held(job="queued")
            await world.reconcile()
            assert await _operations(world) == [*_before(call), (call.value, result)]
            again = await _call_again(world)
            claimed = await world.work()
            assert claimed is not None and claimed.id == world.job.id
            (job,) = await world.rows("SELECT state FROM jobs WHERE id = %s", world.job.id)
            if gdb_gone:
                assert (again.status, job["state"]) == ("done", "succeeded")
            else:
                assert again.data["reason"] == "debugger_result_unknown"
                assert job["state"] == "failed"

    _drive(migrated_url, authority_role_dsns, drive)


def test_a_stalled_gdb_holds_the_system_until_the_provider_is_done(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The server answered its caller and ended before it could prove that the call is over."""

    async def drive(world: Scene) -> None:
        session = await _session(world)
        # An end without a result is believed only in the boot of the call, so use the real ID.
        here = recovery._BOOT_ID.read_text().strip()
        async with service_process(
            world, "server", _stalled_child, session, boot_id=here
        ) as server:
            server.kill()
            await server.witness_end()
            await world.reconcile()
            await world.held(job="queued")
            world.end_call(lost=True)
            await world.reconcile()
        assert await _operations(world) == [("debug_attach", "unknown")]
        assert (await _call_again(world)).data["reason"] == "debugger_result_unknown"

    _drive(migrated_url, authority_role_dsns, drive)


async def _lose(world: Scene, call: EffectOperation, *, job: str = "queued") -> None:
    """End a call of a lost server so that nobody can tell what it did."""
    async with _server_in(world, call) as server:
        server.kill()
        world.end_call(steps=0)
        world.accepted.clear()  # the provider kept no record
        await server.witness_end()
        await world.reconcile()
        await world.held(job=job)
        await world.reboot()
        await world.reconcile()
    assert (await _operations(world))[-1] == (call.value, "unknown")
    refused = await _call_again(world)
    assert refused.data["reason"] == "debugger_result_unknown"
    assert refused.suggested_next_actions[:2] == ["runs.boot", "control.power"]


@CALLS
def test_after_an_unknown_result_only_ending_the_process_helps(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        await _lose(world, call)
        assert await world.work() is not None  # the queued install
        (job,) = await world.rows(
            "SELECT state, failure_context FROM jobs WHERE id = %s", world.job.id
        )
        assert job["state"] == "failed"
        assert job["failure_context"]["failure_detail_reason"] == "debugger_result_unknown"
        for action in (PowerAction.ON, PowerAction.CYCLE, PowerAction.RESET):
            refused = await request_power(world.pool, world.system, action)
            assert refused.data["reason"] == "debugger_result_unknown", action
        assert not world.accepted, "the provider was called"

        off = await request_power(world.pool, world.system, PowerAction.OFF)
        done = await world.work()
        assert done is not None and str(done.id) == off.object_id
        assert (await _operations(world))[-1] == ("power_off", "completed")
        assert (await request_power(world.pool, world.system, PowerAction.ON)).status == "queued"
        assert (await _call_again(world)).data["code"] == "session_outdated"

    _drive(migrated_url, authority_role_dsns, drive)


def test_after_an_unknown_result_the_guest_can_be_booted_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        await world.work()  # the install
        assert (await request_boot(world, run)).status == "queued"
        await world.work()
        assert await _operations(world) == [("install", "completed"), ("boot", "completed")]
        waiting = await request_power(world.pool, world.system, PowerAction.CYCLE)
        await _lose(world, EffectOperation.DEBUG_CONTINUE, job="succeeded")
        assert await world.work() is not None
        job = await job_row(world, waiting)
        assert job["state"] == "failed"
        assert job["failure_context"]["failure_detail_reason"] == "debugger_result_unknown"

        assert (await request_install(world, run)).data["reason"] == "debugger_result_unknown"
        # Without force the answer would be the job of the boot before the debugger call.
        refused = await request_boot(world, run)
        assert refused.data["reason"] == "debugger_result_unknown"
        assert (await request_boot(world, run, force=True)).status == "queued"
        assert await world.work() is not None
        assert (await _operations(world))[-1] == ("boot", "completed")
        assert (await _call_again(world)).data["code"] == "session_outdated"

    run_installed(migrated_url, authority_role_dsns, drive)
