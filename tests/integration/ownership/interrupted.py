"""Interrupt a recorded change of a guest that exists, the same way for every operation (#3945).

``test_converted_*.py`` checks each operation in detail. This support lets one test run for all of
them, and hides who makes the call: a worker, or a server for the debugger.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from uuid import UUID

import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import JOBS
from kdive.domain.operations.jobs import JobKind, PowerAction
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import (
    DebugRuntimeResolver,
    run_engine_op_with_resolver,
)
from kdive.services.debug.changes import DebugChanges
from kdive.services.effects import EffectOperation, own_service_run
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import (
    Scene,
    kill_service,
    run_scene,
    worker_process,
)
from tests.integration.ownership.current_install import first, request_boot
from tests.integration.ownership.guests import Guests
from tests.integration.ownership.test_converted_debugger import (
    _lose,
    _server_in,
    _session,
)
from tests.support.effects import add_service_run

type Dsns = Callable[[str], str]
type Drive = Callable[[Scene], Awaitable[None]]


@dataclass(frozen=True)
class Change:
    """One operation, the job of its scene, and what is recorded before it."""

    call: EffectOperation
    job: JobKind
    power: PowerAction = PowerAction.OFF
    before: tuple[tuple[str, str], ...] = ()

    def __str__(self) -> str:
        prefix = "reprovision-" if self.job is JobKind.REPROVISION else ""
        return f"{prefix}{self.call.value}"

    @property
    def by_server(self) -> bool:
        return self.call.startswith("debug_")

    @property
    def ends_with_its_worker(self) -> bool:
        return self.job is JobKind.AUTHORIZE_SSH_KEY

    @property
    def reached_in_a_reprovision(self) -> EffectOperation | None:
        return self.call if self.job is JobKind.REPROVISION else None

    @property
    def job_state(self) -> str:
        """The state of the scene's job while the change is open."""
        return "queued" if self.by_server else "running"


KEY = Change(EffectOperation.AUTHORIZE_SSH_KEY, JobKind.AUTHORIZE_SSH_KEY)
INSTALL = Change(EffectOperation.INSTALL, JobKind.INSTALL)
BOOT = Change(EffectOperation.BOOT, JobKind.BOOT, before=(("install", "completed"),))
POWER = [
    Change(EffectOperation(f"power_{action.value}"), JobKind.POWER, action)
    for action in (PowerAction.ON, PowerAction.OFF, PowerAction.CYCLE, PowerAction.RESET)
]
CRASH = Change(EffectOperation.FORCE_CRASH, JobKind.FORCE_CRASH)
SYSRQ = Change(EffectOperation.DIAGNOSTIC_SYSRQ, JobKind.DIAGNOSTIC_SYSRQ)
CAPTURE = Change(EffectOperation.CAPTURE_VMCORE, JobKind.CAPTURE_VMCORE)
# In these scenes an install waits for the end of the debugger's call. If the server was lost with
# its gdb attached, the state of the guest is unknown and the install is refused.
ATTACH = Change(EffectOperation.DEBUG_ATTACH, JobKind.INSTALL)
DEBUGGER = [
    ATTACH,
    *(
        Change(call, JobKind.INSTALL, before=(("debug_attach", "completed"),))
        for call in (
            EffectOperation.DEBUG_CONTINUE,
            EffectOperation.DEBUG_INTERRUPT,
            EffectOperation.DEBUG_STEP,
            EffectOperation.DEBUG_BREAKPOINT,
            EffectOperation.DEBUG_WATCHPOINT,
        )
    ),
]
REPROVISION = [
    Change(EffectOperation.TEARDOWN, JobKind.REPROVISION),
    Change(EffectOperation.PROVISION, JobKind.REPROVISION, before=(("teardown", "completed"),)),
]
RETAINED = [KEY, INSTALL, BOOT, *POWER, CRASH, SYSRQ, CAPTURE, *DEBUGGER]


def each(changes: list[Change]) -> pytest.MarkDecorator:
    return pytest.mark.parametrize("change", changes, ids=str)


async def _boot_requested(drive: Drive, world: Scene) -> None:
    """Install the kernel of the Run and make its boot the job of the scene."""
    assert await world.work() is not None
    world.accepted.clear()
    response = await request_boot(world, first(world))
    async with world.pool.connection() as conn:
        job = await JOBS.get(conn, UUID(response.object_id))
    assert job is not None
    world.operation, world.job = JobKind.BOOT, job
    await drive(world)


