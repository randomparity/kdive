"""A slot is retained while the guest may exist, and reused once its teardown is saved (#3941).

Real workers, database roles and reconciler passes race the end of the lease against the teardown,
for a direct grant and for a queued request that only a reconciler pass can promote.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from kdive.domain.operations.jobs import JobKind
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.security.authz.rbac import Role, RoleDenied
from kdive.services.systems.authority_owned import CANCELED_DURING_LEASE
from tests.integration.conftest import request_context
from tests.integration.ownership.cases import competing
from tests.integration.ownership.converted import Scene, cancel, run_scene
from tests.integration.ownership.evidence import require_held
from tests.support.effects import hold_system, release_hold

PLACEMENTS = pytest.mark.parametrize("queued", [False, True], ids=["direct", "promotion"])
type _Dsns = Callable[[str], str]


@dataclass
class Slot:
    """The only slot of the System's host, which another project wants."""

    world: Scene
    allocation: Any
    resource: Any
    queued: bool

    @classmethod
    async def of(cls, world: Scene, *, queued: bool) -> Slot:
        (row,) = await world.rows(
            "SELECT a.id, a.resource_id FROM allocations a JOIN systems s "
            "ON s.allocation_id = a.id WHERE s.id = %s",
            world.system,
        )
        slot = cls(world, row["id"], row["resource_id"], queued)
        if queued:
            response = await competing(world.pool, slot.resource, on_capacity="queue")
            assert response.status == "requested", response
        return slot

    async def end_lease(self) -> None:
        response = await release_allocation(
            self.world.pool, request_context(), str(self.allocation)
        )
        assert response.status == "released", response.data

    async def retained(self, *, held_only: int = 1) -> None:
        """The competitor gets nothing."""
        if self.queued:
            await self.world.reconcile()
            assert await self._competitor() == ["requested"], "early promotion"
            return
        response = await competing(self.world.pool, self.resource)
        require_held(response)
        assert response.data["in_use_held_only"] == held_only

    async def reused(self, *, system: str = "torn_down") -> None:
        """The competitor holds the slot, and nobody else does."""
        if self.queued:
            await self.world.reconcile()
        else:
            response = await competing(self.world.pool, self.resource)
            assert response.status == "granted", response
        assert await self._competitor() == ["granted"], "the free slot was not reused"
        (row,) = await self.world.rows("SELECT state FROM systems WHERE id = %s", self.world.system)
        assert row["state"] == system

    async def _competitor(self) -> list[str]:
        rows = await self.world.rows("SELECT state FROM allocations WHERE project = 'competitor'")
        return [row["state"] for row in rows]


@PLACEMENTS
def test_the_slot_outlives_the_lease_until_the_teardown_is_saved(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool
) -> None:
    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await slot.end_lease()
            await slot.retained()
            world.end_call()
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@PLACEMENTS
def test_the_slot_outlives_the_teardown_until_the_lease_ends(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool
) -> None:
    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        assert await world.work() is not None
        await slot.retained(held_only=0)
        await slot.end_lease()
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@PLACEMENTS
def test_a_lost_worker_keeps_the_slot_until_another_saves_the_teardown(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool
) -> None:
    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        killed = await world.kill_worker_during_the_call()
        await slot.end_lease()
        await world.lease_expired()
        await world.reconcile()
        await slot.retained()
        await world.witness_end(killed)
        await world.reconcile()
        await slot.retained()  # the worker is dead, but the provider is not done
        world.end_call()
        await world.reconcile()
        await slot.retained()  # the guest is gone, but its teardown is not saved
        assert await world.work() is not None
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@PLACEMENTS
def test_an_unknown_teardown_keeps_the_slot_until_an_administrator_repeats_it(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool
) -> None:
    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        killed = await world.kill_worker_during_the_call()
        world.end_call(steps=0)
        world.accepted.clear()  # the provider kept no record
        await slot.end_lease()
        await world.witness_end(killed)
        await world.reboot()
        await world.reconcile()
        (change,) = await world.rows("SELECT result FROM effects")
        assert change["result"] == "unknown"
        await slot.retained()
        assert await world.work() is None, "an unknown teardown was repeated by itself"
        await world.restart_teardown()
        assert await world.work() is not None
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@PLACEMENTS
def test_a_teardown_canceled_during_the_lease_runs_once_after_it(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool
) -> None:
    """An operator cannot keep the slot by canceling the teardown before the release (#4017)."""

    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        await cancel(world, Role.OPERATOR)
        await world.reconcile()
        assert await world.work() is None, "restarted during the lease"
        await slot.end_lease()
        await slot.retained()
        await world.reconcile()
        with pytest.raises(RoleDenied):
            await cancel(world, Role.OPERATOR)
        assert await world.work() is not None
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


async def _is_marked(world: Scene) -> bool:
    """Whether the canceled job still says that its Allocation was live."""
    (row,) = await world.rows("SELECT state, failure_context FROM jobs WHERE id = %s", world.job.id)
    assert row["state"] == "canceled"
    return CANCELED_DURING_LEASE in row["failure_context"]


