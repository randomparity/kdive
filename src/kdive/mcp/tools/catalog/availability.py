"""The `resources.availability` fleet read (ADR-0070).

A `viewer` aggregate over the fleet: per host it reports the free capacity headroom, the
free PCIe devices, and the shapes that fit **now**; at fleet/kind granularity it reports
the pending-queue depth. It is a **point-in-time hint, never a reservation** — a host shown
free can be taken by a concurrent grant before the agent requests it; the admission/
scheduler path stays the authority (ADR-0070).

Headroom and free devices come from the slot holders that admission counts
(:func:`kdive.services.allocation.occupancy.slot_holders`), so the two reads can never disagree: a
slot whose Allocation ended stays in use until its System is gone, and a queued `requested` row
holds only a queue position and is excluded. Availability is
**schedulability-aware**: a `cordoned`, blocked, non-`available`, or invalid-cap host is flagged
non-schedulable and never counts as "fits now", so the view never points the agent at a
host every request would refuse.

The per-host view is filtered by the same project affinity predicate used by allocation
placement: callers see global resources plus resources placeable by at least one of their
projects. Queue depth is reported only as fleet/kind counts, never per project. Untrusted
host-derived PCIe labels are not returned (only the portable `bdf/vendor/device`).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Annotated, NamedTuple
from uuid import UUID

from fastmcp import FastMCP
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.db.repositories import SYSTEM_SHAPES
from kdive.domain.capacity.state import AllocationState, ResourceStatus
from kdive.domain.catalog.resources import HostBlock, LeakedDomain, Resource
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import SystemShape
from kdive.domain.pcie import (
    MatchOutcome,
    PCIeClaim,
    PCIeDescriptor,
    parse_match_spec,
    resolve_spec,
)
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.responses import JsonValue, ToolResponse, validate_stored
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools import _docmeta
from kdive.security.authz.rbac import Role, projects_with_role
from kdive.services.allocation.admission.affinity import resource_visible_to_projects
from kdive.services.allocation.occupancy import SlotHolder, claimed_devices, slot_holders

if TYPE_CHECKING:
    from kdive.security.authz.context import RequestContext

_log = logging.getLogger(__name__)

_TOOL = "resources.availability"
_REQUESTED = AllocationState.REQUESTED.value
_NEXT_ACTIONS = ["resources.describe", "allocations.request"]


class _ResourcesAvailabilityPayload(ToolPayload):
    """Public payload for ``resources.availability`` filters."""

    pcie: str | None = Field(
        default=None,
        description=(
            "Optional PCIe match spec ('<4hex>:<4hex>' or 'class=' plus 2 or 4 hex); "
            "narrows to hosts with a free matching device."
        ),
    )
    shape: str | None = Field(
        default=None,
        description="Optional shape name; restricts the fitting computation to it.",
    )
    include_devices: bool = Field(
        default=False,
        description=(
            "Include the full free PCIe device list per host. Off by default: hosts report "
            "only the free device count ('free_pcie'). Set true to also return 'free_devices' "
            "(bdf/vendor/device/class) when a specific device must be picked."
        ),
    )


class _HostAvailability(NamedTuple):
    response: ToolResponse
    fits: list[str]


def _size_ceiling(resource: Resource) -> tuple[int | None, int | None]:
    """Read the host's ``(vcpus, memory_mb)`` size ceiling; ``None`` per missing/invalid value.

    Admission's ≤-resource-caps check (``validate_against_resource``) reads these same keys and
    *raises* ``configuration_error`` when either is absent — i.e. it treats the host as
    un-grantable. Availability mirrors that verdict without raising: a ``None`` here flags the
    host non-schedulable (never "fits now"), so the two surfaces agree on what can be allocated.
    """
    ceiling = resource.capability_view.size_ceiling()
    if ceiling is None:
        return None, None
    return ceiling


async def _queue_depth(conn: AsyncConnection) -> dict[str, JsonValue]:
    """Report pending-queue depth at fleet/kind granularity (ADR-0070).

    A queued ``requested`` row has ``resource_id`` NULL, so it is not host-attributable. The
    fleet ``total`` is a grouping-independent count of every queued row. The ``by_kind``
    breakdown groups the by-kind rows; a **by-id** queued row carries ``requested_kind`` NULL
    (admission sets exactly one of kind/resource-id), so those land under ``by_id`` — the
    breakdown is exhaustive and the total never understated.
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT count(*) FROM allocations WHERE state = %s", (_REQUESTED,))
        total_row = await cur.fetchone()
        await cur.execute(
            "SELECT requested_kind, count(*) FROM allocations WHERE state = %s "
            "GROUP BY requested_kind",
            (_REQUESTED,),
        )
        kind_rows = await cur.fetchall()
    total = int(total_row[0]) if total_row is not None else 0
    by_kind: dict[str, JsonValue] = {}
    by_id = 0
    for kind, count in kind_rows:
        if kind is None:
            by_id += int(count)
        else:
            by_kind[str(kind)] = int(count)
    return {"total": total, "by_kind": by_kind, "by_id": by_id}


