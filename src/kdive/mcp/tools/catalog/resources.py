"""The `resources.*` MCP tools (Discovery plane reads) (ADR-0023).

Thin FastMCP wrappers over plain async handlers that take the pool + request context as
arguments (tested directly, never through MCP). Resource reads are filtered by the same
project affinity predicate used by allocation placement. Response ``data`` follows the
ADR-0019 ``dict[str, JsonValue]`` contract: the nested ``capabilities`` jsonb is projected
to flat scalar fields (``kind``, ``arch``, ``vcpus``, ``memory_mb``,
``concurrent_allocation_cap``, and ``transports``), while ``resources.describe`` can add
``pool``, ``cost_class``, ``host_uri``, and provider-owned detail fields.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastmcp import FastMCP
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.db.repositories import RESOURCES
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import Resource, ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.platform_auth import actor_for, held_platform_roles
from kdive.mcp.responses import JsonValue, ToolResponse
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT, InvalidCursor
from kdive.mcp.tools._common import clamp_list_limit as _clamp_list_limit
from kdive.mcp.tools._common import decode_ts_uuid_cursor as _decode_ts_uuid_cursor
from kdive.mcp.tools._common import encode_ts_uuid_cursor as _encode_ts_uuid_cursor
from kdive.mcp.tools._common import invalid_cursor_error as _invalid_cursor_error
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools._common import not_found as _not_found
from kdive.mcp.tools._common import paginate as _paginate
from kdive.mcp.tools._resource_envelopes import leaked_domain_data, resource_envelope
from kdive.providers.core.availability import narrow, switched_off
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import (
    PlatformRole,
    Role,
    platform_role_satisfies,
    projects_with_role,
)
from kdive.services.allocation.admission.affinity import resource_visible_to_projects

_log = logging.getLogger(__name__)
type ResourceListItem = Resource | ToolResponse


class _ResourcesListPayload(ToolPayload):
    """Public payload for ``resources.list`` filters and pagination."""

    kind: ResourceKind | None = Field(
        default=None,
        description="Filter by resource kind (e.g. 'local-libvirt'); omit for all.",
    )
    limit: int = Field(
        default=DEFAULT_LIST_LIMIT,
        description=f"Maximum rows returned (capped at {MAX_LIST_LIMIT}).",
    )
    cursor: str | None = Field(
        default=None, description="Opaque continuation cursor from a prior page's next_cursor."
    )


@dataclass(frozen=True, slots=True)
class ResourcesListRequest:
    """Direct-handler request for ``resources.list`` filters and pagination."""

    kind: ResourceKind | None = None
    limit: int = DEFAULT_LIST_LIMIT
    cursor: str | None = None


async def _fetch_resource_rows(
    conn: AsyncConnection, kind: ResourceKind | None
) -> list[dict[str, Any]]:
    """Fetch all resource rows ascending; visibility + paging happen in the handler.

    Visibility (``resource_visible_to_projects``) is computed in Python, so paging must
    run over the *visible* list to keep ``truncated`` exact (ADR-0192). The resources table
    is the bounded operator fleet, so reading it whole per call is cheap.
    """
    if kind is None:
        query = "SELECT * FROM resources ORDER BY created_at, id"
        params: tuple[object, ...] = ()
    else:
        query = "SELECT * FROM resources WHERE kind = %s ORDER BY created_at, id"
        params = (kind.value,)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, params)
        return list(await cur.fetchall())


def _resource_list_item(row: dict[str, Any]) -> ResourceListItem:
    try:
        return Resource.model_validate(row)
    except ValueError:
        object_id = row.get("id")
        _log.warning(
            "resource %s violates the response invariant; degraded",
            object_id if object_id is not None else "<missing>",
            exc_info=True,
        )
        return _resource_row_error(object_id)


def _resource_row_error(object_id: object | None) -> ToolResponse:
    return ToolResponse.failure(
        str(object_id) if object_id is not None else "resources.list",
        ErrorCategory.INFRASTRUCTURE_FAILURE,
    )


_RESOURCES_LIST_TAG = "resources.list"


def _row_visible(row: dict[str, Any], viewer_projects: tuple[str, ...]) -> bool:
    """Visibility for one raw row; a row that fails to validate is kept (degraded, not hidden)."""
    try:
        resource = Resource.model_validate(row)
    except ValueError:
        return True
    return resource_visible_to_projects(resource, viewer_projects)


async def list_resources(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    request: ResourcesListRequest,
) -> ToolResponse:
    """Return a page of visible resources (optionally filtered by ``kind``), ascending.

    Keyset-paginated over the *visible* rows so ``data.truncated`` is exact even though
    visibility is applied in Python (ADR-0192). The fleet table is small, so it is read
    whole per call and paged in memory.
    """
    capped = _clamp_list_limit(request.limit)
    after = None
    # ADR-0192 treats None and empty text as the first page.
    if request.cursor:
        try:
            after = _decode_ts_uuid_cursor(_RESOURCES_LIST_TAG, request.cursor)
        except InvalidCursor:
            return _invalid_cursor_error("resources")
    with bind_context(principal=ctx.principal):
        viewer_projects = tuple(projects_with_role(ctx, Role.VIEWER))
        async with pool.connection() as conn:
            rows = await _fetch_resource_rows(conn, request.kind)
        visible = [row for row in rows if _row_visible(row, viewer_projects)]
        if after is not None:
            visible = [row for row in visible if (row["created_at"], row["id"]) > after]
        kept, truncated = _paginate(visible, capped)
        next_cursor = (
            _encode_ts_uuid_cursor(_RESOURCES_LIST_TAG, kept[-1]["created_at"], kept[-1]["id"])
            if truncated and kept
            else None
        )
        responses = [_resource_envelope_or_degraded(row) for row in kept]
        return ToolResponse.collection(
            "resources",
            "ok",
            responses,
            suggested_next_actions=["resources.describe", "allocations.request"],
            data={"truncated": truncated, "next_cursor": next_cursor},
        )


def _resource_envelope_or_degraded(row: dict[str, Any]) -> ToolResponse:
    item = _resource_list_item(row)
    if isinstance(item, ToolResponse):
        return item
    return resource_envelope(item, next_actions=["resources.describe", "allocations.request"])


async def describe_resource(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    resource_id: str,
    *,
    resolver: ProviderResolver | None = None,
) -> ToolResponse:
    """Return one resource's envelope with pool/cost_class/host_uri, or an error.

    Provider-specific adornments are owned by the bound runtime's optional
    ``resource_detail_projector`` and merged after the shared fields. A platform operator sees every
    host, as in ``resources.set_scheduling``, and its leaked domains by name (#3941) and its host ID
    and why it closes the host (ADR-0903). That read is audited if no project role allows it.
    """
    try:
        uid = UUID(resource_id)
    except ValueError:
        return _invalid_uuid_error("resource_id", resource_id)
    with bind_context(principal=ctx.principal):
        viewer_projects = tuple(projects_with_role(ctx, Role.VIEWER))
        async with pool.connection() as conn:
            resource = await RESOURCES.get(conn, uid)
            operator = platform_role_satisfies(ctx.platform_roles, PlatformRole.PLATFORM_OPERATOR)
            if resource is None:
                return _not_found(resource_id)
            if not resource_visible_to_projects(resource, viewer_projects):
                if not operator:
                    return _not_found(resource_id)
                await _audit_operator_read(conn, ctx, uid)
        try:
            host_arch = resource.capabilities.get("arch")
            runtime = _runtime_for_resource(
                resolver,
                resource.kind,
                resource.name,
                host_arch if isinstance(host_arch, str) else None,
            )
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(resource_id, exc)
        provider_data = await _resource_detail_data(pool, runtime, viewer_projects)
        envelope = resource_envelope(resource, next_actions=["allocations.request"])
        envelope.data["pool"] = resource.pool
        envelope.data["cost_class"] = resource.cost_class
        envelope.data["host_uri"] = resource.host_uri
        _project_capabilities(envelope, runtime)
        envelope.data.update(provider_data)
        if operator:
            envelope.data["leaked_domains"] = leaked_domain_data(resource)
            envelope.data["host_id"] = str(resource.host_id) if resource.host_id else None
            envelope.data["host_block"] = resource.closed_by
        return envelope


async def _audit_operator_read(conn: AsyncConnection, ctx: RequestContext, uid: UUID) -> None:
    async with conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool="resources.describe",
                scope=f"resource:{uid}",
                args={"resource_id": str(uid)},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


def _runtime_for_resource(
    resolver: ProviderResolver | None, kind: ResourceKind, name: str | None, arch: str | None
) -> ProviderRuntime | None:
    """The runtime to describe a host with, narrowed by the host's own architecture."""
    if resolver is None:
        return None
    runtime = resolver.resolve(kind)
    if name is not None:
        runtime = runtime.for_resource(name, invocation=ProviderInvocation.synchronous())
    return narrow(runtime, switched_off(kind, arch))


async def _resource_detail_data(
    pool: AsyncConnectionPool,
    runtime: ProviderRuntime | None,
    viewer_projects: tuple[str, ...],
) -> dict[str, JsonValue]:
    if (
        runtime is None
        or runtime.resource_details is None
        or runtime.resource_details.projector is None
    ):
        return {}
    return await runtime.resource_details.projector(pool, viewer_projects)


def _project_capabilities(envelope: ToolResponse, runtime: ProviderRuntime | None) -> None:
    """Project the bound provider's capability descriptor onto a describe envelope (ADR-0208).

    Reads the resolved runtime's descriptor and emits a provider-neutral ``capabilities`` plane
    list plus the raw supported sets. No ``ResourceKind`` branching: every plane token is derived
    from the descriptor. The block is omitted (never an error) when no
    resolver is wired or the kind is unregistered — the same degrade-don't-fail contract as the
    staged-volume probe (ADR-0194).
    """
    if runtime is None:
        return
    capabilities: list[JsonValue] = [plane for plane in _capability_planes(runtime)]
    capture: list[JsonValue] = [
        method.value for method in sorted(runtime.support.capture_methods, key=lambda m: m.value)
    ]
    transports: list[JsonValue] = [t for t in sorted(runtime.support.debug_transports)]
    introspection: list[JsonValue] = [m for m in sorted(runtime.support.introspection)]
    envelope.data["capabilities"] = capabilities
    envelope.data["supported_capture_methods"] = capture
    envelope.data["supported_debug_transports"] = transports
    envelope.data["supported_introspection"] = introspection


def _capability_planes(runtime: ProviderRuntime) -> list[str]:
    """The sorted supported-plane tokens for ``runtime``, derived only from the descriptor.

    ``build``/``boot`` require explicit support, since required ports may refuse. ``kdump`` and
    ``host-dump`` track the core-producing capture methods; ``debug`` and ``introspect`` track the
    non-empty transport/introspection sets.
    """
    planes: set[str] = set()
    if runtime.support.supports_build:
        planes.add("build")
    if runtime.support.supports_boot:
        planes.add("boot")
    if CaptureMethod.KDUMP in runtime.support.capture_methods:
        planes.add("kdump")
    if CaptureMethod.HOST_DUMP in runtime.support.capture_methods:
        planes.add("host-dump")
    if runtime.support.debug_transports:
        planes.add("debug")
    if runtime.support.introspection:
        planes.add("introspect")
    return sorted(planes)


def register(
    app: FastMCP, pool: AsyncConnectionPool, *, resolver: ProviderResolver | None = None
) -> None:
    """Register resource catalog read tools on ``app``, bound to ``pool``."""

    @app.tool(
        name="resources.list",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def resources_list(
        request: Annotated[
            _ResourcesListPayload | None,
            Field(description="Resource list filters and pagination request."),
        ] = None,
    ) -> ToolResponse:
        """List runtime resources visible to the caller.

        Keyset-paginated: when ``data.truncated`` is true, pass ``data.next_cursor`` back as
        ``request.cursor`` for the next page.

        ``data.host_cpu`` is the host's default guest CPU: ``{model, vendor?, arch,
        baseline_level?}`` — remote under host-model, local the host's native CPU.
        ``baseline_level`` (``x86-64-vN``) is a nominal upper bound; it may be absent for a model
        not in the level table, and a present level is not a guaranteed floor (confirm a hard
        instruction-set requirement against the running guest).

        Local hosts also carry ``data.selectable_cpus`` — ``{arch: [model, ...]}``, the CPU models
        this host can pin for a System via the ``cpu.model`` field of the local-libvirt profile
        section. Pin a portable ``x86-64-vN`` rung for a deterministic reproducer. A pinned model
        **below the rootfs image's ISA floor** (``x86-64-v2`` for EL9/RHEL-family) produces a
        non-booting System — admission validates only that the host can deliver the model, not that
        the image can run on it.
        """
        payload = request or _ResourcesListPayload()
        return await list_resources(
            pool,
            current_context(),
            ResourcesListRequest(kind=payload.kind, limit=payload.limit, cursor=payload.cursor),
        )

    @app.tool(
        name="resources.describe",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def resources_describe(
        resource_id: Annotated[str, Field(description="The Resource UUID to describe.")],
    ) -> ToolResponse:
        """Return one runtime resource visible to the caller.

        ``data.host_cpu`` is the host's default guest CPU: ``{model, vendor?, arch,
        baseline_level?}`` — remote under host-model, local the host's native CPU.
        ``baseline_level`` (``x86-64-vN``) is a nominal upper bound; it may be absent for a model
        not in the level table, and a present level is not a guaranteed floor (confirm a hard
        instruction-set requirement against the running guest).

        Local hosts also carry ``data.selectable_cpus`` — ``{arch: [model, ...]}``, the CPU models
        this host can pin for a System via the ``cpu.model`` field of the local-libvirt profile
        section. Pin a portable ``x86-64-vN`` rung for a deterministic reproducer. A pinned model
        **below the rootfs image's ISA floor** (``x86-64-v2`` for EL9/RHEL-family) produces a
        non-booting System — admission validates only that the host can deliver the model, not that
        the image can run on it.

        ``data.capabilities`` lists advertised provider operations; an inventory-only provider
        can return an empty list without claiming boot or build support.

        ``data.supported_capture_methods`` is the provider-wide set across every guest
        architecture the provider can host; it is not a given System's set or a readiness claim.
        Read ``systems.get``'s ``data.supported_capture_methods`` for a System's own architecture.

        A platform operator also gets ``data.leaked_domains``: each leaked domain of the host by
        name with ``removing``, ``uninspected`` or ``inspected``. The first two stop new placement.
        The operator also gets ``data.host_id``, the KDIVE host ID that the host reported last, or
        null, and ``data.host_block``: null if the ID lets the host take work, else ``not_read``
        (the next pass of the reconciler reads it), ``missing``, ``changed`` or ``duplicate``. Two
        resources with the same ID are normally one physical host.
        """
        return await describe_resource(pool, current_context(), resource_id, resolver=resolver)
