"""A boot against another change of the same guest, with either one first at the lock (#3942)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest

from kdive.jobs.handlers.runs import boot, install
from kdive.mcp.tools.lifecycle.runs import steps
from kdive.mcp.tools.lifecycle.systems import admin
from tests.integration.ownership.converted import Scene, seed_built_run
from tests.integration.ownership.test_current_install import (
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

# The function that each side calls under its locks to decide.
_DECIDES: dict[str, tuple[Any, str]] = {
    "request": (steps, "kernel_refusal"),
    "claim": (boot, "kernel_refusal"),
    "save": (boot, "kernel_refusal"),
    "install": (install, "begin"),
    "reprovision": (admin, "_admit_reprovision"),
}


async def _waits(world: Scene) -> None:
    async with asyncio.timeout(20):
        while not await world.rows("SELECT 1 FROM pg_locks WHERE NOT granted"):
            await asyncio.sleep(0.02)


@contextmanager
def _keeps_locks(world: Scene, side: str) -> Generator[asyncio.Event]:
    """Let ``side`` decide first: it keeps its locks until the other side waits for them."""
    module, name = _DECIDES[side]
    real, decided = getattr(module, name), asyncio.Event()

    async def decide(*args: Any, **kwargs: Any) -> Any:
        answer = await real(*args, **kwargs)
        if not decided.is_set():
            decided.set()
            await _waits(world)
        return answer

    with patch.object(module, name, decide):
        yield decided


async def _race(
    world: Scene, one: str, other: str, start: dict[str, Callable[[], Awaitable[Any]]]
) -> dict[str, Any]:
    """Start ``one``, then ``other`` once ``one`` has decided; return what both answered."""
    with _keeps_locks(world, one) as decided:
        async with asyncio.TaskGroup() as tasks:
            tasks_by_side = {one: tasks.create_task(_call(start[one]))}
            async with asyncio.timeout(30):
                await decided.wait()
            tasks_by_side[other] = tasks.create_task(_call(start[other]))
    return {side: task.result() for side, task in tasks_by_side.items()}


async def _call(start: Callable[[], Awaitable[Any]]) -> Any:
    return await start()


@contextmanager
def _stopped_before_the_save(world: Scene) -> Generator[tuple[asyncio.Event, asyncio.Event]]:
    """Stop the boot job between its provider call and the save of its result."""
    real, booted, may_save = boot._run_boot_and_capture_outcome, asyncio.Event(), asyncio.Event()

    async def call(*args: Any, **kwargs: Any) -> Any:
        result = await real(*args, **kwargs)
        booted.set()
        await may_save.wait()
        return result

    with patch.object(boot, "_run_boot_and_capture_outcome", call):
        yield booted, may_save


async def _after_the_change(world: Scene, event: asyncio.Event) -> None:
    """Set ``event`` once the other install has begun or the System was given to a reprovision."""
    async with asyncio.timeout(30):
        while not await world.rows(
            "SELECT 1 FROM systems WHERE state = 'reprovisioning' "
            "OR (SELECT count(*) FROM effects) > 1"
        ):
            await asyncio.sleep(0.02)
    event.set()


@pytest.mark.parametrize("boot_is_first", [False, True], ids=["change-first", "boot-first"])
@pytest.mark.parametrize("change", ["install", "reprovision"])
@pytest.mark.parametrize("step", ["request", "claim", "save"])
def test_a_boot_and_another_change_meet(
    migrated_url: str, authority_role_dsns: _Dsns, step: str, change: str, boot_is_first: bool
) -> None:
    """Only a boot that was saved first counts, and only until the change."""

    async def drive(world: Scene) -> None:
        run = first(world)
        assert await world.work() is not None
        requested = await request_boot(world, run) if step != "request" else None
        await world.owner.execute("UPDATE jobs SET dispatch_lane = 'later' WHERE state = 'queued'")
        other = await seed_built_run(world.pool, world.owner, world.system)
        if change == "install":
            await request_install(world, other)
        before = guest(world).generation
        start: dict[str, Callable[[], Awaitable[Any]]] = {
            "request": lambda: request_boot(world, run),
            "claim": lambda: world.work(lane="later"),
            "install": world.work,
            "reprovision": lambda: request_reprovision(world),
        }
        order = (step, change) if boot_is_first else (change, step)
        with _stopped_before_the_save(world) as (booted, may_save):
            async with asyncio.TaskGroup() as tasks:
                if step == "save":
                    job = tasks.create_task(world.work(lane="later"))
                    async with asyncio.timeout(30):
                        await booted.wait()

                    async def save() -> Any:
                        may_save.set()
                        return await job

                    start["save"] = save
                elif step == "claim":
                    tasks.create_task(_after_the_change(world, may_save))
                answers = await _race(world, *order, start)
        if step == "request":
            requested = answers["request"]
            await world.owner.execute(
                "UPDATE jobs SET dispatch_lane = 'later' WHERE kind = 'boot' AND state = 'queued'"
            )
        assert requested is not None
        reason = "other_run_installed" if change == "install" else "guest_not_ready"
        if step == "request" and not boot_is_first:
            assert requested.error_category is not None, requested
            assert not await world.rows("SELECT 1 FROM jobs WHERE kind = 'boot'")
            assert guest(world).generation == before, "a refused boot started the guest"
            return
        await world.work(lane="later")  # a boot that had to wait
        row = await job_row(world, requested)
        saved = await world.rows("SELECT 1 FROM run_steps WHERE run_id = %s AND step = 'boot'", run)
        if step == "save" and boot_is_first:
            assert (row["state"], len(saved)) == ("succeeded", 1)
            if change == "reprovision":
                lane = (await job_row(world, answers["reprovision"]))["dispatch_lane"]
                assert await world.work(lane=lane) is not None
                reason = "guest_replaced"
            assert await attach(world, run) == reason
        else:
            assert (row["state"], row["attempt"], len(saved)) == ("failed", 1, 0), row
            # A boot that ends while the other install still runs is refused because of that.
            unfinished = {"install_unfinished"} if change == "install" else set()
            assert row["failure_context"]["failure_detail_reason"] in {reason} | unfinished
            if not (step == "claim" and boot_is_first) and step != "save":
                assert guest(world).generation == before, "a refused boot started the guest"
        refused = await request_boot(world, run)
        assert refused.data["reason"] == reason, refused

    run_installed(migrated_url, authority_role_dsns, drive)
