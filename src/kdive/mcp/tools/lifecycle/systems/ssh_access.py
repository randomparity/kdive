"""systems.ssh_info / systems.authorize_ssh_key handlers (ADR-0271, #782).

``ssh_info`` discloses the provider-agnostic SSH connection descriptor for a ready System;
``authorize_ssh_key`` enqueues a worker job that adds the agent's validated public key to the
guest root ``authorized_keys`` over the managed-key loopback SSH. KDIVE never holds the agent's
private key.
"""

from __future__ import annotations

import hashlib
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.context import authorizing as job_authorizing
from kdive.jobs.payloads import AuthorizeSshKeyPayload, CheckSshReachablePayload
from kdive.log import bind_context
from kdive.mcp.exposure import visible_next_actions
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import external_boot_denial as _external_boot_denial
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools._common import not_found as _not_found
from kdive.mcp.tools.lifecycle.support._idempotency import dedup_replay
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, require_role
from kdive.security.ssh_authorized_key import validate_authorized_public_key
from kdive.services.effects import current_guest
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from kdive.services.runs.guest_kernel import guest_unknown
from kdive.services.systems.authority_owned import (
    authority_ssh_forward_port,
    ordinary_mutation_is_fenced,
)
from kdive.services.systems.reclaim import guest_is_leaving

_SSH_USER = "root"
_REPEAT = queue.JobRecyclePolicy.FAILED_OR_CANCELED
_NOT_READY_DETAIL = "System is not ready; SSH is available only on a ready System."
_LEAVING_DETAIL = "System is about to be torn down; no SSH key is added to it any more."
# The local-libvirt forward is rendered on every domain now (ADR-0281, #937), so a None endpoint
# on a ready System means the provider exposes no SSH forward — a remote-libvirt instance without
# SSH parity — not a missing per-profile credential.
_UNPROVISIONED_DETAIL = (
    "This System's provider exposes no SSH forward; a remote-libvirt instance needs ssh_addr and "
    "ssh_range for direct SSH."
)


async def recorded_endpoint(
    conn: AsyncConnection, resolver: ProviderResolver, system: System
) -> tuple[tuple[str, int] | None, int | None]:
    """The System's SSH endpoint, and the authority-reported port a job must carry (ADR-0811).

    The port is ``None`` unless the System is authority-owned, local or remote (ADR-0815). An
    owned System that reported none raises instead of falling back to a domain this process cannot
    read.
    """
    forward = await authority_ssh_forward_port(conn, system.id)
    binding = await resolver.binding_for_system(
        conn, system.id, invocation=ProviderInvocation.synchronous()
    )
    endpoint = binding.runtime.connector.recorded_ssh_endpoint(
        binding.runtime.system_handle(system.id, system.domain_name), ssh_forward_port=forward
    )
    return endpoint, forward


