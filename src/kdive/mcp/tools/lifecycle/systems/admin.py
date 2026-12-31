"""Destructive system administration MCP handlers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from functools import partial
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.components.validation import ComponentSourceCapabilities
from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import ALLOCATIONS, INVESTIGATIONS, RESOURCES, SYSTEMS
from kdive.domain.capacity.state import (
    IllegalTransition,
    JobState,
    RunState,
    SystemState,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.handlers.change_guard import provider_cannot_recover
from kdive.jobs.payloads import ReprovisionPayload, TeardownPayload
from kdive.log import bind_context
from kdive.mcp.responses import ToolResponse, validate_stored
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import authorizing as job_authorizing
from kdive.mcp.tools._common import authz_denied as _authz_denied
from kdive.mcp.tools._common import config_error as _config_error
from kdive.mcp.tools._common import external_boot_denial as _external_boot_denial
from kdive.mcp.tools._common import job_envelope, teardown_routing_failure
from kdive.mcp.tools._common import stale_handle as _stale_handle
from kdive.mcp.tools.lifecycle.support._device_ops import device_job_active, device_op_in_flight
from kdive.mcp.tools.lifecycle.support._idempotency import (
    dedup_replay,
    object_scoped_kind,
    record_envelope,
    resolve_conflict,
    resolve_envelope_replay,
    validate_idempotency_key,
)
from kdive.profiles.provider_policy import (
    ProfilePolicy,
    require_investigation_binding_for_upload,
)
from kdive.profiles.provisioning import ProvisioningProfile, dump_profile, profile_digest
from kdive.profiles.types import ProvisioningProfileInput
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, RoleDenied, require_role
from kdive.services.allocation.host_identity import new_guest_refusal
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from kdive.services.investigations.common import TERMINAL_INVESTIGATION_STATES
from kdive.services.systems.admission import (
    require_pinned_cpu_selectable,
    require_switched_on,
    stored_profile_for,
)
from kdive.services.systems.authority_owned import (
    AuthoritySystemBinding,
    authority_system_binding,
    enqueue_preactivation_teardown,
)
from kdive.services.systems.guest_crash import active_crash_job
from kdive.services.systems.teardown import (
    TeardownRoutingDenied,
    route_external_boot_teardown,
)
from kdive.services.systems.validation import (
    RootfsValidator,
    validate_profile_for_provider,
    validate_rootfs_for_provider,
)

_NON_TERMINAL_RUN = frozenset({RunState.CREATED, RunState.RUNNING})
_LIVE_JOB_STATES = frozenset({JobState.QUEUED, JobState.RUNNING})
_TEARDOWN = JobKind.TEARDOWN
# Idempotency-store kinds (the registered tool names); ADR-0193.
_REPROVISION_KIND = "systems.reprovision"
_TEARDOWN_KIND = "systems.teardown"
_EXTERNAL_BOOT_ACTIVATIONS = ExternalBootActivationRepository()


def _reprovision_key_kind(system_id: UUID, profile: ProvisioningProfile) -> str:
    """The reprovision key's kind: the System and the parsed profile's digest (ADR-0193).

    The digest is over the parsed profile, so an omitted profile field and its explicit default
    are one request, and a changed one is another.
    """
    return object_scoped_kind(_REPROVISION_KIND, system_id, {"profile": profile_digest(profile)})


def _teardown_dedup_key(system_id: UUID) -> str:
    """One expression for the replay probe and the enqueue; the key does not vary with
    ``idempotency_key``, so the probe runs unconditionally."""
    return f"{system_id}:teardown"


@dataclass(frozen=True, slots=True)
class SystemAdminHandlers:
    """Destructive system handlers with provider validation seams bound at construction."""

    profile_policy: ProfilePolicy
    component_sources: ComponentSourceCapabilities
    rootfs_validator: RootfsValidator
    change_recovery: ChangeRecovery | None

    async def reprovision_system(
        self,
        pool: AsyncConnectionPool,
        ctx: RequestContext,
        *,
        system_id: str,
        profile: ProvisioningProfileInput,
        idempotency_key: str | None = None,
    ) -> ToolResponse:
        """Reprovision a `ready` System in place under the same Allocation."""
        uid = _as_uuid(system_id)
        if uid is None:
            return _config_error(system_id)
        try:
            parsed = ProvisioningProfile.parse(profile)
            validate_profile_for_provider(parsed, self.profile_policy, self.component_sources)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(system_id, exc)
        if idempotency_key is not None:
            try:
                validate_idempotency_key(idempotency_key)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error("idempotency_key", exc)
        kind = _reprovision_key_kind(uid, parsed)
        with bind_context(principal=ctx.principal):
            if idempotency_key is not None:
                async with pool.connection() as conn:
                    replay = await resolve_envelope_replay(
                        conn, principal=ctx.principal, key=idempotency_key, kind=kind
                    )
                if replay is not None:
                    return replay
            try:
                return await _reprovision_locked(
                    pool,
                    ctx,
                    uid,
                    profile,
                    self.profile_policy,
                    self.rootfs_validator,
                    self.change_recovery,
                    idempotency_key=idempotency_key,
                    idempotency_kind=kind,
                )
            except IllegalTransition:
                async with pool.connection() as conn:
                    latest = await SYSTEMS.get(conn, uid)
                data = {"current_status": latest.state.value} if latest else {}
                return _config_error(system_id, data=data)


async def _reprovision_locked(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: UUID,
    requested: ProvisioningProfileInput,
    profile_policy: ProfilePolicy,
    rootfs_validator: RootfsValidator,
    change_recovery: ChangeRecovery | None,
    *,
    idempotency_key: str | None = None,
    idempotency_kind: str,
) -> ToolResponse:
    try:
        async with (
            pool.connection() as conn,
            conn.transaction(),
            advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
        ):
            return await _reprovision_in_lock(
                conn,
                ctx,
                system_id,
                requested,
                profile_policy,
                rootfs_validator,
                change_recovery,
                idempotency_key,
                idempotency_kind,
            )
    except UniqueViolation:
        if idempotency_key is None:
            raise  # only the keyed path records, so an unkeyed collision is not ours
        async with pool.connection() as conn:
            try:
                return await resolve_conflict(
                    conn,
                    principal=ctx.principal,
                    key=idempotency_key,
                    kind=idempotency_kind,
                )
            except CategorizedError as exc:
                return ToolResponse.failure_from_error("idempotency_key", exc)


async def _reprovision_in_lock(
    conn: AsyncConnection,
    ctx: RequestContext,
    system_id: UUID,
    requested: ProvisioningProfileInput,
    profile_policy: ProfilePolicy,
    rootfs_validator: RootfsValidator,
    change_recovery: ChangeRecovery | None,
    idempotency_key: str | None,
    idempotency_kind: str,
) -> ToolResponse:
    system = await SYSTEMS.get(conn, system_id)
    if system is None or system.project not in ctx.projects:
        return _config_error(str(system_id))
    allocation = await ALLOCATIONS.get(conn, system.allocation_id)
    if allocation is None or allocation.project not in ctx.projects:
        return _config_error(str(system_id))
    # Reprovision is contributor leaseholder lifecycle (ADR-0326): re-staging your own granted
    # System is iterating, not administering. Enforced in-handler (the handler-direct path
    # bypasses the registrar gate), mirroring control.power.
    require_role(ctx, system.project, Role.CONTRIBUTOR)
    try:
        # Sizes follow provision's rules, settled before the digest, the job key and any write: the
        # job destroys the old guest first, so it cannot be where a size is found missing (#4127).
        profile = stored_profile_for(requested, allocation)
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(str(system_id), exc)
    try:
        # An upload-rootfs reprovision resolves the base within the System's investigation, so the
        # System must already carry a write-once binding (ADR-0441 §2); reject a missing one here
        # rather than let the worker fetch fail late.
        require_investigation_binding_for_upload(profile_policy, profile, system.investigation_id)
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(str(system_id), exc)
    if system.investigation_id is not None:
        # A reprovision re-materializes the base under the System's investigation, so it must not
        # begin under a closed/abandoned one (ADR-0441 §7). Take the INVESTIGATION lock
        # close_investigation holds so a reprovision and a close serialize: the close sees this
        # System (and blocks or force-reaps it), or this read sees the close and rejects. The xact
        # lock is held to commit, covering the ready->reprovisioning transition, not only the read.
        async with advisory_xact_lock(conn, LockScope.INVESTIGATION, system.investigation_id):
            investigation = await INVESTIGATIONS.get(conn, system.investigation_id)
        if investigation is None or investigation.state in TERMINAL_INVESTIGATION_STATES:
            state = investigation.state.value if investigation is not None else "missing"
            return _config_error(str(system_id), data={"investigation_state": state})
    if await authority_system_binding(conn, system_id) is not None:
        return ToolResponse.failure(
            str(system_id),
            ErrorCategory.CONFLICT,
            detail="authority-owned Systems cannot be reprovisioned in place",
            suggested_next_actions=["systems.teardown", "systems.get"],
            data={"reason": "authority_system_reprovision_unsupported"},
        )
    resource = await RESOURCES.get(conn, allocation.resource_id) if allocation.resource_id else None
    if resource is not None:
        try:
            require_switched_on(resource.kind, profile, profile_policy)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(str(system_id), exc)
    digest = profile_digest(profile)
    dedup_key = f"{system_id}:reprovision:{digest}"
    if system.state is SystemState.REPROVISIONING:
        existing = await _job_for_dedup_key(conn, dedup_key)
        if existing is not None:
            return job_envelope(existing, "system_id", system_id)
        return _config_error(str(system_id), data={"current_status": system.state.value})
    if await _EXTERNAL_BOOT_ACTIVATIONS.teardown_authority_is_current(conn, system_id):
        return ToolResponse.failure(
            str(system_id),
            ErrorCategory.CONFLICT,
            detail="System teardown is already in progress",
            suggested_next_actions=["systems.get"],
            data={"reason": "external_boot_teardown_in_progress"},
        )
    # Below the `REPROVISIONING` replay return above: a repeat call that finds the live dedup job
    # enqueues nothing and returns it unchanged, so it is a poll rather than fresh work, and an
    # activation that appeared since must not turn it into a `conflict` while that job stays
    # queued and runs. Still ahead of every write — `_admit_reprovision` is the first.
    try:
        await check_external_boot_admission(
            conn, system_id, ExternalBootOperation.SYSTEM_REPROVISION, project=system.project
        )
    except ExternalBootDenied as exc:
        return _external_boot_denial(str(system_id), exc, ctx)
    # A `crashing` System is accepted: if nobody saw the crash, replacing the guest is the way on.
    if system.state not in (SystemState.READY, SystemState.CRASHING):
        return _config_error(str(system_id), data={"current_status": system.state.value})
    if await active_crash_job(conn, system_id) is not None:  # it would crash the new guest
        return ToolResponse.failure(
            str(system_id),
            ErrorCategory.CONFLICT,
            detail="the forced crash of this System has not finished; wait for its job",
            suggested_next_actions=["systems.get", "jobs.list"],
            data={"reason": "crash_in_progress"},
        )
    if change_recovery is None:
        # The worker would refuse too, but only after the System had left `ready` (#3941).
        exc = provider_cannot_recover(profile.provider.kind, JobKind.REPROVISION)
        return ToolResponse.failure_from_error(str(system_id), exc)
    refusal = await new_guest_refusal(conn, allocation.resource_id)
    if refusal is not None:
        return ToolResponse.failure_from_error(str(system_id), refusal)
    activation = await _EXTERNAL_BOOT_ACTIVATIONS.get_latest_for_system(conn, system_id)
    if activation is not None and not await _EXTERNAL_BOOT_ACTIVATIONS.is_settled(
        conn, activation.id
    ):
        # The authority still owns the host domain, so the worker refuses to remove it (ADR-0620).
        return ToolResponse.failure(
            str(system_id),
            ErrorCategory.CONFLICT,
            detail="a System with external-boot history cannot be reprovisioned in place; "
            "tear it down and provision another",
            suggested_next_actions=["systems.teardown", "systems.get"],
            data={"reason": "external_boot_reprovision_not_supported"},
        )
    # An ordinary teardown enqueue leaves the System `ready`, so only its job row shows it is
    # pending (#2979). A settled row is safe: the teardown handler re-checks state under this lock.
    # Below the READY check, so a System the teardown already moved keeps its `current_status`.
    teardown = await _job_for_dedup_key(conn, _teardown_dedup_key(system_id))
    if teardown is not None and teardown.state in _LIVE_JOB_STATES:
        return ToolResponse.failure(
            str(system_id),
            ErrorCategory.CONFLICT,
            detail="System teardown is queued or running; check systems.get before reprovisioning",
            suggested_next_actions=["systems.get"],
            data={"reason": "teardown_in_progress"},
        )
    if await device_job_active(conn, system_id):
        return device_op_in_flight(str(system_id))
    if await _has_live_run(conn, system_id):
        return _stale_handle(str(system_id), current_status=system.state.value)
    try:
        await validate_rootfs_for_provider(profile, profile_policy, rootfs_validator)
        # A reprovision can carry a new cpu.model pin; validate it against the bound host's
        # selectable_cpus fail-closed BEFORE the ready->reprovisioning transition (ADR-0369), so an
        # undeliverable pin is rejected pre-mutation exactly as on first provision — never destroy a
        # working System by rendering a custom <cpu> the host cannot deliver. Only load the bound
        # Resource when a pin is present (the common pin-less reprovision skips the round-trip).
        section = profile.provider.local_libvirt_section
        if section is not None and section.cpu is not None:
            resource = (
                await RESOURCES.get(conn, allocation.resource_id)
                if allocation.resource_id is not None
                else None
            )
            require_pinned_cpu_selectable(
                profile, resource.capability_view if resource is not None else None
            )
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(str(system_id), exc)
    envelope = await _admit_reprovision(conn, ctx, system, profile, digest, dedup_key)
    if idempotency_key is not None:
        await record_envelope(
            conn,
            principal=ctx.principal,
            key=idempotency_key,
            project=system.project,
            kind=idempotency_kind,
            envelope=envelope,
        )
    return envelope


async def _audit_destructive_denied(
    conn: AsyncConnection,
    ctx: RequestContext,
    system: System,
    op_kind: JobKind,
    missing: list[str],
) -> None:
    await audit.record(
        conn,
        ctx,
        audit.AuditEvent(
            tool=f"systems.{op_kind.value}",
            object_kind="systems",
            object_id=system.id,
            transition=f"{op_kind.value}:denied",
            args={"system_id": str(system.id), "missing": missing},
            project=system.project,
        ),
    )


async def _has_live_run(conn: AsyncConnection, system_id: UUID) -> bool:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT 1 FROM runs WHERE system_id = %s AND state = ANY(%s) LIMIT 1",
            (system_id, [s.value for s in _NON_TERMINAL_RUN]),
        )
        return await cur.fetchone() is not None


async def _job_for_dedup_key(conn: AsyncConnection, dedup_key: str) -> Job | None:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM jobs WHERE dedup_key = %s", (dedup_key,))
        row = await cur.fetchone()
    return validate_stored(Job, row) if row else None


async def _admit_reprovision(
    conn: AsyncConnection,
    ctx: RequestContext,
    system: System,
    profile: ProvisioningProfile,
    digest: str,
    dedup_key: str,
) -> ToolResponse:
    """Transition to reprovisioning, write the new profile, enqueue the keyed job."""
    await SYSTEMS.update_state(conn, system.id, SystemState.REPROVISIONING)
    await conn.execute(
        "UPDATE systems SET provisioning_profile = %s WHERE id = %s",
        (Jsonb(dump_profile(profile)), system.id),
    )
    # Clear a LOCAL System's prior resolved_cpu: the rebuilt domain has not booted, so the
    # live-verified value is unknown until Phase C re-reads it at the reprovision READY boundary
    # (ADR-0369). Remote/fault keep their mint-time snapshot — reprovision does not re-mint it and
    # the bound host is unchanged, so NULLing it would drop the signal permanently.
    if profile.provider.kind is ResourceKind.LOCAL_LIBVIRT:
        await conn.execute("UPDATE systems SET resolved_cpu = NULL WHERE id = %s", (system.id,))
    await audit.record(
        conn,
        ctx,
        audit.AuditEvent(
            tool="systems.reprovision",
            object_kind="systems",
            object_id=system.id,
            transition=f"{system.state.value}->reprovisioning",
            args={"system_id": str(system.id), "profile_digest": digest},
            project=system.project,
        ),
    )
    job = await queue.enqueue(
        conn,
        JobKind.REPROVISION,
        ReprovisionPayload(system_id=str(system.id), profile_digest=digest),
        job_authorizing(ctx, system.project),
        dedup_key,
        # An older request's call, if one still runs, holds the System, so this job waits for it.
        recycle=queue.JobRecyclePolicy.TERMINAL_OR_CANCELED,
    )
    return job_envelope(job, "system_id", system.id)


class _TeardownReentryKeyInUse(Exception):
    """Roll back the recycle when its key names an earlier request."""


async def teardown_system(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    *,
    idempotency_key: str | None = None,
    resolver: ProviderResolver | None = None,
) -> ToolResponse:
    """Enqueue an idempotent teardown for a System the caller's project administers.

    Requires ``admin`` on the owning project (ADR-0129). Teardown is the normal lifecycle
    terminus of a granted System, so it does not run the destructive-op gate — the gate's role
    and profile-opt-in factors add no safety for destroying your own System. ``RoleDenied`` is
    caught locally (not propagated to ``DenialAuditMiddleware``),
    so the denial is audited once, keyed on ``system_id``, with ``data["missing_checks"]``. The
    admin check runs before the idempotent ``torn_down`` short-circuit, so a non-admin never
    learns a System's terminal state.
    """
    uid = _as_uuid(system_id)
    if uid is None:
        return _config_error(system_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            if idempotency_key is not None:
                try:
                    validate_idempotency_key(idempotency_key)
                except CategorizedError as exc:
                    return ToolResponse.failure_from_error("idempotency_key", exc)
            try:
                return await _teardown_locked(conn, ctx, uid, system_id, idempotency_key, resolver)
            except _TeardownReentryKeyInUse:
                return ToolResponse.failure_from_error(
                    "idempotency_key",
                    CategorizedError(
                        "choose a fresh idempotency key for the expired teardown job",
                        category=ErrorCategory.CONFLICT,
                        details={"reason": "idempotency_key_in_use"},
                    ),
                )
            except UniqueViolation:
                if idempotency_key is None:
                    raise  # only the keyed path records, so an unkeyed collision is not ours
                try:
                    return await resolve_conflict(
                        conn,
                        principal=ctx.principal,
                        key=idempotency_key,
                        kind=object_scoped_kind(_TEARDOWN_KIND, uid),
                    )
                except CategorizedError as exc:
                    return ToolResponse.failure_from_error("idempotency_key", exc)


async def _teardown_locked(
    conn: AsyncConnection,
    ctx: RequestContext,
    uid: UUID,
    system_id: str,
    idempotency_key: str | None,
    resolver: ProviderResolver | None,
) -> ToolResponse:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, uid):
        system = await SYSTEMS.get(conn, uid)
        if system is None or system.project not in ctx.projects:
            return _config_error(system_id)
        allocation = await ALLOCATIONS.get(conn, system.allocation_id)
        if allocation is None or allocation.project not in ctx.projects:
            return _config_error(system_id)
        try:
            require_role(ctx, allocation.project, Role.ADMIN)
        except RoleDenied:
            await _audit_destructive_denied(conn, ctx, system, _TEARDOWN, ["admin_role"])
            return _authz_denied(system_id, ["admin_role"])

        if (
            idempotency_key is not None
            and resolver is not None
            and system.state is not SystemState.TORN_DOWN
        ):
            replay = await _recycled_teardown_replay(conn, ctx, system, idempotency_key)
            if replay is not None:
                return replay

        async def record_routed_job(
            connection: AsyncConnection, job: Job, skip_matching_key: bool, readmitted: bool
        ) -> None:
            if idempotency_key is None:
                return
            envelope = job_envelope(job, "system_id", system.id)
            if skip_matching_key and await _key_names_job(
                connection, ctx, system.id, idempotency_key, envelope.object_id
            ):
                return
            if readmitted:
                inserted = await connection.execute(
                    "INSERT INTO idempotency_keys (principal,key,project,kind,result) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (principal,key) DO NOTHING",
                    (
                        ctx.principal,
                        idempotency_key,
                        system.project,
                        object_scoped_kind(_TEARDOWN_KIND, system.id),
                        Jsonb(
                            {
                                "envelope": envelope.model_dump(mode="json", by_alias=True),
                                "teardown_reentry": _recycle_witness(system, job),
                            }
                        ),
                    ),
                )
                if inserted.rowcount != 1:
                    raise _TeardownReentryKeyInUse
                return
            await record_envelope(
                connection,
                principal=ctx.principal,
                key=idempotency_key,
                project=system.project,
                kind=object_scoped_kind(_TEARDOWN_KIND, system.id),
                envelope=envelope,
            )

        try:
            routed = await route_external_boot_teardown(
                conn,
                system,
                job_authorizing(ctx, system.project),
                resolver,
                on_recycle=partial(_audit_teardown_recycle, conn, ctx, system),
                recorder=record_routed_job if idempotency_key is not None else None,
                allow_admin_recovery=True,
            )
        except TeardownRoutingDenied as exc:
            return teardown_routing_failure(system_id, exc.error, ctx)
        if routed is not None:
            return job_envelope(routed, "system_id", system.id)
        if idempotency_key is not None:
            replay = await resolve_envelope_replay(
                conn,
                principal=ctx.principal,
                key=idempotency_key,
                kind=object_scoped_kind(_TEARDOWN_KIND, uid),
            )
            if replay is not None:
                return replay
        if system.state is SystemState.TORN_DOWN:
            # The System is already terminal, but its Allocation may still be `active`; point the
            # agent at the second wind-down step so the idempotent replay steers identically to a
            # freshly-completed teardown job (#1385, ADR-0414). This branch is reached only after
            # the ADMIN gate above, so the caller always holds the CONTRIBUTOR that
            # allocations.release requires — no RBAC filtering needed.
            return ToolResponse.success(
                system_id,
                "torn_down",
                suggested_next_actions=["allocations.release", "systems.get"],
                data={"project": system.project},
            )
        authority_binding = await authority_system_binding(conn, uid)
        if authority_binding is not None:
            return await _enqueue_preactivation_authority_teardown(
                conn,
                ctx,
                system,
                authority_binding,
                system_id,
                idempotency_key,
            )
        # `{uid}:teardown` is stable, so an unkeyed repeat replays a live or succeeded
        # teardown job. A `failed` or `canceled` one is reset to a fresh attempt so provider and
        # core reclaim run again (#2929, ADR-0435). Both replay paths stay below the
        # current-activation safety fence: an old ordinary teardown job cannot gain authority from
        # its replay envelope.
        replay = await dedup_replay(
            conn, _teardown_dedup_key(uid), recycle=queue.JobRecyclePolicy.FAILED_OR_CANCELED
        )
        if replay is not None:
            return job_envelope(replay, "system_id", uid)
        try:
            await check_external_boot_admission(
                conn, system.id, ExternalBootOperation.SYSTEM_TEARDOWN, project=system.project
            )
        except ExternalBootDenied as exc:
            return teardown_routing_failure(system_id, exc, ctx)
        prior = await queue.get_by_dedup_key(conn, _teardown_dedup_key(uid))
        job, changed = await queue.enqueue_with_status(
            conn,
            JobKind.TEARDOWN,
            TeardownPayload(system_id=str(uid)),
            job_authorizing(ctx, system.project),
            _teardown_dedup_key(uid),
            recycle=queue.JobRecyclePolicy.FAILED_OR_CANCELED,
        )
        # A recycle keeps the first enqueuer as `job.authorizing` (ADR-0447); audit the requester.
        if prior is not None and changed:
            await _audit_teardown_recycle(conn, ctx, system, job)
        envelope = job_envelope(job, "system_id", uid)
        if idempotency_key is not None:
            await record_envelope(
                conn,
                principal=ctx.principal,
                key=idempotency_key,
                project=system.project,
                kind=object_scoped_kind(_TEARDOWN_KIND, uid),
                envelope=envelope,
            )
        return envelope


async def _enqueue_preactivation_authority_teardown(
    conn: AsyncConnection,
    ctx: RequestContext,
    system: System,
    binding: AuthoritySystemBinding,
    system_id: str,
    idempotency_key: str | None,
) -> ToolResponse:
    """Enqueue and bind one activation-free teardown to immutable ownership."""
    try:
        # `job.authorizing` stays the first enqueuer's by design (ADR-0447); audit the requester.
        # A failed job, or one whose final attempt's lease lapsed, restarts unless an absence
        # receipt is pending (ADR-0620, #3617, #3627).
        job = await enqueue_preactivation_teardown(
            conn,
            system,
            binding,
            job_authorizing(ctx, system.project),
            recycle=queue.JobRecyclePolicy.FAILED_OR_LAPSED_EXHAUSTED,
            on_recycle=partial(_audit_teardown_recycle, conn, ctx, system),
        )
    except CategorizedError as exc:
        if exc.category is not ErrorCategory.CONFLICT:
            raise
        return ToolResponse.failure(
            system_id,
            ErrorCategory.CONFLICT,
            detail="an ordinary teardown job cannot be replayed for an authority-owned System",
            suggested_next_actions=["jobs.wait", "systems.get"],
            data={"reason": "ordinary_teardown_fenced_by_system_authority"},
        )
    envelope = job_envelope(job, "system_id", system.id)
    if idempotency_key is not None:
        await record_envelope(
            conn,
            principal=ctx.principal,
            key=idempotency_key,
            project=system.project,
            kind=object_scoped_kind(_TEARDOWN_KIND, system.id),
            envelope=envelope,
        )
    return envelope


async def _audit_teardown_recycle(
    conn: AsyncConnection, ctx: RequestContext, system: System, job: Job
) -> None:
    """Record who asked for a teardown recycle, in the recycle's transaction.

    A recycled job keeps the ``authorizing`` principal of whoever first enqueued it (ADR-0447, with
    ADR-0435 and ADR-0620), so the requester would otherwise leave no trace. The recycling caller
    audits its own invocation; the row is written only when the job was actually restarted.
    """
    await audit.record(
        conn,
        ctx,
        audit.AuditEvent(
            tool="systems.teardown",
            object_kind="systems",
            object_id=system.id,
            transition="teardown:recycled",
            args={"system_id": str(system.id), "job_id": str(job.id)},
            project=system.project,
        ),
    )


def _recycle_witness(system: System, job: Job) -> dict[str, object]:
    return {
        "allocation_id": str(system.allocation_id),
        "job_id": str(job.id),
        "recycled_at": job.created_at.astimezone(UTC)
        .replace(tzinfo=None)
        .isoformat(timespec="microseconds"),
        "marker": job.payload.get("external_boot_authority_v1"),
    }


async def _recycled_teardown_replay(
    conn: AsyncConnection, ctx: RequestContext, system: System, key: str
) -> ToolResponse | None:
    """Return the original envelope only while its recorded re-entry still owns this live job."""
    row = await (
        await conn.execute(
            """
        SELECT k.result->'envelope' FROM idempotency_keys AS k
        JOIN jobs AS j ON j.dedup_key = %s AND j.kind = 'teardown'
        JOIN LATERAL (
            SELECT x.id,x.run_id,x.plan_identity,x.state FROM external_boot_activations AS x
            WHERE x.system_id = %s ORDER BY x.created_at DESC,x.id DESC LIMIT 1
        ) AS activation ON true
        WHERE k.principal = %s AND k.key = %s AND k.project = %s AND k.kind = %s
          AND (j.state = 'queued' OR
               (j.state = 'running' AND j.lease_expires_at > clock_timestamp()))
          AND k.result #>> '{envelope,object_id}' = j.id::text
          AND k.result #>> '{envelope,data,system_id}' = j.payload->>'system_id'
          AND j.payload->>'system_id' = %s
          AND k.result->'teardown_reentry' = jsonb_build_object(
              'allocation_id', %s::uuid, 'job_id', j.id,
              'recycled_at',to_char(j.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US'),
              'marker',j.payload->'external_boot_authority_v1')
          AND activation.state = 'preparing'
          AND j.payload->'external_boot_authority_v1' @> jsonb_build_object(
              'purpose','teardown','operation','teardown','provider_kind','local-libvirt',
              'system_id',%s::uuid,'activation_id',activation.id,'run_id',activation.run_id,
              'plan_identity',activation.plan_identity)
          AND NOT EXISTS (
              SELECT 1 FROM external_boot_activation_settlements AS settlement
              WHERE settlement.activation_id=activation.id AND settlement.settled_at IS NOT NULL)
        """,
            (
                _teardown_dedup_key(system.id),
                system.id,
                ctx.principal,
                key,
                system.project,
                object_scoped_kind(_TEARDOWN_KIND, system.id),
                str(system.id),
                system.allocation_id,
                system.id,
            ),
        )
    ).fetchone()
    return ToolResponse.model_validate(row[0]) if row is not None else None


async def _key_names_job(
    conn: AsyncConnection, ctx: RequestContext, system_id: UUID, key: str, job_id: str | None
) -> bool:
    stored = await resolve_envelope_replay(
        conn, principal=ctx.principal, key=key, kind=object_scoped_kind(_TEARDOWN_KIND, system_id)
    )
    return stored is not None and stored.object_id == job_id
