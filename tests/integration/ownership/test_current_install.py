"""A Run boots only the kernel that its own install left in the guest (#3942).

The requests and jobs are real; only the provider is the fake one, which also shows whether a guest
was started and with which kernel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Literal
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from kdive.db.repositories import RUNS
from kdive.domain.lifecycle.records import System
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.sessions.lifecycle import _attach_preconditions
from kdive.mcp.tools.lifecycle.runs.steps import install_run
from kdive.mcp.tools.lifecycle.runs.view import get_run
from kdive.providers.fault_inject.guest import BootScript
from kdive.providers.ports.handles import TransportHandle
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug.lifecycle import (
    AttachRequest,
    DebugSessionRejected,
    insert_session_locked,
    succeeded_boot,
)
from tests.integration.ownership.converted import Scene, seed_built_run
from tests.integration.ownership.current_install import (
    CTX,
    attach,
    first,
    guest,
    job_row,
    request_boot,
    request_install,
    request_reprovision,
    run_installed,
)

type _Dsns = Callable[[str], str]
type _Change = Literal[
    "reprovision", "install", "failed_install", "unknown_install", "unknown_boot"
]

_REASONS: dict[_Change, str] = {
    "reprovision": "guest_replaced",
    "install": "other_run_installed",
    "failed_install": "install_failed",
    "unknown_install": "change_result_unknown",
    "unknown_boot": "change_result_unknown",
}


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
    if change == "unknown_boot":
        await _install(world, other)
        await request_boot(world, other)
        return await world.lose_call()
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
        world.pool, CTX, str(run), resolver=world.resolver(), secret_registry=SecretRegistry()
    )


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
        unknown = change in ("unknown_install", "unknown_boot")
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
            world.pool, CTX, str(other), resolver=world.resolver(), cmdline="quiet"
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
        unknown = change in ("unknown_install", "unknown_boot")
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


@pytest.mark.parametrize("lost", ["install", "boot"])
def test_an_install_that_waited_for_an_unknown_change_fails_only_its_job(
    migrated_url: str, authority_role_dsns: _Dsns, lost: str
) -> None:
    async def drive(world: Scene) -> None:
        if lost == "boot":
            assert await world.work() is not None
            await request_boot(world, first(world))
        waiting = await seed_built_run(world.pool, world.owner, world.system)
        response = await request_install(world, waiting)
        await world.owner.execute(
            "UPDATE jobs SET dispatch_lane = 'later' WHERE id = %s", (UUID(response.object_id),)
        )
        await world.lose_call()
        begun = await world.rows("SELECT id FROM effects")
        assert await world.work(lane="later") is not None
        row = await job_row(world, response)
        assert (row["state"], row["attempt"]) == ("failed", 1)
        assert row["error_category"] == "configuration_error"
        assert row["failure_context"]["failure_detail_reason"] == "change_result_unknown"
        assert "systems.reprovision" in row["failure_context"]["failure_message"]
        assert await world.rows("SELECT id FROM effects") == begun, "the install began"
        (run,) = await world.rows("SELECT state FROM runs WHERE id = %s", waiting)
        assert run["state"] == "succeeded", "the Run can no longer be installed"
        await _reprovision(world)
        await _install(world, waiting)
        await _boot(world, waiting)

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


@pytest.mark.parametrize("consoles", [True, False], ids=["console", "no-console"])
@pytest.mark.parametrize(
    ("change", "next_action"),
    [
        ("other_run_installed", "runs.install"),
        ("boot_first", "runs.boot"),
        ("booted_again", "debug.start_session"),
    ],
)
def test_a_session_is_refused_after_a_change_while_it_was_opened(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    change: str,
    next_action: str,
    consoles: bool,
) -> None:
    """The first check passed; the one under the System lock decides."""

    async def drive(world: Scene) -> None:
        run, connector = first(world), Mock()
        if not consoles:  # the results of two boots are then equal
            world.script_boot(BootScript(console=b""))
        assert await world.work() is not None
        await _boot(world, run)
        async with world.pool.connection() as conn:
            row = await RUNS.get(conn, run)
            assert row is not None
            boot = await succeeded_boot(conn, run)
            system = await _attach_preconditions(conn, row, "gdbstub")
            assert isinstance(system, System)
        if change == "booted_again":
            await request_boot(world, run, force=True)
            assert await world.work() is not None
        else:
            await _change(world, "install")
        if change == "boot_first":
            await _install(world, run)
        request = AttachRequest(
            run=row,
            system=system,
            session_id=uuid4(),
            transport="gdbstub",
            connector=connector,
            checked_boot=boot,
        )
        async with world.pool.connection() as conn:
            answer = await insert_session_locked(conn, CTX, request, TransportHandle("handle"))
        assert isinstance(answer, DebugSessionRejected)
        assert answer.data == {"reason": change}
        assert answer.suggested_next_actions[0] == next_action
        connector.close_transport.assert_called_once()
        assert await world.rows("SELECT 1 FROM debug_sessions") == []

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
            assert refused.data["reason"] == "system_held", refused
            world.end_call()

    run_installed(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("force", [False, True], ids=["plain", "forced"])
def test_a_canceled_boot_can_be_requested_again_after_a_new_install(
    migrated_url: str, authority_role_dsns: _Dsns, force: bool
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        waiting = await request_boot(world, run)
        await world.owner.execute("UPDATE jobs SET state = 'canceled' WHERE kind = 'boot'")
        await _change(world, "install")
        await _install(world, run)
        again = await request_boot(world, run, force=force)
        assert (again.object_id, again.status) == (waiting.object_id, "queued")
        assert again.data["replayed"] is False
        assert await world.work() is not None
        assert (await job_row(world, again))["state"] == "succeeded"

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_canceled_repeat_of_an_install_can_be_requested_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        await _boot(world, run)
        await _change(world, "install")
        repeat = await request_install(world, run)
        await world.owner.execute(
            "UPDATE jobs SET state = 'canceled' WHERE id = %s", (UUID(repeat.object_id),)
        )
        await _install(world, run)
        await _boot(world, run)

    run_installed(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize(
    ("state", "reason", "next_action"),
    [
        ("ready", "install_first", "runs.install"),
        ("reprovisioning", "guest_not_ready", "systems.get"),
        ("torn_down", "system_gone", "runs.create"),
    ],
)
def test_advice_for_a_run_that_was_never_installed(
    migrated_url: str, authority_role_dsns: _Dsns, state: str, reason: str, next_action: str
) -> None:
    async def drive(world: Scene) -> None:
        run = await seed_built_run(world.pool, world.owner, world.system)
        await world.owner.execute(
            "UPDATE systems SET state = %s WHERE id = %s", (state, world.system)
        )
        refused = await request_boot(world, run)
        assert (refused.data["reason"], refused.suggested_next_actions[0]) == (reason, next_action)
        outdated = (await _view(world, run)).data.get("steps_outdated")
        assert outdated is None, "nothing was installed that could be outdated"

    run_installed(migrated_url, authority_role_dsns, drive)
