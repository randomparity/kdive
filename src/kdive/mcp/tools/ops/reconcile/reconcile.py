"""On-demand reconcile MCP tool (``ops.reconcile_now``) — ADR-0062 §reconcile, ADR-0785.

``ops.reconcile_now`` asks the reconciler service for one pass and waits, with a time limit, for the
report of a pass that started after the request. The server runs no repair: the pass is a periodic
pass, with the reconciler's database account, configuration and provider ports.

Gated ``platform_operator`` (a cross-project control action). The request is audited to
``platform_audit_log`` in the transaction that makes it, so the entry names the caller even when
no result arrives.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import psycopg
from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool

from kdive.db import reconcile_requests
from kdive.domain.errors import ErrorCategory
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.platform_auth import actor_for, audit_platform_denial, held_platform_roles
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.reconciler.cleanup.system_object_versions import (
    MAX_TARGETS_PER_KEY,
    MAX_TARGETS_PER_LANE,
)
from kdive.reconciler.loop import ALL_REPAIR_KINDS, ReconcileReport, UnreadableReport
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import AuthorizationError, PlatformRole, require_platform_role
from kdive.serialization import JsonValue

_log = logging.getLogger(__name__)

_RECONCILE_TOOL = "ops.reconcile_now"
_RECONCILE_OBJECT_ID = "reconcile"
# A control action over every project, not one project/object (ADR-0062 §reconcile).
_RECONCILE_SCOPE = "all-projects"

#: How long one call waits for the reconciler's report, on the server's monotonic clock.
PASS_TIME_LIMIT_S = 120
_POLL_S = 0.5


def _with_enforced_limits(
    func: Callable[[], Awaitable[ToolResponse]],
) -> Callable[[], Awaitable[ToolResponse]]:
    """Interpolate enforced limits before FastMCP reads the wrapper docstring."""
    if func.__doc__ is None:
        raise AssertionError("ops.reconcile_now wrapper must have a docstring")
    func.__doc__ = func.__doc__.format(
        max_targets_per_lane=MAX_TARGETS_PER_LANE,
        max_targets_per_key=MAX_TARGETS_PER_KEY,
        time_limit_s=PASS_TIME_LIMIT_S,
    )
    return func


async def reconcile_now(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    time_limit_s: float = PASS_TIME_LIMIT_S,
    poll_s: float = _POLL_S,
) -> ToolResponse:
    """Request one reconcile pass and return its per-repair counts.

    Denials are audited, and make no request. No pool connection is held between two looks at the
    request, and a cancelled call stops looking.
    """
    with bind_context(principal=ctx.principal):
        try:
            require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
        except AuthorizationError:
            await audit_platform_denial(
                pool,
                ctx,
                tool=_RECONCILE_TOOL,
                scope=_RECONCILE_SCOPE,
                args={"tool": _RECONCILE_TOOL},
            )
            return ToolResponse.denied(
                _RECONCILE_OBJECT_ID, missing_roles=[PlatformRole.PLATFORM_OPERATOR]
            )
        request_id = await _request_pass(pool, ctx)
        clock = asyncio.get_running_loop().time
        deadline = clock() + time_limit_s
        while True:
            answer = await _look(pool, request_id, timeout_s=max(deadline - clock(), poll_s))
            if answer is not None:
                break
            if (remaining := deadline - clock()) <= 0:
                return _not_answered()
            await asyncio.sleep(min(poll_s, remaining))
        try:
            report = ReconcileReport.from_payload(answer[0])
        except UnreadableReport:
            return _unreadable()
        return _reconcile_response(report)


async def _look(
    pool: AsyncConnectionPool, request_id: UUID, *, timeout_s: float
) -> tuple[object] | None:
    """Read the report once. A database fault is no answer yet: the request is already made."""
    try:
        async with asyncio.timeout(timeout_s), pool.connection() as conn:
            return await reconcile_requests.finished_report(conn, request_id)
    except psycopg.OperationalError, TimeoutError:
        _log.warning("could not look for the report of a requested pass", exc_info=True)
        return None


async def _request_pass(pool: AsyncConnectionPool, ctx: RequestContext) -> UUID:
    """Add the request and its audit entry in one transaction."""
    request_id = uuid4()
    async with pool.connection() as conn, conn.transaction():
        await reconcile_requests.add(conn, request_id)
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=_RECONCILE_TOOL,
                scope=_RECONCILE_SCOPE,
                args={"tool": _RECONCILE_TOOL},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )
    return request_id


def _not_answered() -> ToolResponse:
    return ToolResponse.failure(
        _RECONCILE_OBJECT_ID,
        ErrorCategory.INFRASTRUCTURE_FAILURE,
        detail=(
            f"No reconciler returned a result within {PASS_TIME_LIMIT_S} seconds. The requested "
            "pass may still run, or be running. Check that the reconciler service runs at the "
            "server's version, then call ops.reconcile_now again."
        ),
        data={"reason": "reconcile_pass_not_answered", "time_limit_s": PASS_TIME_LIMIT_S},
        suggested_next_actions=["ops.reconcile_now"],
    )


def _unreadable() -> ToolResponse:
    return ToolResponse.failure(
        _RECONCILE_OBJECT_ID,
        ErrorCategory.INFRASTRUCTURE_FAILURE,
        detail=(
            "A pass ran, but its report cannot be read. Run the server and the reconciler at the "
            "same version."
        ),
        data={"reason": "reconcile_report_unreadable"},
    )


def _reconcile_response(report: ReconcileReport) -> ToolResponse:
    """Render a :class:`ReconcileReport` as a per-class summary ``ToolResponse``."""
    repair_counts: dict[str, JsonValue] = {
        repair_kind: report.repair_counts[repair_kind] for repair_kind in ALL_REPAIR_KINDS
    }
    data: dict[str, JsonValue] = {
        "repair_counts": repair_counts,
        "expired_allocations": report.expired_allocations,
        "reaped_active_allocations": report.reaped_active_allocations,
        "promoted_allocations": report.promoted_allocations,
        "queue_timeouts": report.queue_timeouts,
        "orphaned_systems": report.orphaned_systems,
        "abandoned_jobs": report.abandoned_jobs,
        "dead_sessions": report.dead_sessions,
        "leaked_domains": report.leaked_domains,
        "idempotency_keys_gc_count": report.idempotency_keys_gc_count,
        "abandoned_uploads": report.abandoned_uploads,
        "reconciled_inventory": report.reconciled_inventory,
        "leaked_images": report.leaked_images,
        "dangling_images": report.dangling_images,
        "expired_private_images": report.expired_private_images,
        "reaped_dump_volumes": report.reaped_dump_volumes,
        "reaped_captures": report.reaped_captures,
        "captures_budget_unattempted": report.captures_budget_unattempted,
        "dump_volumes_budget_unattempted": report.dump_volumes_budget_unattempted,
        "failures": ",".join(report.failures),
    }
    by_kind = {failure.repair_kind: failure for failure in report.repair_failures}
    repair_failures: list[JsonValue] = []
    for kind in report.failures:
        failure = by_kind.get(kind)
        repair_failures.append(
            {
                "repair_kind": kind,
                "reason_code": failure.reason_code if failure else "repair_failed",
                "recovery": failure.recovery if failure else "operator_inspection",
            }
        )
    data["repair_failures"] = repair_failures
    if report.failures:
        return ToolResponse.failure(
            _RECONCILE_OBJECT_ID,
            ErrorCategory.INFRASTRUCTURE_FAILURE,
            detail="Some repairs failed; inspect repair_failures before further cleanup.",
            data=data,
        )
    return ToolResponse.success(
        _RECONCILE_OBJECT_ID,
        "ok",
        suggested_next_actions=["ops.reconcile_now"],
        data=data,
    )


def register(app: FastMCP, pool: AsyncConnectionPool) -> None:
    """Register ``ops.reconcile_now``."""

    @app.tool(
        name=_RECONCILE_TOOL,
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    @_with_enforced_limits
    async def ops_reconcile_now() -> ToolResponse:
        """Ask the reconciler for one cleanup pass and wait for its result (platform_operator).

        The reconciler service runs its periodic pass now, with its own account and
        configuration, and repairs runtime drift such as expired leases and orphaned
        allocations. Among its repairs, the local System-object sweep can permanently delete at
        most {max_targets_per_lane} rowless local System object version identities per pass and at
        most {max_targets_per_key} per exact key. It first takes the System lock and confirms a
        present gone System and that no artifact row names the exact key, then releases the
        database transaction before the object-store deletion. After a successful pass, if
        eligible versions remain, call `ops.reconcile_now` again. Confirmed deletions appear in
        `data.repair_counts.local_system_object_versions_deleted`. Where the reconciler hosts the
        consoles of remote-libvirt Systems, the pass can also permanently delete remote System
        object versions, counted in `remote_system_object_versions_deleted`. With several
        reconcilers,
        each one that sees the request may run a pass, and the result is that of the first to
        finish: its counts and failures are only its own share, so success does not exclude a
        failure in another pass. The reconciler logs hold the others.

        The result is of a pass that started after this call; two calls at the same time may
        share one pass. The call waits at most {time_limit_s} seconds (server clock). After that
        it returns `error` / `infrastructure_failure` with `data.reason`
        `reconcile_pass_not_answered` and no counts: the pass may still run, or be running.
        Check that the reconciler service runs at the server's version, then call again; a
        repeated call asks for one more pass. `data.reason` `reconcile_report_unreadable`
        means that a pass ran and the server cannot read its report. The platform audit log
        records the request, not a completed pass.

        A completed pass returns `data.repair_counts`, keyed by every cataloged repair kind, plus
        the human-readable scalar summary fields and comma-joined `data.failures`. Any isolated
        repair exception returns `error` / `infrastructure_failure` with partial counts and
        `data.repair_failures`: a list of `repair_kind`, `reason_code`
        (`database_permission_denied` or `repair_failed`) and `recovery`
        (`operator_inspection`) objects. No raw exception details are returned in these fields.
        Counts can undercount work committed before a repair raises. Inspect the failed kinds
        and recovery before further cleanup; do not blindly repeat a failed destructive pass.
        Success includes an empty `data.repair_failures` list.

        `data.captures_budget_unattempted` and
        `data.dump_volumes_budget_unattempted` report, per reaping lane, the candidates the lane's
        per-pass time budget stopped it from starting this pass; 0 means the lane drained its
        worklist. These are signal, not failures — an unattempted candidate is never counted in
        `data.repair_counts.reaped_captures` or `reaped_dump_volumes`.

        The pass includes the periodic reconcile of `systems.toml` into the catalog, which can
        prune rows that left the file. `ops.reconcile_systems` runs that part alone, in the
        server, and lists what it changed.
        """
        return await reconcile_now(pool, current_context())