def run_change(url: str, dsns: Dsns, guests: Guests, change: Change, drive: Drive) -> None:
    boot = change.job is JobKind.BOOT
    run_scene(
        url,
        dsns,
        JobKind.INSTALL if boot else change.job,
        partial(_boot_requested, drive) if boot else drive,
        ssh_port=guests.port if change is KEY else None,
        power=change.power,
    )


async def expire_lease(world: Scene) -> None:
    """End the lease of a killed worker now; nobody is left to renew it, so waiting shows no more.

    The job of a server's change was not claimed and has no lease.
    """
    await world.owner.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = %s AND lease_expires_at IS NOT NULL",
        (world.job.id,),
    )


@asynccontextmanager
async def killed_during(
    world: Scene, change: Change, guests: Guests
) -> AsyncGenerator[Callable[[], Awaitable[None]]]:
    """Kill the caller during ``change``, whose call goes on; yield the witness of its end."""
    if change.by_server:
        async with _server_in(world, change.call) as server:
            server.kill()
            yield server.witness_end
        return
    if change is KEY:
        guests.block("script")
        name = await world.register()
        with worker_process(world, name) as child:
            await guests.wait("connected")
            kill_service(child)
    else:
        name = await world.kill_worker_during_the_call(change.reached_in_a_reprovision)
    await expire_lease(world)
    yield partial(world.witness_end, name)


@asynccontextmanager
async def running(
    world: Scene, change: Change, guests: Guests
) -> AsyncGenerator[Callable[[], None]]:
    """Make ``change`` in this process; yield what ends its call, and wait for its caller."""
    async with asyncio.TaskGroup() as tasks:
        if change is KEY:
            guests.block("script")
            tasks.create_task(world.work())
            await guests.wait("connected")
            yield partial(guests.unblock, "script")
            return
        if change.by_server:
            assert change.call is EffectOperation.DEBUG_ATTACH
            tasks.create_task(_attach_here(world))
            await world.called()
        else:
            tasks.create_task(world.work(delayed=True))
            await world.reached(change.call)
        yield world.end_call


async def _attach_here(world: Scene) -> None:
    """Attach the debugger as a server does, and save the end as its periodic sweep does."""
    dsn = world.dsn("kdive_server")
    session = await _session(world)
    _run, credential = await add_service_run(world.owner, "server")
    async with AsyncConnectionPool(dsn, min_size=1, max_size=1, open=False) as pool:
        async with pool.connection() as conn:  # as if this server had started the session
            await conn.execute(
                "UPDATE debug_sessions SET service_run = %s WHERE id = %s",
                (await own_service_run(conn, credential), session),
            )
        changes = DebugChanges(pool, credential)
        answer = await run_engine_op_with_resolver(
            pool,
            request_context(),
            str(session),
            DebugRuntimeResolver(world.resolver(delayed=True), changes=changes),
            lambda _engine, _attachment: ToolResponse.success(str(session), "done"),
        )
        assert answer.status == "done", answer
        await changes.save_unsaved()


async def end_call(world: Scene, change: Change, guests: Guests) -> None:
    """Let the call of a killed caller end, with nobody left to hear its result."""
    if change is KEY:
        guests.unblock("script")
        await guests.wait("ended")
    else:
        world.end_call()


async def lose_result(world: Scene, change: Change) -> None:
    """End ``change`` so that nobody can tell what it did."""
    if change.by_server:
        await _lose(world, change.call)
    else:
        await world.lose_call()
    assert await recorded(world) == [*change.before, (change.call.value, "unknown")]


async def recorded(world: Scene) -> list[tuple[str, str | None]]:
    rows = await world.rows("SELECT operation, result FROM effects ORDER BY begun_at")
    return [(row["operation"], row["result"]) for row in rows]


async def install_refused(world: Scene) -> None:
    """Expect that the waiting install failed because gdb was lost with its server."""
    (job,) = await world.rows("SELECT state, failure_context FROM jobs WHERE id = %s", world.job.id)
    assert job["state"] == "failed"
    assert job["failure_context"]["failure_detail_reason"] == "debugger_result_unknown"


async def open_change(world: Scene, change: Change) -> None:
    """Expect that ``change`` is the only unfinished one."""
    assert await recorded(world) == [*change.before, (change.call.value, None)]
