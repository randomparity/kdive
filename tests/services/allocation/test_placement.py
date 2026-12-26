"""Behavior tests for allocation placement candidate resolution."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kdive.db.repositories import ALLOCATIONS, RESOURCES
from kdive.domain.capacity.state import AllocationState, ResourceStatus
from kdive.domain.catalog.resource_capabilities import (
    CONCURRENT_ALLOCATION_CAP_KEY,
    GUEST_ARCHES_KEY,
)
from kdive.domain.catalog.resources import Resource, ResourceKind
from kdive.domain.lifecycle.records import Allocation
from kdive.domain.pcie import PCIE_DEVICES_KEY, PCIeClaim, PCIeDescriptor
from kdive.services.allocation.admission.placement import (
    PlacementRequest,
    lock_schedulable_host,
    resolve_placement_candidates,
)
from tests.support.open_hosts import open_host

_DT = datetime(2026, 1, 1, tzinfo=UTC)
_NIC = PCIeDescriptor(
    bdf="0000:01:00.0",
    vendor_id="8086",
    device_id="1572",
    class_code="020000",
    label="x710",
)


@asynccontextmanager
async def _conn(url: str) -> AsyncGenerator[psycopg.AsyncConnection]:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    try:
        yield conn
    finally:
        await conn.close()


async def _resource(
    conn: psycopg.AsyncConnection,
    *,
    created_offset: timedelta = timedelta(0),
    status: ResourceStatus = ResourceStatus.AVAILABLE,
    cordoned: bool = False,
    pcie: bool = False,
    owner_project: str | None = None,
    affinity_allowlist: list[str] | None = None,
    pool: str = "local-libvirt",
    guest_arches: dict[str, object] | None = None,
) -> Resource:
    capabilities: dict[str, object] = {
        CONCURRENT_ALLOCATION_CAP_KEY: 10,
        "vcpus": 64,
        "memory_mb": 65536,
    }
    if pcie:
        capabilities[PCIE_DEVICES_KEY] = [_NIC]
    if guest_arches is not None:
        capabilities[GUEST_ARCHES_KEY] = guest_arches
    resource = await RESOURCES.insert(
        conn,
        Resource(
            **open_host(),
            id=uuid4(),
            created_at=_DT + created_offset,
            updated_at=_DT + created_offset,
            kind=ResourceKind.LOCAL_LIBVIRT,
            capabilities=capabilities,
            pool=pool,
            cost_class="local",
            status=status,
            host_uri="qemu:///system",
            cordoned=cordoned,
            owner_project=owner_project,
            affinity_allowlist=affinity_allowlist or [],
        ),
    )
    created_at = _DT + created_offset
    await conn.execute(
        "UPDATE resources SET created_at = %s, updated_at = %s WHERE id = %s",
        (created_at, created_at, resource.id),
    )
    refreshed = await RESOURCES.get(conn, resource.id)
    assert refreshed is not None
    return refreshed


async def _claim(conn: psycopg.AsyncConnection, resource_id: UUID) -> None:
    await ALLOCATIONS.insert(
        conn,
        Allocation(
            id=uuid4(),
            created_at=_DT,
            updated_at=_DT,
            principal="alice",
            project="proj",
            resource_id=resource_id,
            state=AllocationState.GRANTED,
            pcie_claim=[
                PCIeClaim(bdf=_NIC["bdf"], vendor_id=_NIC["vendor_id"], device_id=_NIC["device_id"])
            ],
        ),
    )


def test_explicit_resource_selection_rejects_unschedulable_hosts(migrated_url: str) -> None:
    async def _run() -> None:
        async with _conn(migrated_url) as conn:
            available = await _resource(conn)
            cordoned = await _resource(conn, cordoned=True)
            unavailable = await _resource(conn, status=ResourceStatus.OFFLINE)

            selected = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=available.id)
            )
            cordoned_result = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=cordoned.id)
            )
            unavailable_result = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=unavailable.id)
            )

        assert [resource.id for resource in selected.resources] == [available.id]
        assert cordoned_result.resources == []
        assert unavailable_result.resources == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("domains", "open_"),
    [({"a": "removing"}, False), ({"a": "inspected", "b": "uninspected"}, False)]
    + [({"a": "inspected"}, True)],
)
@pytest.mark.parametrize("by", ["resource_id", "kind", "pool"])
def test_a_leaked_domain_closes_its_own_host_only(
    migrated_url: str, by: str, domains: dict[str, str], open_: bool
) -> None:
    async def _run() -> None:
        async with _conn(migrated_url) as conn:
            other = (await _resource(conn)).id
            host = (await _resource(conn, created_offset=timedelta(minutes=1))).id
            await conn.execute(
                "UPDATE resources SET leaked_domains = %s WHERE id = %s", (Jsonb(domains), host)
            )
            wanted = {
                "resource_id": PlacementRequest(resource_id=host),
                "kind": PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT),
                "pool": PlacementRequest(resource_id=None, pool="local-libvirt"),
            }[by]
            found = [
                item.id for item in (await resolve_placement_candidates(conn, wanted)).resources
            ]
            async with conn.transaction():
                assert (await lock_schedulable_host(conn, host, None) is not None) == open_
        assert found == [other] * (by != "resource_id") + [host] * open_

    asyncio.run(_run())


def test_kind_candidates_are_schedulable_and_created_ordered(migrated_url: str) -> None:
    async def _run() -> tuple[list[UUID], UUID, UUID]:
        async with _conn(migrated_url) as conn:
            newer = await _resource(conn, created_offset=timedelta(minutes=2))
            await _resource(conn, created_offset=timedelta(minutes=1), cordoned=True)
            await _resource(
                conn,
                created_offset=timedelta(minutes=3),
                status=ResourceStatus.OFFLINE,
            )
            older = await _resource(conn)
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT)
            )
        return [resource.id for resource in candidates.resources], older.id, newer.id

    ids, older_id, newer_id = asyncio.run(_run())
    assert ids == [older_id, newer_id]


def test_pool_candidates_are_schedulable_and_created_ordered(migrated_url: str) -> None:
    async def _run() -> tuple[list[UUID], UUID, UUID]:
        async with _conn(migrated_url) as conn:
            newer = await _resource(conn, created_offset=timedelta(minutes=2), pool="big")
            await _resource(conn, created_offset=timedelta(minutes=1), cordoned=True, pool="big")
            await _resource(
                conn, created_offset=timedelta(minutes=3), status=ResourceStatus.OFFLINE, pool="big"
            )
            await _resource(conn, created_offset=timedelta(minutes=4), pool="small")  # other pool
            older = await _resource(conn, pool="big")
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=None, pool="big")
            )
        return [resource.id for resource in candidates.resources], older.id, newer.id

    ids, older_id, newer_id = asyncio.run(_run())
    assert ids == [older_id, newer_id]


def test_pool_unknown_returns_no_candidates(migrated_url: str) -> None:
    async def _run() -> list[UUID]:
        async with _conn(migrated_url) as conn:
            await _resource(conn, pool="big")
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=None, pool="nope")
            )
        return [r.id for r in candidates.resources]

    assert asyncio.run(_run()) == []


def test_pool_excludes_affinity_disallowed_scoped_member(migrated_url: str) -> None:
    async def _run() -> tuple[list[UUID], UUID]:
        async with _conn(migrated_url) as conn:
            await _resource(conn, pool="big", owner_project="other", affinity_allowlist=["other"])
            allowed = await _resource(conn, pool="big")
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=None, pool="big", project="mine")
            )
        return [r.id for r in candidates.resources], allowed.id

    ids, allowed_id = asyncio.run(_run())
    assert ids == [allowed_id]


def test_pcie_resolution_reports_busy_capacity_candidate(migrated_url: str) -> None:
    async def _run() -> tuple[list[UUID], UUID | None, UUID, UUID]:
        async with _conn(migrated_url) as conn:
            busy = await _resource(conn, pcie=True)
            free = await _resource(conn, created_offset=timedelta(minutes=1), pcie=True)
            await _claim(conn, busy.id)
            candidates = await resolve_placement_candidates(
                conn,
                PlacementRequest(
                    resource_id=None,
                    kind=ResourceKind.LOCAL_LIBVIRT,
                    pcie_specs=("8086:1572",),
                ),
            )
        ids = [resource.id for resource in candidates.resources]
        capacity_id = candidates.capacity_candidate.id if candidates.capacity_candidate else None
        return ids, capacity_id, free.id, busy.id

    matched_ids, capacity_id, free_id, busy_id = asyncio.run(_run())
    assert matched_ids == [free_id]
    assert capacity_id == busy_id


def test_pcie_no_matching_device_reports_no_capacity_candidate(migrated_url: str) -> None:
    # A host that lacks the requested device entirely is a NO_MATCH, not a busy CAPACITY
    # candidate: it must never be reported as the capacity fallback (a `capacity_candidate is
    # None` short-circuit would otherwise latch the first schedulable host regardless of match).
    async def _run() -> tuple[list[UUID], UUID | None]:
        async with _conn(migrated_url) as conn:
            await _resource(conn, pcie=True)  # advertises only the 8086:1572 NIC
            candidates = await resolve_placement_candidates(
                conn,
                PlacementRequest(
                    resource_id=None,
                    kind=ResourceKind.LOCAL_LIBVIRT,
                    pcie_specs=("10de:1234",),  # a GPU no host advertises
                ),
            )
        capacity_id = candidates.capacity_candidate.id if candidates.capacity_candidate else None
        return [r.id for r in candidates.resources], capacity_id

    matched, capacity_id = asyncio.run(_run())
    assert matched == []
    assert capacity_id is None


def test_pool_request_applies_arch_filter(migrated_url: str) -> None:
    # A by-pool request must still honour the arch predicate: an x86_64-only member of the pool
    # is dropped for a ppc64le request, leaving only the ppc64le-capable member.
    async def _run() -> tuple[list[UUID], UUID]:
        async with _conn(migrated_url) as conn:
            await _resource(conn, pool="big", guest_arches={"x86_64": _KVM})
            power = await _resource(
                conn,
                created_offset=timedelta(seconds=1),
                pool="big",
                guest_arches={"ppc64le": _TCG},
            )
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=None, pool="big", arch="ppc64le")
            )
            return [r.id for r in candidates.resources], power.id

    ids, power_id = asyncio.run(_run())
    assert ids == [power_id]


def test_any_available_skips_scoped_and_lands_on_global(migrated_url: str) -> None:
    """An any-available request skips a foreign-scoped host and selects the global one.

    The scoped host is older (sorts first), so absent the affinity filter selection would
    pick it and then be hard-denied at admit. The filter must exclude it so selection falls
    through to the legal global host (Task 4.2, the load-bearing selection path).
    """

    async def _run() -> tuple[list[UUID], UUID, UUID]:
        async with _conn(migrated_url) as conn:
            scoped = await _resource(conn, owner_project="other")
            glob = await _resource(conn, created_offset=timedelta(minutes=1))
            candidates = await resolve_placement_candidates(
                conn,
                PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT, project="mine"),
            )
        return [resource.id for resource in candidates.resources], glob.id, scoped.id

    ids, global_id, scoped_id = asyncio.run(_run())
    assert ids == [global_id]
    assert scoped_id not in ids


def test_any_available_keeps_owned_and_allowlisted(migrated_url: str) -> None:
    async def _run() -> tuple[list[UUID], UUID, UUID, UUID]:
        async with _conn(migrated_url) as conn:
            owned = await _resource(conn, owner_project="mine")
            allowed = await _resource(
                conn,
                created_offset=timedelta(minutes=1),
                owner_project="o",
                affinity_allowlist=["mine"],
            )
            glob = await _resource(conn, created_offset=timedelta(minutes=2))
            candidates = await resolve_placement_candidates(
                conn,
                PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT, project="mine"),
            )
        return [r.id for r in candidates.resources], owned.id, allowed.id, glob.id

    ids, owned_id, allowed_id, global_id = asyncio.run(_run())
    assert ids == [owned_id, allowed_id, global_id]


def test_explicit_scoped_resource_filtered_for_foreign_project(migrated_url: str) -> None:
    async def _run() -> list[UUID]:
        async with _conn(migrated_url) as conn:
            scoped = await _resource(conn, owner_project="other")
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=scoped.id, project="mine")
            )
        return [r.id for r in candidates.resources]

    assert asyncio.run(_run()) == []


_KVM = {"accel": "kvm", "emulator": "/usr/bin/qemu-system-x86_64"}
_TCG = {"accel": "tcg", "emulator": "/usr/bin/qemu-system-ppc64"}


def test_arch_filter_excludes_host_without_requested_arch(migrated_url: str) -> None:
    # A host advertising only x86_64 is dropped for a ppc64le request; a ppc64le-capable host
    # is kept — arch-aware routing across a multi-arch fleet (ADR-0362).
    async def _run() -> tuple[list[UUID], UUID]:
        async with _conn(migrated_url) as conn:
            await _resource(conn, guest_arches={"x86_64": _KVM})
            power = await _resource(
                conn, created_offset=timedelta(seconds=1), guest_arches={"ppc64le": _TCG}
            )
            candidates = await resolve_placement_candidates(
                conn,
                PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT, arch="ppc64le"),
            )
            return [r.id for r in candidates.resources], power.id

    ids, power_id = asyncio.run(_run())
    assert ids == [power_id]


def test_arch_filter_keeps_host_advertising_no_guest_arches(migrated_url: str) -> None:
    # A resource that advertises no guest_arches (remote-libvirt / fault-inject) is fail-open:
    # it cannot prove it lacks the arch, so it stays a candidate (ADR-0362).
    async def _run() -> int:
        async with _conn(migrated_url) as conn:
            await _resource(conn)  # no guest_arches key
            candidates = await resolve_placement_candidates(
                conn,
                PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT, arch="ppc64le"),
            )
            return len(candidates.resources)

    assert asyncio.run(_run()) == 1


def test_arch_none_disables_arch_filter(migrated_url: str) -> None:
    # An arch-blind request (arch=None) selects every schedulable host regardless of guest_arches.
    async def _run() -> int:
        async with _conn(migrated_url) as conn:
            await _resource(conn, guest_arches={"x86_64": _KVM})
            await _resource(
                conn, created_offset=timedelta(seconds=1), guest_arches={"ppc64le": _TCG}
            )
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=None, kind=ResourceKind.LOCAL_LIBVIRT)
            )
            return len(candidates.resources)

    assert asyncio.run(_run()) == 2


def test_explicit_resource_id_rejects_wrong_arch(migrated_url: str) -> None:
    # By-id targeting an x86_64-only host with a ppc64le request yields no candidate.
    async def _run() -> list[UUID]:
        async with _conn(migrated_url) as conn:
            host = await _resource(conn, guest_arches={"x86_64": _KVM})
            candidates = await resolve_placement_candidates(
                conn, PlacementRequest(resource_id=host.id, arch="ppc64le")
            )
            return [r.id for r in candidates.resources]

    assert asyncio.run(_run()) == []
