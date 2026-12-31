"""What must hold for a recorded install, before a real provider may run one (#3942)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest

from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.handlers.runs import install
from kdive.mcp.tools.lifecycle.runs.steps import boot_run, install_run
from kdive.providers.fault_inject import work
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.reconciler.cleanup.artifacts.artifact_retention import _mark_generation_reclaiming
from kdive.security.authz.rbac import Role
from kdive.services.runs.steps import step_progress
from tests.integration.conftest import request_context
from tests.integration.live_stack.build_use_recovery import _leave_pin
from tests.integration.ownership.converted import Scene, cancel, run_scene, seed_built_run
from tests.integration.ownership.current_install import (
    first,
    job_row,
    request_boot,
    request_install,
)

type _Dsns = Callable[[str], str]


def _run(
    url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]], *, max_attempts: int = 3
) -> None:
    run_scene(url, dsns, JobKind.INSTALL, drive, max_attempts=max_attempts)


def _run_id(world: Scene) -> UUID:
    return UUID(world.job.payload["run_id"])


async def _expect(
    world: Scene,
    *,
    job: str,
    step: str,
    results: list[str | None],
    calls: int,
    run: str = "succeeded",
) -> None:
    """Compare the job, its Run and the step that ``runs.get`` shows."""
    await world.expect(job=job, system="ready", results=results, calls=calls, domain=True)
    (row,) = await world.rows("SELECT state FROM runs WHERE id = %s", _run_id(world))
    assert row["state"] == run
    assert (await step_progress(world.owner, _run_id(world))).install == step


async def _held(world: Scene, *, job: str = "running") -> None:
    """Expect a hold that also keeps the build, although the build's time is up."""
    await world.held(job=job)
    ctx, run = request_context(Role.CONTRIBUTOR), str(_run_id(world))
    again = await install_run(world.pool, ctx, run, resolver=world.resolver())
    assert again.data["reason"] == "step_in_progress"
    boot = await boot_run(world.pool, ctx, run, resolver=world.resolver())
    assert boot.data["reason"] == "install_first"
    assert (await step_progress(world.owner, _run_id(world))).install == "running"
    await world.owner.execute("UPDATE investigation_builds SET expires_at = now()")
    await world.reconcile()
    assert await _build(world) == "active", "a build was retired during its install"
    await world.owner.execute("UPDATE investigation_builds SET expires_at = now() + interval '1 h'")


async def _build(world: Scene) -> str | None:
    rows = await world.rows("SELECT state FROM investigation_builds")
    return rows[0]["state"] if rows else None


def _kernel(world: Scene) -> tuple[UUID | None, UUID | None]:
    """Return the Runs whose kernels are staged and installed in the guest."""
    guest = world.guests.get(domain_name(world.system))
    if guest is None:
        return None, None
    staged, installed = guest.staged, guest.installed
    return staged and staged.run_id, installed and installed.run_id


async def _settled(
    world: Scene, *, results: list[str | None], calls: int, requests: int = 1
) -> None:
    """Expect the requested kernel, saved once, and a build that may be retired again."""
    await _expect(world, job="succeeded", step="succeeded", results=results, calls=calls)
    assert _kernel(world) == (_run_id(world), _run_id(world))
    (row,) = await world.rows(
        "SELECT count(*) AS n FROM audit_log WHERE tool = 'runs.install' AND transition = 'install'"
    )
    assert row["n"] == requests + 1, "one entry per request, and one for the installed kernel"
    await _build_can_go(world)


async def _build_can_go(world: Scene) -> None:
    await world.owner.execute("UPDATE investigation_builds SET expires_at = now()")
    await world.reconcile()
    assert await _build(world) is None, "a finished install still keeps its build"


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
    assert await world.work() is None, "a canceled install restarted by itself"
    ctx, run = request_context(Role.CONTRIBUTOR), str(_run_id(world))
    again = await install_run(world.pool, ctx, run, resolver=world.resolver())
    assert (again.object_id, again.status) == (str(world.job.id), "queued")
    assert await world.work() is not None
    await _settled(world, results=["completed", "completed"], calls=2, requests=2)


