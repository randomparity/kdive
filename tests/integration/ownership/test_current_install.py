"""A Run boots only the kernel that its own install left in the guest (#3942).

The requests and jobs are real; only the provider is the fake one, which also shows whether a guest
was started and with which kernel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from psycopg.types.json import Jsonb

from kdive.db.repositories import RUNS
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.runs import boot
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.sessions.lifecycle import _attach_preconditions
from kdive.mcp.tools.lifecycle.runs.steps import boot_run, install_run
from kdive.mcp.tools.lifecycle.runs.view import get_run
from kdive.mcp.tools.lifecycle.systems.admin import SystemAdminHandlers
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.ports.handles import TransportHandle
from kdive.security.authz.rbac import Role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug.lifecycle import (
    AttachRequest,
    DebugSessionRejected,
    insert_session_locked,
)
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, run_scene, seed_built_run
from tests.support.effects import hold_system

type _Dsns = Callable[[str], str]
type _Change = Literal["reprovision", "install", "failed_install", "unknown_install"]

_CTX = request_context(Role.CONTRIBUTOR)
_REASONS: dict[_Change, str] = {
    "reprovision": "guest_replaced",
    "install": "other_run_installed",
    "failed_install": "install_failed",
    "unknown_install": "change_result_unknown",
}


def run_installed(url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]]) -> None:
    run_scene(url, dsns, JobKind.INSTALL, drive)


def first(world: Scene) -> UUID:
    return UUID(world.job.payload["run_id"])


def guest(world: Scene) -> FakeGuest:
    return world.guests[domain_name(world.system)]


async def job_row(world: Scene, response: ToolResponse) -> dict[str, Any]:
    assert response.error_category is None, response
    (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", UUID(response.object_id))
    return row


async def request_boot(world: Scene, run: UUID, *, force: bool = False) -> ToolResponse:
    return await boot_run(world.pool, _CTX, str(run), resolver=world.resolver(), force=force)


async def request_install(world: Scene, run: UUID) -> ToolResponse:
    return await install_run(world.pool, _CTX, str(run), resolver=world.resolver())


async def _install(world: Scene, run: UUID) -> None:
    response = await request_install(world, run)
    assert await world.work() is not None, response
    assert (await job_row(world, response))["state"] == "succeeded"
    installed = guest(world).installed
    assert installed is not None and installed.run_id == run


async def _boot(world: Scene, run: UUID) -> None:
    before = guest(world).generation
    response = await request_boot(world, run)
    assert await world.work() is not None, response
    assert (await job_row(world, response))["state"] == "succeeded"
    now = guest(world)
    assert now.generation > before, "the guest was not started"
    assert now.running is not None and now.running.run_id == run


async def request_reprovision(world: Scene) -> ToolResponse:
    """Ask for a new guest as a contributor does."""
    runtime = world.resolver().resolve(ResourceKind.FAULT_INJECT)
    handlers = SystemAdminHandlers(
        profile_policy=runtime.profile_policy,
        component_sources=runtime.support.component_sources,
        rootfs_validator=lambda _root: None,
        change_recovery=runtime.change_recovery,
    )
    (row,) = await world.rows(
        "SELECT provisioning_profile AS p FROM systems WHERE id = %s", world.system
    )
    return await handlers.reprovision_system(
        world.pool, _CTX, system_id=str(world.system), profile=row["p"]
    )


async def _reprovision(world: Scene) -> None:
    response = await request_reprovision(world)
    lane = (await job_row(world, response))["dispatch_lane"]
    assert await world.work(lane=lane) is not None
    assert (await job_row(world, response))["state"] == "succeeded"


async def _change(world: Scene, change: _Change) -> None:
    """Let something else happen to the guest after the first Run's install."""
    if change == "reprovision":
        return await _reprovision(world)
    other = await seed_built_run(world.pool, world.owner, world.system)
    if change == "install":
        return await _install(world, other)
    job = await job_row(world, await request_install(world, other))
    if change == "unknown_install":
        return await world.lose_call()
    await world.owner.execute("UPDATE jobs SET max_attempts = 1 WHERE id = %s", (job["id"],))
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        world.end_call(steps=1)
    return None


async def _view(world: Scene, run: UUID) -> ToolResponse:
    return await get_run(
        world.pool, _CTX, str(run), resolver=world.resolver(), secret_registry=SecretRegistry()
    )


