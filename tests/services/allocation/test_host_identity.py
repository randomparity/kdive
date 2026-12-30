"""One open ``resources`` row stands for each physical host (#3941, ADR-0903)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import RESOURCES
from kdive.domain.catalog.resources import HostBlock, Resource, ResourceKind
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.ops.resources.host_ops import set_resource_scheduling
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import PlatformRole
from kdive.services.allocation import host_identity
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

    async def grant(self, row: UUID) -> UUID:
        allocation = uuid4()
        await self.conn.execute(
            "INSERT INTO allocations (id, principal, project, resource_id, state) "
            "VALUES (%s, 'bob', 'proj', %s, 'granted')",
            (allocation, row),
        )
        return allocation

    async def leak(self, row: UUID, state: str = "uninspected") -> None:
        await self.conn.execute(
            "UPDATE resources SET leaked_domains = %s WHERE id = %s",
            (Jsonb({"guest": state}), row),
        )

    async def get(self, row: UUID) -> Resource:
        found = await RESOURCES.get(self.conn, row)
        assert found is not None
        return found

    async def block(self, row: UUID) -> HostBlock | None:
        return (await self.get(row)).host_block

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

    async def accept(self, row: UUID, host_id: UUID | str, **kwargs: Any) -> ToolResponse:
        return await set_resource_scheduling(
            self.pool, _OPERATOR, resource_id=str(row), accept_host_id=str(host_id), **kwargs
        )

    async def audits(self) -> list[str]:
        cursor = await self.conn.execute("SELECT scope FROM platform_audit_log ORDER BY ts")
        return [row[0] for row in await cursor.fetchall()]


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


async def test_the_first_reading_opens_the_oldest_row_that_is_not_cordoned(rows: Rows) -> None:
    cordoned = await rows.add(None, HostBlock.NOT_READ, cordoned=True)
    oldest = await rows.add(None, HostBlock.NOT_READ)
    newest = await rows.add(None, HostBlock.NOT_READ)
    listed = [newest, cordoned, oldest]
    async with rows.conn.transaction():
        await host_identity.record_reading(rows.conn, listed, uuid4())
    blocks = [await rows.block(row) for row in (cordoned, oldest, newest)]
    assert blocks == [HostBlock.DUPLICATE, None, HostBlock.DUPLICATE]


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


async def test_accepting_the_id_does_not_end_the_block_of_a_leaked_domain(rows: Rows) -> None:
    machine = uuid4()
    old = await rows.add(machine, None, cordoned=True)
    row = await rows.add(machine, HostBlock.DUPLICATE)
    await rows.leak(old)
    assert (await rows.accept(row, machine)).data["host_block"] is None
    assert not await rows.takes_work(row)
    await rows.leak(old, "inspected")
    assert await rows.takes_work(row)


async def test_the_operator_accepts_the_id_that_was_read_last(rows: Rows) -> None:
    old, new = uuid4(), uuid4()
    row = await rows.add(old, HostBlock.CHANGED, read=new)
    refused = await rows.accept(row, old)
    assert refused.error_category == "configuration_error"
    assert (await rows.block(row), await rows.audits()) == (HostBlock.CHANGED, [])

    accepted = await rows.accept(row, new)
    assert (accepted.status, accepted.data["host_block"]) == ("available", None)
    assert (await rows.get(row)).accepted_host_id == new
    assert await rows.takes_work(row)
    assert await rows.audits() == [f"resource:{row}:host_id=accepted"]


async def test_a_row_without_a_reading_cannot_be_accepted(rows: Rows) -> None:
    missing = await rows.add(None, HostBlock.MISSING)
    byo = await rows.add(None, HostBlock.NOT_READ, kind=ResourceKind.BYO_HOST)
    for row, host_id in ((missing, uuid4()), (byo, uuid4()), (uuid4(), uuid4()), (missing, "x")):
        assert (await rows.accept(row, host_id)).error_category == "configuration_error"
    assert await rows.block(missing) is HostBlock.MISSING


async def test_a_machine_moves_to_another_row_only_after_a_cordon(rows: Rows) -> None:
    machine = uuid4()
    first = await rows.add(machine, None)
    second = await rows.add(machine, HostBlock.DUPLICATE)
    refused = await rows.accept(second, machine)
    assert refused.error_category == "conflict"
    assert refused.data["open_resource_id"] == str(first)
    assert (await rows.block(first), await rows.audits()) == (None, [])

    await rows.conn.execute("UPDATE resources SET cordoned = true WHERE id = %s", (first,))
    assert (await rows.accept(second, machine)).status == "available"
    assert (await rows.block(first), await rows.block(second)) == (HostBlock.DUPLICATE, None)
    assert await rows.audits() == [f"resource:{second}:host_id=accepted yielded={first}"]


async def test_a_row_that_holds_slots_of_another_machine_keeps_its_id(rows: Rows) -> None:
    """Its guests would count on the new machine from then on, and no longer on their own."""
    old, new = uuid4(), uuid4()
    row = await rows.add(old, HostBlock.CHANGED, read=new)
    twin = await rows.add(old, HostBlock.DUPLICATE)
    await rows.grant(twin)  # belongs to the old machine, not to this row
    allocation = await rows.grant(row)
    refused = await rows.accept(row, new)
    assert (refused.error_category, refused.data["held_slots"]) == ("conflict", 1)
    assert (await rows.get(row)).accepted_host_id == old

    await rows.conn.execute(
        "UPDATE allocations SET state = 'released' WHERE id = %s", (allocation,)
    )
    assert (await rows.accept(row, new)).status == "available"


@pytest.mark.parametrize("state", ["uninspected", "removing"])
@pytest.mark.parametrize("block", [HostBlock.CHANGED, HostBlock.MISSING])
async def test_a_row_with_uninspected_domains_of_another_machine_keeps_its_id(
    rows: Rows, block: HostBlock, state: str
) -> None:
    """The records would block the new machine, and no longer the old one that has the domains."""
    old, new = uuid4(), uuid4()
    row = await rows.add(old, block, read=new)
    await rows.leak(row, state)
    refused = await rows.accept(row, new)
    assert refused.error_category == "conflict"
    assert refused.detail is not None and "inspected_domains" in refused.detail
    assert (await rows.get(row)).accepted_host_id == old
    # The way out, also for a removal: the sweep does not look at this host any more.
    inspected = await set_resource_scheduling(
        rows.pool, _OPERATOR, resource_id=str(row), inspected_domains=["guest"]
    )
    assert inspected.data["leaked_domains"] == {"guest": "inspected"}
    assert (await rows.accept(row, new)).status == "available"


async def test_a_missing_row_that_reads_another_id_is_closed_as_changed(rows: Rows) -> None:
    """The last ID read can be empty again, and the row must still say that it showed another."""
    row = await rows.add(uuid4(), HostBlock.MISSING)
    other = uuid4()
    async with rows.conn.transaction():
        await host_identity.record_reading(rows.conn, [row], other)
        assert await host_identity.record_reading(rows.conn, [row], None) == [HostBlock.CHANGED]


async def test_uninspected_domains_do_not_keep_a_row_from_its_own_id(rows: Rows) -> None:
    machine = uuid4()
    row = await rows.add(machine, HostBlock.CHANGED)
    await rows.leak(row)
    assert (await rows.accept(row, machine)).status == "available"


@pytest.mark.parametrize(
    ("accepted", "block"),
    [(True, None), (True, HostBlock.DUPLICATE), (False, HostBlock.MISSING)],
)
async def test_a_removal_that_still_runs_needs_no_inspection(
    rows: Rows, accepted: bool, block: HostBlock | None
) -> None:
    row = await rows.add(uuid4() if accepted else None, block)
    await rows.leak(row, "removing")
    refused = await set_resource_scheduling(
        rows.pool, _OPERATOR, resource_id=str(row), inspected_domains=["guest"]
    )
    assert refused.error_category == "configuration_error"


async def test_the_id_that_a_row_already_has_is_accepted_while_it_holds_slots(rows: Rows) -> None:
    """A host whose ID was lost for a while goes on with the work that it has."""
    machine = uuid4()
    row = await rows.add(machine, HostBlock.MISSING)
    await rows.grant(row)
    assert (await rows.accept(row, machine)).status == "available"


async def test_each_block_ends_on_its_own(rows: Rows) -> None:
    machine = uuid4()
    row = await rows.add(machine, HostBlock.MISSING)
    await rows.leak(row)
    response = await set_resource_scheduling(
        rows.pool, _OPERATOR, resource_id=str(row), state="schedulable", inspected_domains=["guest"]
    )
    assert response.data["host_block"] == "missing"
    assert not await rows.takes_work(row)
    # An unknown domain undoes the whole call, the accepted ID included.
    refused = await rows.accept(row, machine, inspected_domains=["other"])
    assert refused.error_category == "configuration_error"
    assert await rows.block(row) is HostBlock.MISSING


async def test_only_an_operator_accepts_an_id(rows: Rows) -> None:
    machine = uuid4()
    row = await rows.add(machine, HostBlock.MISSING)
    member = replace(_OPERATOR, platform_roles=frozenset())
    response = await set_resource_scheduling(
        rows.pool, member, resource_id=str(row), accept_host_id=str(machine)
    )
    assert response.error_category == "authorization_denied"
    assert await rows.block(row) is HostBlock.MISSING
