"""One open ``resources`` row stands for each physical host (#3941, ADR-0903)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import RESOURCES
from kdive.domain.catalog.resources import HostBlock, Resource, ResourceKind
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import PlatformRole
from kdive.services.allocation.admission.placement import (
    PlacementCandidates,
    PlacementRequest,
    lock_schedulable_host,
    resolve_placement_candidates,
)
from tests.reconciler.conftest import connect

pytestmark = pytest.mark.anyio

_KIND = ResourceKind.REMOTE_LIBVIRT
_OPERATOR = RequestContext(
    principal="op",
    agent_session="s",
    projects=(),
    platform_roles=frozenset({PlatformRole.PLATFORM_OPERATOR}),
)


@dataclass
class Rows:
    """The registered hosts of one test."""

    conn: psycopg.AsyncConnection
    pool: AsyncConnectionPool

    async def add(
        self,
        accepted: UUID | None,
        block: HostBlock | None,
        *,
        read: UUID | None = None,
        kind: ResourceKind = _KIND,
        cordoned: bool = False,
    ) -> UUID:
        """Add a host. It read the accepted ID last, unless ``read`` says something else."""
        cursor = await self.conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri, host_id, "
            "accepted_host_id, host_block, cordoned) VALUES (%s, %s, 'p', 'c', 'available', "
            "'test://host', %s, %s, %s, %s) RETURNING id",
            (kind.value, uuid4().hex, read or accepted, accepted, block, cordoned),
        )
        row = await cursor.fetchone()
        assert row is not None
        return row[0]

    async def leak(self, row: UUID, state: str = "uninspected") -> None:
        await self.conn.execute(
            "UPDATE resources SET leaked_domains = %s WHERE id = %s",
            (Jsonb({"guest": state}), row),
        )

    async def get(self, row: UUID) -> Resource:
        found = await RESOURCES.get(self.conn, row)
        assert found is not None
        return found

    async def candidates(self, **selector: Any) -> PlacementCandidates:
        request = PlacementRequest(**(selector or {"resource_id": None, "kind": _KIND}))
        return await resolve_placement_candidates(self.conn, request)

    async def takes_work(self, row: UUID) -> bool:
        """Both checks of placement: the choice of the host, and the last one under its lock."""
        chosen = [found.id for found in (await self.candidates(resource_id=row)).resources]
        async with self.conn.transaction():
            locked = await lock_schedulable_host(self.conn, row, None)
        assert (locked is not None) == (chosen == [row])
        return locked is not None


@pytest.fixture
async def rows(migrated_url: str) -> AsyncIterator[Rows]:
    async with (
        await connect(migrated_url) as conn,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool,
    ):
        yield Rows(conn, pool)


@pytest.mark.parametrize("block", list(HostBlock))
@pytest.mark.parametrize("kind", list(ResourceKind))
async def test_every_kind_that_can_report_an_id_is_closed_without_a_good_one(
    rows: Rows, kind: ResourceKind, block: HostBlock
) -> None:
    accepted = None if block is HostBlock.NOT_READ else uuid4()
    row = await rows.add(accepted, block, kind=kind)
    assert await rows.takes_work(row) is (kind is ResourceKind.BYO_HOST)


async def test_the_refusal_prefers_what_ends_without_an_operator(rows: Rows) -> None:
    await rows.add(uuid4(), HostBlock.MISSING)
    assert (await rows.candidates()).closed_by is HostBlock.MISSING
    await rows.add(None, HostBlock.NOT_READ)
    assert (await rows.candidates()).closed_by is HostBlock.NOT_READ
    row = await rows.add(uuid4(), None)
    found = await rows.candidates()
    assert ([host.id for host in found.resources], found.closed_by) == ([row], None)


@pytest.mark.parametrize(
    ("state", "free"), [("uninspected", False), ("removing", False), ("inspected", True)]
)
async def test_a_leaked_domain_blocks_the_machine_through_every_row(
    rows: Rows, state: str, free: bool
) -> None:
    machine = uuid4()
    closed = await rows.add(machine, HostBlock.DUPLICATE)
    row, elsewhere = await rows.add(machine, None), await rows.add(uuid4(), None)
    await rows.leak(closed, state)
    assert await rows.takes_work(row) is free
    assert await rows.takes_work(elsewhere)
