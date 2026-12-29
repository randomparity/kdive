"""A change that a run of the server or reconciler owns, without a job (#3989, ADR 0902).

The queued install in each scene shows what a hold means to others: it waits, and nothing else is
done to it. There is no case for a canceled job, because these changes have none.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest

from kdive.domain.operations.jobs import JobKind
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.reconciler.repairs import effects as recovery
from kdive.services import effects
from kdive.services.effects import EffectResult
from tests.integration.ownership.converted import Scene, _shared_inventory, run_scene
from tests.integration.ownership.service_runs import (
    begin,
    detach,
    nothing_to_settle,
    service_process,
)
from tests.reconciler.conftest import connect
from tests.support.effects import add_service_run

type _Dsns = Callable[[str], str]
SERVICES = pytest.mark.parametrize("service", ["server", "reconciler"])


def _drive(url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]]) -> None:
    run_scene(url, dsns, JobKind.INSTALL, drive)


async def _held(world: Scene) -> None:
    await world.held(job="queued")


async def _released(world: Scene, result: str, *, by: str, calls: int = 1) -> None:
    """Expect the change closed, the install untouched and free to start, and no second call."""
    await world.expect(job="queued", system="ready", results=[result], calls=calls, domain=True)
    (row,) = await world.rows("SELECT closed_by FROM effects")
    assert row["closed_by"] == by
    audits = await world.rows(
        "SELECT tool, transition, on_behalf_of, change_id = (SELECT id FROM effects) AS linked "
        "FROM audit_log WHERE principal = 'system:reconciler'"
    )
    recovered = {
        "tool": "debug.end_session",
        "transition": f"held->recovered:{result}",
        "on_behalf_of": None,  # as for a change from before 0233
        "linked": True,
    }
    assert audits == ([recovered] if by == "recovery" else [])
    claimed = await world.work()
    assert claimed is not None and claimed.id == world.job.id


@SERVICES
@pytest.mark.parametrize(("steps", "result"), [(None, "completed"), (0, "nothing")])
def test_a_killed_services_change_waits_for_both_proofs(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    service: str,
    steps: int | None,
    result: str,
) -> None:
    """The call outlives its service, as a request does that libvirt accepted."""

    async def drive(world: Scene) -> None:
        async with service_process(world, service) as process:
            process.kill()
            await world.reconcile()
            await _held(world)

            await process.witness_end()
            await world.reconcile()
            await _held(world)

            world.end_call(steps=steps)
            await _held(world)
            await world.reconcile()
            await _released(world, result, by="recovery")

    _drive(migrated_url, authority_role_dsns, drive)


@SERVICES
def test_finished_work_does_not_release_the_change_of_a_service_that_may_still_run(
    migrated_url: str, authority_role_dsns: _Dsns, service: str
) -> None:
    async def drive(world: Scene) -> None:
        async with service_process(world, service) as process:
            process.kill()
            world.end_call()
            await world.reconcile()
            await _held(world)
            await process.witness_end()
            await world.reconcile()
            await _released(world, "completed", by="recovery")

    _drive(migrated_url, authority_role_dsns, drive)


@SERVICES
def test_an_unknown_result_ends_the_hold_and_repeats_nothing(
    migrated_url: str, authority_role_dsns: _Dsns, service: str
) -> None:
    async def drive(world: Scene) -> None:
        async with service_process(world, service) as process:
            process.kill()
            world.end_call(steps=0)
            world.accepted.clear()  # the provider kept no record
            await process.witness_end()
            await world.reconcile()
            await _held(world)

            await world.reboot()
            await world.reconcile()
            await _released(world, "unknown", by="recovery", calls=0)

    _drive(migrated_url, authority_role_dsns, drive)


@SERVICES
def test_a_service_finishes_its_own_change(
    migrated_url: str, authority_role_dsns: _Dsns, service: str
) -> None:
    async def drive(world: Scene) -> None:
        _run, credential = await add_service_run(world.owner, service)
        work = FaultInjectWork(
            _shared_inventory(world.domains, world.guests), accepted=world.accepted
        )
        dsn = world.dsn(f"kdive_{service}")
        assert await detach(dsn, credential, world.system, work, nothing_to_settle)
        await _released(world, "completed", by="service")

    _drive(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("first", ["service", "recovery"])
def test_a_service_and_recovery_do_not_both_finish_a_change(
    migrated_url: str, authority_role_dsns: _Dsns, first: str
) -> None:
    """The service lost the reply, so recovery may close the change while the service still runs."""

    async def drive(world: Scene) -> None:
        _run, credential = await add_service_run(world.owner, "server")
        work = FaultInjectWork(
            _shared_inventory(world.domains, world.guests), accepted=world.accepted
        )
        leading, go, settled = asyncio.Event(), asyncio.Event(), []
        audit = recovery._audit

        async def hold_lock() -> None:
            leading.set()
            await go.wait()

        async def slow_audit(*args: Any) -> None:
            await hold_lock()
            await audit(*args)

        async def settle() -> None:
            settled.append(True)
            if first == "service":
                await hold_lock()

        async with (
            await connect(world.dsn("kdive_server")) as server,
            await connect(world.dsn("kdive_reconciler")) as reconciler,
        ):
            change = await begin(server, world.system, credential)
            work.run(change.call, world.system, change.domain_name, ("debug",))
            assert await effects.record_return(server, change, None, credential=credential)
            await _held(world)

            async def finish() -> bool:
                return await effects.finish(
                    server, change, EffectResult.COMPLETED, settle, credential=credential
                )

            async def recover() -> bool:
                return await recovery.recover_unfinished_effects(reconciler, world.resolver()) == 1

            with patch.object(recovery, "_audit", slow_audit):
                leader, follower = (finish, recover) if first == "service" else (recover, finish)
                led = asyncio.create_task(leader())
                await leading.wait()
                followed = asyncio.create_task(follower())
                waiter = reconciler if first == "service" else server
                blocked = "SELECT pg_blocking_pids(%s) <> '{}' AS yes"
                while not (await world.rows(blocked, waiter.info.backend_pid))[0]["yes"]:
                    await asyncio.sleep(0.01)
                go.set()
                assert (await led, await followed) == (True, False)
        assert settled == ([True] if first == "service" else [])
        await _released(world, "completed", by=first)

    _drive(migrated_url, authority_role_dsns, drive)
