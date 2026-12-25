"""Registrar for the `allocations.*` MCP tools."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from opentelemetry import metrics as otel_metrics
from psycopg_pool import AsyncConnectionPool
from pydantic import Field, ValidationError

from kdive.domain.capacity.state import AllocationState
from kdive.domain.errors import CategorizedError
from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import (
    AllocationRequestPayload,
    ResourceByKind,
    ResourceSelector,
    ToolPayload,
)
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import (
    DEFAULT_LIST_LIMIT,
    DEFAULT_WAIT_S,
    MAX_LIST_LIMIT,
    MAX_WAIT_S,
)
from kdive.mcp.tools.lifecycle.allocations.lifecycle import (
    release_allocation as _release_allocation,
)
from kdive.mcp.tools.lifecycle.allocations.lifecycle import renew_allocation as _renew_allocation
from kdive.mcp.tools.lifecycle.allocations.request import (
    _guard_resource_kind,
)
from kdive.mcp.tools.lifecycle.allocations.request import (
    request_allocation as _request_allocation,
)
from kdive.mcp.tools.lifecycle.allocations.view import (
    AllocationsListRequest,
)
from kdive.mcp.tools.lifecycle.allocations.view import (
    list_allocations as _list_allocations,
)
from kdive.mcp.tools.lifecycle.allocations.view import (
    wait_allocation as _wait_allocation,
)
from kdive.providers.core.resolver import ProviderResolver
from kdive.services.allocation.admission.metrics import AdmissionMetrics

_DEFAULT_RESOURCE_SELECTOR: ResourceSelector = ResourceByKind()
_DEFAULT_PCIE_DEVICES: list[str] = []


class _AllocationsListPayload(ToolPayload):
    """Public payload for ``allocations.list`` filters and pagination."""

    project: str | None = Field(
        default=None,
        description=(
            "Optional project to narrow within the caller's readable projects; an unreadable "
            "project returns an empty collection. Omitted lists all readable projects."
        ),
    )
    state: AllocationState | None = Field(
        default=None, description="Only allocations in this lifecycle state."
    )
    limit: int = Field(
        default=DEFAULT_LIST_LIMIT,
        description=f"Maximum rows returned (capped at {MAX_LIST_LIMIT}).",
    )
    cursor: str | None = Field(
        default=None, description="Opaque continuation cursor from a prior page's next_cursor."
    )


def register(app: FastMCP, pool: AsyncConnectionPool, *, resolver: ProviderResolver) -> None:
    """Register the `allocations.*` tools on ``app``, bound to ``pool``.

    Args:
        app: The FastMCP application to register tools on.
        pool: Async database connection pool.
        resolver: Provider resolver used for call-time kind guard (ADR-0269).
    """
    _register_allocations_request(app, pool, resolver)
    _register_allocations_release(app, pool)
    _register_allocations_renew(app, pool)
    _register_allocations_list(app, pool)
    _register_allocations_wait(app, pool)


def _register_allocations_request(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    # Constructed at build time off the proxy meter (ADR-0190 D), like TelemetryMiddleware: the
    # proxy binds to the real MeterProvider once init_telemetry installs it, so this needs no
    # process-global lazy singleton and no boot-order dependency from the handler.
    admission_metrics = AdmissionMetrics(meter=otel_metrics.get_meter("kdive.mcp"))

    @app.tool(
        name="allocations.request",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def allocations_request(
        project: Annotated[str, Field(description="Project to admit the allocation for.")],
        shape: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Named size from `shapes.list`; mutually exclusive with "
                    "vcpus/memory_gb/disk_gb (supply exactly one sizing source)."
                ),
            ),
        ] = None,
        vcpus: Annotated[
            int | None,
            Field(
                default=None,
                description=("Guest vCPUs (part of the custom triple; omit when using a shape)."),
            ),
        ] = None,
        memory_gb: Annotated[
            int | None,
            Field(
                default=None,
                description=(
                    "Guest memory in GB (part of the custom triple; omit when using a shape)."
                ),
            ),
        ] = None,
        disk_gb: Annotated[
            int | None,
            Field(
                default=None,
                description=(
                    "Guest disk in GB (part of the custom triple; omit when using a shape). Sizes "
                    "the guest's usable disk — the filesystem grows to fill it on first boot — so "
                    "allow headroom for tool installs + build artifacts + a vmcore. Bounded by the "
                    "host disk ceiling (over-ceiling is a configuration_error)."
                ),
            ),
        ] = None,
        window: Annotated[
            Decimal | None,
            Field(
                default=None,
                gt=0,
                description=(
                    "Lease window length in hours, e.g. 24; omit for the operator-configured "
                    "default. The window is per allocation, not per call: the grant returns its "
                    "absolute end as data.lease_expiry (ISO-8601 UTC) with data.server_time as "
                    "the reference clock, so compare those two rather than assuming a wall "
                    "clock. Once the lease lapses the reconciler sweeps the allocation to "
                    "expired and reclaims it; extend it before then with allocations.renew."
                ),
            ),
        ] = None,
        resource: Annotated[
            ResourceSelector,
            Field(
                discriminator="mode",
                description=(
                    "Resource selector chosen by its 'mode': by kind (default), by id, or by "
                    "pool. Omit to select any resource of the default kind."
                ),
            ),
        ] = _DEFAULT_RESOURCE_SELECTOR,
        arch: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Guest architecture to place and price for (e.g. 'ppc64le'); omit for an "
                    "architecture-blind request. When set, only hosts that can boot it are "
                    "candidates (a host advertising other guest arches is skipped; one "
                    "advertising none is still eligible), and the reserved cost reflects the "
                    "host's accelerator for this arch — an emulated (TCG) guest is priced above a "
                    "native (KVM) one. The bill is finalized from the System's provisioned "
                    "architecture."
                ),
            ),
        ] = None,
        pcie_devices: Annotated[
            list[str],
            Field(
                description="PCIe match specs ('vendor:device' or 'class=NN') to resolve + claim.",
            ),
        ] = _DEFAULT_PCIE_DEVICES,
        on_capacity: Annotated[
            Literal["deny", "queue"],
            Field(
                default="deny",
                description=(
                    "On a capacity denial (host cap / concurrency quota): 'deny' (default) returns "
                    "the denial; 'queue' enqueues a durable 'requested' allocation holding a queue "
                    "position (no budget/lease/occupancy). Budget and configuration denials always "
                    "hard-deny."
                ),
            ),
        ] = "deny",
        idempotency_key: Annotated[
            str | None,
            Field(description="Replay-safe key; a repeated key returns the prior grant."),
        ] = None,
    ) -> ToolResponse:
        """Request capacity and create an allocation.

        Size with a named ``shape`` XOR a full custom ``{vcpus, memory_gb, disk_gb}`` triple.
        ``disk_gb`` sizes the guest's usable disk (the guest filesystem grows to fill it on
        first boot), so pick a value with headroom for runtime tool installs plus build
        artifacts plus a captured vmcore — the ``debug`` shape (`shapes.list`) is pre-sized
        for that. ``disk_gb`` is bounded by the host disk ceiling; an over-ceiling request is
        a ``configuration_error`` naming the ceiling.

        Two outcomes on success: the allocation is admitted immediately (state
        ``granted``, ready to use), or — when a capacity denial is hit with
        ``on_capacity="queue"`` — it comes back queued (state ``requested``)
        holding a queue position instead of a live grant. A queued allocation is not
        usable yet; poll `allocations.wait` on its id until it leaves the ``requested``
        state before treating it as granted.

        A grant states its lease in full: ``data.lease_expiry`` is the absolute ISO-8601 UTC
        instant the lease ends and ``data.server_time`` is the server clock it is measured
        against — compare the two rather than assuming a wall clock, and re-read either from
        `allocations.wait`. The window is per allocation, not per call; once it lapses the
        reconciler sweeps the allocation to ``expired`` and reclaims it. Extend it before then
        with `allocations.renew`. A queued allocation holds no lease yet, so it carries neither
        field until it is granted.
        """
        try:
            request = AllocationRequestPayload(
                shape=shape,
                vcpus=vcpus,
                memory_gb=memory_gb,
                disk_gb=disk_gb,
                window=window,
                resource=resource,
                arch=arch,
                pcie_devices=pcie_devices,
                on_capacity=on_capacity,
            )
        except ValidationError as exc:
            # These are flat caller arguments, not stored data or a handler failure (ADR-0844).
            raise FastMCPValidationError(str(exc), log_level=logging.WARNING) from exc
        try:
            _guard_resource_kind(request, resolver)  # ADR-0269: on the shared handler path
        except CategorizedError as exc:
            return ToolResponse.failure_from_error("allocations.request", exc)
        return await _request_allocation(
            pool,
            current_context(),
            project=project,
            request=request,
            idempotency_key=idempotency_key,
            admission_metrics=admission_metrics,
        )


def _register_allocations_release(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="allocations.release",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def allocations_release(
        allocation_id: Annotated[str, Field(description="The Allocation to release.")],
    ) -> ToolResponse:
        """Release an allocation when done.

        The host slot stays in use until the System's teardown is confirmed, so an immediate
        `allocations.request` for the same host can return `at_capacity`; `on_capacity="queue"`
        waits instead. The teardown deletes the System's disk, also that of a `failed` System.

        Idempotent on an already-released grant: releasing one returns `ok` (a no-op), so this
        is safe to call as a final cleanup step. A completed `systems.teardown` does not itself
        release the allocation, but the reconciler auto-releases the now-orphaned grant after a
        short grace, so a release call after teardown may find it already released and return
        `ok`. An `expired` (lease lapsed) or `failed` (provision failed) grant instead returns
        `stale_handle`; read `allocations.wait` (timeout_s=0) to see its real state.
        """
        return await _release_allocation(pool, current_context(), allocation_id)


def _register_allocations_renew(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="allocations.renew",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def allocations_renew(
        allocation_id: Annotated[str, Field(description="The Allocation to renew.")],
        extend: Annotated[
            float | str,
            Field(description="Additional hours to add (number or decimal string, > 0)."),
        ],
        idempotency_key: Annotated[
            str | None,
            Field(description="Replay-safe key; a repeated key returns the prior renewal."),
        ] = None,
    ) -> ToolResponse:
        """Extend an allocation lease window.

        Success returns the new absolute end in ``data.lease_expiry`` (ISO-8601 UTC) with
        ``data.server_time`` as the reference clock, so the extension is verifiable rather than
        assumed — ``extend`` is added to the current expiry, not to now, and is clamped to the
        operator-configured maximum window. A long session keeps its allocation by calling
        `allocations.renew` again before that new deadline; once the lease lapses the reconciler
        sweeps the allocation to ``expired`` and renewing it returns ``stale_handle``.
        """
        return await _renew_allocation(
            pool,
            current_context(),
            allocation_id,
            extend=extend,
            idempotency_key=idempotency_key,
        )


def _register_allocations_list(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="allocations.list",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def allocations_list(
        request: Annotated[
            _AllocationsListPayload | None,
            Field(description="Allocations list filters and pagination request."),
        ] = None,
    ) -> ToolResponse:
        """List allocations visible to the caller, newest first, filterable by project and state.

        Keyset-paginated: when ``data.truncated`` is true, pass ``data.next_cursor`` back as
        ``request.cursor`` for the next page. Filters never reveal an unreadable project's
        existence; they compose with the cursor.
        """
        request = request or _AllocationsListPayload()
        return await _list_allocations(
            pool,
            current_context(),
            AllocationsListRequest(
                project=request.project,
                limit=request.limit,
                cursor=request.cursor,
                state=request.state,
            ),
        )


def _register_allocations_wait(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="allocations.wait",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def allocations_wait(
        allocation_id: Annotated[
            str,
            Field(description="The Allocation to read, or to poll until it leaves the queue."),
        ],
        timeout_s: Annotated[
            float,
            Field(
                description=(
                    "Seconds to wait before returning; defaults to "
                    f"{int(DEFAULT_WAIT_S)} and is capped at {int(MAX_WAIT_S)}. Pass "
                    "timeout_s=0 for a plain point read: one lookup, return the allocation's "
                    "current state immediately, never block. Otherwise a non-terminal return "
                    "is the 'still queued, call allocations.wait again' signal; prefer "
                    "repeated short waits over one long hold that an intermediary proxy may "
                    "sever."
                )
            ),
        ] = DEFAULT_WAIT_S,
    ) -> ToolResponse:
        """Read or poll one allocation — the single way to learn an allocation's state.

        Pass ``timeout_s=0`` to read the allocation's current state once and return
        immediately, without waiting. That is the plain point read: use it to look up, fetch,
        or check an allocation by id when you do not want to block.

        With a positive ``timeout_s`` (the default) this returns as soon as the allocation
        leaves the ``requested`` (queued) state or the timeout elapses, whichever comes
        first. A still-queued return carries the current ``queue_position``.
        """
        return await _wait_allocation(pool, current_context(), allocation_id, timeout_s)
