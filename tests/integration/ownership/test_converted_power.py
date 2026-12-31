"""What must hold for a recorded power action, before a real provider may run one (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import patch
from uuid import uuid4

import pytest

from kdive.domain.operations.jobs import JobKind, PowerAction
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.providers.fault_inject import work
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from tests.integration.ownership.converted import Scene, cancel, request_power, run_scene

type _Dsns = Callable[[str], str]
type _Drive = Callable[[Scene, PowerAction], Awaitable[None]]

ON, OFF, CYCLE, RESET = (
    PowerAction.ON,
    PowerAction.OFF,
    PowerAction.CYCLE,
    PowerAction.RESET,
)
EACH_ACTION = pytest.mark.parametrize("action", [ON, OFF, CYCLE, RESET])
_LOSES_DEVICES = (OFF, CYCLE)


def _run(
    url: str, dsns: _Dsns, action: PowerAction, drive: _Drive, *, max_attempts: int = 3
) -> None:
    run_scene(
        url,
        dsns,
        JobKind.POWER,
        lambda world: drive(world, action),
        max_attempts=max_attempts,
        power=action,
    )


def _guest(world: Scene) -> FakeGuest:
    return world.guests.get(domain_name(world.system), FakeGuest())


def _changed(action: PowerAction) -> FakeGuest:
    """The guest after ``action`` took place once."""
    new = FakeGuest()
    match action:
        case PowerAction.OFF:
            return FakeGuest(power=None)
        case PowerAction.CYCLE:
            return FakeGuest(power=None).started()
        case PowerAction.RESET:
            return new.started()
        case _:
            return new


async def _expect(
    world: Scene, *, job: str, results: list[str | None], calls: int, devices: str
) -> None:
    await world.expect(job=job, system="ready", results=results, calls=calls, domain=True)
    (row,) = await world.rows("SELECT state FROM system_devices")
    assert row["state"] == devices


async def _settled(
    world: Scene, action: PowerAction, *, results: list[str | None], calls: int
) -> None:
    """Expect that ``action`` took place once, and that its request and its end were audited."""
    devices = "lost" if action in _LOSES_DEVICES else "attached"
    await _expect(world, job="succeeded", results=results, calls=calls, devices=devices)
    assert _guest(world) == _changed(action)
    audited = await world.rows(
        "SELECT transition FROM audit_log WHERE tool = 'control.power' "
        "AND transition NOT LIKE 'held->%%'"
    )
    assert [row["transition"] for row in audited] == [f"power:{action.value}"] * 2


async def _worker_killed(world: Scene, action: PowerAction) -> None:
    killed = await world.kill_worker_during_the_call()
    await world.lease_expired()
    await world.reconcile()
    await world.held()
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()  # the worker is dead, but the provider is not done
    world.end_call()
    await world.reconcile()
    assert await world.work() is not None
    await _settled(world, action, results=["completed"], calls=1)


async def _late_completion(world: Scene, action: PowerAction) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.called()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call()
    assert await world.work() is not None
    await _settled(world, action, results=["completed"], calls=1)


async def _canceled(world: Scene, action: PowerAction) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        world.end_call()
    devices = "lost" if action in _LOSES_DEVICES else "attached"
    await _expect(world, job="canceled", results=["completed"], calls=1, devices=devices)
    assert await world.work() is None, "a canceled action was repeated"
    assert (await request_power(world.pool, world.system, ON)).status == "queued"


async def _unknown_result(world: Scene, action: PowerAction) -> None:
    await world.lose_call()
    assert await world.work() is None, "an unknown action was repeated by itself"
    await _expect(world, job="failed", results=["unknown"], calls=0, devices="attached")
    (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
    assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
    message = row["failure_context"]["failure_message"]
    assert "systems.reprovision" in message and "systems.teardown" in message
    refused = await request_power(world.pool, world.system, ON)
    assert refused.data["reason"] == "change_result_unknown", refused
    assert refused.suggested_next_actions == ["systems.reprovision", "systems.teardown"]


_CASES: dict[FakeCase, _Drive] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.POWER]))
@EACH_ACTION
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, action: PowerAction, case: FakeCase
) -> None:
    _run(migrated_url, authority_role_dsns, action, _CASES[case])


@EACH_ACTION
def test_an_undisturbed_action(
    migrated_url: str, authority_role_dsns: _Dsns, action: PowerAction
) -> None:
    async def drive(world: Scene, action: PowerAction) -> None:
        assert await world.work() is not None
        await _settled(world, action, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, action, drive)


@EACH_ACTION
def test_an_action_that_never_reached_the_guest_is_repeated(
    migrated_url: str, authority_role_dsns: _Dsns, action: PowerAction
) -> None:
    async def drive(world: Scene, action: PowerAction) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        await world.lease_expired()
        assert await world.work() is not None
        await _settled(world, action, results=["nothing", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, action, drive)


@EACH_ACTION
def test_after_a_failed_call_only_on_and_off_are_repeated(
    migrated_url: str, authority_role_dsns: _Dsns, action: PowerAction
) -> None:
    async def drive(world: Scene, action: PowerAction) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            world.end_call(steps=0)
        if action in (ON, OFF):
            await _expect(world, job="queued", results=["partial"], calls=1, devices="attached")
            assert await world.work() is not None
            await _settled(world, action, results=["partial", "completed"], calls=2)
            return
        await _expect(world, job="failed", results=["partial"], calls=1, devices="attached")
        await _not_repeated(world, "control_failure")

    _run(migrated_url, authority_role_dsns, action, drive)


async def _not_repeated(world: Scene, category: str) -> None:
    (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
    assert row["error_category"] == category
    assert row["failure_context"]["failure_detail_reason"] == "power_not_repeated"
    assert "control.power" in row["failure_context"]["failure_message"]


def test_a_cycle_that_ended_halfway_is_not_repeated(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene, _action: PowerAction) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=1)
        await world.reconcile()
        await world.lease_expired()
        assert await world.work() is not None
        await _expect(world, job="failed", results=["partial"], calls=1, devices="lost")
        await _not_repeated(world, "infrastructure_failure")
        assert (await request_power(world.pool, world.system, ON)).status == "queued"
        assert await world.work() is not None
        assert _guest(world).power is not None

    _run(migrated_url, authority_role_dsns, CYCLE, drive)


@EACH_ACTION
def test_a_lost_reply_does_not_end_the_call(
    migrated_url: str, authority_role_dsns: _Dsns, action: PowerAction
) -> None:
    async def drive(world: Scene, action: PowerAction) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        await world.held(job="queued")
        world.end_call()
        await world.reconcile()
        assert await world.work() is not None
        await _settled(world, action, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, action, drive)


def test_a_failing_action_delays_a_teardown_by_one_call(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene, _action: PowerAction) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            teardown = await world.request_teardown()
            assert await world.work() is None, "the hold was skipped"
            world.end_call(steps=0)
        await _expect(world, job="queued", results=["partial"], calls=1, devices="attached")
        refused = await world.work()
        assert refused is not None and refused.id == world.job.id
        await _expect(world, job="failed", results=["partial"], calls=1, devices="attached")
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "system_not_ready"
        done = await world.work()
        assert done is not None and str(done.id) == teardown

    _run(migrated_url, authority_role_dsns, OFF, drive)


def test_an_action_that_waited_for_an_unknown_one_fails(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene, _action: PowerAction) -> None:
        waiting = await request_power(world.pool, world.system, ON)
        assert waiting.status == "queued"
        await world.lose_call()
        assert await world.work() is not None
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", waiting.object_id)
        assert (row["state"], row["attempt"]) == ("failed", 1)
        assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
        assert len(world.accepted) == 0

    _run(migrated_url, authority_role_dsns, RESET, drive)


@EACH_ACTION
def test_a_guest_of_another_system_is_left_alone(
    migrated_url: str, authority_role_dsns: _Dsns, action: PowerAction
) -> None:
    async def drive(world: Scene, action: PowerAction) -> None:
        name = domain_name(world.system)
        world.domains[name] = uuid4()
        assert await world.work() is not None
        assert await world.work() is None, "a refused action was repeated"
        assert _guest(world) == FakeGuest() and not world.accepted
        (row,) = await world.rows("SELECT state, failure_context AS f FROM jobs")
        assert row["state"] == "failed"
        assert row["f"]["failure_detail_reason"] == "domain_ownership_unproved"
        assert "restarted" not in row["f"]["failure_message"]
        world.domains[name] = world.system
        assert (await request_power(world.pool, world.system, ON)).status == "queued"

    _run(migrated_url, authority_role_dsns, action, drive)
