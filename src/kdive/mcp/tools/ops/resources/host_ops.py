"""Platform resource host operation tools (ADR-0062).

These handlers own cross-tenant host mutation and drain orchestration. Catalog reads stay
in `kdive.mcp.tools.catalog.resources`; runtime inventory register/deregister/renew tools
stay in `kdive.mcp.tools.ops.resources.registrar`.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from typing import Annotated
from uuid import UUID

from fastmcp import FastMCP
from psycopg import AsyncConnection, Rollback
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.db.repositories import RESOURCES
from kdive.domain.capacity.state import AllocationState, ResourceStatus
from kdive.domain.catalog.resources import LeakedDomain, Resource
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.platform_auth import actor_for, audit_platform_denial, held_platform_roles
from kdive.mcp.responses import ToolResponse, validate_stored
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools._resource_envelopes import (
    leaked_domain_data,
    resource_config_error,
    resource_envelope,
)
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_failure
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import (
    AuthorizationError,
    PlatformRole,
    require_platform_role,
)
from kdive.services.allocation import host_identity
from kdive.services.allocation.release import (
    BreakglassReleaseAudit,
    ReleaseOutcome,
    breakglass_release_allocation,
)

_SET_STATUS_TOOL = "resources.set_status"
_SET_SCHEDULING_TOOL = "resources.set_scheduling"
_DRAIN_TOOL = "resources.drain"

# The schedulability axis, as the two agent-facing state names and the `cordoned` boolean each
# one writes. Separate from the `status` health triad by ADR-0062 §3 / ADR-0460.
_SCHEDULING_STATES: dict[str, bool] = {"cordoned": True, "schedulable": False}

# Live Allocations on the host; an ended one can still hold a slot (#3941). `requested` allocations
# are waiting for placement, not holding the host, and are not releasable (ADR-0062).
_DRAINABLE = (AllocationState.GRANTED, AllocationState.ACTIVE, AllocationState.RELEASING)
_DRAIN_MODES = ("passive", "force_release")


async def _audit_host_action(
    conn: AsyncConnection,
    ctx: RequestContext,
    *,
    tool: str,
    resource_id: UUID,
    detail: str,
) -> None:
    """Record one ``platform_audit_log`` row for an operator host action (ADR-0062)."""
    async with conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=tool,
                scope=f"resource:{resource_id}:{detail}",
                args={"resource_id": str(resource_id)},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


def _denied(object_id: str, role: PlatformRole) -> ToolResponse:
    """The denial envelope naming ``role`` — the gate this call actually failed (ADR-0490).

    ``role`` is a parameter rather than a module constant because ``resources.drain``
    gates on ``_drain_role(mode)``: a ``force_release`` drain needs ``platform_admin``
    where an ordinary drain needs ``platform_operator``.
    """
    return ToolResponse.denied(object_id, missing_roles=[role])


def _classify_drain_release(
    alloc_id: str, outcome: ReleaseOutcome, ctx: RequestContext, project: str
) -> ToolResponse:
    """Map one break-glass release outcome to a per-allocation drain result item."""
    if outcome.released:
        return ToolResponse.success(alloc_id, "released")
    if outcome.category is ErrorCategory.STALE_HANDLE:
        data = {"current_status": outcome.current_status} if outcome.current_status else {}
        return ToolResponse.success(alloc_id, "skipped", data=data)
    return release_failure(alloc_id, outcome, ctx, project, breakglass=True)


async def set_resource_status(
    pool: AsyncConnectionPool, ctx: RequestContext, *, resource_id: str, status: str
) -> ToolResponse:
    """Set a host's health ``status`` and leave its schedulability unchanged."""
    try:
        require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
    except AuthorizationError:
        await audit_platform_denial(
            pool,
            ctx,
            tool=_SET_STATUS_TOOL,
            scope=f"resource:{resource_id}",
            args={"resource_id": resource_id, "status": status},
        )
        return _denied(resource_id, PlatformRole.PLATFORM_OPERATOR)
    uid = _as_uuid(resource_id)
    if uid is None:
        return _invalid_uuid_error("resource_id", resource_id)
    try:
        new_status = ResourceStatus(status)
    except ValueError:
        return resource_config_error(status)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            resource = await RESOURCES.get(conn, uid)
            if resource is None:
                return resource_config_error(resource_id)
            if resource.status is not new_status:
                resource = await RESOURCES.update_state(conn, uid, new_status)
            await _audit_host_action(
                conn, ctx, tool=_SET_STATUS_TOOL, resource_id=uid, detail=f"status={status}"
            )
        return resource_envelope(resource, next_actions=["resources.describe"])