async def ssh_info(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    *,
    resolver: ProviderResolver,
) -> ToolResponse:
    """Return the SSH connection descriptor for a ready System (read-only, VIEWER)."""
    uid = _as_uuid(system_id)
    if uid is None:
        return _invalid_uuid_error("system_id", system_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            system = await SYSTEMS.get(conn, uid)
            if system is None or system.project not in ctx.projects:
                return _not_found(system_id)
            require_role(ctx, system.project, Role.VIEWER)
            if system.state is not SystemState.READY:
                return ToolResponse.failure(
                    system_id, ErrorCategory.READINESS_FAILURE, detail=_NOT_READY_DETAIL
                )
            try:
                recorded, forward = await recorded_endpoint(conn, resolver, system)
                fenced = forward is not None and await ordinary_mutation_is_fenced(conn, uid)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(system_id, exc)
    if recorded is None:
        return ToolResponse.failure(
            system_id,
            ErrorCategory.CONFIGURATION_ERROR,
            detail=_UNPROVISIONED_DETAIL,
            data={"reason": "ssh_not_provisioned"},
        )
    host, port = recorded
    # An authority System refuses both job tools before its first activation.
    actions = visible_next_actions(
        ["systems.get"]
        if fenced
        else ["systems.check_ssh_reachable", "systems.authorize_ssh_key", "systems.get"],
        ctx,
        system.project,
    )
    return ToolResponse.success(
        system_id,
        "ok",
        data={
            "ssh": {
                "user": _SSH_USER,
                "host": host,
                "port": port,
                "jump_host": None,
                "host_scope": "worker_loopback",
            }
        },
        suggested_next_actions=actions,
    )


async def authorize_ssh_key(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    public_key: str,
    *,
    resolver: ProviderResolver,
) -> ToolResponse:
    """Authorize an agent public key in a ready System's guest (mutating, contributor gate)."""
    uid = _as_uuid(system_id)
    if uid is None:
        return _invalid_uuid_error("system_id", system_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            system = await SYSTEMS.get(conn, uid)
            if system is None or system.project not in ctx.projects:
                return _not_found(system_id)
            require_role(ctx, system.project, Role.CONTRIBUTOR)
            if system.state is not SystemState.READY:
                return ToolResponse.failure(
                    system_id, ErrorCategory.READINESS_FAILURE, detail=_NOT_READY_DETAIL
                )
            try:
                normalized = validate_authorized_public_key(public_key)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(system_id, exc)
            # Probe the stable key before the admission guard or any provider read. An existing
            # job remains a replay even when a later activation now fences fresh SSH mutations.
            # The guest is part of the key because a new one starts without the agent's key (#3941).
            fingerprint = hashlib.sha256(normalized.encode()).hexdigest()[:16]
            guest = await current_guest(conn, uid)
            dedup_key = f"{uid}:authorize_ssh_key:{guest}:{fingerprint}"
            replay = await dedup_replay(conn, dedup_key, recycle=_REPEAT)
            if replay is not None:
                return ToolResponse.from_job(replay)
            try:
                await check_external_boot_admission(
                    conn,
                    uid,
                    ExternalBootOperation.SYSTEM_AUTHORIZE_SSH_KEY,
                    project=system.project,
                )
            except ExternalBootDenied as exc:
                return _external_boot_denial(system_id, exc, ctx)
            try:
                recorded, forward = await recorded_endpoint(conn, resolver, system)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(system_id, exc)
            if recorded is None:
                return ToolResponse.failure(
                    system_id,
                    ErrorCategory.CONFIGURATION_ERROR,
                    detail=_UNPROVISIONED_DETAIL,
                    data={"reason": "ssh_not_provisioned"},
                )
            # The dedup_key includes the key fingerprint so re-authorizing the *same* key is
            # idempotent, but a *distinct* key gets its own job — a System-only key would collapse
            # every key after the first into the first job (dedup_key is a permanent UNIQUE column).
            # A failed or canceled job is started again.
            # SAVEPOINT, not a top-level transaction: `conn` already read the System above, so
            # this block defers to the request's own commit and holds the SYSTEM lock until then.
            # Nothing but the envelope render follows it, so the lock never spans later work.
            async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, uid):
                # This tool takes no `idempotency_key`, so the fingerprinted dedup key above is
                # its only replay path — a caller has no keyed escape hatch. Probed ahead of the
                # guard: re-authorizing the same key while its job is live must keep returning
                # that job rather than becoming a refusal.
                replay = await dedup_replay(conn, dedup_key, recycle=_REPEAT)
                if replay is not None:
                    return ToolResponse.from_job(replay)
                try:
                    await check_external_boot_admission(
                        conn,
                        uid,
                        ExternalBootOperation.SYSTEM_AUTHORIZE_SSH_KEY,
                        project=system.project,
                    )
                except ExternalBootDenied as exc:
                    return _external_boot_denial(system_id, exc, ctx)
                if await guest_is_leaving(conn, system):
                    return ToolResponse.failure(
                        system_id, ErrorCategory.READINESS_FAILURE, detail=_LEAVING_DETAIL
                    )
                unknown = await guest_unknown(conn, uid)
                if unknown is not None:
                    return ToolResponse.failure_from_error(
                        system_id, unknown.error(), suggested_next_actions=unknown.next_actions
                    )
                job = await queue.enqueue(
                    conn,
                    JobKind.AUTHORIZE_SSH_KEY,
                    AuthorizeSshKeyPayload(
                        system_id=str(uid),
                        public_key=normalized,
                        ssh_forward_port=forward,
                        guest=guest,
                    ),
                    job_authorizing(ctx, system.project),
                    dedup_key,
                    recycle=_REPEAT,
                )
                # A failed job that starts again keeps its first requester, so record this one.
                await audit.record(
                    conn,
                    ctx,
                    audit.AuditEvent(
                        tool="systems.authorize_ssh_key",
                        object_kind="systems",
                        object_id=uid,
                        transition="authorize_ssh_key:queued",
                        args={"system_id": str(uid), "job_id": str(job.id), "key": fingerprint},
                        project=system.project,
                    ),
                )
    return ToolResponse.from_job(job)


async def check_ssh_reachable(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    *,
    resolver: ProviderResolver,
) -> ToolResponse:
    """Enqueue a runtime SSH-reachability probe for a ready System (read-only, VIEWER)."""
    uid = _as_uuid(system_id)
    if uid is None:
        return _invalid_uuid_error("system_id", system_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            system = await SYSTEMS.get(conn, uid)
            if system is None or system.project not in ctx.projects:
                return _not_found(system_id)
            require_role(ctx, system.project, Role.VIEWER)
            if system.state is not SystemState.READY:
                return ToolResponse.failure(
                    system_id, ErrorCategory.READINESS_FAILURE, detail=_NOT_READY_DETAIL
                )
            async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, uid):
                if await ordinary_mutation_is_fenced(conn, uid):
                    return ToolResponse.failure(
                        system_id,
                        ErrorCategory.CONFIGURATION_ERROR,
                        data={"reason": "authority_system_preactivation_mutation_fenced"},
                    )
            try:
                recorded, forward = await recorded_endpoint(conn, resolver, system)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(system_id, exc)
            if recorded is None:
                return ToolResponse.failure(
                    system_id,
                    ErrorCategory.CONFIGURATION_ERROR,
                    detail=_UNPROVISIONED_DETAIL,
                    data={"reason": "ssh_not_provisioned"},
                )
            # A liveness probe is a fresh measurement each call: a nonce dedup_key mints a distinct
            # job so a re-issue never returns a prior (succeeded, permanent-UNIQUE) job's stale
            # verdict. authorize_ssh_key keys on the key fingerprint for the opposite, idempotent,
            # reason.
            job = await queue.enqueue(
                conn,
                JobKind.CHECK_SSH_REACHABLE,
                CheckSshReachablePayload(system_id=system_id, ssh_forward_port=forward),
                job_authorizing(ctx, system.project),
                f"{system_id}:check_ssh_reachable:{uuid4().hex}",
            )
    # reachable is a banner-only probe: a true verdict means sshd is answering, not that the
    # caller's key is authorized. Point a contributor at authorize_ssh_key so reachable=true is
    # not misread as login-ready (#1250, ADR-0377); the sibling ssh_info surfaces the same action.
    authorize_action = visible_next_actions(["systems.authorize_ssh_key"], ctx, system.project)
    return ToolResponse.from_job(job, extra_next_actions=authorize_action)
