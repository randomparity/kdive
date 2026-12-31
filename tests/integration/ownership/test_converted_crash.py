"""What must hold for a forced crash, before a real provider may run one (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from itertools import chain, repeat
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest

from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind, PowerAction, dispatch_lane_for_kind
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.handlers.control import force_crash
from kdive.mcp.tools.lifecycle.control import registrar
from kdive.providers.fault_inject import work
from kdive.providers.fault_inject.guest import BootScript, FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.ports.guest_crash import CrashAnswer
from tests.integration.ownership.converted import (
    Scene,
    allow_crash,
    cancel,
    request_crash,
    request_power,
    run_scene,
    seed_built_run,
)
from tests.integration.ownership.current_install import (
    first,
    job_row,
    request_boot,
    request_install,
    request_reprovision,
    run_installed,
)

type _Dsns = Callable[[str], str]
type _Drive = Callable[[Scene], Awaitable[None]]


@pytest.fixture(autouse=True)
def _short_wait() -> Generator[None]:
    with (
        patch.object(force_crash, "OBSERVE_S", 0.3),
        patch.object(force_crash, "OBSERVE_EVERY_S", 0.05),
    ):
        yield


def _run(url: str, dsns: _Dsns, drive: _Drive, *, max_attempts: int = 3) -> None:
    run_scene(url, dsns, JobKind.FORCE_CRASH, drive, max_attempts=max_attempts)


def _guest(world: Scene) -> FakeGuest:
    return world.guests.get(domain_name(world.system), FakeGuest())


def _set_guest(world: Scene, guest: FakeGuest) -> None:
    world.guests[domain_name(world.system)] = guest


async def _crashed(world: Scene, *, job: str, results: list[str | None], calls: int) -> None:
    """Expect one crash of the guest, saved with the ID of the last call."""
    await world.expect(job=job, system="crashed", results=results, calls=calls, domain=True)
    assert _guest(world).crashes == 1
    seen = await world.rows("SELECT id FROM guest_crashes WHERE seen_at IS NOT NULL")
    last = (await world.rows("SELECT id FROM effects ORDER BY begun_at"))[-1]
    assert seen == [last]
    audited = await world.rows(
        "SELECT transition FROM audit_log WHERE tool = 'control.force_crash' "
        "AND transition NOT LIKE 'held->%%' ORDER BY ts"
    )
    assert [row["transition"] for row in audited] == ["ready->crashing", "crashing->crashed"]


async def _not_seen(world: Scene, reason: str, *, results: list[str | None], calls: int = 1) -> str:
    """Expect that the job failed for ``reason`` and that nothing calls the System crashed."""
    await world.expect(job="failed", system="crashing", results=results, calls=calls, domain=True)
    assert await world.rows("SELECT 1 FROM guest_crashes WHERE seen_at IS NOT NULL") == []
    (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
    assert row["failure_context"]["failure_detail_reason"] == reason
    message = row["failure_context"]["failure_message"]
    assert "systems.reprovision" in message and "systems.teardown" in message
    return message


async def _worker_killed(world: Scene) -> None:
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
    await _crashed(world, job="succeeded", results=["completed"], calls=1)


async def _late_completion(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.called()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call()
    assert await world.work() is not None
    await _crashed(world, job="succeeded", results=["completed"], calls=1)


async def _canceled(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        world.end_call()
    assert await world.work() is None, "a canceled crash was repeated"
    await world.reconcile()
    await _crashed(world, job="canceled", results=["completed"], calls=1)


async def _unknown_result(world: Scene) -> None:
    await world.lose_call()
    assert await world.work() is None, "an unknown crash was repeated by itself"
    await _not_seen(world, "change_result_unknown", results=["unknown"], calls=0)
    refused = await request_crash(world.pool, world.system, world.resolver())
    assert refused.data["current_status"] == "crashing"


_CASES: dict[FakeCase, _Drive] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.FORCE_CRASH]))
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, case: FakeCase
) -> None:
    _run(migrated_url, authority_role_dsns, _CASES[case])


@pytest.mark.parametrize("crash", ["stops", "turns_off", "restarts"])
def test_an_undisturbed_crash(migrated_url: str, authority_role_dsns: _Dsns, crash: str) -> None:
    async def drive(world: Scene) -> None:
        _set_guest(world, FakeGuest(booted=BootScript(crash=crash)))  # ty: ignore[invalid-argument-type]
        assert await world.work() is not None
        await _crashed(world, job="succeeded", results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        (BootScript(crash="ignored"), "crash_not_observed"),
        (BootScript(crash_visible=False), "crash_unknown"),
    ],
)
def test_a_returned_call_does_not_prove_a_crash(
    migrated_url: str, authority_role_dsns: _Dsns, script: BootScript, reason: str
) -> None:
    async def drive(world: Scene) -> None:
        _set_guest(world, FakeGuest(booted=script))
        assert await world.work() is not None
        await _not_seen(world, reason, results=["completed"])
        await world.reconcile()
        assert await world.work() is None
        await _not_seen(world, reason, results=["completed"])

    _run(migrated_url, authority_role_dsns, drive)


def test_a_check_that_fails_is_not_a_crash(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        broken = CategorizedError("no answer", category=ErrorCategory.CONTROL_FAILURE)
        with patch.object(FaultInjectInventory, "crashed_since", side_effect=broken):
            assert await world.work() is not None
            await world.reconcile()
        await _not_seen(world, "crash_check_failed", results=["completed"])
        await world.reconcile()  # the provider answers again
        await _crashed(world, job="failed", results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_failed_call_is_not_repeated(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            world.end_call(steps=0)
        message = await _not_seen(world, "crash_not_observed", results=["partial"])
        assert "the call itself failed" in message
        assert await world.work() is None

    _run(migrated_url, authority_role_dsns, drive)


def test_a_crash_that_never_reached_the_guest_is_repeated(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        await world.lease_expired()
        assert await world.work() is not None
        await _crashed(world, job="succeeded", results=["nothing", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_guest_that_crashed_between_two_attempts_is_not_asked_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        _set_guest(world, _guest(world).crashed())
        await world.lease_expired()
        assert await world.work() is not None
        await _crashed(world, job="succeeded", results=["nothing"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_crash_between_two_attempts_counts_also_if_it_is_seen_later(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        _set_guest(world, _guest(world).crashed())
        await world.lease_expired()
        answers = [CrashAnswer.NOT_SEEN, CrashAnswer.CRASHED]
        with patch.object(FaultInjectInventory, "crashed_since", side_effect=answers) as ask:
            assert await world.work() is not None
        assert len({call.args for call in ask.call_args_list}) == 1, "the first mark stays"
        (system,) = await world.rows("SELECT state FROM systems WHERE id = %s", world.system)
        assert system["state"] == "crashed"

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize(
    "answer", [CrashAnswer.UNKNOWN, CategorizedError("no", category=ErrorCategory.CONTROL_FAILURE)]
)
@pytest.mark.parametrize("later", [None, CrashAnswer.NOT_SEEN])
def test_a_call_that_did_nothing_is_not_repeated_without_a_clear_answer(
    migrated_url: str, authority_role_dsns: _Dsns, answer: Any, later: Any
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        await world.lease_expired()
        answers = chain([answer], repeat(later or answer))
        with patch.object(FaultInjectInventory, "crashed_since", side_effect=answers):
            assert await world.work() is not None
        message = await _not_seen(world, "crash_not_repeated", results=["nothing"])
        assert message.startswith(
            "the request to crash did not reach the guest, and it was not repe"
        )

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("canceled", [False, True])
def test_a_crash_by_itself_after_the_mark_counts(
    migrated_url: str, authority_role_dsns: _Dsns, canceled: bool
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            if canceled:
                await cancel(world)
            _set_guest(world, _guest(world).crashed())
            world.end_call(steps=0)
        await world.reconcile()
        await _crashed(
            world, job="canceled" if canceled else "succeeded", results=["partial"], calls=1
        )

    _run(migrated_url, authority_role_dsns, drive)


def test_a_crash_before_the_mark_does_not_count(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        guest = FakeGuest(
            booted=BootScript(crash="restarts"), script=BootScript(crash="ignored")
        ).crashed()
        assert (guest.crashes, guest.stopped) == (1, False)
        _set_guest(world, guest)
        assert await world.work() is not None
        await _not_seen(world, "crash_not_observed", results=["completed"])

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("guest", [FakeGuest(power=None), FakeGuest().crashed()])
def test_a_guest_that_does_not_run_is_not_asked(
    migrated_url: str, authority_role_dsns: _Dsns, guest: FakeGuest
) -> None:
    async def drive(world: Scene) -> None:
        _set_guest(world, guest)
        assert await world.work() is not None
        await world.expect(job="failed", system="ready", results=[], calls=0, domain=True)
        (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "guest_not_running"
        # The System is still ready, so another request starts another job.
        _set_guest(world, FakeGuest())
        again = await request_crash(world.pool, world.system, world.resolver())
        assert again.status == "queued" and again.object_id != str(world.job.id)
        assert await world.work() is not None
        (system,) = await world.rows("SELECT state FROM systems WHERE id = %s", world.system)
        assert system["state"] == "crashed"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_lost_reply_does_not_end_the_call(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        await world.held(job="queued")
        world.end_call()
        await world.reconcile()
        assert await world.work() is not None
        await _crashed(world, job="succeeded", results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("during_the_call", [True, False])
def test_a_teardown_takes_over_while_the_job_looks_for_the_crash(
    migrated_url: str, authority_role_dsns: _Dsns, during_the_call: bool
) -> None:
    """The job sees the teardown while its call still holds the System, or after its end."""
    asked, look = asyncio.Event(), asyncio.Event()
    is_waiting = force_crash._is_waiting

    async def looks_again(*args: Any) -> bool:
        asked.set()
        await look.wait()
        return await is_waiting(*args)

    async def job_states(world: Scene) -> list[str]:
        rows = await world.rows("SELECT state FROM jobs ORDER BY created_at")
        return [row["state"] for row in rows]

    async def drive(world: Scene) -> None:
        _set_guest(world, FakeGuest(booted=BootScript(crash="ignored")))
        async with asyncio.timeout(30):
            crash = asyncio.create_task(world.work())
            looking = asyncio.create_task(asked.wait())
            await asyncio.wait({crash, looking}, return_when=asyncio.FIRST_COMPLETED)
            assert asked.is_set(), "the crash job ended before it looked"
            teardown = await world.request_teardown()
            tearing_down = asyncio.create_task(world.work(delayed=True))
            await world.called()
            if during_the_call:
                look.set()
                await crash
                # The System is held, so the job cannot end yet, and no worker may claim it.
                assert await job_states(world) == ["queued", "running"]
                (row,) = await world.rows("SELECT attempt FROM jobs WHERE id = %s", world.job.id)
                assert row["attempt"] == 0, "it failed instead of waiting for the System"
                assert await world.work() is None
            world.end_call()
            done = await tearing_down
            assert done is not None and str(done.id) == teardown
            if during_the_call:
                claimed = await world.work()
                assert claimed is not None and claimed.id == world.job.id
            else:
                look.set()
                await crash
        await world.expect(
            job="failed", system="torn_down", results=["completed"] * 2, calls=2, domain=False
        )
        assert await job_states(world) == ["failed", "succeeded"]
        (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "system_not_ready"
        assert await world.work() is None

    with (
        patch.object(force_crash, "OBSERVE_S", 60.0),
        patch.object(force_crash, "_is_waiting", looks_again),
    ):
        _run(migrated_url, authority_role_dsns, drive)


def test_a_guest_whose_crash_was_not_seen_can_be_replaced_and_crashed(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        _set_guest(world, FakeGuest(booted=BootScript(crash="ignored")))
        await world.witness_end(await world.kill_worker_during_the_call())
        refused = await request_reprovision(world)
        assert refused.data["reason"] == "system_held", "the call is running"
        world.end_call()
        await world.reconcile()
        refused = await request_reprovision(world)
        assert refused.data["reason"] == "crash_in_progress", "the job will look for the crash"
        await cancel(world)
        assert (await request_reprovision(world)).status == "queued"
        assert await world.work(lane=dispatch_lane_for_kind(JobKind.REPROVISION)) is not None
        again = await request_crash(world.pool, world.system, world.resolver())
        assert again.status == "queued" and again.object_id != str(world.job.id)
        assert await world.work() is not None
        rows = await world.rows(
            "SELECT s.state, c.seen_at IS NOT NULL AS seen, e.job_id FROM guest_crashes c "
            "JOIN effects e USING (id) JOIN systems s ON s.id = c.system_id ORDER BY e.begun_at"
        )
        assert [(row["state"], row["seen"]) for row in rows] == [
            ("crashed", False),
            ("crashed", True),
        ]
        assert str(rows[1]["job_id"]) == again.object_id

    _run(migrated_url, authority_role_dsns, drive)


def test_a_waiting_crash_cannot_reach_the_next_guest(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        refused = await request_reprovision(world)
        assert refused.data["reason"] == "crash_in_progress"
        await cancel(world)
        assert (await request_reprovision(world)).status == "queued"
        crash = await request_crash(world.pool, world.system, world.resolver())
        assert crash.data["current_status"] == "reprovisioning"

    _run(migrated_url, authority_role_dsns, drive)


def test_no_crash_is_accepted_if_a_reprovision_begins_during_the_request(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await cancel(world)
        gate = registrar.authorize_destructive

        async def slow(*args: Any, **kwargs: Any) -> Any:
            allowed = await gate(*args, **kwargs)
            assert (await request_reprovision(world)).status == "queued"
            return allowed

        with patch.object(registrar, "authorize_destructive", slow):
            crash = await request_crash(world.pool, world.system, world.resolver())
        assert crash.data["current_status"] == "reprovisioning"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_waiting_teardown_goes_before_the_crash(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.request_teardown()
        assert await world.work() is not None
        await world.expect(job="failed", system="ready", results=[], calls=0, domain=True)
        (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "system_not_ready"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_system_that_changes_while_the_mark_is_taken_is_not_crashed(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        def mark(_self: object, _domain: str) -> str:
            with psycopg.connect(migrated_url) as other:
                other.execute("UPDATE systems SET state = 'reprovisioning'")
            return "0:0"

        with patch.object(FaultInjectInventory, "mark", mark):
            assert await world.work() is not None
        await world.expect(job="failed", system="reprovisioning", results=[], calls=0, domain=True)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_teardown_that_begins_after_the_crash_was_seen_keeps_the_system(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        end = force_crash.save_end

        async def slow(*args: Any, **kwargs: Any) -> Any:
            await world.owner.execute("UPDATE systems SET state = 'tearing_down'")
            return await end(*args, **kwargs)

        with patch.object(force_crash, "save_end", slow):
            assert await world.work() is not None
        (system,) = await world.rows("SELECT state FROM systems WHERE id = %s", world.system)
        assert system["state"] == "tearing_down"
        (job,) = await world.rows("SELECT state FROM jobs WHERE id = %s", world.job.id)
        assert job["state"] == "succeeded"

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("state", [SystemState.CRASHING, SystemState.CRASHED])
def test_a_guest_that_was_asked_to_crash_takes_no_other_change(
    migrated_url: str, authority_role_dsns: _Dsns, state: SystemState
) -> None:
    async def drive(world: Scene) -> None:
        run = await seed_built_run(world.pool, world.owner, world.system)
        await world.owner.execute(
            "UPDATE systems SET state = %s WHERE id = %s", (state.value, world.system)
        )
        install = await request_install(world, run)
        assert install.data["reason"] == "system_crashed"
        power = await request_power(world.pool, world.system, PowerAction.RESET)
        assert power.data["current_status"] == state.value

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("step", ["install", "boot"])
def test_a_job_accepted_before_the_crash_leaves_the_guest_alone(
    migrated_url: str, authority_role_dsns: _Dsns, step: str
) -> None:
    async def drive(world: Scene) -> None:
        waiting = world.job.id
        if step == "boot":
            assert await world.work() is not None
            waiting = (await job_row(world, await request_boot(world, first(world))))["id"]
        calls = len(world.accepted)
        await world.owner.execute("UPDATE systems SET state = 'crashing'")
        if step == "boot":
            refused = await request_boot(world, first(world))
            assert refused.data["reason"] == "system_crashed"
        assert await world.work() is not None
        (job,) = await world.rows("SELECT * FROM jobs WHERE id = %s", waiting)
        assert job["state"] == "failed"
        assert job["failure_context"]["failure_detail_reason"] == "system_crashed"
        assert len(world.accepted) == calls

    run_installed(migrated_url, authority_role_dsns, drive)


def test_no_crash_is_asked_for_while_the_guest_is_unknown(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await allow_crash(world.owner, world.system)
        waiting = await request_crash(world.pool, world.system, world.resolver())
        assert waiting.status == "queued"
        await world.lose_call()
        assert await world.work() is not None
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", waiting.object_id)
        assert (row["state"], row["attempt"]) == ("failed", 1)
        assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
        again = await request_crash(world.pool, world.system, world.resolver())
        assert again.data["reason"] == "change_result_unknown"
        assert again.suggested_next_actions == ["systems.reprovision", "systems.teardown"]
        assert len(world.accepted) == 0

    run_scene(migrated_url, authority_role_dsns, JobKind.POWER, drive, power=PowerAction.RESET)


def test_a_guest_of_another_system_is_not_crashed_and_the_system_stays_ready(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        name = domain_name(world.system)
        world.domains[name] = uuid4()
        assert await world.work() is not None
        assert await world.work() is None, "a refused crash was repeated"
        assert _guest(world) == FakeGuest() and not world.accepted
        (row,) = await world.rows(
            "SELECT j.state AS job, s.state AS system, "
            "j.failure_context ->> 'failure_detail_reason' AS reason "
            "FROM jobs j, systems s WHERE j.id = %s",
            world.job.id,
        )
        assert (row["job"], row["system"]) == ("failed", "ready")
        assert row["reason"] == "domain_ownership_unproved"
        assert not await world.rows("SELECT 1 FROM guest_crashes")

    _run(migrated_url, authority_role_dsns, drive)
