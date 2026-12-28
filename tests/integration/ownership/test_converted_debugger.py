"""The debugger of a server that is lost during a call, on the fake provider (#3989, ADR 0902).

The server process is real and makes the call as the debug tools do. There is no case for a canceled
job, because a debugger call has none.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.domain.operations.jobs import JobKind
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import (
    _RECORDED_OPS,
    DebugRuntimeResolver,
    _op_audit,
    run_engine_op_with_resolver,
)
from kdive.providers.ports.lifecycle import TransportHandleData
from kdive.services.debug.changes import DebugChanges
from kdive.services.effects import EffectOperation
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, _resolver, run_scene
from tests.integration.ownership.service_runs import ServiceProcess, service_process
from tests.reconciler.conftest import seed_debug_session
from tests.support.effects import add_service_run

type _Dsns = Callable[[str], str]

_TOOLS = {operation: tool for tool, operation in _RECORDED_OPS.items()}
_CALLS = [EffectOperation.DEBUG_ATTACH, *_TOOLS]
CALLS = pytest.mark.parametrize("call", _CALLS)


async def _debug(
    dsn: str, credential: SecretStr, session: UUID, resolver: Any, call: EffectOperation
) -> ToolResponse:
    """Make one debugger call as the first of a server, so that it attaches before."""
    async with AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False) as pool:
        # Reading the registers changes nothing, so only its attach is recorded.
        tool = _TOOLS.get(call, "debug.read_registers")
        return await run_engine_op_with_resolver(
            pool,
            request_context(),
            str(session),
            DebugRuntimeResolver(resolver, changes=DebugChanges(pool, credential)),
            lambda _engine, _attachment: ToolResponse.success(str(session), "done"),
            audit=_op_audit(tool),
        )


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
    """The call outlives its server, so other work waits for both proofs and then goes on."""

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
            assert (await _call_again(world)).status == "done"
            claimed = await world.work()
            assert claimed is not None and claimed.id == world.job.id

    _drive(migrated_url, authority_role_dsns, drive)


@CALLS
def test_after_an_unknown_result_the_guest_must_be_replaced(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        async with _server_in(world, call) as server:
            server.kill()
            world.end_call(steps=0)
            world.accepted.clear()  # the provider kept no record
            await server.witness_end()
            await world.reconcile()
            await world.held(job="queued")

            await world.reboot()
            await world.reconcile()
            expected = [*_before(call), (call.value, "unknown")]
            assert await _operations(world) == expected

            refused = await _call_again(world)
            assert refused.data["reason"] == "change_result_unknown"
            assert refused.suggested_next_actions == ["systems.reprovision", "systems.teardown"]
            assert (await world.work()) is not None  # the queued install
            (job,) = await world.rows(
                "SELECT state, failure_context FROM jobs WHERE id = %s", world.job.id
            )
            assert job["state"] == "failed"
            assert job["failure_context"]["failure_detail_reason"] == "change_result_unknown"
            assert not world.accepted, "the provider was called"
            assert await _operations(world) == expected

    _drive(migrated_url, authority_role_dsns, drive)
