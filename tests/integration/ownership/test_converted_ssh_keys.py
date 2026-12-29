"""What must hold for an SSH key change, with real workers and a fake ``ssh`` program (#3941)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest

from kdive.domain.operations.jobs import JobKind, dispatch_lane_for_kind
from kdive.jobs import queue
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.handlers.connectivity import ssh_authorize
from tests.integration.ownership.converted import (
    AGENT_KEY,
    AUTH,
    Scene,
    cancel,
    kill_service,
    request_replacement,
    run_scene,
    worker_process,
)
from tests.integration.ownership.guests import Guests
from tests.support.effects import hold_system, release_hold
from tests.support.worker_fence import claim_job

type _Dsns = Callable[[str], str]
type _Drive = Callable[[Scene], Awaitable[None]]
type _Run = Callable[..., None]
_REPROVISION_LANE = dispatch_lane_for_kind(JobKind.REPROVISION)


@pytest.fixture
def run(migrated_url: str, authority_role_dsns: _Dsns, guests: Guests) -> _Run:
    """Run a test on a ``ready`` System whose key change was requested."""

    def start(drive: _Drive) -> None:
        run_scene(
            migrated_url,
            authority_role_dsns,
            JobKind.AUTHORIZE_SSH_KEY,
            drive,
            ssh_port=guests.port,
        )

    return start


async def _expect(world: Scene, job: str, results: list[str | None]) -> None:
    await world.expect(job=job, system="ready", results=results, calls=0, domain=True)


async def _kill_during(world: Scene, guests: Guests, event: str) -> str:
    """Kill the worker once its call has reached ``event``, and let its lease run out."""
    name = await world.register()
    with worker_process(world, name) as child:
        await guests.wait(event)
        kill_service(child)
    await world.lease_expired()
    await world.reconcile()
    await world.held()
    return name


async def _replace_guest(world: Scene, guests: Guests) -> None:
    """Reprovision the System; its new guest gets the address of the old one."""
    payload = await request_replacement(world.owner, world.system)
    job = await queue.enqueue(
        world.owner, JobKind.REPROVISION, payload, AUTH, f"{world.system}:reprovision"
    )
    assert await world.work(lane=_REPROVISION_LANE) is not None
    guests.start("second")
    (row,) = await world.rows("SELECT state FROM jobs WHERE id = %s", job.id)
    assert row["state"] == "succeeded"


async def _worker_killed(world: Scene, guests: Guests) -> None:
    guests.block("script")
    killed = await _kill_during(world, guests, "connected")
    guests.unblock("script")
    await guests.wait("ended")
    await world.reconcile()
    await world.held()  # the call has ended, but nothing has shown that the worker did
    await world.witness_end(killed)
    await world.held()
    await world.reconcile()
    await _expect(world, "running", ["partial"])
    assert await world.work() is not None
    await _expect(world, "succeeded", ["partial", "completed"])
    assert guests.count("connected") == 2


async def _late_completion(world: Scene, guests: Guests) -> None:
    """The worker lost its claim during the call, so it saves only what the call did."""
    guests.block("script")
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(renew=False))
        await guests.wait("connected")
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        guests.unblock("script")
    await _expect(world, "running", ["completed"])
    assert await world.work() is not None
    await _expect(world, "succeeded", ["completed"])
    assert guests.count("connected") == 1, "a completed change was made again"


async def _canceled(world: Scene, guests: Guests) -> None:
    guests.block("script")
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work())
        await guests.wait("connected")
        await cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        guests.unblock("script")
    await world.reconcile()
    await _expect(world, "canceled", ["completed"])
    assert await world.work() is None


async def _unknown_result(world: Scene, guests: Guests) -> None:
    """The script ended, but no worker was left to hear it."""
    guests.block("reply")
    killed = await _kill_during(world, guests, "ended")
    guests.unblock("reply")
    await world.witness_end(killed)
    await world.reconcile()
    await _expect(world, "running", ["partial"])
    assert await world.work() is not None
    await _expect(world, "succeeded", ["partial", "completed"])


_CASES: dict[FakeCase, Callable[[Scene, Guests], Awaitable[None]]] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.AUTHORIZE_SSH_KEY]))
def test_case_that_a_real_provider_requires(run: _Run, guests: Guests, case: FakeCase) -> None:
    async def drive(world: Scene) -> None:
        await _CASES[case](world, guests)
        assert guests.added("first") == [AGENT_KEY]

    run(drive)


def test_an_undisturbed_key_change(run: _Run, guests: Guests) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await world.reconcile()
        await _expect(world, "succeeded", ["completed"])
        assert guests.added("first") == [AGENT_KEY]

    run(drive)


@pytest.mark.parametrize("lost", ["before the connection", "in the guest"])
def test_a_late_call_cannot_reach_the_guest_that_replaced_the_old_one(
    run: _Run, guests: Guests, lost: str
) -> None:
    """The new guest has the address of the old one, and the job was for the old guest.

    A call without a connection dies with its service, which the kill here takes for granted; that
    the hold waits for this proof is what the first case shows.
    """
    connects = lost == "in the guest"
    step, event = ("script", "connected") if connects else ("connect", "calls")

    async def drive(world: Scene) -> None:
        guests.block(step)
        killed = await _kill_during(world, guests, event)
        await world.witness_end(killed)
        await world.reconcile()
        await _replace_guest(world, guests)
        guests.unblock(step)
        if connects:
            await guests.wait("ended")
        assert guests.added("first") == ([AGENT_KEY] if connects else [])
        assert guests.added("second") == []

        # The request was for the old guest, so its job does not touch the new one either.
        assert await world.work() is not None
        (job,) = await world.rows(
            "SELECT state, failure_context->>'failure_detail_reason' AS reason FROM jobs "
            "WHERE id = %s",
            world.job.id,
        )
        assert job == {"state": "failed", "reason": "guest_replaced"}
        assert guests.added("second") == []
        assert guests.count("connected") == connects

        assert (await world.request_key()).id != world.job.id
        assert await world.work() is not None
        assert guests.added("second") == [AGENT_KEY]

    run(drive)


@pytest.mark.parametrize("kind", [JobKind.REPROVISION, JobKind.TEARDOWN])
def test_a_job_that_replaces_or_removes_the_guest_waits_for_the_key_change(
    run: _Run, guests: Guests, kind: JobKind
) -> None:
    async def drive(world: Scene) -> None:
        guests.block("script")
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work())
            await guests.wait("connected")
            if kind is JobKind.TEARDOWN:
                await world.request_teardown()
            else:
                payload = await request_replacement(world.owner, world.system)
                await queue.enqueue(world.owner, kind, payload, AUTH, f"{world.system}:{kind}")
            lane = dispatch_lane_for_kind(kind)
            assert await world.work(lane=lane) is None, "the hold was skipped"
            guests.unblock("script")
        done = await world.work(lane=lane)
        assert done is not None and done.kind is kind
        results = await world.rows("SELECT operation, result FROM effects ORDER BY begun_at")
        assert results[0] == {"operation": "authorize_ssh_key", "result": "completed"}
        assert all(row["result"] == "completed" for row in results)

    run(drive)


def test_queued_key_changes_delay_a_teardown_by_one_call(run: _Run, guests: Guests) -> None:
    async def drive(world: Scene) -> None:
        for number in range(3):  # another comment is another key
            await world.request_key(key=f"{AGENT_KEY}-{number}")
        guests.block("script")
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work())
            await guests.wait("connected")
            await world.request_teardown()
            assert await world.work() is None, "the hold was skipped"
            guests.unblock("script")
        for _ in range(3):
            done = await world.work()
            assert done is not None and done.kind is JobKind.AUTHORIZE_SSH_KEY
        done = await world.work()
        assert done is not None and done.kind is JobKind.TEARDOWN
        jobs = await world.rows(
            "SELECT state, attempt, failure_context->>'failure_detail_reason' AS reason FROM jobs "
            "ORDER BY created_at"
        )
        refused = {"state": "failed", "attempt": 1, "reason": "system_not_ready"}
        succeeded = {"state": "succeeded", "attempt": 1, "reason": None}
        assert jobs == [succeeded, refused, refused, refused, succeeded]
        assert guests.count("calls") == 1

    run(drive)


@pytest.mark.parametrize("cause", ["teardown", "allocation"])
def test_no_key_is_added_to_a_system_that_is_leaving(run: _Run, guests: Guests, cause: str) -> None:
    async def drive(world: Scene) -> None:
        if cause == "teardown":
            await world.request_teardown()
        else:
            await world.owner.execute("UPDATE allocations SET state = 'expired'")
        refused = await world.ask_for_key(f"{AGENT_KEY}-2")
        assert refused.error_category == "readiness_failure"
        assert (await world.rows("SELECT count(*) AS n FROM jobs WHERE kind <> 'teardown'")) == [
            {"n": 1}
        ]
        assert await world.work() is not None
        (job,) = await world.rows("SELECT state FROM jobs WHERE id = %s", world.job.id)
        assert job["state"] == "failed"
        assert guests.count("calls") == 0

    run(drive)


def test_no_key_is_added_to_a_guest_in_an_unknown_state(run: _Run, guests: Guests) -> None:
    async def drive(world: Scene) -> None:
        change, _worker = await hold_system(world.owner, world.system, operation="power_cycle")
        await release_hold(world.owner, change, result="unknown")
        refused = await world.ask_for_key(f"{AGENT_KEY}-2")
        assert refused.data["reason"] == "change_result_unknown"
        assert refused.suggested_next_actions == ["systems.reprovision", "systems.teardown"]
        assert await world.work() is not None
        (job,) = await world.rows(
            "SELECT state, failure_context->>'failure_detail_reason' AS reason "
            "FROM jobs WHERE id = %s",
            world.job.id,
        )
        assert job == {"state": "failed", "reason": "change_result_unknown"}
        assert guests.count("calls") == 0

    run(drive)


def _changed_after_the_probe(change: Callable[[], Awaitable[None]]) -> Any:
    """Run ``change`` after the handler has looked at the System and before it saves its change."""
    original = ssh_authorize.load_system_bootstrap_private_key

    async def loaded(*args: Any, **kwargs: Any) -> str:
        key = await original(*args, **kwargs)
        await change()
        return key

    return patch.object(ssh_authorize, "load_system_bootstrap_private_key", loaded)


@pytest.mark.parametrize("reason", ["guest_replaced", "system_not_ready"])
def test_the_system_is_checked_again_when_the_change_begins(
    run: _Run, guests: Guests, reason: str
) -> None:
    async def drive(world: Scene) -> None:
        async def change() -> None:
            if reason == "guest_replaced":
                await _replace_guest(world, guests)
            else:
                await world.owner.execute("UPDATE systems SET state = 'crashing'")

        with _changed_after_the_probe(change):
            assert await world.work() is not None
        (job,) = await world.rows(
            "SELECT failure_context->>'failure_detail_reason' AS reason FROM jobs WHERE id = %s",
            world.job.id,
        )
        assert job["reason"] == reason
        assert guests.count("calls") == 0
        changes = await world.rows("SELECT 1 FROM effects WHERE operation = 'authorize_ssh_key'")
        assert changes == []

    run(drive)


def test_the_heartbeat_goes_on_during_a_slow_call(run: _Run, guests: Guests) -> None:
    """The call takes longer than the lease, so only a heartbeat keeps the claim."""

    async def drive(world: Scene) -> None:
        guests.block("script")
        with worker_process(world, await world.register()) as child:
            await guests.wait("connected")
            (before,) = await world.rows("SELECT lease_expires_at AS lease FROM jobs")
            await world.lease_expired()
            await asyncio.sleep(1)
            (after,) = await world.rows(
                "SELECT lease_expires_at AS lease, "
                "lease_expires_at > clock_timestamp() AS live FROM jobs"
            )
            assert after["live"] and after["lease"] > before["lease"]
            await world.held()
            guests.unblock("script")
            await asyncio.to_thread(child.join, 30)
        await _expect(world, "succeeded", ["completed"])
        (job,) = await world.rows("SELECT attempt, claim_number FROM jobs")
        assert job == {"attempt": 1, "claim_number": 1}

    run(drive)


def test_a_call_that_takes_too_long_is_ended_and_tried_again(run: _Run, guests: Guests) -> None:
    async def drive(world: Scene) -> None:
        guests.block("script")
        with patch.object(ssh_authorize, "_SSH_RUN_TIMEOUT_S", 0.5):
            assert await world.work() is not None
        await _expect(world, "queued", ["partial"])
        assert guests.added("first") == []
        guests.unblock("script")
        await guests.wait("ended")
        assert await world.work() is not None
        await _expect(world, "succeeded", ["partial", "completed"])
        assert guests.added("first") == [AGENT_KEY]

    run(drive)


@pytest.mark.parametrize("state", ["queued", "running", "succeeded"])
def test_a_repeated_request_returns_the_job_of_this_guest(run: _Run, state: str) -> None:
    async def drive(world: Scene) -> None:
        if state == "running":
            await claim_job(world.owner, world.job)
        else:
            await world.owner.execute("UPDATE jobs SET state = %s", (state,))
        again = await world.request_key()
        assert (again.id, again.state) == (world.job.id, state)
        assert again.created_at == world.job.created_at
        audited = await world.rows(
            "SELECT 1 FROM audit_log WHERE tool = 'systems.authorize_ssh_key'"
        )
        assert len(audited) == 1, "a request that starts nothing was recorded as new"

    run(drive)


@pytest.mark.parametrize("state", ["failed", "canceled"])
def test_a_repeated_request_tries_again_after_a_job_that_ended_early(
    run: _Run, guests: Guests, state: str
) -> None:
    async def drive(world: Scene) -> None:
        await world.owner.execute("UPDATE jobs SET state = %s", (state,))
        again = await world.request_key("user-2")
        requests = await world.rows(
            "SELECT principal FROM audit_log WHERE tool = 'systems.authorize_ssh_key' ORDER BY ts"
        )
        assert [row["principal"] for row in requests] == ["user-1", "user-2"]
        assert (again.id, again.state, again.attempt) == (world.job.id, "queued", 0)
        assert await world.work() is not None
        await _expect(world, "succeeded", ["completed"])
        assert guests.added("first") == [AGENT_KEY]

    run(drive)


def test_a_new_guest_gets_the_key_that_the_old_one_had(run: _Run, guests: Guests) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _replace_guest(world, guests)
        again = await world.request_key()
        assert (again.id != world.job.id, again.state) == (True, "queued")
        assert (await world.request_key()).id == again.id
        assert await world.work() is not None
        assert guests.added("second") == [AGENT_KEY]
        assert (await world.request_key()).state == "succeeded"

    run(drive)


def test_a_provision_job_does_not_take_a_key_change_for_its_own(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """Its last attempt created the guest, and its System was not yet ``ready``."""

    async def drive(world: Scene) -> None:
        for operation, result in (("provision", "completed"), ("authorize_ssh_key", "partial")):
            change, _worker = await hold_system(world.owner, world.system, operation=operation)
            await release_hold(world.owner, change, result=result)
        assert await world.work() is not None
        await world.expect(
            job="succeeded",
            system="ready",
            results=["completed", "partial"],
            calls=0,
            domain=False,
        )

    run_scene(migrated_url, authority_role_dsns, JobKind.PROVISION, drive)
