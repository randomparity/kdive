"""What must hold for a reprovision, for each of its two recorded calls and between them (#3941)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from psycopg import AsyncConnection

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import Job, JobKind, dispatch_lane_for_kind
from kdive.jobs import queue
from kdive.jobs.handlers import change_guard, systems
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.payloads import ReprovisionPayload
from kdive.services.effects import EffectOperation
from tests.integration.ownership.converted import AUTH, Scene
from tests.integration.ownership.test_converted import _cancel
from tests.integration.ownership.test_converted import _run as _run_scene

PROVISION, TEARDOWN = EffectOperation.PROVISION, EffectOperation.TEARDOWN
EACH_CALL = pytest.mark.parametrize("call", [TEARDOWN, PROVISION])
_TEARDOWN_LANE = dispatch_lane_for_kind(JobKind.TEARDOWN)
type _Dsns = Callable[[str], str]


def _run(
    url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]], *, max_attempts: int = 3
) -> None:
    _run_scene(url, dsns, JobKind.REPROVISION, drive, max_attempts=max_attempts)


def _before(call: EffectOperation) -> list[str | None]:
    return [] if call is TEARDOWN else ["completed"]


async def _replaced(world: Scene, *, results: list[str | None] | None = None) -> None:
    """Expect the new guest, published once, after one call for each entry of ``results``."""
    expected = results or ["completed", "completed"]
    await world.expect(
        job="succeeded", system="ready", results=expected, calls=len(expected), domain=True
    )
    (row,) = await world.rows(
        "SELECT target_fingerprint = payload->>'profile_digest' AS applied, "
        "(SELECT count(*) FROM system_devices) AS devices FROM systems, jobs WHERE jobs.id = %s",
        world.job.id,
    )
    assert row == {"applied": True, "devices": 0}


async def _failed(
    world: Scene,
    *,
    job: str,
    results: list[str | None],
    calls: int,
    domain: bool,
    category: str = "reprovision_incomplete",
) -> None:
    await world.expect(job=job, system="failed", results=results, calls=calls, domain=domain)
    (row,) = await world.rows(
        "SELECT failure_category, (SELECT string_agg(state, ',') FROM system_devices) AS devices "
        "FROM systems"
    )
    assert row == {"failure_category": category, "devices": "lost"}


async def _teardown_jobs(world: Scene) -> list[str]:
    return [
        row["state"] for row in await world.rows("SELECT state FROM jobs WHERE kind='teardown'")
    ]


async def _removed(world: Scene, *, job: str, results: list[str | None], calls: int) -> None:
    """Run the System's teardown job, and expect that nothing remains."""
    assert await world.work(lane=_TEARDOWN_LANE) is not None
    await world.expect(job=job, system="failed", results=results, calls=calls, domain=False)


async def _worker_killed(world: Scene, call: EffectOperation) -> None:
    killed = await world.kill_worker_during_the_call(call)
    await world.lease_expired()
    await world.reconcile()
    await world.held()
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()  # the worker is dead, but the provider is not done
    world.end_call()
    await world.held()
    await world.reconcile()
    assert await world.work() is not None
    await _replaced(world)


async def _late_completion(world: Scene, call: EffectOperation) -> None:
    """The worker lost its claim during the call, so it may not go on or publish."""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.reached(call)
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call()
    done = [*_before(call), "completed"]
    await world.expect(
        job="running",
        system="reprovisioning",
        results=done,
        calls=len(done),
        domain=call is PROVISION,
    )
    assert await world.work() is not None
    await _replaced(world)


async def _canceled(world: Scene, call: EffectOperation) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.reached(call)
        await _cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        world.end_call()
    await world.reconcile()
    done = [*_before(call), "completed"]
    await _failed(world, job="canceled", results=done, calls=len(done), domain=call is PROVISION)
    if call is TEARDOWN:
        assert await _teardown_jobs(world) == [], "nothing is left to remove"
    else:
        await _removed(world, job="canceled", results=[*done, "completed"], calls=3)


