"""The slot of a seeded System, which another project wants."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from tests.integration.conftest import request_context
from tests.integration.ownership.cases import competing
from tests.integration.ownership.converted import Scene
from tests.integration.ownership.evidence import require_held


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
