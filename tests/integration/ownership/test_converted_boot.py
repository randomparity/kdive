"""What must hold for a recorded boot, before a real provider may run one (#3942)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest

from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import AllocationState
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.mcp.tools import jobs as jobs_tools
from kdive.providers.fault_inject import work
from kdive.providers.fault_inject.guest import BootScript
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.services.runs.steps import latest_booted_run_id, step_progress
from tests.integration.ownership.converted import Scene, cancel, seed_built_run
from tests.integration.ownership.current_install import (
    CTX,
    attach,
    first,
    guest,
    request_boot,
    request_install,
    run_installed,
)

type _Dsns = Callable[[str], str]


def _run(
    url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]], *, max_attempts: int = 3
) -> None:
    """Install the kernel of a Run and request its boot, before ``drive`` goes on."""

    async def boot(world: Scene) -> None:
        assert await world.work() is not None
        world.accepted.clear()
        response = await request_boot(world, first(world))
        assert response.error_category is None, response
        await world.owner.execute(
            "UPDATE jobs SET max_attempts = %s WHERE id = %s",
            (max_attempts, UUID(response.object_id)),
        )
        async with world.pool.connection() as conn:
            job = await JOBS.get(conn, UUID(response.object_id))
        assert job is not None
        world.operation, world.job = JobKind.BOOT, job
        await drive(world)

    run_installed(url, dsns, boot)


async def _expect(
    world: Scene, *, job: str, step: str, results: list[str | None], calls: int
) -> None:
    """Compare the job, the boots after the install, and the step that ``runs.get`` shows."""
    await world.expect(
        job=job, system="ready", results=["completed", *results], calls=calls, domain=True
    )
    (row,) = await world.rows("SELECT state FROM runs WHERE id = %s", first(world))
    assert row["state"] == "succeeded", "a boot ended its Run"
    assert (await step_progress(world.owner, first(world))).boot == step


async def _held(world: Scene, *, job: str = "running") -> None:
    """Expect a hold, whatever the user asks for meanwhile."""
    await world.held(job=job)
    run = first(world)
    assert (await step_progress(world.owner, run)).boot == "running"
    install = await request_install(world, run)
    assert install.data["reason"] == "step_in_progress"
    forced, again = await request_boot(world, run, force=True), await request_boot(world, run)
    if job in ("queued", "running"):
        for refused in (install, forced):
            assert refused.suggested_next_actions == ["jobs.wait"]
            assert refused.data == {
                "reason": "step_in_progress", "step": "boot", "job_id": str(world.job.id)
            }  # fmt: skip
        assert (again.object_id, again.data["replayed"]) == (str(world.job.id), True)
    else:
        assert install.suggested_next_actions == ["systems.get"]
        for refused in (forced, again):
            assert refused.data["reason"] == "system_held", refused
            assert refused.suggested_next_actions == ["systems.get"]
    assert await attach(world, run) is not None, "a session may attach during the boot"


async def _settled(world: Scene, *, results: list[str | None], calls: int) -> None:
    """Expect a guest that runs the kernel of the Run, and one saved step."""
    await _expect(world, job="succeeded", step="succeeded", results=results, calls=calls)
    running = guest(world).running
    assert running is not None and running.run_id == first(world)
    assert await attach(world, first(world)) is None


async def _audited_once(world: Scene) -> None:
    (row,) = await world.rows(
        "SELECT count(*) AS n FROM audit_log WHERE tool = 'runs.boot' AND transition = 'boot'"
    )
    assert row["n"] == 2, "one entry is the request, the other the finished boot"


async def _worker_killed(world: Scene) -> None:
    killed = await world.kill_worker_during_the_call()
    await world.lease_expired()
    await world.reconcile()
    await _held(world)
    await world.witness_end(killed)
    await world.reconcile()
    await _held(world)  # the worker is dead, but the provider is not done
    world.end_call()
    await world.reconcile()
    assert await world.work() is not None
    await _settled(world, results=["completed", "completed"], calls=2)


async def _late_completion(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.called()
        await world.lease_expired()
        await world.reconcile()
        await _held(world)
        world.end_call()
    await _expect(world, job="running", step="pending", results=["completed"], calls=1)
    assert await world.work() is not None
    await _settled(world, results=["completed", "completed"], calls=2)


async def _canceled(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await cancel(world)
        await world.reconcile()
        await _held(world, job="canceled")
        world.end_call()
    await _expect(world, job="canceled", step="pending", results=["completed"], calls=1)
    assert await world.work() is None, "a canceled boot restarted by itself"
    again = await request_boot(world, first(world))
    assert (again.object_id, again.status) == (str(world.job.id), "queued")
    assert await world.work() is not None
    await _settled(world, results=["completed", "completed"], calls=2)


async def _unknown_result(world: Scene) -> None:
    killed = await world.kill_worker_during_the_call()
    world.end_call(steps=1)
    world.accepted.clear()  # the provider kept no record
    await world.witness_end(killed)
    await world.reconcile()
    await _held(world)
    await world.reboot()
    await world.reconcile()
    assert await world.work() is None, "an unknown boot was repeated by itself"
    await _expect(world, job="failed", step="pending", results=["unknown"], calls=0)
    (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
    assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
    message = row["failure_context"]["failure_message"]
    assert "systems.reprovision" in message and "systems.teardown" in message
    for answer in (
        await request_boot(world, first(world)),
        await request_install(world, first(world)),
    ):
        assert answer.data["reason"] == "change_result_unknown", answer


_CASES: dict[FakeCase, Callable[[Scene], Awaitable[None]]] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.BOOT]))
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, case: FakeCase
) -> None:
    _run(migrated_url, authority_role_dsns, _CASES[case])


def test_an_undisturbed_boot(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)
        await _audited_once(world)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("lost", ["worker", "reply"])
@pytest.mark.parametrize("steps", [0, 1])
def test_a_boot_cut_off_after_any_step_is_repeated(
    migrated_url: str, authority_role_dsns: _Dsns, steps: int, lost: str
) -> None:
    async def drive(world: Scene) -> None:
        if lost == "worker":
            await world.witness_end(await world.kill_worker_during_the_call())
            world.end_call(steps=steps)
            await world.reconcile()
            await world.lease_expired()
            interrupted = "partial" if steps else "nothing"
        else:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(delayed=True))
                await world.called()
                world.end_call(steps=steps)
            interrupted = "partial"  # the worker does not ask how far a failed call came
            await _expect(world, job="queued", step="pending", results=[interrupted], calls=1)
        assert await world.work() is not None
        await _settled(world, results=[interrupted, "completed"], calls=2)
        await _audited_once(world)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_boot_whose_last_attempt_failed_can_be_requested_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        world.script_boot(BootScript(console=b"no init\n", ready=False))
        assert await world.work() is not None
        await _expect(world, job="failed", step="pending", results=["partial"], calls=1)
        (saved,) = await world.rows("SELECT object_key FROM artifacts")
        assert world.store.objects[saved["object_key"]] == b"no init\n"
        world.script_boot(BootScript())
        assert (await request_boot(world, first(world))).status == "queued"
        assert await world.work() is not None
        await _expect(
            world, job="succeeded", step="succeeded", results=["partial", "completed"], calls=2
        )

    _run(migrated_url, authority_role_dsns, drive, max_attempts=1)


def test_a_failing_boot_delays_a_teardown_by_one_call(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        world.script_boot(BootScript(ready=False))
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            teardown = await world.request_teardown()
            assert await world.work() is None, "the hold was skipped"
            world.end_call()
        await _expect(world, job="queued", step="pending", results=["partial"], calls=1)
        refused = await world.work()
        assert refused is not None and refused.id == world.job.id
        await _expect(world, job="failed", step="pending", results=["partial"], calls=1)
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "system_not_ready"
        done = await world.work()
        assert done is not None and str(done.id) == teardown
        (system,) = await world.rows("SELECT state FROM systems WHERE id = %s", world.system)
        assert system["state"] == "torn_down"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_guest_whose_allocation_has_ended_is_not_booted(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url) as conn:
            ended = await conn.execute(
                "UPDATE allocations SET state = %s FROM systems s "
                "WHERE s.id = %s AND allocations.id = s.allocation_id",
                (AllocationState.EXPIRED.value, world.system),
            )
        assert ended.rowcount == 1
        assert await world.work() is not None
        await _expect(world, job="failed", step="pending", results=[], calls=0)
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "system_not_ready"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_timeout_does_not_end_the_call(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        await _held(world, job="queued")
        world.end_call()
        await world.reconcile()
        assert await world.work() is not None
        await _settled(world, results=["completed", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("ready", [True, False])
def test_a_boot_of_another_kernel_does_not_count(
    migrated_url: str, authority_role_dsns: _Dsns, ready: bool
) -> None:
    """Neither as ready nor as a crash, because the crash is that of the other kernel."""
    panic = b"Kernel panic - not syncing: no init\n"

    async def drive(world: Scene) -> None:
        await world.owner.execute(
            "UPDATE runs SET expected_boot_failure = "
            """'{"kind": "console_crash", "pattern": "Kernel panic"}'"""
        )
        world.script_boot(
            BootScript(console=b"up\n" if ready else panic, ready=ready, kernel="previous")
        )
        assert await world.work() is not None
        await _expect(world, job="failed", step="pending", results=["partial"], calls=1)
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
        assert (row["attempt"], row["error_category"]) == (1, "install_failure")
        assert row["failure_context"]["failure_detail_reason"] == "unexpected_kernel"
        assert len(await world.rows("SELECT 1 FROM artifacts")) == 1, "one text per attempt"
        assert await attach(world, first(world)) is not None

        world.script_boot(BootScript())
        await request_boot(world, first(world))
        assert await world.work() is not None
        await _expect(
            world, job="succeeded", step="succeeded", results=["partial", "completed"], calls=2
        )

    _run(migrated_url, authority_role_dsns, drive)


def test_a_boot_of_a_reverted_definition_does_not_count(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """A snapshot restore brings back the kernel that an earlier install defined (#3948)."""

    async def drive(world: Scene) -> None:
        installed = guest(world).installed
        assert installed is not None
        world.guests[domain_name(world.system)] = replace(
            guest(world), installed=replace(installed, run_id=uuid4())
        )
        assert await world.work() is not None
        await _expect(world, job="failed", step="pending", results=["partial"], calls=1)
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
        assert row["failure_context"]["failure_detail_reason"] == "unexpected_kernel"

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("canceled", [False, True])
def test_console_parts_belong_to_the_run_that_booted_last(
    migrated_url: str, authority_role_dsns: _Dsns, canceled: bool
) -> None:
    """Rotation goes on during a boot, and a sealed part never gets another Run."""

    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        other = await seed_built_run(world.pool, world.owner, world.system)
        await request_install(world, other)
        assert await world.work() is not None
        boot = await request_boot(world, other)
        async with await psycopg.AsyncConnection.connect(
            authority_role_dsns("kdive_worker")
        ) as conn:
            assert await latest_booted_run_id(conn, world.system) == first(world)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(delayed=True))
                await world.called()
                assert await latest_booted_run_id(conn, world.system) == other
                if canceled:
                    done = await jobs_tools.cancel_job(world.pool, CTX, boot.object_id)
                    assert done.status == "canceled", done
                world.end_call()
            assert await latest_booted_run_id(conn, world.system) == other
            await request_install(world, first(world))
            assert await world.work() is not None
            await request_boot(world, first(world), force=True)
            assert await world.work() is not None
            assert await latest_booted_run_id(conn, world.system) == first(world)

    _run(migrated_url, authority_role_dsns, drive)
