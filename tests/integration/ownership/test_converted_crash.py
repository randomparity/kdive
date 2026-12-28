"""What must hold for a forced crash, before a real provider may run one (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from kdive.domain.capacity.state import SystemState
from kdive.domain.operations.jobs import JobKind
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from tests.integration.ownership.converted import (
    Scene,
    cancel,
    request_install,
    run_scene,
    seed_built_run,
)

type _Dsns = Callable[[str], str]


async def _call_killed(world: Scene) -> None:
    await world.witness_end(await world.kill_worker_during_the_call())
    world.end_call(steps=0)
    await world.lease_expired()


async def _call_canceled(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await cancel(world)
        world.end_call(steps=0)


async def _call_failed(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        world.end_call(steps=0)


@pytest.mark.parametrize("disturb", [_call_killed, _call_canceled, _call_failed])
def test_a_guest_that_never_crashed_is_not_called_crashed(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    disturb: Callable[[Scene], Awaitable[None]],
) -> None:
    async def drive(world: Scene) -> None:
        await disturb(world)
        await world.reconcile()
        await world.work()
        await world.reconcile()
        assert world.guests.get(domain_name(world.system), FakeGuest()).logs == ()
        (row,) = await world.rows("SELECT state FROM systems WHERE id = %s", world.system)
        assert row["state"] == SystemState.CRASHING

    run_scene(migrated_url, authority_role_dsns, JobKind.FORCE_CRASH, drive)


def test_nothing_changes_the_system_while_the_crash_call_runs(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.witness_end(killed)
        await world.reconcile()
        await world.held()

    run_scene(migrated_url, authority_role_dsns, JobKind.FORCE_CRASH, drive)


@pytest.mark.parametrize("state", [SystemState.CRASHING, SystemState.CRASHED])
def test_no_kernel_is_installed_in_a_crashed_guest(
    migrated_url: str, authority_role_dsns: _Dsns, state: SystemState
) -> None:
    async def drive(world: Scene) -> None:
        run = await seed_built_run(world.pool, world.owner, world.system)
        await world.owner.execute(
            "UPDATE systems SET state = %s WHERE id = %s", (state.value, world.system)
        )
        with pytest.raises(AssertionError, match="error_category"):
            await request_install(world.pool, run, world.resolver())

    run_scene(migrated_url, authority_role_dsns, JobKind.FORCE_CRASH, drive)