async def _update_host(
    conn: AsyncConnection, uid: UUID, *, cordoned: bool | None, inspected: Sequence[str] = ()
) -> Resource | None:
    """Write what is given and return the row.

    ``inspected`` marks leaked domains that still wait for an operator; the names of others do
    nothing, so the caller checks them in the returned row. A removal does not wait for one, except
    on a host whose ID was lost: the sweep no longer looks at it there.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "UPDATE resources SET cordoned = COALESCE(%s, cordoned), leaked_domains = "
            "leaked_domains || (SELECT COALESCE(jsonb_object_agg(key, %s::text), '{}') "
            "FROM jsonb_each_text(leaked_domains) WHERE key = ANY(%s) AND (value = %s "
            "OR accepted_host_id IS NOT NULL AND host_block IN ('missing', 'changed'))) "
            "WHERE id = %s RETURNING *",
            (cordoned, LeakedDomain.INSPECTED, list(inspected), LeakedDomain.UNINSPECTED, uid),
        )
        row = await cur.fetchone()
    return validate_stored(Resource, row) if row is not None else None


async def set_resource_scheduling(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    resource_id: str,
    state: str | None = None,
    inspected_domains: Sequence[str] = (),
    accept_host_id: str | None = None,
) -> ToolResponse:
    """Cordon or uncordon a host, and end the blocks that need an inspection (#3941).

    Each part is separate: ending one block leaves the other and the cordon as they are.
    ``state`` is validated before the role gate, matching :func:`drain_resource`: the state
    vocabulary is public schema, so rejecting an unknown one first leaks nothing and keeps an
    unrecognised argument from being recorded as a denial.
    """
    if state is None and not inspected_domains and accept_host_id is None:
        return resource_config_error(resource_id)
    if state is not None and state not in _SCHEDULING_STATES:
        return resource_config_error(state)
    detail = f"state={state}" if state is not None else ""
    if inspected_domains:  # quoted, because a host chooses the names
        detail += f" inspected={json.dumps(sorted(set(inspected_domains)))}"
    if accept_host_id is not None:  # the audit does not need the ID itself
        detail += " host_id=accepted"
    detail = detail.strip()
    try:
        require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
    except AuthorizationError:
        await audit_platform_denial(
            pool,
            ctx,
            tool=_SET_SCHEDULING_TOOL,
            scope=f"resource:{resource_id}",
            args={"resource_id": resource_id, "requested": detail},
        )
        return _denied(resource_id, PlatformRole.PLATFORM_OPERATOR)
    uid = _as_uuid(resource_id)
    if uid is None:
        return _invalid_uuid_error("resource_id", resource_id)
    host_id = None if accept_host_id is None else _as_uuid(accept_host_id)
    if accept_host_id is not None and host_id is None:
        return _invalid_uuid_error("accept_host_id", accept_host_id)
    with bind_context(principal=ctx.principal):
        try:
            async with pool.connection() as conn, conn.transaction() as tx:
                if host_id is not None:
                    yielded = await host_identity.accept_host_id(conn, uid, host_id)
                    detail += "" if yielded is None else f" yielded={yielded}"
                resource = await _update_host(
                    conn,
                    uid,
                    cordoned=None if state is None else _SCHEDULING_STATES[state],
                    inspected=inspected_domains,
                )
                if resource is None:
                    return resource_config_error(resource_id)
                unknown = [
                    name
                    for name in inspected_domains
                    if resource.leaked_domains.get(name) is not LeakedDomain.INSPECTED
                ]
                if unknown:
                    raise Rollback(tx)
                await _audit_host_action(
                    conn, ctx, tool=_SET_SCHEDULING_TOOL, resource_id=uid, detail=detail
                )
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(
                resource_id, exc, suggested_next_actions=["resources.describe"]
            )
        except UniqueViolation:
            return ToolResponse.failure(
                resource_id,
                ErrorCategory.CONFLICT,
                detail="another resource was opened for this machine during the call; repeat it",
                suggested_next_actions=["resources.describe"],
            )
        if unknown:
            return ToolResponse.failure(
                resource_id,
                ErrorCategory.CONFIGURATION_ERROR,
                data={
                    "reason": "these domains do not wait for an inspection; nothing was changed",
                    "domains": list(unknown),
                },
                suggested_next_actions=["resources.describe"],
            )
        envelope = resource_envelope(resource, next_actions=["resources.describe"])
        envelope.data["leaked_domains"] = leaked_domain_data(resource)
        envelope.data["host_block"] = resource.closed_by
        return envelope


def _drain_role(mode: str) -> PlatformRole:
    """`force_release` empties tenant allocations; passive cordon is operator-only."""
    if mode == "force_release":
        return PlatformRole.PLATFORM_ADMIN
    return PlatformRole.PLATFORM_OPERATOR


async def _live_allocations(conn: AsyncConnection, resource_id: UUID) -> list[Allocation]:
    """Allocations currently holding a slot on the host, oldest first."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM allocations WHERE resource_id = %s AND state = ANY(%s) "
            "ORDER BY created_at, id",
            (resource_id, [s.value for s in _DRAINABLE]),
        )
        rows = await cur.fetchall()
    return [validate_stored(Allocation, row) for row in rows]


