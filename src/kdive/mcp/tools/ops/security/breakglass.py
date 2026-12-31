"""Break-glass `ops.force_teardown` / `ops.force_release` MCP tools (ADR-0062 §4).

A ``platform_admin`` break-glass path that **fully overrides** the project destructive
gate (`assert_destructive_allowed`): the gate protects a member operating within their own
project, and a stuck cross-project object may fail the project-local checks, which is exactly
when break-glass is needed. Authority comes solely from ``require_platform_role(PLATFORM_ADMIN)``
+ a non-blank ``reason`` + an always-written ``platform_audit_log`` row.

These reuse the per-project tools' teardown/release **mechanics** (`release_with_backstops`
for the release transition; `systems.teardown`'s routing and `JobKind.TEARDOWN` enqueue for
teardown, including the external-boot authority teardown, #3007) but not their
authorization or audit attribution: `audit.record` enforces project membership and a
break-glass admin is never a member, so the release path writes its per-allocation audit rows
through the guard-exempt `audit.record_system` writer, recording the platform principal against
the target's project. The per-project `systems.teardown` / `allocations.release` are unchanged.

The `platform_audit_log` row is the sole accountability mechanism for a gate-bypassing tool, so
it is written in its own committed transaction **before** the release/teardown mechanic runs:
a rolled-back or failed release never rolls back the accountability record.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal
from uuid import UUID

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import ALLOCATIONS, SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError
from kdive.jobs import queue
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.platform_auth import actor_for, audit_platform_denial, held_platform_roles
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import authorizing as job_authorizing
from kdive.mcp.tools._common import config_error as _config_error
from kdive.mcp.tools._common import job_envelope, teardown_routing_failure
from kdive.mcp.tools.external_boot.recovery_idempotency import MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES
from kdive.mcp.tools.external_boot.recovery_requests import (
    MAX_OBJECT_IDENTITIES as _MAX_OBJECT_IDENTITIES,
)
from kdive.mcp.tools.external_boot.recovery_requests import (
    MAX_OBJECT_IDENTITY_LENGTH as _MAX_OBJECT_IDENTITY_LENGTH,
)
from kdive.mcp.tools.external_boot.recovery_requests import (
    resolve_recovery_orphan as _resolve_recovery_orphan,
)
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_failure
from kdive.providers.core.resolver import ProviderResolver
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import AuthorizationError, PlatformRole, require_platform_role
from kdive.services.allocation.host_identity import teardown_refusal
from kdive.services.allocation.release import (
    BreakglassReleaseAudit,
    ReleaseOutcome,
    breakglass_release_allocation,
)
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from kdive.services.external_boot.settlement import (
    SETTLEMENT_REASON_MAX_BYTES,
    request_stranded_observation,
    settle_observed_stranded_activation,
    settlement_reason,
)
from kdive.services.systems.authority_owned import (
    enqueue_control_teardown,
    ordinary_mutation_is_fenced,
)
from kdive.services.systems.teardown import (
    TeardownRoutingDenied,
    route_external_boot_teardown,
)

_log = logging.getLogger(__name__)

_FORCE_RELEASE_TOOL = "ops.force_release"
_FORCE_TEARDOWN_TOOL = "ops.force_teardown"
_RECOVER_STRANDED_TOOL = "ops.recover_stranded_activation"
StrandedStep = Literal["observe", "settle"]


def _blank(reason: str) -> bool:
    return not reason.strip()


async def _record_breakglass(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    tool: str,
    project: str,
    object_id: str,
    reason: str,
    past_host_id_change: bool = False,
) -> None:
    """Write the always-on `platform_audit_log` row in its own committed transaction.

    The reason rides the ``args`` digest input (tamper-evident, never plaintext); ``scope``
    pairs the target project with the object id so the row is attributable cross-tenant.
    """
    scope = f"{project}:{object_id}"
    if past_host_id_change:  # The args are only digested, so the scope says it.
        scope = f"{scope}:past-host-id-change"
    async with pool.connection() as conn, conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=tool,
                scope=scope,
                args={"object_id": object_id, "reason": reason},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


async def force_release(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    allocation_id: str,
    reason: str,
) -> ToolResponse:
    """Break-glass release of a stuck cross-project allocation (``platform_admin``).

    Bypasses the project destructive gate entirely. Authority = platform_admin + a
    non-blank ``reason`` + the always-written ``platform_audit_log`` row. The per-allocation
    release transition rows are audited under the platform principal via the guard-exempt
    writer (the admin is not a project member). A reconcile failure or stale handle returns a
    typed envelope; the accountability row is written regardless.
    """
    try:
        require_platform_role(ctx, PlatformRole.PLATFORM_ADMIN)
    except AuthorizationError:
        await audit_platform_denial(
            pool,
            ctx,
            tool=_FORCE_RELEASE_TOOL,
            scope=f"denied:{allocation_id}",
            args={"allocation_id": allocation_id},
        )
        return ToolResponse.denied(allocation_id, missing_roles=[PlatformRole.PLATFORM_ADMIN])
    with bind_context(principal=ctx.principal):
        if _blank(reason):
            return _config_error(allocation_id)
        uid = _as_uuid(allocation_id)
        if uid is None:
            return _config_error(allocation_id)
        async with pool.connection() as conn:
            alloc = await ALLOCATIONS.get(conn, uid)
        if alloc is None:
            return _config_error(allocation_id)
        _log.warning(
            "break-glass release of allocation %s in project %s by %s via %s",
            alloc.id,
            alloc.project,
            ctx.principal,
            _FORCE_RELEASE_TOOL,
        )
        outcome = await breakglass_release_allocation(
            pool,
            ctx,
            alloc=alloc,
            release_audit=BreakglassReleaseAudit(
                tool=_FORCE_RELEASE_TOOL,
                reason=reason,
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )
        return _force_release_response(uid, outcome, ctx, alloc.project)


def _force_release_response(
    uid: UUID, outcome: ReleaseOutcome, ctx: RequestContext, project: str
) -> ToolResponse:
    """Map release service outcome to the break-glass MCP envelope."""
    if outcome.released:
        return ToolResponse.success(str(uid), "released")
    return release_failure(str(uid), outcome, ctx, project, breakglass=True)


async def force_teardown(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    system_id: str,
    reason: str,
    resolver: ProviderResolver | None = None,
) -> ToolResponse:
    """Break-glass teardown of a stuck cross-project System (``platform_admin``).

    Bypasses the project destructive gate entirely. Authority = platform_admin + a
    non-blank ``reason`` + the always-written ``platform_audit_log`` row. Enqueues the same
    idempotent ``JobKind.TEARDOWN`` job as ``systems.teardown`` (same dedup key) under an
    authorizing context bound to the target's project; a System with external-boot activation
    history gets the authority-marked teardown, which needs ``resolver`` (#3007), unless its
    latest activation was settled, which gets the ordinary teardown (#3551). A terminal System
    returns success idempotently. A failed or canceled ordinary teardown restarts, but an exhausted
    preactivation authority teardown comes back unchanged; ``systems.teardown`` restarts it
    (ADR-0620).
    """
    try:
        require_platform_role(ctx, PlatformRole.PLATFORM_ADMIN)
    except AuthorizationError:
        await audit_platform_denial(
            pool,
            ctx,
            tool=_FORCE_TEARDOWN_TOOL,
            scope=f"denied:{system_id}",
            args={"system_id": system_id},
        )
        return ToolResponse.denied(system_id, missing_roles=[PlatformRole.PLATFORM_ADMIN])
    with bind_context(principal=ctx.principal):
        if _blank(reason):
            return _config_error(system_id)
        uid = _as_uuid(system_id)
        if uid is None:
            return _config_error(system_id)
        async with pool.connection() as conn:
            system = await SYSTEMS.get(conn, uid)
            if system is None:
                return _config_error(system_id)
            # Read once: the job may skip only a refusal that the audit row names.
            allocation = await ALLOCATIONS.get(conn, system.allocation_id)
            resource_id = None if allocation is None else allocation.resource_id
            past_change = await teardown_refusal(conn, resource_id) is not None
        await _record_breakglass(
            pool,
            ctx,
            tool=_FORCE_TEARDOWN_TOOL,
            project=system.project,
            object_id=str(uid),
            reason=reason,
            past_host_id_change=past_change,
        )
        _log.warning(
            "break-glass force_teardown of system %s in project %s by %s",
            uid,
            system.project,
            ctx.principal,
        )
        return await _teardown_locked(pool, ctx, uid, resolver, past_change)


async def _teardown_locked(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    uid: UUID,
    resolver: ProviderResolver | None,
    past_host_id_change: bool,
) -> ToolResponse:
    """Read state, short-circuit `torn_down`, and enqueue — all under the System lock.

    Mirrors `systems.teardown`'s concurrency discipline (`lifecycle/systems/admin.py`): the
    `advisory_xact_lock(SYSTEM)` spans the authoritative state read, the idempotent
    `torn_down` short-circuit, and the enqueue, so a concurrent teardown cannot slip a state
    change between the check and the enqueue. The `{uid}:teardown` dedup key keeps it
    re-invokable regardless. The `platform_audit_log` row is already committed by the caller.
    """
    async with (
        pool.connection() as conn,
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.SYSTEM, uid),
    ):
        system = await SYSTEMS.get(conn, uid)
        if system is None:  # Resolved a moment ago; a concurrent delete is a stale handle.
            return _config_error(str(uid))
        if system.state is SystemState.TORN_DOWN:
            return ToolResponse.success(
                str(uid),
                "torn_down",
                suggested_next_actions=["systems.get"],
                data={"project": system.project},
            )
        # External-boot history takes `systems.teardown`'s authority route: the worker refuses an
        # ordinary job for it (#2966, #3007). No idempotency key: break-glass takes none.
        try:
            routed = await route_external_boot_teardown(
                conn,
                system,
                job_authorizing(ctx, system.project),
                resolver,
                past_host_id_change=past_host_id_change,
            )
        except TeardownRoutingDenied as exc:
            return teardown_routing_failure(str(uid), exc.error, ctx)
        if routed is not None:
            return job_envelope(routed, "system_id", system.id)
        # The matrix refuses SYSTEM_TEARDOWN before an authority System's first activation, so a
        # preactivation System skips it, as in `systems.teardown`. Unlike there, the matrix runs
        # before the dedup replay inside `enqueue_control_teardown`; it admits every ordinary
        # teardown today, so the order changes no outcome.
        if not await ordinary_mutation_is_fenced(conn, uid):
            try:
                await check_external_boot_admission(
                    conn, system.id, ExternalBootOperation.SYSTEM_TEARDOWN, project=system.project
                )
            except ExternalBootDenied as exc:
                return teardown_routing_failure(str(uid), exc, ctx)
        # A failed or canceled ordinary teardown is re-run, matching `systems.teardown` (#2978).
        job = await enqueue_control_teardown(
            conn,
            system,
            job_authorizing(ctx, system.project),
            recycle=queue.JobRecyclePolicy.FAILED_OR_CANCELED,
            past_host_id_change=past_host_id_change,
        )
    return job_envelope(job, "system_id", uid)


async def recover_stranded_activation(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    activation_id: str,
    step: str,
    reason: str,
) -> ToolResponse:
    """Observe, then settle, a stranded fixed-worker activation (``platform_admin``, ADR-0816).

    Every outcome reaches ``platform_audit_log``: a role denial, each observe request (written
    before it runs), each refusal of either step under scope ``refused:<reason>:<activation>``,
    and a settlement through the settlement function's own row.
    """
    try:
        require_platform_role(ctx, PlatformRole.PLATFORM_ADMIN)
    except AuthorizationError:
        await audit_platform_denial(
            pool,
            ctx,
            tool=_RECOVER_STRANDED_TOOL,
            scope=f"denied:{activation_id}",
            args={"activation_id": activation_id, "step": step},
        )
        return ToolResponse.denied(activation_id, missing_roles=[PlatformRole.PLATFORM_ADMIN])
    with bind_context(principal=ctx.principal):
        uid = _as_uuid(activation_id)
        normalized = settlement_reason(reason)
        if uid is None or normalized is None or step not in ("observe", "settle"):
            return _config_error(activation_id)
        try:
            if step == "observe":
                return await _observe_stranded(pool, ctx, uid, normalized)
            async with pool.connection() as conn:
                system_id = await settle_observed_stranded_activation(
                    conn, ctx, activation_id=uid, actor=actor_for(ctx), reason=normalized
                )
        except CategorizedError as exc:
            return await _stranded_refusal(pool, ctx, uid, step, normalized, exc)
    return ToolResponse.success(
        str(uid),
        "settled",
        suggested_next_actions=["ops.force_teardown", "systems.get"],
        data={"system_id": str(system_id)},
    )


async def _observe_stranded(
    pool: AsyncConnectionPool, ctx: RequestContext, uid: UUID, reason: str
) -> ToolResponse:
    await _record_stranded(
        pool, ctx, scope=f"observe:{uid}", uid=uid, step="observe", reason=reason
    )
    async with pool.connection() as conn:
        job = await request_stranded_observation(conn, ctx, activation_id=uid)
    # `jobs.wait` answers `not_found` for this platform-internal kind; `settle` reads it.
    return ToolResponse.success(
        str(uid),
        "observation_requested",
        suggested_next_actions=[_RECOVER_STRANDED_TOOL],
        data={"job_id": str(job.id), "job_state": job.state.value},
    )


async def _stranded_refusal(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    uid: UUID,
    step: str,
    reason: str,
    exc: CategorizedError,
) -> ToolResponse:
    refusal = str(exc.details.get("reason") or exc.category.value)
    await _record_stranded(
        pool, ctx, scope=f"refused:{refusal}:{uid}", uid=uid, step=step, reason=reason
    )
    return ToolResponse.failure_from_error(
        str(uid), exc, suggested_next_actions=[_RECOVER_STRANDED_TOOL, "systems.get"]
    )


async def _record_stranded(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    scope: str,
    uid: UUID,
    step: str,
    reason: str,
) -> None:
    async with pool.connection() as conn, conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=_RECOVER_STRANDED_TOOL,
                scope=scope,
                args={"activation_id": str(uid), "step": step, "reason": reason},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


def register(
    app: FastMCP, pool: AsyncConnectionPool, *, resolver: ProviderResolver | None = None
) -> None:
    """Register the break-glass `ops.*` tools on ``app``, bound to ``pool``."""

    @app.tool(
        name="ops.force_release",
        annotations=_docmeta.destructive(),
        meta={"maturity": "implemented"},
    )
    async def ops_force_release(
        allocation_id: Annotated[
            str, Field(description="The cross-project Allocation to release.")
        ],
        reason: Annotated[
            str, Field(description="Mandatory non-blank break-glass justification (audited).")
        ],
    ) -> ToolResponse:
        """Break-glass release of a stuck cross-project Allocation. Requires platform_admin."""
        return await force_release(
            pool, current_context(), allocation_id=allocation_id, reason=reason
        )

    @app.tool(
        name="ops.force_teardown",
        annotations=_docmeta.destructive(),
        meta={"maturity": "implemented"},
    )
    async def ops_force_teardown(
        system_id: Annotated[str, Field(description="The cross-project System to tear down.")],
        reason: Annotated[
            str, Field(description="Mandatory non-blank break-glass justification (audited).")
        ],
    ) -> ToolResponse:
        """Break-glass teardown of a stuck cross-project System. Requires platform_admin.

        A System with external-boot activation history gets the authority-marked teardown that
        systems.teardown enqueues, never an ordinary job the worker would refuse. The exception is
        a System whose latest activation ops.recover_stranded_activation settled: it gets the
        ordinary teardown on the worker that owns its domain. It does not restart an exhausted
        preactivation authority teardown, which it returns unchanged; systems.teardown does.

        If the resource's address now shows another KDIVE host ID, this call still ends the System
        and frees its slot, although the old guest may still run on the old machine: check that
        first. A queued or running teardown job comes back unchanged; call again after it fails.
        """
        return await force_teardown(
            pool, current_context(), system_id=system_id, reason=reason, resolver=resolver
        )

    @app.tool(
        name=_RECOVER_STRANDED_TOOL,
        annotations=_docmeta.destructive(),
        meta={"maturity": "implemented"},
    )
    async def ops_recover_stranded_activation(
        activation_id: Annotated[
            str, Field(description="The stranded `preparing` external-boot activation.")
        ],
        step: Annotated[
            StrandedStep,
            Field(
                description=(
                    "'observe' asks both owners for fresh evidence; 'settle' reads that "
                    "observation and settles the activation only if it succeeded."
                )
            ),
        ],
        reason: Annotated[
            str,
            Field(
                description=(
                    f"Mandatory justification, 1 to {SETTLEMENT_REASON_MAX_BYTES} bytes (audited)."
                )
            ),
        ],
    ) -> ToolResponse:
        """Recover a fixed-worker activation stranded on the external-boot authority.

        Requires platform_admin; a denial is audited. Run step='observe' first: the fixed worker
        confirms its daemon holds the System's domain and the authority confirms its own daemon
        and store hold nothing for the activation. Then run step='settle', which also reports a
        pending observation. It settles only when the latest observation succeeded and returns
        any refusal unchanged in data.reason, such as authority_objects_present (whose detail
        names the objects the authority still holds) or stranded_observation_unsupported (a
        provider without the observation). Evidence is valid for one hour; after a refusal run
        'observe' again rather than settling. Each observe request and each refusal is written
        to the platform audit log; a settlement writes its own row.

        A settled System's teardown then runs on its worker: call ops.force_teardown, and once
        the System is torn_down, release the allocation. Until then neither lease expiry nor
        release ends the allocation.

        Upgrade order: migrate, the authority host, every worker and the reconciler, then
        servers. Do not use this tool until every server is upgraded: an older server still
        routes a settled System's teardown to the authority.

        In 0.6.0 new activations are refused on ppc64le; recovery stays available.
        """
        return await recover_stranded_activation(
            pool, current_context(), activation_id=activation_id, step=step, reason=reason
        )

    @app.tool(
        name="ops.resolve_recovery_orphan",
        annotations=_docmeta.destructive(),
        meta={"maturity": "implemented"},
    )
    async def ops_resolve_recovery_orphan(
        system_id: Annotated[
            str, Field(description="The System whose quarantined recovery objects to repair.")
        ],
        object_identities: Annotated[
            list[Annotated[str, Field(max_length=_MAX_OBJECT_IDENTITY_LENGTH)]],
            Field(
                max_length=_MAX_OBJECT_IDENTITIES,
                description=(
                    "The bounded list of quarantined recovery-object identities to repair; an "
                    "out-of-bounds list is refused with reason invalid_object_identities, whose "
                    "detail names the accepted range."
                ),
            ),
        ],
        disposition: Annotated[
            str,
            Field(
                description=(
                    "'delete' to remove the named objects permanently, or 'adopt' to bring "
                    "them back under the System's own external-boot activation."
                )
            ),
        ],
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES,
                description=(
                    f"Optional replay key, bounded to {MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES} "
                    "bytes encoded as UTF-8."
                ),
            ),
        ] = None,
    ) -> ToolResponse:
        """Queue a durable repair for an exact set of quarantined recovery objects.

        Requires platform_admin, and a denial is audited. `delete` permanently removes every
        named object; `adopt` brings each object back under its recorded activation. The repair
        snapshots the selected quarantine rows and provider binding atomically, then returns a
        job handle in `object_id`; pass it as `job_id` to `jobs.wait`.

        The response's `data.recovery_readiness_deadline` is an absolute server-clock timestamp,
        five minutes after this request is admitted. It applies to this repair job and bounds
        every selected-object mutation; once reached, the worker or authority refuses further
        mutation and the job fails. Inspect the System and submit a new
        `ops.resolve_recovery_orphan` request to retry. Exact replays with the same idempotency key
        return the original job. The repair covers quarantined objects, not the activation state,
        and an unrelated quarantined sibling is not changed.

        In 0.6.0 new activations are refused on ppc64le; recovery stays available.
        """
        return await _resolve_recovery_orphan(
            pool,
            current_context(),
            system_id=system_id,
            object_identities=object_identities,
            disposition=disposition,
            resolver=resolver,
            idempotency_key=idempotency_key,
        )