def _free_descriptors(resource: Resource, claims: list[PCIeClaim]) -> list[PCIeDescriptor]:
    """The host's static PCIe descriptors minus the BDFs held by active claims."""
    descriptors = resource.capability_view.pcie_descriptors()
    claimed = {claim["bdf"] for claim in claims}
    return [d for d in descriptors if d["bdf"] not in claimed]


def _redact_descriptor(descriptor: PCIeDescriptor) -> dict[str, JsonValue]:
    """Project a descriptor to the portable identity; drop the untrusted host-local label."""
    return {
        "bdf": descriptor["bdf"],
        "vendor_id": descriptor["vendor_id"],
        "device_id": descriptor["device_id"],
        "class_code": descriptor["class_code"],
    }


def _shape_fits(
    shape: SystemShape,
    *,
    schedulable: bool,
    headroom: int,
    free: list[PCIeDescriptor],
    ceiling: tuple[int | None, int | None],
) -> bool:
    """Whether ``shape`` fits NOW on this host: schedulable + headroom + ceiling + a free device.

    A non-schedulable host or a host with no size headroom never fits. The shape's
    ``vcpus`` / ``memory_mb`` must not exceed the host's size ceiling — the same ≤-resource-caps
    bound admission enforces (ADR-0007 §2), so ``fits`` cannot advertise a shape admission would
    reject. When the shape carries a ``pcie_match``, a free device must resolve for that single
    spec (MATCHED); a shape with no PCIe requirement fits on size headroom alone.
    """
    if not schedulable or headroom < 1:
        return False
    ceiling_vcpus, ceiling_memory_mb = ceiling
    if ceiling_vcpus is None or ceiling_memory_mb is None:
        return False
    if shape.vcpus > ceiling_vcpus or shape.memory_mb > ceiling_memory_mb:
        return False
    if shape.pcie_match is None:
        return True
    return resolve_spec(shape.pcie_match, free, claims=[]).outcome is MatchOutcome.MATCHED


def _host_item(
    resource: Resource,
    *,
    occupancy: int,
    blocked: bool,
    needs_inspection: bool,
    free: list[PCIeDescriptor],
    shapes: list[SystemShape],
    include_devices: bool,
) -> _HostAvailability:
    """Build one per-host availability item (headroom, free PCIe, fitting shapes).

    ``free_pcie`` (the free device count) is always reported; the full ``free_devices``
    descriptor list is included only when ``include_devices`` is set (summarize-by-default,
    ADR-0332), so the unfiltered view stays cheap.
    """
    cap = resource.capability_view.allocation_cap()
    ceiling = _size_ceiling(resource)
    has_ceiling = ceiling[0] is not None and ceiling[1] is not None
    # A missing or invalid cap makes only this host unschedulable; the aggregate still succeeds.
    schedulable = (
        cap is not None
        and has_ceiling
        and resource.status is ResourceStatus.AVAILABLE
        and not resource.cordoned
        and not blocked
        and resource.closed_by is None
    )
    headroom = max(cap - occupancy, 0) if cap is not None else 0
    fits = [
        shape.name
        for shape in shapes
        if _shape_fits(
            shape, schedulable=schedulable, headroom=headroom, free=free, ceiling=ceiling
        )
    ]
    fits_json: list[JsonValue] = list(fits)
    data: dict[str, JsonValue] = {
        "kind": resource.kind.value,
        "status": resource.status.value,
        "cordoned": resource.cordoned,
        "needs_inspection": needs_inspection
        or resource.closed_by not in (None, HostBlock.NOT_READ),
        "schedulable": schedulable,
        "cap": cap if cap is not None else 0,
        "in_use": occupancy,
        "headroom": headroom,
        "free_pcie": len(free),
        "fits": fits_json,
    }
    if include_devices:
        data["free_devices"] = [_redact_descriptor(d) for d in free]
    return _HostAvailability(ToolResponse.success(str(resource.id), "available", data=data), fits)


async def _resolve_shapes(conn: AsyncConnection, shape: str | None) -> list[SystemShape]:
    """The shapes to measure: the whole catalog, or the one named ``shape``.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` if ``shape`` names no catalog row.
    """
    if shape is None:
        return await SYSTEM_SHAPES.list_all(conn)
    resolved = await SYSTEM_SHAPES.get(conn, shape)
    if resolved is None:
        raise CategorizedError(
            f"system shape {shape!r} is not in the catalog",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"shape": shape},
        )
    return [resolved]


