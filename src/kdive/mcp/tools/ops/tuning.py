"""Runtime capacity/cost tuning `ops.*` MCP tools (ADR-0062 §4).

Two `platform_operator` knobs, both audited to ``platform_audit_log``:

* **``ops.set_cost_class_coeff(cost_class, coeff)``** upserts the ``cost_class_coefficients``
  row the pricing path reads (``domain/accounting/cost.py``). New pricing applies from the **next**
  charge onward; it never retro-reprices committed ledger rows. The pricing read is already
  DB-backed and fail-closed on a missing row, so this is a direct upsert.
* **``ops.set_host_capacity(resource_id, concurrent_allocation_cap)``** updates the host's
  ``concurrent_allocation_cap`` inside its ``capabilities`` jsonb — the value admission's
  per-host cap reads (``services/allocation/admission/core.py``). Lowering the cap below the live
  occupying count does **not** evict anyone; it blocks *new* placement until the count
  falls (admission only ever compares the live count against the cap at request time).

Both gate on :func:`require_platform_role` (``PLATFORM_OPERATOR``); a caller lacking the
role gets an ``authorization_denied`` envelope (the denial is audited iff the caller holds
≥1 platform role, mirroring ``accounting.report``'s all-projects SoD-denial rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, LiteralString
from uuid import UUID

from fastmcp import FastMCP
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.domain.accounting.cost_class_rules import parse_positive_coeff, validate_cost_class_name
from kdive.domain.catalog.resource_capabilities import CONCURRENT_ALLOCATION_CAP_KEY
from kdive.domain.catalog.resources import ManagedBy, ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.inventory.overrides import (
    InventoryOverrideDisposition,
    InventorySourceKind,
    OverrideIdentity,
    set_override,
)
from kdive.inventory.reconcile.locks import resource_identity_lock
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.platform_auth import actor_for, audit_platform_denial, held_platform_roles
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.security import audit
from kdive.security.authz.rbac import AuthorizationError, PlatformRole, require_platform_role

if TYPE_CHECKING:
    from kdive.security.authz.context import RequestContext

_COEFF_OBJECT_ID = "cost_class_coefficient"
_CAPACITY_OBJECT_ID = "host_capacity"
_EXPORT_OBJECT_ID = "cost_class_export"
_SET_COEFF_TOOL = "ops.set_cost_class_coeff"
_SET_CAPACITY_TOOL = "ops.set_host_capacity"
_EXPORT_TOOL = "ops.export_cost_classes"
_EXPORT_SCOPE = "all-cost-classes"


async def set_cost_class_coeff(
    pool: AsyncConnectionPool, ctx: RequestContext, *, cost_class: str, coeff: object
) -> ToolResponse:
    """Upsert a ``cost_class → coeff`` pricing row (platform_operator; audited).

    The new coefficient prices charges from the next charge onward; committed ledger rows
    are unchanged (no retro-reprice). Fails closed on a non-finite/negative coefficient.
    """
    with bind_context(principal=ctx.principal):
        try:
            require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
        except AuthorizationError:
            await audit_platform_denial(pool, ctx, tool=_SET_COEFF_TOOL, scope=cost_class)
            return _denied(_COEFF_OBJECT_ID)
        try:
            _validate_cost_class(cost_class)
            parsed = _parse_positive_coeff(coeff)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(
                _COEFF_OBJECT_ID,
                exc,
                suggested_next_actions=[_SET_COEFF_TOOL],
            )
        async with pool.connection() as conn, conn.transaction():
            await _upsert_coeff(conn, cost_class, parsed)
            await _audit_applied(conn, ctx, _SET_COEFF_TOOL, cost_class, {"coeff": str(parsed)})
        return ToolResponse.success(
            _COEFF_OBJECT_ID,
            "ok",
            suggested_next_actions=["accounting.estimate", "allocations.request"],
            data={"cost_class": cost_class, "coeff": str(parsed)},
        )


async def export_cost_classes(pool: AsyncConnectionPool, ctx: RequestContext) -> ToolResponse:
    """Serialize the live ``cost_class_coefficients`` table to a ``[[cost_class]]`` fragment.

    Read-only (``PLATFORM_OPERATOR``; audited as a platform read). Returns a deterministic,
    name-sorted TOML fragment so a break-glass override can be captured back into
    ``systems.toml`` (override → export → commit → reconcile re-asserts from the file). It
    returns text and does **not** write any file. Reliable only for an **ops-owned** class
    (one not yet in the file); an override on an already-declared class is transient and may
    be re-asserted by the reconciler before the export runs (ADR-0115 §5).
    """
    with bind_context(principal=ctx.principal):
        try:
            require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
        except AuthorizationError:
            await audit_platform_denial(pool, ctx, tool=_EXPORT_TOOL, scope=_EXPORT_SCOPE)
            return _denied(_EXPORT_OBJECT_ID)
        async with pool.connection() as conn:
            rows = await _all_coefficients(conn)
            await _audit_read(conn, ctx)
        return ToolResponse.success(
            _EXPORT_OBJECT_ID,
            "ok",
            suggested_next_actions=[_EXPORT_TOOL],
            data={"toml": _render_toml(rows)},
        )


async def set_host_capacity(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    resource_id: str,
    concurrent_allocation_cap: int,
) -> ToolResponse:
    """Set a host's ``concurrent_allocation_cap`` in its capabilities (platform_operator).

    Admission honors the new cap on the next request. Lowering it below the live count
    blocks new placement without evicting anyone. Audited to ``platform_audit_log``.

    For a ``managed_by='config'`` host the change writes a ``detached`` override-ledger entry
    (ADR-0199) in the same transaction under the per-identity lock, so reconcile stops re-asserting
    the file's cap and the runtime value sticks across passes. A runtime/discovery host writes no
    entry (reconcile never overwrites a runtime row's cap; a discovery row is outside the ledger).
    """
    with bind_context(principal=ctx.principal):
        try:
            require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
        except AuthorizationError:
            await audit_platform_denial(pool, ctx, tool=_SET_CAPACITY_TOOL, scope=resource_id)
            return _denied(_CAPACITY_OBJECT_ID)
        try:
            target = _parse_resource_id(resource_id)
            cap = _parse_cap(concurrent_allocation_cap)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(
                _CAPACITY_OBJECT_ID,
                exc,
                suggested_next_actions=[_SET_CAPACITY_TOOL],
            )
        async with pool.connection() as conn, conn.transaction():
            named = await _host_for_cap(conn, target)
            if named is None:
                return _no_host_for_cap()
            # The identity lock comes before the row, as in every other writer of a host.
            async with resource_identity_lock(conn, named.kind, named.name):
                host = await _host_for_cap(conn, target, lock=True)
                if host is None:
                    return _no_host_for_cap()
                if host != named:
                    return ToolResponse.failure(
                        _CAPACITY_OBJECT_ID,
                        ErrorCategory.CONFLICT,
                        detail="the host was renamed or changed owner during the call; repeat it",
                        suggested_next_actions=[_SET_CAPACITY_TOOL],
                    )
                if host.kind is ResourceKind.BYO_HOST and (cap != 1 or isinstance(cap, bool)):
                    return ToolResponse.failure(
                        _CAPACITY_OBJECT_ID,
                        ErrorCategory.CONFIGURATION_ERROR,
                        detail="BYO hosts require concurrent_allocation_cap=1; use "
                        "resources.set_scheduling(state='cordoned') to freeze new placement",
                        suggested_next_actions=["resources.set_scheduling"],
                    )
                await _merge_host_cap(conn, target, cap)
                if host.managed_by == ManagedBy.CONFIG.value:
                    await set_override(
                        conn,
                        OverrideIdentity(
                            source_kind=InventorySourceKind.RESOURCE,
                            resource_kind=host.kind.value,
                            name=host.name,
                        ),
                        disposition=InventoryOverrideDisposition.DETACHED,
                        reason=_SET_CAPACITY_TOOL,
                        actor=actor_for(ctx),
                    )
            await _audit_applied(
                conn,
                ctx,
                _SET_CAPACITY_TOOL,
                resource_id,
                {CONCURRENT_ALLOCATION_CAP_KEY: str(cap)},
            )
        return ToolResponse.success(
            _CAPACITY_OBJECT_ID,
            "ok",
            suggested_next_actions=["resources.list", "allocations.request"],
            data={"resource_id": resource_id, CONCURRENT_ALLOCATION_CAP_KEY: cap},
        )


def _validate_cost_class(cost_class: str) -> None:
    """Reject a blank cost class (fail closed); delegates to the shared rule (ADR-0115 §1)."""
    try:
        validate_cost_class_name(cost_class)
    except ValueError as exc:
        raise CategorizedError(
            str(exc),
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"field": "cost_class", "value": cost_class},
        ) from None


def _parse_positive_coeff(value: object) -> Decimal:
    """Parse ``value`` into a finite, positive coefficient (the shared rule; ADR-0115 §1)."""
    try:
        return parse_positive_coeff(value)
    except ValueError as exc:
        raise CategorizedError(
            str(exc),
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"field": "coeff", "value": str(value)},
        ) from None


def _parse_cap(value: int) -> int:
    """Reject a negative cap (fail closed); ``0`` is a valid full freeze on new placement."""
    if value < 0:
        raise CategorizedError(
            f"{CONCURRENT_ALLOCATION_CAP_KEY} {value} must be >= 0",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"field": CONCURRENT_ALLOCATION_CAP_KEY, "value": value},
        )
    return value


def _parse_resource_id(value: str) -> UUID:
    """Parse the host id, rejecting a malformed UUID as ``configuration_error``."""
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError) as _exc:
        raise CategorizedError(
            f"resource_id {value!r} is not a UUID",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"field": "resource_id", "value": value},
        ) from None


async def _upsert_coeff(conn: AsyncConnection, cost_class: str, coeff: Decimal) -> None:
    """Upsert the ``cost_class_coefficients`` row; the updated_at trigger stamps it."""
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO cost_class_coefficients (cost_class, coeff) VALUES (%s, %s) "
            "ON CONFLICT (cost_class) DO UPDATE SET coeff = EXCLUDED.coeff",
            (cost_class, coeff),
        )


@dataclass(frozen=True, slots=True)
class _CapHostRow:
    """The identity/ownership fields a cap change needs for the lock key and ledger PK."""

    kind: ResourceKind
    name: str
    managed_by: str


def _no_host_for_cap() -> ToolResponse:
    return ToolResponse.failure(
        _CAPACITY_OBJECT_ID,
        ErrorCategory.CONFIGURATION_ERROR,
        suggested_next_actions=["resources.list"],
    )


async def _host_for_cap(
    conn: AsyncConnection, resource_id: UUID, *, lock: bool = False
) -> _CapHostRow | None:
    """Return the host's ``(kind, name, managed_by)``; ``None`` when the id is absent.

    The first read, without ``lock``, only names the identity lock. The second one, under it, locks
    the row so that its ownership cannot change underneath the detach decision. A config host with
    no ``name`` cannot be detached (the ledger is keyed by name); reconcile always names one, so a
    missing name is treated as a non-detachable row and the cap merge still applies.
    """
    query: LiteralString = "SELECT kind, name, managed_by FROM resources WHERE id = %s"
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query + (" FOR UPDATE" if lock else ""), (resource_id,))
        row = await cur.fetchone()
    if row is None:
        return None
    name = row["name"]
    return _CapHostRow(
        kind=ResourceKind(str(row["kind"])),
        name=str(name) if name is not None else "",
        managed_by=str(row["managed_by"]),
    )


async def _merge_host_cap(conn: AsyncConnection, resource_id: UUID, cap: int) -> None:
    """Merge ``concurrent_allocation_cap`` into the host's capabilities jsonb in place.

    A targeted ``jsonb ||`` merge (not a whole-model upsert) so a concurrent status/health
    write cannot be clobbered by a stale read, and the rest of the host's capabilities are
    preserved. The row was already locked ``FOR UPDATE`` by :func:`_host_for_cap`.
    """
    await conn.execute(
        "UPDATE resources "
        "SET capabilities = capabilities || jsonb_build_object(%s::text, %s::int) "
        "WHERE id = %s",
        (CONCURRENT_ALLOCATION_CAP_KEY, cap, resource_id),
    )


async def _audit_applied(
    conn: AsyncConnection,
    ctx: RequestContext,
    tool: str,
    target: str,
    values: dict[str, str],
) -> None:
    """Write the success ``platform_audit_log`` row (scope = the tuned target)."""
    await audit.record_platform(
        conn,
        principal=ctx.principal,
        agent_session=ctx.agent_session,
        event=audit.PlatformAuditEvent(
            tool=tool,
            scope=target,
            args=values,
            platform_role=held_platform_roles(ctx),
            actor=actor_for(ctx),
        ),
    )


async def _all_coefficients(conn: AsyncConnection) -> list[tuple[str, Decimal]]:
    """Read every ``(cost_class, coeff)`` row, name-sorted for a deterministic export."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT cost_class, coeff FROM cost_class_coefficients ORDER BY cost_class"
        )
        return [(name, Decimal(coeff)) for name, coeff in await cur.fetchall()]


