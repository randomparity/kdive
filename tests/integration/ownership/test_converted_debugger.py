"""The debugger of a server that is lost during a call, on the fake provider (#3989, ADR 0902).

The server process is real and makes the call as the debug tools do. There is no case for a canceled
job, because a debugger call has none.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.domain.operations.jobs import JobKind, PowerAction, dispatch_lane_for_kind
from kdive.mcp.tools.debug.operations.runtime import DebugRuntimeResolver
from kdive.mcp.tools.debug.sessions.lifecycle import DebugSessionHandlers
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.reconciler.repairs import effects as recovery
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug.changes import DebugChanges
from kdive.services.effects import EffectOperation
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, recorded, request_power, run_scene
from tests.integration.ownership.current_install import (
    first,
    job_row,
    request_boot,
    request_install,
    run_installed,
)
from tests.integration.ownership.debugger import (
    TOOLS,
    add_session,
    call_again,
    lose_server,
    server_in,
    stalled_child,
)
from tests.integration.ownership.service_runs import service_process
from tests.support.effects import add_service_run

type _Dsns = Callable[[str], str]

_CALLS = [EffectOperation.DEBUG_ATTACH, *TOOLS, EffectOperation.DEBUG_DETACH]
CALLS = pytest.mark.parametrize("call", _CALLS)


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
        async with server_in(world, call) as server:
            assert await recorded(world) == [*_before(call), (call.value, None)]
            server.kill()
            await world.reconcile()
            await world.held(job="queued")
            assert (await call_again(world)).data["reason"] == "system_held"

            await server.witness_end()
            await world.reconcile()
            await world.held(job="queued")

            world.end_call(steps=steps)
            await world.held(job="queued")
            await world.reconcile()
            assert await recorded(world) == [*_before(call), (call.value, result)]
            again = await call_again(world)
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
        session = await add_session(world)
        # An end without a result is believed only in the boot of the call, so use the real ID.
        here = recovery._BOOT_ID.read_text().strip()
        async with service_process(world, "server", stalled_child, session, boot_id=here) as server:
            server.kill()
            await server.witness_end()
            await world.reconcile()
            await world.held(job="queued")
            world.end_call(lost=True)
            await world.reconcile()
        assert await recorded(world) == [("debug_attach", "unknown")]
        assert (await call_again(world)).data["reason"] == "debugger_result_unknown"

    _drive(migrated_url, authority_role_dsns, drive)


@CALLS
def test_after_an_unknown_result_only_ending_the_process_helps(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        await lose_server(world, call)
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
        assert (await recorded(world))[-1] == ("power_off", "completed")
        assert (await request_power(world.pool, world.system, PowerAction.ON)).status == "queued"
        assert (await call_again(world)).data["code"] == "session_outdated"

    _drive(migrated_url, authority_role_dsns, drive)


def test_after_an_unknown_result_the_guest_can_be_booted_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        await world.work()  # the install
        assert (await request_boot(world, run)).status == "queued"
        await world.work()
        assert await recorded(world) == [("install", "completed"), ("boot", "completed")]
        waiting = await request_power(world.pool, world.system, PowerAction.CYCLE)
        await lose_server(world, EffectOperation.DEBUG_CONTINUE, job="succeeded")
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
        assert (await recorded(world))[-1] == ("boot", "completed")
        assert (await call_again(world)).data["code"] == "session_outdated"

    run_installed(migrated_url, authority_role_dsns, drive)


def test_an_attach_to_a_guest_of_another_system_is_refused_without_a_session(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await job_row(world, await request_boot(world, run))
        assert await world.work(lane=dispatch_lane_for_kind(JobKind.BOOT)) is not None
        _service, credential = await add_service_run(world.owner, "server")
        async with AsyncConnectionPool(world.dsn("kdive_server"), open=False) as pool:
            handlers = DebugSessionHandlers.from_resolver(
                world.resolver(),
                runtime_resolver=DebugRuntimeResolver(
                    world.resolver(), changes=DebugChanges(pool, credential)
                ),
                secret_registry=SecretRegistry(),
            )
            world.domains[domain_name(world.system)] = uuid4()
            refused = await handlers.start_session(pool, request_context(), run_id=str(run))
            assert refused.data.get("reason") == "domain_ownership_unproved", refused
            assert not await world.rows("SELECT 1 FROM debug_sessions")
            world.domains[domain_name(world.system)] = world.system
            started = await handlers.start_session(pool, request_context(), run_id=str(run))
            assert started.error_category is None, started

    _drive(migrated_url, authority_role_dsns, drive)