async def attach(world: Scene, run: UUID) -> str | None:
    """Return why a debug session of the Run is refused, or ``None`` if it may start."""
    async with world.pool.connection() as conn:
        row = await RUNS.get(conn, run)
        assert row is not None
        answer = await _attach_preconditions(conn, row, "gdbstub")
    return str(answer.data["reason"]) if isinstance(answer, ToolResponse) else None


@pytest.mark.parametrize("change", _REASONS)
def test_a_boot_is_refused_after_the_guest_changed(
    migrated_url: str, authority_role_dsns: _Dsns, change: _Change
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await _boot(world, run)
        await _change(world, change)
        started = guest(world).generation

        for force in (False, True):
            refused = await request_boot(world, run, force=force)
            assert refused.data.get("reason") == _REASONS[change], refused
        unknown = change == "unknown_install"
        next_calls = ["systems.reprovision", "systems.teardown"] if unknown else ["runs.install"]
        assert refused.suggested_next_actions == next_calls
        assert refused.detail and next_calls[0] in refused.detail
        assert guest(world).generation == started, "a refused boot started the guest"

        seen = await _view(world, run)
        assert seen.data["steps"] == {
            "build": "succeeded",
            "install": "succeeded",
            "boot": "succeeded",
        }
        outdated = seen.data["steps_outdated"]
        assert isinstance(outdated, dict)
        assert outdated["reason"] == _REASONS[change]
        assert outdated["next_actions"] == next_calls
        assert next_calls[0] in seen.suggested_next_actions
        assert await attach(world, run) == _REASONS[change]

        if unknown:
            again = await request_install(world, run)
            assert again.data["reason"] == "change_result_unknown", again
            assert again.suggested_next_actions == next_calls
            await _reprovision(world)
        await _install(world, run)
        assert "steps_outdated" not in (await _view(world, run)).data
        await _boot(world, run)
        assert await attach(world, run) is None

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_session_does_not_attach_to_the_kernel_of_another_run(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """It stays refused when a forced boot or a new install drops the saved steps of the other."""

    async def drive(world: Scene) -> None:
        run, other = first(world), await seed_built_run(world.pool, world.owner, world.system)
        assert await world.work() is not None
        await _boot(world, run)
        await _install(world, other)
        await _boot(world, other)
        assert await attach(world, run) == "other_run_installed"
        assert await attach(world, other) is None

        assert (await request_boot(world, other, force=True)).status == "queued"
        assert await attach(world, run) == "other_run_installed"
        assert await world.work() is not None
        again = await install_run(
            world.pool, _CTX, str(other), resolver=world.resolver(), cmdline="quiet"
        )
        assert again.status == "queued", again
        assert await attach(world, run) == "other_run_installed"
        assert await world.work() is not None

        await _install(world, run)
        await _boot(world, run)
        assert await attach(world, run) is None

    run_installed(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("change", _REASONS)
def test_a_queued_boot_is_refused_after_the_guest_changed(
    migrated_url: str, authority_role_dsns: _Dsns, change: _Change
) -> None:
    """The boot was requested in time, but it runs after the change."""

    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        response = await request_boot(world, run)
        boot = UUID(response.object_id)
        await world.owner.execute("UPDATE jobs SET dispatch_lane = 'later' WHERE id = %s", (boot,))
        await _change(world, change)
        started = guest(world).generation
        assert await world.work(lane="later") is not None
        row = await job_row(world, response)
        assert (row["state"], row["attempt"]) == ("failed", 1), "the refusal was retried"
        assert row["error_category"] == "configuration_error"
        assert row["failure_context"]["failure_detail_reason"] == _REASONS[change]
        unknown = change == "unknown_install"
        call = "systems.reprovision" if unknown else "runs.install"
        assert call in row["failure_context"]["failure_message"]
        assert guest(world).generation == started, "a refused boot started the guest"
        (state,) = await world.rows("SELECT state FROM runs WHERE id = %s", run)
        assert state["state"] == "succeeded", "the Run can no longer be installed"
        if unknown:
            await _reprovision(world)
        await _install(world, run)
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


def test_an_install_that_waited_for_an_unknown_one_is_refused(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        waiting = await seed_built_run(world.pool, world.owner, world.system)
        response = await request_install(world, waiting)
        killed = await world.kill_worker_during_the_call()
        assert (await job_row(world, response))["state"] == "queued"
        world.end_call(steps=1)
        world.accepted.clear()
        await world.witness_end(killed)
        await world.reboot()
        await world.reconcile()
        assert await world.work() is not None
        row = await job_row(world, response)
        assert (row["state"], row["attempt"]) == ("failed", 1)
        assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
        assert "systems.reprovision" in row["failure_context"]["failure_message"]
        assert len(await world.rows("SELECT 1 FROM effects")) == 1, "the install began"

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_repeated_install_does_not_overtake_a_boot_of_its_run(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await _boot(world, run)
        waiting = await request_boot(world, run, force=True)
        await world.owner.execute("UPDATE jobs SET dispatch_lane = 'later' WHERE state = 'queued'")
        await _change(world, "install")
        dropped = "SELECT 1 FROM audit_log WHERE transition = 'steps_dropped'"
        saved = "SELECT step FROM run_steps WHERE run_id = %s AND step <> 'build'"

        refused = await request_install(world, run)
        assert refused.data["reason"] == "step_in_progress", refused
        assert await world.rows(saved, run) == [{"step": "install"}]
        assert await world.rows(dropped) == []

        assert await world.work(lane="later") is not None
        assert (await job_row(world, waiting))["state"] == "failed"
        requested = await request_install(world, run)
        assert requested.status == "queued", requested
        assert await world.rows(saved, run) == [], "old steps were kept beside a new install"
        assert len(await world.rows(dropped)) == 1
        assert await world.work() is not None
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


def test_an_install_of_an_older_version_must_be_repeated(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """Such an install left no record, so nobody can tell in which guest it was made."""

    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await _boot(world, run)
        await world.owner.execute("DELETE FROM effects")
        refused = await request_boot(world, run, force=True)
        assert refused.data["reason"] == "install_not_recorded", refused
        assert refused.suggested_next_actions == ["runs.install"]
        assert await attach(world, run) == "install_not_recorded"
        await _install(world, run)
        await _boot(world, run)
        assert await attach(world, run) is None

    run_installed(migrated_url, authority_role_dsns, drive)


def test_an_install_that_did_nothing_does_not_count(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        other = await seed_built_run(world.pool, world.owner, world.system)
        await request_install(world, other)
        killed = await world.kill_worker_during_the_call()
        world.end_call(steps=0)
        await world.witness_end(killed)
        await world.reconcile()
        await world.owner.execute("UPDATE jobs SET dispatch_lane = 'later' WHERE state = 'queued'")
        results = await world.rows("SELECT result FROM effects ORDER BY begun_at")
        assert [row["result"] for row in results] == ["completed", "nothing"]
        assert "steps_outdated" not in (await _view(world, run)).data
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("again", [False, True], ids=["another-run", "same-run"])
def test_a_session_is_refused_after_an_install_while_it_was_opened(
    migrated_url: str, authority_role_dsns: _Dsns, again: bool
) -> None:
    """The first check passed; the one under the System lock decides."""

    async def drive(world: Scene) -> None:
        run, connector = first(world), Mock()
        assert await world.work() is not None
        await _boot(world, run)
        async with world.pool.connection() as conn:
            row = await RUNS.get(conn, run)
            assert row is not None
            system = await _attach_preconditions(conn, row, "gdbstub")
            assert isinstance(system, System)
        await _change(world, "install")
        if again:
            await _install(world, run)
        request = AttachRequest(
            run=row, system=system, session_id=uuid4(), transport="gdbstub", connector=connector
        )
        async with world.pool.connection() as conn:
            answer = await insert_session_locked(conn, _CTX, request, TransportHandle("handle"))
        assert isinstance(answer, DebugSessionRejected)
        assert answer.data == {"reason": "boot_first" if again else "other_run_installed"}
        assert answer.suggested_next_actions[0] == ("runs.boot" if again else "runs.install")
        connector.close_transport.assert_called_once()
        assert await world.rows("SELECT 1 FROM debug_sessions") == []

    run_installed(migrated_url, authority_role_dsns, drive)


async def _leave_running_boot(world: Scene, run: UUID, *, age: str) -> None:
    """Leave the claim of a boot whose worker died."""
    await world.owner.execute(
        "INSERT INTO run_steps (run_id, step, state) VALUES (%s, 'boot', 'running')", (run,)
    )
    async with world.owner.transaction():
        await world.owner.execute("SET LOCAL session_replication_role = replica")
        await world.owner.execute(
            "UPDATE run_steps SET updated_at = now() - %s::interval WHERE run_id = %s "
            "AND step = 'boot'",
            (age, run),
        )


def test_a_refused_boot_drops_the_claim_of_a_dead_worker(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        response = await request_boot(world, run)
        await world.owner.execute("UPDATE jobs SET dispatch_lane = 'later' WHERE state = 'queued'")
        await _change(world, "install")
        await _leave_running_boot(world, run, age="1 minute")
        assert await world.work(lane="later") is not None
        assert (await job_row(world, response))["state"] == "failed"
        await _install(world, run)
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


def test_an_old_claim_of_a_canceled_boot_does_not_block_an_install(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """It is refused while the claim is young or any job of the Run is open."""

    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await _change(world, "install")
        await _leave_running_boot(world, run, age="1 minute")
        refused = await request_install(world, run)
        assert refused.data["reason"] == "step_in_progress", refused
        await world.owner.execute("DELETE FROM run_steps WHERE step = 'boot'")
        await _leave_running_boot(world, run, age="31 minutes")
        await world.owner.execute(
            "INSERT INTO jobs (kind, state, max_attempts, payload, authorizing, dedup_key) "
            "VALUES ('capture_traffic', 'queued', 1, %s, '{}', 'open')",
            (Jsonb({"run_id": str(run)}),),
        )
        refused = await request_install(world, run)
        assert refused.data["reason"] == "step_in_progress", refused
        await world.owner.execute("DELETE FROM jobs WHERE dedup_key = 'open'")
        await _install(world, run)
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_key_change_does_not_cost_a_finished_boot_its_result(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        response = await request_boot(world, run)
        real = boot._run_boot_and_capture_outcome

        async def call(*args: Any, **kwargs: Any) -> Any:
            result = await real(*args, **kwargs)
            await hold_system(world.owner, world.system, operation="authorize_ssh_key")
            return result

        with patch.object(boot, "_run_boot_and_capture_outcome", call):
            assert await world.work() is not None
        assert (await job_row(world, response))["state"] == "succeeded"

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_run_of_a_removed_system_needs_a_new_run(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await world.request_teardown()
        lanes = await world.rows("SELECT dispatch_lane FROM jobs WHERE kind = 'teardown'")
        assert await world.work(lane=lanes[0]["dispatch_lane"]) is not None
        seen = await _view(world, run)
        outdated = seen.data["steps_outdated"]
        assert isinstance(outdated, dict)
        assert (outdated["reason"], outdated["next_actions"]) == ("system_gone", ["runs.create"])
        assert "runs.install" not in seen.suggested_next_actions
        refused = await request_install(world, run)
        assert refused.data["reason"] == "system_gone", refused

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_run_is_not_installed_while_its_guest_is_replaced(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The job would fail and end the Run, so the request is refused and the steps stay."""

    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await _boot(world, run)
        fresh = await seed_built_run(world.pool, world.owner, world.system)
        reprovision = await job_row(world, await request_reprovision(world))
        saved = "SELECT * FROM run_steps ORDER BY run_id, step"
        jobs, steps = await world.rows("SELECT id FROM jobs"), await world.rows(saved)

        for target in (run, fresh):
            refused = await request_install(world, target)
            assert refused.data["reason"] == "guest_not_ready", refused
            assert refused.suggested_next_actions == ["systems.get", "runs.install"]
        assert await world.rows("SELECT id FROM jobs") == jobs
        assert await world.rows(saved) == steps
        seen = await _view(world, run)
        outdated = seen.data["steps_outdated"]
        assert isinstance(outdated, dict)
        assert outdated["reason"] == "guest_not_ready"
        assert "systems.get" in seen.suggested_next_actions

        assert await world.work(lane=reprovision["dispatch_lane"]) is not None
        await _install(world, run)
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_repeated_request_returns_the_boot_that_waits_for_an_install(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        waiting = await request_boot(world, run)
        await world.owner.execute("UPDATE jobs SET dispatch_lane = 'later' WHERE state = 'queued'")
        other = await seed_built_run(world.pool, world.owner, world.system)
        await request_install(world, other)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            again = await request_boot(world, run)
            assert again.object_id == waiting.object_id, again
            assert again.data["replayed"] is True
            await world.owner.execute("UPDATE jobs SET state = 'canceled' WHERE kind = 'boot'")
            refused = await request_boot(world, run)
            assert refused.data["reason"] == "install_unfinished", refused
            world.end_call()

    run_installed(migrated_url, authority_role_dsns, drive)
