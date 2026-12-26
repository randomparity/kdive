"""Allocation placement candidate resolution shared by request and promotion."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row

from kdive.db.repositories import RESOURCES
from kdive.domain.capacity.state import ResourceStatus
from kdive.domain.catalog.resources import HostBlock, Resource, ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.pcie import MatchOutcome, resolve_multiset
from kdive.providers.fault_inject.capabilities import validate_capabilities
from kdive.services.allocation.admission.affinity import project_may_place, resource_supports_arch
from kdive.services.allocation.occupancy import (
    blocked_through_other_rows,
    claimed_devices,
    slot_holders,
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PlacementRequest:
    resource_id: UUID | None
    kind: ResourceKind | None = None
    pool: str | None = None
    pcie_specs: tuple[str, ...] = ()
    project: str | None = None
    arch: str | None = None


@dataclass(frozen=True, slots=True)
class PlacementCandidates:
    resources: list[Resource]
    capacity_candidate: Resource | None = None
    # Without any candidate: why the KDIVE host ID closes a host that would fit (ADR-0903).
    closed_by: HostBlock | None = None


async def resolve_placement_candidates(
    conn: AsyncConnection, request: PlacementRequest
) -> PlacementCandidates:
    """Return schedulable placement candidates, filtered by affinity and free PCIe matches.

    Candidates are first filtered by the per-project affinity predicate (a disallowed scoped
    resource is never selected, so an any-available request falls through to a legal global
    one — ADR-0112, Task 4.2). When ``request.project`` is ``None`` no affinity filtering is
    applied. The PCIe-spec filtering then narrows the affinity-allowed set.
    """
    candidates = await _schedulable_candidates(
        conn, request.resource_id, request.kind, request.pool, request.project, request.arch
    )
    candidates = [
        candidate
        for candidate in candidates
        if _fault_configuration_valid(candidate, explicit=request.resource_id is not None)
    ]
    blocks = {candidate.closed_by for candidate in candidates}
    candidates = [candidate for candidate in candidates if candidate.closed_by is None]
    if not candidates and blocks:
        # The next pass may open a host that was not read; the others wait for an operator.
        not_read = HostBlock.NOT_READ
        return PlacementCandidates([], closed_by=not_read if not_read in blocks else blocks.pop())
    if not request.pcie_specs:
        return PlacementCandidates(resources=candidates)

    resources: list[Resource] = []
    capacity_candidate: Resource | None = None
    specs = list(request.pcie_specs)
    for candidate in candidates:
        descriptors = candidate.capability_view.pcie_descriptors()
        claims = claimed_devices(await slot_holders(conn, candidate.id))
        resolution = resolve_multiset(specs, descriptors, claims=claims)
        if resolution.outcome is MatchOutcome.MATCHED:
            resources.append(candidate)
        elif resolution.outcome is MatchOutcome.CAPACITY and capacity_candidate is None:
            capacity_candidate = candidate
    return PlacementCandidates(resources=resources, capacity_candidate=capacity_candidate)


async def lock_schedulable_host(
    conn: AsyncConnection, resource_id: UUID, arch: str | None
) -> Resource | None:
    """Return the host as it is now, and keep it so until the transaction ends (ADR 0676).

    The caller holds the host's RESOURCE lock and chose the host before it. The shared row lock
    makes every change or removal of the host wait for this placement, and this placement for
    them, whichever lock the writer takes. ``None`` means that nothing new may be placed there.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM resources WHERE id = %s AND status = 'available' "
            "AND NOT cordoned FOR SHARE",
            (resource_id,),
        )
        row = await cur.fetchone()
    resource = None if row is None else Resource.model_validate(row)
    if resource is None or resource.closed_by is not None or not _placeable(resource, None, arch):
        return None
    return None if await blocked_through_other_rows(conn, [resource.id]) else resource


async def _schedulable_candidates(
    conn: AsyncConnection,
    resource_id: UUID | None,
    kind: ResourceKind | None,
    pool: str | None,
    project: str | None,
    arch: str | None,
) -> list[Resource]:
    """Return schedulable candidates for an explicit host, a pool, or a resource kind.

    They include hosts that their KDIVE host ID closes, so that the caller can say so.
    Candidates are filtered by the per-project affinity predicate when ``project`` is set;
    a disallowed scoped resource is excluded so it is never selected (Task 4.2). An explicit
    ``resource_id`` targeting a disallowed scoped host yields no candidate. A by-pool request
    (ADR-0186) selects every schedulable resource carrying the pool label, oldest-first, exactly
    like by-kind — selection routes around a busy/cordoned member. When ``arch`` is set the
    architecture predicate additionally excludes a host that advertises guest arches without it
    (ADR-0362), so a ``ppc64le`` request routes to a ``ppc64le``-capable host.
    """
    if resource_id is not None:
        resource = await RESOURCES.get(conn, resource_id)
        if resource is None or resource.cordoned or resource.status is not ResourceStatus.AVAILABLE:
            return []
        candidates = [resource]
    elif pool is not None:
        candidates = await _label_candidates(conn, "pool", pool)
    elif kind is not None:
        candidates = await _label_candidates(conn, "kind", kind.value)
    else:
        return []
    candidates = [candidate for candidate in candidates if _placeable(candidate, project, arch)]
    blocked = await blocked_through_other_rows(conn, [candidate.id for candidate in candidates])
    return [candidate for candidate in candidates if candidate.id not in blocked]


async def _label_candidates(
    conn: AsyncConnection, column: LiteralString, value: str
) -> list[Resource]:
    """Available, uncordoned resources matching ``column = value``, oldest-first."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            sql.SQL(
                "SELECT * FROM resources WHERE {col} = %s AND status = 'available' "
                "AND NOT cordoned ORDER BY created_at, id"
            ).format(col=sql.Identifier(column)),
            (value,),
        )
        rows = await cur.fetchall()
    return [Resource.model_validate(row) for row in rows]


def _fault_configuration_valid(resource: Resource, *, explicit: bool) -> bool:
    if resource.kind is not ResourceKind.FAULT_INJECT:
        return True
    try:
        validate_capabilities(resource.capabilities)
    except CategorizedError as exc:
        if explicit:
            raise CategorizedError(
                f"Resource {resource.id} has invalid fault configuration; "
                "ask the operator to check its capabilities",
                category=ErrorCategory.CONFIGURATION_ERROR,
            ) from None
        _log.warning("skipping fault-inject resource %s after %s", resource.id, exc.category.value)
        return False
    return True


def _placeable(resource: Resource, project: str | None, arch: str | None) -> bool:
    """Refuse a host with a blocking leaked domain, then apply affinity and architecture.

    A ``None`` value disables that filter.
    """
    if resource.blocking_domains:
        return False
    if project is not None and not project_may_place(resource, project):
        return False
    return arch is None or resource_supports_arch(resource, arch)