async def _unknown_result(world: Scene, call: EffectOperation) -> None:
    killed = await world.kill_worker_during_the_call(call)
    world.end_call(steps=1 if call is PROVISION else 0)
    world.accepted.clear()  # the provider kept no record
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()
    await world.reboot()
    await world.reconcile()
    done = [*_before(call), "unknown"]
    await _failed(world, job="failed", results=done, calls=0, domain=True)
    await world.reconcile()
    assert await world.work() is None, "an unknown change was repeated by itself"
    (job,) = await world.rows(
        "SELECT failure_context->>'failure_message' AS message, "
        "failure_context ? 'teardown_recovery_reason' AS retry FROM jobs WHERE id = %s",
        world.job.id,
    )
    queued = await _teardown_jobs(world)
    if call is TEARDOWN:
        assert queued == [], "an unknown teardown was repeated by itself"
        assert (
            "recovery fails the System and queues no teardown; call systems.teardown"
            in (job["message"])
        )
        await world.request_teardown()
    else:
        assert queued == ["queued"]
        assert "recovery fails the System and queues a teardown" in job["message"]
    assert not job["retry"], "a reprovision has no automatic teardown retry"
    await _removed(world, job="failed", results=[*done, "completed"], calls=1)


_CASES: dict[FakeCase, Callable[[Scene, EffectOperation], Awaitable[None]]] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@EACH_CALL
@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.REPROVISION]))
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, case: FakeCase, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        await _CASES[case](world, call)

    _run(migrated_url, authority_role_dsns, drive)


