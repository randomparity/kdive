"""A leaked domain is removed once, by a real worker, and keeps its host closed until then (#3941).

Each reconciler pass is a new process with nothing but the database, so every pass is a restart.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest

from kdive.domain.operations.jobs import JobKind
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.providers.fault_inject.inventory import FaultInjectInventory, synthetic_host_id
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from tests.integration.conftest import request_context
from tests.integration.ownership.cases import competing
from tests.integration.ownership.converted import Scene, run_scene

type _Dsns = Callable[[str], str]


async def _records(world: Scene) -> dict[str, str]:
    (row,) = await world.rows("SELECT leaked_domains FROM resources WHERE name = 'ownership'")
    return row["leaked_domains"]


async def _teardown(world: Scene) -> tuple[str, int]:
    """The state of the one teardown job, and how many teardowns the provider was asked for."""
    (job,) = await world.rows("SELECT state FROM jobs WHERE kind = 'teardown'")
    return job["state"], len(world.accepted)


async def _place(world: Scene) -> Any:
    (host,) = await world.rows("SELECT id FROM resources WHERE name = 'ownership'")
    return await competing(world.pool, host["id"])


async def _refused(world: Scene) -> None:
    """The host is refused as a cordoned one is, although its slot is free."""
    refused = await _place(world)
    assert (refused.status, refused.error_category) == ("error", "configuration_error")
    assert refused.detail is not None and "no schedulable resource" in refused.detail


async def _torn_down_and_released(world: Scene) -> str:
    """Remove the System and end its lease; return the name that its domain had."""
    assert await world.work() is not None
    (lease,) = await world.rows("SELECT id FROM allocations")
    response = await release_allocation(world.pool, request_context(), str(lease["id"]))
    assert response.status == "released", response.data
    return domain_name(world.system)


def test_an_exact_match_is_removed_once_and_then_the_host_opens(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        name = await _torn_down_and_released(world)
        world.domains[name] = world.system
        for _ in range(2):
            await world.reconcile()
            assert await _records(world) == {name: "removing"}
            assert await _teardown(world) == ("queued", 1)
        await _refused(world)

        assert await world.work() is not None
        assert dict(world.domains) == {}
        for _ in range(2):
            await world.reconcile()
            assert await _records(world) == {}
            assert await _teardown(world) == ("succeeded", 2)
        assert (await _place(world)).status == "granted"

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize("seen_gone", [False, True])
def test_a_domain_that_comes_back_is_not_removed_again(
    migrated_url: str, authority_role_dsns: _Dsns, seen_gone: bool
) -> None:
    async def drive(world: Scene) -> None:
        name = await _torn_down_and_released(world)
        world.domains[name] = world.system
        await world.reconcile()
        assert await world.work() is not None
        if seen_gone:
            await world.reconcile()
            assert await _records(world) == {}
        world.domains[name] = world.system
        for _ in range(2):
            await world.reconcile()
            assert await _records(world) == {name: "uninspected"}
        assert await _teardown(world) == ("succeeded", 2)
        assert dict(world.domains) == {name: world.system}
        await _refused(world)

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize("operation", [JobKind.PROVISION, JobKind.TEARDOWN, JobKind.REPROVISION])
def test_the_domain_of_a_running_change_is_not_leaked(
    migrated_url: str, authority_role_dsns: _Dsns, operation: JobKind
) -> None:
    """The guest is there before its provision is saved, and until its teardown has ended."""

    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            world.domains[domain_name(world.system)] = world.system
            await world.reconcile()
            assert await _records(world) == {}
            assert len(world.accepted) == 1
            world.end_call()
            if operation is JobKind.REPROVISION:
                await world.called()
                world.end_call()
        await world.reconcile()
        assert await _records(world) == {}
        jobs = await world.rows("SELECT kind, state FROM jobs")
        assert jobs == [{"kind": operation.value, "state": "succeeded"}]

    run_scene(migrated_url, authority_role_dsns, operation, drive)


@pytest.mark.parametrize("new_machine_accepted", [False, True])
def test_a_guest_left_on_the_old_machine_blocks_the_row_that_stands_for_it(
    migrated_url: str, authority_role_dsns: _Dsns, new_machine_accepted: bool
) -> None:
    """The address leads to another machine, so the teardown finds nothing and ends as done."""
    old, new = synthetic_host_id("ownership"), uuid4()

    async def drive(world: Scene) -> None:
        name = domain_name(world.system)

        def seen(inventory: FaultInjectInventory) -> None:
            inventory.set_host_id("ownership", new)
            inventory.set_host_id("other-address", old)
            inventory.place(name, "other-address")

        await world.reconcile(seen)
        await world.owner.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri, capabilities) "
            "SELECT kind, 'other-address', pool, cost_class, status, host_uri, capabilities "
            "FROM resources WHERE name = 'ownership'"
        )
        await world.reconcile(seen)
        # The address reads as the accepted machine again, so the teardown is not refused (#3947).
        await world.owner.execute(
            "UPDATE resources SET host_id = accepted_host_id WHERE name = 'ownership'"
        )
        world.domains.clear()  # the worker asks the new machine, which has no such guest
        await _torn_down_and_released(world)
        if new_machine_accepted:
            await world.owner.execute(
                "UPDATE resources SET host_id = %s, accepted_host_id = %s, host_block = NULL "
                "WHERE name = 'ownership'",
                (new, new),
            )
        world.domains[name] = world.system  # it still runs on the old one

        async def state() -> dict[str, tuple[str | None, list[str]]]:
            rows = await world.rows("SELECT name, host_block, leaked_domains FROM resources")
            return {r["name"]: (r["host_block"], list(r["leaked_domains"].values())) for r in rows}

        for _ in range(2):
            await world.reconcile(seen)
        first = "uninspected" if new_machine_accepted else "removing"
        row = None if new_machine_accepted else "changed"
        assert await state() == {"ownership": (row, []), "other-address": (None, [first])}
        if not new_machine_accepted:
            # The sweep repeats the teardown once. It asks the new machine again, so nothing is
            # removed, and the guest is left to an operator.
            world.domains.clear()
            assert await world.work() is not None
            world.domains[name] = world.system
            await world.reconcile(seen)
            assert (await state())["other-address"] == (None, ["uninspected"])
        (host,) = await world.rows("SELECT id FROM resources WHERE name = 'other-address'")
        assert (await competing(world.pool, host["id"])).error_category == "configuration_error"

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)