async def _force_release_allocations(
    pool: AsyncConnectionPool, ctx: RequestContext, live: list[Allocation], *, reason: str
) -> tuple[list[ToolResponse], dict[str, int]]:
    """Break-glass release each live allocation; return result items and a tally."""
    items: list[ToolResponse] = []
    for alloc in live:
        outcome = await breakglass_release_allocation(
            pool,
            ctx,
            alloc=alloc,
            release_audit=BreakglassReleaseAudit(
                tool=_DRAIN_TOOL,
                reason=reason,
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )
        items.append(_classify_drain_release(str(alloc.id), outcome, ctx, alloc.project))
    counts = Counter(item.status for item in items)
    tally = {
        "released": counts["released"],
        "skipped": counts["skipped"],
        "failed": counts["error"],
    }
    return items, tally


async def drain_resource(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    resource_id: str,
    mode: str = "passive",
    reason: str = "",
) -> ToolResponse:
    """Cordon a host, then report or force-release its live allocations."""
    if mode not in _DRAIN_MODES:
        return resource_config_error(mode)
    try:
        require_platform_role(ctx, _drain_role(mode))
    except AuthorizationError:
        await audit_platform_denial(
            pool,
            ctx,
            tool=_DRAIN_TOOL,
            scope=f"resource:{resource_id}",
            args={"resource_id": resource_id, "mode": mode},
        )
        return _denied(resource_id, _drain_role(mode))
    if mode == "force_release" and not reason.strip():
        return resource_config_error(resource_id)
    uid = _as_uuid(resource_id)
    if uid is None:
        return _invalid_uuid_error("resource_id", resource_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            resource = await _update_host(conn, uid, cordoned=True)
            if resource is None:
                return resource_config_error(resource_id)
            await _audit_host_action(
                conn, ctx, tool=_DRAIN_TOOL, resource_id=uid, detail="cordoned=true"
            )
        async with pool.connection() as conn:
            live = await _live_allocations(conn, uid)
        if mode == "passive":
            items = [
                ToolResponse.success(
                    str(alloc.id),
                    alloc.state.value,
                    data={"project": alloc.project, "resource_id": str(uid)},
                )
                for alloc in live
            ]
            return ToolResponse.collection(
                resource_id,
                "cordoned",
                items,
                suggested_next_actions=[_DRAIN_TOOL, "inventory.list"],
                data={"mode": mode},
            )
        release_items, tally = await _force_release_allocations(pool, ctx, live, reason=reason)
        return ToolResponse.collection(
            resource_id,
            "cordoned",
            release_items,
            suggested_next_actions=[_DRAIN_TOOL],
            data={"mode": mode, **{key: str(value) for key, value in tally.items()}},
        )


def register(app: FastMCP, pool: AsyncConnectionPool) -> None:
    """Register operator host operation tools on ``app``."""

    @app.tool(
        name="resources.set_status",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def resources_set_status(
        resource_id: Annotated[str, Field(description="The host Resource UUID.")],
        status: Annotated[str, Field(description="Health: 'available', 'degraded', or 'offline'.")],
    ) -> ToolResponse:
        """Set a host's health status; leaves cordoned unchanged. Requires platform operator."""
        return await set_resource_status(
            pool, current_context(), resource_id=resource_id, status=status
        )

    @app.tool(
        name="resources.set_scheduling",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def resources_set_scheduling(
        resource_id: Annotated[str, Field(description="The host Resource UUID.")],
        state: Annotated[
            str | None,
            Field(
                description="Schedulability: 'cordoned' (no new placement) or 'schedulable'. "
                "Optional together with inspected_domains or accept_host_id; the cordon then "
                "stays as it is."
            ),
        ] = None,
        inspected_domains: Annotated[
            list[str] | None,
            Field(
                max_length=100,
                description="Leaked domains that you inspected on the host; they stop blocking "
                "placement. resources.describe names them in data.leaked_domains.",
            ),
        ] = None,
        accept_host_id: Annotated[
            str | None,
            Field(
                description="The KDIVE host ID that `host-id.sh show` prints on the host that you "
                "inspected; it opens a host that data.host_block of resources.describe closes."
            ),
        ] = None,
    ) -> ToolResponse:
        """Set a host's schedulability; leaves health status unchanged. Requires platform
        operator.

        'cordoned' stops new placement on the host — the pick-by-kind query skips it and an
        explicit `resource_id` naming it is rejected — while allocations already running there
        are left untouched; use `resources.drain` to also release them. 'schedulable' restores
        placement. Schedulability and health are orthogonal axes: this tool never changes
        `status` and `resources.set_status` never changes schedulability, so a degraded host
        stays degraded across a cordon and an `offline` status never clears one. Setting the
        state a host already holds is a no-op success.

        A leaked domain that nobody inspected also stops new placement, and 'schedulable' does not
        end that: name the domain in `inspected_domains`, which changes nothing on the host itself.
        `data.leaked_domains` lists what is left; `removing` and `uninspected` domains still block.

        A host that lost its KDIVE host ID, has another one now, or has that of another resource is
        closed, and only `accept_host_id` opens it again. The ID must be the one that KDIVE read
        last. If another resource already takes the work of the same machine, cordon that one first;
        it then gives up the machine. A host that still holds slots or uninspected domains of
        another machine refuses a new ID.
        """
        return await set_resource_scheduling(
            pool,
            current_context(),
            resource_id=resource_id,
            state=state,
            inspected_domains=inspected_domains or (),
            accept_host_id=accept_host_id,
        )

    @app.tool(
        name="resources.drain",
        annotations=_docmeta.destructive(),
        meta={"maturity": "implemented"},
    )
    async def resources_drain(
        resource_id: Annotated[str, Field(description="The host Resource UUID to drain.")],
        mode: Annotated[
            str,
            Field(description="'passive' (operator: cordon + report) or 'force_release' (admin)."),
        ] = "passive",
        reason: Annotated[
            str,
            Field(description="Mandatory non-blank justification for 'force_release' (audited)."),
        ] = "",
    ) -> ToolResponse:
        """Cordon a host, then report or force-release its allocations. Requires platform
        operator ('passive') or platform admin ('force_release').

        'passive' only cordons the host (no new placement) and reports the live allocations —
        running tenant work is left untouched. 'force_release' additionally break-glass releases
        every live allocation on the host: it evicts in-flight tenant sessions (their leases are
        forcibly released, ending any debug/run work booked on those allocations), so it is
        destructive and demands a non-blank audited `reason`.
        """
        return await drain_resource(
            pool, current_context(), resource_id=resource_id, mode=mode, reason=reason
        )