async def _never_again(world: Scene, slot: Slot) -> None:
    """Later passes, each by a new reconciler, neither queue a teardown nor free the slot."""
    for _ in range(3):
        await world.reconcile()
        assert await world.work() is None, "a second teardown ran by itself"
    await slot.retained()


@pytest.mark.parametrize("end", ["finishes", "fails", "is killed"])
def test_a_running_teardown_canceled_during_the_lease_is_settled_first(
    migrated_url: str, authority_role_dsns: _Dsns, end: str
) -> None:
    """The old worker's end, whatever it is, does not remove the mark of the cancel (#4017)."""

    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=False)

        async def leave() -> None:
            await cancel(world, Role.OPERATOR)
            await slot.end_lease()
            await world.reconcile()
            assert await world.work() is None, "queued behind an unfinished call"
            await slot.retained()

        if end == "is killed":
            killed = await world.kill_worker_during_the_call()
            await leave()
            world.end_call(steps=0)
            await world.witness_end(killed)
        else:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(delayed=True))
                await world.called()
                await leave()
                world.end_call(steps=None if end == "finishes" else 0)
        assert await _is_marked(world)
        if end == "finishes":
            await world.reconcile()
            assert await world.work() is None, "a finished teardown was repeated"
        else:
            await world.reconcile()  # settles the change of the killed worker
            await world.reconcile()
            assert await world.work() is not None
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize("by", ["reconciler", "worker"])
def test_a_finished_teardown_is_saved_although_a_later_change_did_nothing(
    migrated_url: str, authority_role_dsns: _Dsns, by: str
) -> None:
    """A begin that the database did not confirm leaves such a change after it (#4017)."""

    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=False)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await cancel(world, Role.OPERATOR)
            world.end_call()
        change, _worker = await hold_system(world.owner, world.system)
        await release_hold(world.owner, change, result="nothing")
        await slot.end_lease()
        await slot.retained()
        if by == "worker":
            await world.restart_teardown()
            assert await world.work() is not None
        else:
            await world.reconcile()
            assert await world.work() is None, "a finished teardown was repeated"
        assert len(world.accepted) == 1, "the provider was called again"
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize("repeated", [False, True])
def test_a_teardown_restarted_after_the_lease_is_not_repeated_if_its_result_is_unknown(
    migrated_url: str, authority_role_dsns: _Dsns, repeated: bool
) -> None:
    """Also if the restarted job was itself the repeat of an unknown teardown."""

    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=False)
        if repeated:
            await world.lose_call()
            await world.restart_teardown()
        await cancel(world, Role.OPERATOR)
        await slot.end_lease()
        await world.reconcile()
        await world.lose_call()  # by the one automatic teardown
        await _never_again(world, slot)
        await world.restart_teardown()
        assert await world.work() is not None
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize("repeated", [False, True])
def test_a_canceled_unknown_teardown_runs_only_if_an_admin_asked_for_the_repeat(
    migrated_url: str, authority_role_dsns: _Dsns, repeated: bool
) -> None:
    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=False)
        killed = await world.kill_worker_during_the_call()
        if not repeated:
            await cancel(world, Role.OPERATOR)
        world.end_call(steps=0)
        world.accepted.clear()  # the provider kept no record
        await world.witness_end(killed)
        await world.reboot()
        await world.reconcile()
        (change,) = await world.rows("SELECT result FROM effects")
        assert change["result"] == "unknown"
        if repeated:
            await world.restart_teardown()
            await cancel(world, Role.OPERATOR)
        await slot.end_lease()
        await world.reconcile()
        await slot.retained()
        assert (await world.work() is not None) == repeated
        if repeated:
            await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@PLACEMENTS
@pytest.mark.parametrize("force", [False, True], ids=["systems.teardown", "ops.force_teardown"])
def test_an_admin_can_still_stop_a_teardown_after_the_lease(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool, force: bool
) -> None:
    """The slot is then free only after a teardown that somebody asks for, in either way."""

    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        await cancel(world, Role.OPERATOR)
        await slot.end_lease()
        await world.reconcile()
        await cancel(world, Role.ADMIN)
        assert not await _is_marked(world)
        await _never_again(world, slot)
        await world.restart_teardown(force=force)
        assert await world.work() is not None
        await slot.reused()

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@PLACEMENTS
def test_a_failed_system_is_removed_after_its_lease(
    migrated_url: str, authority_role_dsns: _Dsns, queued: bool
) -> None:
    """Nobody has to ask for the teardown, and the failure stays visible (ADR 0435)."""

    async def drive(world: Scene) -> None:
        slot = await Slot.of(world, queued=queued)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            world.domains[domain_name(world.system)] = world.system  # what the failure leaves
            world.end_call(steps=0)
        failed = await world.rows("SELECT state, failure_category FROM systems")
        assert failed[0]["state"] == "failed"
        await world.reconcile()
        assert await world.work() is None, "torn down during its lease"
        await slot.end_lease()
        await slot.retained()
        await world.reconcile()
        assert await world.work() is not None
        assert not world.domains
        await slot.reused(system="failed")
        assert await world.rows("SELECT state, failure_category FROM systems") == failed

    run_scene(migrated_url, authority_role_dsns, JobKind.PROVISION, drive)