async def _fetch_resources(conn: AsyncConnection) -> list[Resource]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM resources ORDER BY created_at, id")
        rows = await cur.fetchall()
    return [validate_stored(Resource, row) for row in rows]


def _passes_pcie_filter(free: list[PCIeDescriptor], pcie: str | None) -> bool:
    """Whether a host has ≥1 free device matching the optional ``pcie`` filter spec.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` if ``pcie`` is malformed (parse path).
    """
    if pcie is None:
        return True
    return resolve_spec(pcie, free, claims=[]).outcome is MatchOutcome.MATCHED


async def availability_tool(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    pcie: str | None,
    shape: str | None,
    include_devices: bool = False,
) -> ToolResponse:
    """Report fleet availability: per-host headroom / free PCIe / fitting shapes + queue depth.

    Viewer (any authenticated context) sees global resources plus resources visible to one of the
    caller's projects. ``pcie`` narrows to hosts with a free matching device; ``shape``
    restricts the fitting computation to one named shape. Each host reports the free device
    count (``free_pcie``); the full ``free_devices`` list is included only when
    ``include_devices`` is set (ADR-0332 summarize-by-default). A malformed ``pcie`` spec or an
    unknown ``shape`` is a ``configuration_error``. The view is a point-in-time hint, not a
    reservation (ADR-0070).
    """
    if pcie is not None:
        try:
            parse_match_spec(pcie)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(_TOOL, exc, suggested_next_actions=[_TOOL])
    # One REPEATABLE READ transaction so the whole aggregate reflects a single snapshot:
    # without it a grant committing mid-read could be counted in occupancy but its device
    # still read as free (or vice-versa). The view is a point-in-time hint either way, but a
    # self-consistent hint is the cheap, correct one.
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            try:
                shapes = await _resolve_shapes(conn, shape)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(_TOOL, exc, suggested_next_actions=[_TOOL])
            fleet = await _fetch_resources(conn)
            holders: defaultdict[UUID, list[SlotHolder]] = defaultdict(list)
            machines = {resource.id: resource.machine for resource in fleet}
            for holder in await slot_holders(conn):
                machine = machines.get(holder.resource_id, holder.resource_id)
                holders[machine].append(holder)
            queue = await _queue_depth(conn)
        items: list[ToolResponse] = []
        global_fits: set[str] = set()
        blocked: set[UUID] = set()  # a leaked domain blocks the machine, through whichever row
        inspect: set[UUID] = set()
        for resource in fleet:
            if resource.blocking_domains:
                blocked.add(resource.machine)
            if LeakedDomain.UNINSPECTED in resource.leaked_domains.values():
                inspect.add(resource.machine)
        projects = tuple(projects_with_role(ctx, Role.VIEWER))
        for resource in fleet:
            if not resource_visible_to_projects(resource, projects):
                continue
            free = _free_descriptors(resource, claimed_devices(holders[resource.machine]))
            if not _passes_pcie_filter(free, pcie):
                continue
            item = _host_item(
                resource,
                occupancy=len(holders[resource.machine]),
                blocked=resource.machine in blocked,
                needs_inspection=resource.machine in inspect,
                free=free,
                shapes=shapes,
                include_devices=include_devices,
            )
            items.append(item.response)
            global_fits.update(item.fits)
        fits_now: list[JsonValue] = []
        for shape_name in sorted(global_fits):
            fits_now.append(shape_name)
        return ToolResponse.collection(
            "resources",
            "ok",
            items,
            suggested_next_actions=_NEXT_ACTIONS,
            data={"queue_depth": queue, "fits_now": fits_now},
        )


def register(app: FastMCP, pool: AsyncConnectionPool) -> None:
    """Register the `resources.availability` tool on ``app``, bound to ``pool``."""

    @app.tool(
        name=_TOOL,
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def resources_availability(
        request: Annotated[
            _ResourcesAvailabilityPayload | None,
            Field(
                description="Resource availability filters request; omit for an unfiltered view."
            ),
        ] = None,
    ) -> ToolResponse:
        """Report fleet availability (headroom, free PCIe, fitting shapes, queue depth). Viewer.

        A point-in-time hint, not a reservation; the admission path stays the authority. `in_use`
        includes slots whose allocation ended but whose System is not confirmed gone yet.
        """
        payload = request or _ResourcesAvailabilityPayload()
        return await availability_tool(
            pool,
            current_context(),
            pcie=payload.pcie,
            shape=payload.shape,
            include_devices=payload.include_devices,
        )