async def _unknown_result(world: Scene) -> None:
    killed = await world.kill_worker_during_the_call()
    world.end_call(steps=1)
    world.accepted.clear()  # the provider kept no record
    await world.witness_end(killed)
    await world.reconcile()
    await _held(world)
    await world.reboot()
    await world.reconcile()
    assert await world.work() is None, "an unknown install was repeated by itself"
    await _expect(world, job="failed", step="pending", results=["unknown"], calls=0, run="failed")
    (row,) = await world.rows("SELECT failure_context, error_category FROM jobs")
    assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
    message = row["failure_context"]["failure_message"]
    assert "systems.reprovision" in message and "systems.teardown" in message
    await _build_can_go(world)


_CASES: dict[FakeCase, Callable[[Scene], Awaitable[None]]] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.INSTALL]))
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, case: FakeCase
) -> None:
    _run(migrated_url, authority_role_dsns, _CASES[case])


def test_an_undisturbed_install(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("lost", ["worker", "reply"])
@pytest.mark.parametrize("steps", [0, 1])
def test_an_install_cut_off_after_any_step_is_repeated(
    migrated_url: str, authority_role_dsns: _Dsns, steps: int, lost: str
) -> None:
    """ADR 0902 allows a repeat only if it leaves exactly the requested kernel."""

    async def drive(world: Scene) -> None:
        if lost == "worker":
            await world.witness_end(await world.kill_worker_during_the_call())
            world.end_call(steps=steps)
            await world.reconcile()
            await world.lease_expired()
            first = "partial" if steps else "nothing"
        else:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(delayed=True))
                await world.called()
                world.end_call(steps=steps)
            first = "partial"  # the worker does not ask how far a failed call came
            await _expect(world, job="queued", step="pending", results=[first], calls=1)
        assert _kernel(world) == ((_run_id(world) if steps else None), None)
        assert await world.work() is not None
        await _settled(world, results=[first, "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, drive)


def test_the_last_failed_attempt_fails_its_run(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            world.end_call(steps=1)
        await _expect(
            world, job="failed", step="pending", results=["partial"], calls=1, run="failed"
        )

    _run(migrated_url, authority_role_dsns, drive, max_attempts=1)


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


def test_a_system_replaced_before_the_call_is_left_alone(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The guest went away after the handler planned the install and before it recorded it."""

    async def drive(world: Scene) -> None:
        planned = install.require_recoverable

        async def meanwhile(*args: Any, **kwargs: Any) -> Any:
            await world.owner.execute("UPDATE systems SET state = 'reprovisioning'")
            return await planned(*args, **kwargs)

        with patch.object(install, "require_recoverable", meanwhile):
            assert await world.work() is not None
        await world.expect(job="failed", system="reprovisioning", results=[], calls=0, domain=True)

    _run(migrated_url, authority_role_dsns, drive)


def test_an_install_is_repeated_after_another_run_installed_its_kernel(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The first call completed, but its result was not saved before the other Run's install."""

    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True, renew=False))
            await world.called()
            await world.lease_expired()
            world.end_call()
        guest, other = world.guests[domain_name(world.system)], uuid4()
        assert _kernel(world) == (_run_id(world), _run_id(world))
        kernel = replace(guest.installed, run_id=other)
        world.guests[domain_name(world.system)] = replace(guest, staged=kernel, installed=kernel)
        assert _kernel(world) == (other, other)
        assert await world.work() is not None
        await _settled(world, results=["completed", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("retired", ["reclaiming", "deleted"])
def test_an_install_does_not_begin_after_its_build_was_retired(
    migrated_url: str, authority_role_dsns: _Dsns, retired: str
) -> None:
    async def drive(world: Scene) -> None:
        await world.owner.execute(
            "UPDATE investigation_builds SET state = 'reclaiming'"
            if retired == "reclaiming"
            else "DELETE FROM investigation_builds"
        )
        assert await world.work() is not None
        await _expect(world, job="failed", step="pending", results=[], calls=0, run="failed")

    _run(migrated_url, authority_role_dsns, drive)


async def _blocked(world: Scene) -> None:
    """Wait until a transaction waits for a lock that another one holds."""
    async with asyncio.timeout(20):
        while not await world.rows("SELECT 1 FROM pg_locks WHERE NOT granted"):
            await asyncio.sleep(0.02)


async def _retire(world: Scene, conn: psycopg.AsyncConnection) -> Any:
    (build,) = await world.rows("SELECT investigation_id, generation FROM investigation_builds")
    return await _mark_generation_reclaiming(conn, build["investigation_id"], build["generation"])


def test_an_install_waits_for_a_retirement_and_then_refuses(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The retirement saw no user of the build: the install was requested after it looked."""

    async def drive(world: Scene) -> None:
        await world.owner.execute("UPDATE jobs SET state = 'canceled'")
        dsn = authority_role_dsns("kdive_reconciler")
        async with (
            await psycopg.AsyncConnection.connect(dsn) as retirement,
            asyncio.TaskGroup() as tasks,
        ):
            execute = retirement.execute

            async def mark_slowly(query: Any, *args: Any) -> Any:
                done = await execute(query, *args)
                if "SET state = 'reclaiming'" in query:
                    await world.owner.execute("UPDATE jobs SET state = 'queued'")
                    tasks.create_task(world.work())
                    await _blocked(world)
                return done

            with patch.object(retirement, "execute", mark_slowly):
                assert await _retire(world, retirement) is not None
        await _expect(world, job="failed", step="pending", results=[], calls=0, run="failed")

    _run(migrated_url, authority_role_dsns, drive)


def test_a_retirement_waits_for_an_install_that_begins(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        begin, retired = install.begin, []

        async def retire() -> None:
            dsn = authority_role_dsns("kdive_reconciler")
            async with await psycopg.AsyncConnection.connect(dsn) as conn:
                retired.append(await _retire(world, conn))

        async with asyncio.TaskGroup() as tasks:

            async def begin_first(*args: Any, **kwargs: Any) -> Any:
                change = await begin(*args, **kwargs)
                tasks.create_task(retire())
                await _blocked(world)
                return change

            with patch.object(install, "begin", begin_first):
                assert await world.work() is not None
        assert retired == [None], "a build was retired although its install had begun"
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_build_that_an_older_version_pinned_is_kept(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The live cells of the build-use tools (#3111) write the same row."""

    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _leave_pin(migrated_url, str(world.job.id))
        await world.owner.execute("UPDATE investigation_builds SET expires_at = now()")
        await world.reconcile()
        assert await _build(world) == "active"
        await world.owner.execute("DELETE FROM investigation_build_uses")
        await _build_can_go(world)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("refused", ["root_disk_moved", "domain_ownership_unproved"])
def test_a_refused_install_changes_nothing_and_fails_once(
    migrated_url: str, authority_role_dsns: _Dsns, refused: str
) -> None:
    """The refusal comes before any change, so the job's Run stays as it was (#3948)."""

    async def drive(world: Scene) -> None:
        name = domain_name(world.system)
        if refused == "root_disk_moved":
            world.guests[name] = replace(world.guests.get(name, FakeGuest()), root_moved=True)
        else:
            world.domains[name] = uuid4()
        before = world.guests.get(name)
        assert await world.work() is not None
        world.domains[name] = world.system  # ``_expect`` compares the System's own domain
        await _expect(world, job="failed", step="pending", results=["nothing"], calls=0)
        (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", world.job.id)
        assert row["attempt"] == 1
        assert row["failure_context"]["failure_detail_reason"] == refused
        assert world.guests.get(name) == before

    _run(migrated_url, authority_role_dsns, drive)


def test_a_refused_install_leaves_the_installed_kernel_bootable(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        name = domain_name(world.system)
        world.guests[name] = replace(world.guests[name], root_moved=True)
        other = await seed_built_run(world.pool, world.owner, world.system)
        response = await request_install(world, other)
        assert await world.work() is not None
        assert (await job_row(world, response))["state"] == "failed"
        booted = await job_row(world, await request_boot(world, run))
        assert await world.work() is not None
        (row,) = await world.rows("SELECT state FROM jobs WHERE id = %s", booted["id"])
        assert row["state"] == "succeeded"

    _run(migrated_url, authority_role_dsns, drive)