def test_an_undisturbed_reprovision(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _replaced(world)
        rows = await world.rows("SELECT operation, claim_number FROM effects ORDER BY begun_at")
        assert rows == [
            {"operation": "teardown", "claim_number": 1},
            {"operation": "provision", "claim_number": 1},
        ]
        await world.reconcile()
        await _replaced(world)

    _run(migrated_url, authority_role_dsns, drive)


@EACH_CALL
def test_a_witness_outage_keeps_the_hold(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    """The provider is done, but nothing has shown that the worker is dead."""

    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call(call)
        world.end_call()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        await world.witness_end(killed)
        await world.reconcile()
        assert await world.work() is not None
        await _replaced(world)

    _run(migrated_url, authority_role_dsns, drive)


def _between_the_calls(meanwhile: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``meanwhile`` once, after the teardown is saved and before the provision begins."""
    original, waiting = systems._bootstrap_key_material, [meanwhile]

    async def interrupted(*args: Any) -> Any:
        if waiting:
            await waiting.pop()()
        return await original(*args)

    return patch.object(systems, "_bootstrap_key_material", interrupted)


@pytest.mark.parametrize("successor", ["none", "calling", "finished"])
def test_a_worker_that_lost_its_claim_between_the_calls_makes_no_second_call(
    migrated_url: str, authority_role_dsns: _Dsns, successor: str
) -> None:
    async def drive(world: Scene) -> None:
        tasks: list[asyncio.Task[Job | None]] = []

        async def replaced_by_successor() -> None:
            await world.lease_expired()
            if successor == "finished":
                assert await world.work() is not None
            elif successor == "calling":
                tasks.append(asyncio.create_task(world.work(delayed=True)))
                await world.called()

        with _between_the_calls(replaced_by_successor):
            await world.work(renew=False)
        calls = {"none": 1, "calling": 2, "finished": 2}[successor]
        assert len(world.accepted) == calls, "a worker without the claim called the provider"
        if successor == "calling":
            await world.held()
            world.end_call()
            assert await tasks[0] is not None
        elif successor == "none":
            assert await world.work() is not None
        await _replaced(world)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("ended", ["canceled", "failed"])
def test_a_job_that_ends_between_the_calls_fails_the_system_and_queues_nothing(
    migrated_url: str, authority_role_dsns: _Dsns, ended: str
) -> None:
    async def drive(world: Scene) -> None:
        async def end() -> None:
            await (_cancel(world) if ended == "canceled" else world.lease_expired())
            await world.reconcile()

        with _between_the_calls(end):
            await world.work(renew=ended == "canceled")
        await world.reconcile()
        await _failed(world, job=ended, results=["completed"], calls=1, domain=False)
        assert await _teardown_jobs(world) == []

    _run(migrated_url, authority_role_dsns, drive, max_attempts=1)


@pytest.mark.parametrize("requested", ["during the first call", "between the calls"])
def test_a_teardown_takes_the_system_between_the_calls(
    migrated_url: str, authority_role_dsns: _Dsns, requested: str
) -> None:
    """The reprovision then succeeds without a second call and leaves the System torn down."""

    async def drive(world: Scene) -> None:
        async def tear_down() -> None:
            if requested == "between the calls":
                await world.request_teardown()
            assert await world.work(lane=_TEARDOWN_LANE) is not None

        with _between_the_calls(tear_down):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(delayed=True))
                await world.called()
                if requested == "during the first call":
                    await world.request_teardown()
                    assert await world.work(lane=_TEARDOWN_LANE) is None, "the hold was skipped"
                world.end_call()
        for _ in range(2):
            await world.expect(
                job="succeeded",
                system="torn_down",
                results=["completed", "completed"],
                calls=2,
                domain=False,
            )
            assert await _teardown_jobs(world) == ["succeeded"]
            await world.reconcile()
            assert await world.work() is None

    _run(migrated_url, authority_role_dsns, drive)


@EACH_CALL
def test_a_provider_error_fails_the_system_and_job_together(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.reached(call)
            world.end_call(steps=0)
        done = [*_before(call), "partial"]
        await _failed(
            world,
            job="failed",
            results=done,
            calls=len(done),
            domain=call is TEARDOWN,
            category="infrastructure_failure",
        )

    _run(migrated_url, authority_role_dsns, drive)


@EACH_CALL
def test_a_failure_after_the_lease_expired_repeats_only_the_teardown(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True, renew=False))
            await world.reached(call)
            await world.lease_expired()
            world.end_call(steps=0)
        assert await world.work() is not None
        done = [*_before(call), "partial"]
        if call is TEARDOWN:
            await _replaced(world, results=[*done, "completed", "completed"])
        else:
            await _failed(
                world,
                job="failed",
                results=done,
                calls=2,
                domain=False,
                category="infrastructure_failure",
            )

    _run(migrated_url, authority_role_dsns, drive)


@EACH_CALL
def test_a_call_that_ended_without_effect_is_made_again(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call(call))
        world.end_call(steps=0)
        await world.reconcile()
        await world.lease_expired()
        assert await world.work() is not None
        after: list[str | None] = ["completed"] if call is PROVISION else ["completed"] * 2
        await _replaced(world, results=[*_before(call), "nothing", *after])

    _run(migrated_url, authority_role_dsns, drive)


@EACH_CALL
def test_a_reply_that_could_not_be_saved_is_not_asked_for_again(
    migrated_url: str, authority_role_dsns: _Dsns, call: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        original, failing = systems.finish, [call]

        async def finish(conn: AsyncConnection, change: Any, *args: Any, **kwargs: Any) -> bool:
            if failing and change.operation == failing[0]:
                failing.clear()
                raise psycopg.errors.DeadlockDetected("deadlock detected")
            return await original(conn, change, *args, **kwargs)

        with patch.object(systems, "finish", finish):
            assert await world.work() is not None
            done = [*_before(call), "completed"]
            await world.expect(
                job="queued",
                system="reprovisioning",
                results=done,
                calls=len(done),
                domain=call is PROVISION,
            )
            assert await world.work() is not None
        await _replaced(world)

    _run(migrated_url, authority_role_dsns, drive)


async def _request_again(world: Scene) -> UUID:
    """Ask for the same profile again, which reuses the job of the first request."""
    (row,) = await world.rows(
        "UPDATE systems SET state = 'reprovisioning' WHERE id = %s RETURNING target_fingerprint",
        world.system,
    )
    job, restarted = await queue.enqueue_with_status(
        world.owner,
        JobKind.REPROVISION,
        ReprovisionPayload(system_id=str(world.system), profile_digest=row["target_fingerprint"]),
        AUTH,
        world.job.dedup_key,
        recycle=queue.JobRecyclePolicy.TERMINAL_OR_CANCELED,
    )
    assert restarted
    return job.id


def test_a_repeated_request_does_not_publish_the_result_of_the_earlier_one(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        assert await _request_again(world) == world.job.id
        assert await world.work() is not None
        await _replaced(world, results=["completed"] * 4)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_repeated_request_canceled_before_its_first_call_leaves_the_guest(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _request_again(world)
        await _cancel(world)
        await world.reconcile()
        await world.expect(
            job="canceled",
            system="failed",
            results=["completed", "completed"],
            calls=2,
            domain=True,
        )
        assert await _teardown_jobs(world) == []

    _run(migrated_url, authority_role_dsns, drive)


def test_a_worker_without_a_boot_id_leaves_the_guest_for_an_explicit_teardown(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.owner.execute(
            "UPDATE resources SET kind = %s", (ResourceKind.LOCAL_LIBVIRT.value,)
        )

        async def no_boot_id(*_args: Any, **_kwargs: Any) -> bool:
            return False

        with patch.object(change_guard, "worker_has_boot_id", no_boot_id):
            assert await world.work() is not None
        await world.reconcile()
        await world.expect(job="failed", system="failed", results=[], calls=0, domain=True)
        assert await _teardown_jobs(world) == []
        await world.request_teardown()
        await _removed(world, job="failed", results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)