def _render_toml(rows: list[tuple[str, Decimal]]) -> str:
    """Render rows as ``[[cost_class]]`` blocks; coeff is a quoted string (exact round-trip)."""
    blocks = [f'[[cost_class]]\nname = "{name}"\ncoeff = "{coeff}"\n' for name, coeff in rows]
    return "\n".join(blocks)


async def _audit_read(conn: AsyncConnection, ctx: RequestContext) -> None:
    """Audit the platform read to ``platform_audit_log`` (no row mutated)."""
    async with conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=_EXPORT_TOOL,
                scope=_EXPORT_SCOPE,
                args={"tool": _EXPORT_TOOL},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


def _denied(object_id: str) -> ToolResponse:
    """The denial envelope for every tool in this module — all gate ``platform_operator``."""
    return ToolResponse.denied(object_id, missing_roles=[PlatformRole.PLATFORM_OPERATOR])


def register(app: FastMCP, pool: AsyncConnectionPool) -> None:
    """Register the runtime-tuning `ops.*` tools on ``app``, bound to ``pool``."""

    @app.tool(
        name=_SET_COEFF_TOOL,
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def ops_set_cost_class_coeff(
        cost_class: Annotated[
            str, Field(description="Cost class whose pricing coefficient to set.")
        ],
        coeff: Annotated[
            float | str,
            Field(description="Pricing multiplier (number or decimal string, > 0)."),
        ],
    ) -> ToolResponse:
        """Upsert a cost class's pricing coefficient. Applies from the next charge. Operator."""
        return await set_cost_class_coeff(
            pool, current_context(), cost_class=cost_class, coeff=coeff
        )

    @app.tool(
        name=_SET_CAPACITY_TOOL,
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def ops_set_host_capacity(
        resource_id: Annotated[str, Field(description="Host (resource) id to set the cap for.")],
        concurrent_allocation_cap: Annotated[
            int,
            Field(
                description=(
                    "Per-resource concurrent allocation count (>=0; not clock based). BYO requires "
                    "exactly 1; other values return configuration_error without mutation. "
                    "Freeze BYO placement with resources.set_scheduling(state='cordoned')."
                )
            ),
        ],
    ) -> ToolResponse:
        """Set a host's concurrent allocation cap; no eviction. Operator.

        BYO hosts require exactly 1; other values return configuration_error without mutation.
        Use resources.set_scheduling(state='cordoned') to freeze new BYO placement.
        """
        return await set_host_capacity(
            pool,
            current_context(),
            resource_id=resource_id,
            concurrent_allocation_cap=concurrent_allocation_cap,
        )

    @app.tool(
        name=_EXPORT_TOOL,
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def ops_export_cost_classes() -> ToolResponse:
        """Export the cost-class coefficient table as a systems.toml fragment. Operator."""
        return await export_cost_classes(pool, current_context())
