"""A slot is occupied until its System is gone, and every reader counts it the same way (#3941)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import BUDGETS, QUOTAS, RESOURCES
from kdive.domain.accounting.cost import Selector
from kdive.domain.accounting.records import Budget, Quota
from kdive.domain.capacity.state import ResourceStatus
from kdive.domain.catalog.resource_capabilities import CONCURRENT_ALLOCATION_CAP_KEY
from kdive.domain.catalog.resources import HostBlock, Resource, ResourceKind
from kdive.domain.pcie import PCIE_DEVICES_KEY
from kdive.mcp.tools.catalog.availability import availability_tool
from kdive.reconciler.fleet import read_fleet_snapshot
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role
from kdive.services.allocation.admission.core import AdmissionOutcome, AllocationRequest, admit
from kdive.services.allocation.occupancy import slot_holders
from tests.support.effects import hold_system, release_hold
from tests.support.open_hosts import open_host

pytestmark = pytest.mark.anyio

DEVICE = {"bdf": "0000:3b:00.0", "vendor_id": "8086", "device_id": "1572"}
CTX = RequestContext(
    principal="alice", agent_session="s", projects=("proj",), roles={"proj": Role.VIEWER}
)


@dataclass
class Host:
    """One host whose slots and devices a test fills."""

    conn: psycopg.AsyncConnection
    resource: Resource

    async def allocation(
        self, state: str, *, project: str = "other", active: bool = True, device: bool = False
    ) -> UUID:
        allocation = uuid4()
        await self.conn.execute(
            "INSERT INTO allocations (id, principal, project, resource_id, state, "
            "active_started_at, pcie_claim) VALUES (%s, 'bob', %s, %s, %s, "
            "CASE WHEN %s THEN now() END, %s)",
            (
                allocation,
                project,
                self.resource.id,
                state,
                active,
                Jsonb([DEVICE] if device else []),
            ),
        )
        return allocation

    async def system(self, allocation: UUID, state: str, *changes: tuple[str, str | None]) -> UUID:
        """Add a System with its recorded changes; a change without a result is unfinished."""
        system = uuid4()
        await self.conn.execute(
            "INSERT INTO systems (id, allocation_id, state, provisioning_profile, principal, "
            "project) VALUES (%s, %s, %s, '{}', 'bob', 'other')",
            (system, allocation, state),
        )
        for operation, result in changes:
            change, _worker = await hold_system(self.conn, system, operation=operation)
            if result is not None:
                await release_hold(self.conn, change, result=result)
        return system

    async def set_cap(self, cap: int) -> None:
        await self.conn.execute(
            "UPDATE resources SET capabilities = capabilities || jsonb_build_object(%s::text, "
            "%s::int) WHERE id = %s",
            (CONCURRENT_ALLOCATION_CAP_KEY, cap, self.resource.id),
        )
        self.resource = await RESOURCES.get(self.conn, self.resource.id) or self.resource

    async def held(self) -> bool:
        return bool(await slot_holders(self.conn, self.resource.id))

    async def request(self, *, device: bool = False) -> AdmissionOutcome:
        return await admit(
            self.conn,
            AllocationRequest(
                ctx=CTX,
                resource=self.resource,
                project="proj",
                selector=Selector(vcpus=1, memory_gb=1),
                window=1,
                pcie_specs=("8086:1572",) if device else (),
            ),
        )


@pytest.fixture
async def host(migrated_url: str) -> AsyncIterator[Host]:
    """A host with one slot, and a project that may hold two."""
    now = datetime.now(UTC)
    async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
        await BUDGETS.upsert(conn, Budget(project="proj", limit_kcu=Decimal(1000), updated_at=now))
        await QUOTAS.upsert(
            conn,
            Quota(
                project="proj",
                max_concurrent_allocations=2,
                max_concurrent_systems=2,
                updated_at=now,
            ),
        )
        resource = await RESOURCES.insert(
            conn,
            Resource(
                **open_host(),
                id=uuid4(),
                created_at=now,
                updated_at=now,
                kind=ResourceKind.LOCAL_LIBVIRT,
                capabilities={
                    CONCURRENT_ALLOCATION_CAP_KEY: 1,
                    "vcpus": 8,
                    "memory_mb": 8192,
                    "disk_gb": 100,
                    PCIE_DEVICES_KEY: [{**DEVICE, "class_code": "020000", "label": "nic"}],
                },
                pool="local-libvirt",
                cost_class="local",
                status=ResourceStatus.AVAILABLE,
                host_uri="qemu:///system",
            ),
        )
        yield Host(conn, resource)


@pytest.mark.parametrize(
    ("state", "changes", "held"),
    [
        ("provisioning", [], True),
        ("ready", [], True),
        ("crashed", [("provision", "completed")], True),
        ("reprovisioning", [("teardown", "completed")], True),
        ("tearing_down", [("teardown", "unknown")], True),
        ("torn_down", [("teardown", "completed")], False),
        ("torn_down", [], False),
        ("torn_down", [("teardown", None)], True),
        ("failed", [("provision", None)], True),
        ("failed", [("provision", "nothing")], False),
        ("failed", [("provision", "partial")], True),
        ("failed", [("provision", "unknown")], True),
        ("failed", [("provision", "partial"), ("teardown", None)], True),
        ("failed", [("provision", "partial"), ("teardown", "partial")], True),
        ("failed", [("provision", "partial"), ("teardown", "unknown")], True),
        ("failed", [("provision", "partial"), ("teardown", "nothing")], True),
        ("failed", [("provision", "partial"), ("teardown", "completed")], False),
        ("failed", [("teardown", "completed"), ("provision", "nothing")], False),
        ("failed", [("teardown", "completed"), ("provision", "partial")], True),
        # No key change, install or debugger call says whether the guest is there.
        ("failed", [("teardown", "completed"), ("authorize_ssh_key", "partial")], False),
        ("failed", [("authorize_ssh_key", "completed")], False),
        ("failed", [("teardown", "completed"), ("install", "unknown")], False),
        ("failed", [("provision", "partial"), ("install", "completed")], True),
        ("failed", [("teardown", "completed"), ("debug_detach", "unknown")], False),
        ("failed", [("provision", "partial"), ("debug_detach", "completed")], True),
        ("torn_down", [("teardown", "completed"), ("debug_detach", None)], True),
    ],
)
async def test_an_ended_allocation_holds_its_slot_while_its_system_may_exist(
    host: Host, state: str, changes: list[tuple[str, str | None]], held: bool
) -> None:
    allocation = await host.allocation("released", active=False)
    await host.system(allocation, state, *changes)
    assert await host.held() is held


@pytest.mark.parametrize("state", ["released", "expired", "failed"])
async def test_an_allocation_without_a_system_returns_its_slot_at_once(
    host: Host, state: str
) -> None:
    await host.allocation(state)
    assert not await host.held()


@pytest.mark.parametrize(
    ("state", "active", "teardown_job", "held"),
    [
        ("ready", True, None, True),
        ("torn_down", True, "succeeded", False),
        ("failed", True, None, True),
        ("failed", True, "failed", True),
        ("failed", True, "succeeded", False),
        ("failed", False, None, False),
    ],
)
async def test_a_system_from_before_recorded_changes_is_judged_by_its_old_records(
    host: Host, state: str, active: bool, teardown_job: str | None, held: bool
) -> None:
    """An upgrade must not free the slot of a guest that is still there, nor hold one forever."""
    system = await host.system(await host.allocation("released", active=active), state)
    if teardown_job is not None:
        await host.conn.execute(
            "INSERT INTO jobs (kind, state, max_attempts, authorizing, dedup_key) "
            "VALUES ('teardown', %s, 1, '{}', %s)",
            (teardown_job, f"{system}:teardown"),
        )
    assert await host.held() is held


@pytest.mark.parametrize("live", [True, False])
async def test_one_allocation_holds_one_slot_however_many_systems_remain(
    host: Host, live: bool
) -> None:
    allocation = await host.allocation("active" if live else "released")
    for state in ("torn_down", "ready", "provisioning"):
        await host.system(allocation, state)
    (holder,) = await slot_holders(host.conn, host.resource.id)
    assert (holder.allocation_id, holder.live) == (allocation, live)


async def test_the_denial_counts_held_slots_apart_from_live_allocations(host: Host) -> None:
    """``in_use_held_only`` added to either split is ``in_use``, and nobody is named."""
    await host.set_cap(3)
    await host.system(await host.allocation("active", project="proj"), "ready")
    await host.system(await host.allocation("releasing"), "tearing_down")
    # The project's quota returned with this lease, or the request would be over it.
    await host.system(await host.allocation("released", project="proj"), "tearing_down")

    outcome = await host.request()

    assert (outcome.reason, outcome.cap, outcome.in_use) == ("at_capacity", 3, 3)
    assert outcome.queueable
    assert outcome.details == {
        "in_use_own_projects": 1,
        "in_use_other_projects": 1,
        "in_use_held_only": 1,
        "in_use_by_state": {"granted": 0, "active": 1, "releasing": 1},
    }


async def test_every_reader_sees_the_held_slot_and_its_device(
    host: Host, migrated_url: str
) -> None:
    system = await host.system(
        await host.allocation("released", device=True), "ready", ("provision", "completed")
    )

    async def readings() -> tuple[object, object, int]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as pool:
            view = await availability_tool(pool, CTX, pcie=None, shape=None)
        (item,) = view.items
        used = (await read_fleet_snapshot(host.conn)).capacity_used.get("local-libvirt", 0)
        return item.data["in_use"], item.data["free_pcie"], used

    assert await readings() == (1, 0, 1)
    assert (await host.request()).reason == "at_capacity"

    change, _worker = await hold_system(host.conn, system)
    await release_hold(host.conn, change, result="completed")
    await host.conn.execute("UPDATE systems SET state = 'torn_down' WHERE id = %s", (system,))
    assert await readings() == (0, 1, 0)
    assert (await host.request(device=True)).granted


async def test_a_held_device_is_not_granted_while_a_slot_is_free(host: Host) -> None:
    await host.set_cap(2)
    await host.system(await host.allocation("released", device=True), "tearing_down")
    denied = await host.request(device=True)
    assert (denied.granted, denied.queueable) == (False, True)
    assert (await host.request()).granted


async def _closed_twin(host: Host) -> Host:
    """A second row for the machine of ``host``, which is closed because of that."""
    twin = await RESOURCES.insert(
        host.conn,
        host.resource.model_copy(update={"id": uuid4(), "host_block": HostBlock.DUPLICATE}),
    )
    return replace(host, resource=twin)


async def test_two_rows_for_one_machine_share_its_slots_and_devices(
    host: Host, migrated_url: str
) -> None:
    """The guests that a closed row still has keep their place on the machine (ADR-0903)."""
    await host.set_cap(2)
    await (await _closed_twin(host)).allocation("active", device=True)

    async with AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as pool:
        view = await availability_tool(pool, CTX, pcie=None, shape=None)
    shown = [
        [item.data[key] for key in ("schedulable", "in_use", "free_pcie")] for item in view.items
    ]
    assert sorted(shown) == [[False, 1, 0], [True, 1, 0]]
    fleet = await read_fleet_snapshot(host.conn)
    assert (fleet.capacity_used, fleet.capacity_total) == (
        {"local-libvirt": 1},
        {"local-libvirt": 2},
    )

    assert not (await host.request(device=True)).granted
    assert (await host.request()).granted
    full = await host.request()
    assert (full.reason, full.in_use) == ("at_capacity", 2)


async def test_a_changed_row_counts_on_the_machine_that_it_was_accepted_with(host: Host) -> None:
    twin = await _closed_twin(host)
    await host.conn.execute(
        "UPDATE resources SET accepted_host_id = gen_random_uuid(), host_id = %s, "
        "host_block = 'changed' WHERE id = %s",
        (host.resource.accepted_host_id, twin.resource.id),
    )
    await twin.allocation("active")
    assert not await host.held()
