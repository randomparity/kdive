"""`runs.install` and `runs.boot` MCP handlers."""

from __future__ import annotations

import hashlib
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.db.external_boot_activations import (
    ExternalBootActivationRepository,
    ExternalBootTeardownInProgress,
)
from kdive.db.idempotency import delete_run_step
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.capacity.state import (
    ExternalBootActivationState,
    ExternalBootReservationState,
    JobState,
    RunState,
)
from kdive.domain.capture import KDUMP_FAMILY
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_activation import ExternalBootActivation, ExternalBootReservation
from kdive.domain.lifecycle.records import Run
from kdive.domain.lifecycle.run_steps import RUN_STEP_RUNNING, RUN_STEP_SUCCEEDED
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import BootPayload, InstallPayload, RunPayload
from kdive.log import bind_context
from kdive.mcp.responses import JsonValue, ToolResponse
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import authorizing as job_authorizing
from kdive.mcp.tools._common import config_error as _config_error
from kdive.mcp.tools._common import external_boot_denial as _external_boot_denial
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools.lifecycle.runs.common import run_job_envelope
from kdive.mcp.tools.lifecycle.support._idempotency import dedup_replay, keyed_mutation
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, require_role
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from kdive.services.external_boot.payloads import build_external_boot_payload
from kdive.services.external_boot.plan import (
    construct_external_boot_plan,
    external_boot_root_arguments,
)
from kdive.services.external_boot.route_admission import admit_authority_route
from kdive.services.external_boot.routing import (
    authority_reservation_geometry,
)
from kdive.services.runs.build_catalog import resolve_build, resolve_build_expiry
from kdive.services.runs.guest_kernel import (
    GUEST_UNKNOWN,
    KernelRefusal,
    crash_refusal,
    guest_refusal,
    kernel_refusal,
)
from kdive.services.runs.steps import (
    build_baked_cmdline_extra,
    install_method_for,
    platform_owned_cmdline_token,
    step_progress,
    system_arch,
    system_required_cmdline,
)
from kdive.services.systems.root_provenance import read_root_spec

# A new request also restarts a canceled job (#3942). An external boot keeps the narrower policy,
# because its activation outlives the job.
_FRESH_ATTEMPT = queue.JobRecyclePolicy.TERMINAL_OR_CANCELED


def _crashkernel_error(run_id: str, crashkernel: str | None) -> ToolResponse | None:
    """Reject a malformed crashkernel reservation at the tool boundary (ADR-0300), else ``None``.

    Injection-safe, not range-validating: the token is opaque (a size or a multi-range), but a
    blank value, internal whitespace (which would inject an extra kernel token into the space-joined
    cmdline), a non-printable character (which would fail XML rendering of the domain
    ``<cmdline>``), or a leading ``crashkernel=`` prefix is rejected. Mirrors the ``InstallPayload``
    validator with per-reason codes for the synchronous tool response.
    """
    if crashkernel is None:
        return None
    stripped = crashkernel.strip()
    if not stripped:
        return _config_error(run_id, data={"reason": "crashkernel_blank"})
    if (
        stripped.split() != [stripped]
        or not stripped.isprintable()
        or stripped.lower().startswith("crashkernel=")
    ):
        return _config_error(run_id, data={"reason": "crashkernel_malformed"})
    return None


async def install_run(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    run_id: str,
    *,
    cmdline: str | None = None,
    crashkernel: str | None = None,
    resolver: ProviderResolver,
    idempotency_key: str | None = None,
) -> ToolResponse:
    """Admit an idempotent install for a built, SUCCEEDED Run.

    ``cmdline`` (ADR-0299, #988) is an optional boot-cmdline override applied against the
    already-built kernel: it **replaces** any build-time extra args (platform tokens are always
    preserved). ``crashkernel`` (ADR-0300, #989) is the optional kdump reservation size that tunes
    the platform ``crashkernel=<size>`` token (default 256M); it applies only to kdump-capture
    Systems. A value differing from the currently-installed one (either field) re-stages the boot
    without a rebuild; the same values are an idempotent no-op.
    """
    uid = _as_uuid(run_id)
    if uid is None:
        return _invalid_uuid_error("run_id", run_id)
    owned = platform_owned_cmdline_token(cmdline)
    if owned is not None:
        return _config_error(
            run_id, data={"reason": "cmdline_overrides_platform_args", "token": owned}
        )
    if cmdline is not None and not cmdline.strip():
        return _config_error(run_id, data={"reason": "cmdline_blank"})
    crashkernel_error = _crashkernel_error(run_id, crashkernel)
    if crashkernel_error is not None:
        return crashkernel_error
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            run = await RUNS.get(conn, uid)
            if run is None or run.project not in ctx.projects:
                return _config_error(run_id)
            require_role(ctx, run.project, Role.CONTRIBUTOR)
            if run.state is not RunState.SUCCEEDED:
                return _config_error(run_id, data={"current_status": run.state.value})
            if run.system_id is None:
                return _not_bound(run_id)
            try:
                binding = await resolver.binding_for_system(
                    conn, run.system_id, invocation=ProviderInvocation.synchronous()
                )
                # Before keyed replay, so a stored key cannot bypass a now-invalid route.
                authority_instance = await admit_authority_route(conn, run.system_id, binding)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(run_id, exc)
            # The method gate is on the crashkernel path only: an install without a reservation is
            # byte-unchanged (no System fetch, no binding call, no new failure surface, ADR-0300).
            if crashkernel is not None:
                gate = await _reject_crashkernel_off_kdump(conn, run, resolver)
                if gate is not None:
                    return gate
            return await keyed_mutation(
                conn,
                idempotency_key=idempotency_key,
                principal=ctx.principal,
                project=run.project,
                kind="runs.install",
                do_work=lambda: _restage_and_enqueue_install(
                    conn, ctx, run, cmdline, crashkernel, binding, authority_instance
                ),
            )


async def _reject_crashkernel_off_kdump(
    conn: AsyncConnection, run: Run, resolver: ProviderResolver
) -> ToolResponse | None:
    """Reject a crashkernel reservation on a non-kdump-family System, else ``None`` (ADR-0300).

    The kdump family is ``KDUMP`` and ``FADUMP`` (both reserve boot memory via ``crashkernel=``,
    ADR-0349); any other method rejects the reservation.

    Resolves the System's capture method (a cheap ``(kind, name)`` lookup plus in-process runtime
    construction — no libvirt round-trip). A resolution failure is mapped to ``configuration_error``
    rather than escaping as a 500. The install handler carries the same guard as a backstop for a
    hand-crafted payload or an accept-then-reprovision skew.
    """
    system_id = run.require_system_id()
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        return _config_error(str(run.id))
    try:
        binding = await resolver.binding_for_system(
            conn, system_id, invocation=ProviderInvocation.synchronous()
        )
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(str(run.id), exc)
    method = install_method_for(system, binding.runtime.profile_policy)
    if method not in KDUMP_FAMILY:
        return _config_error(
            str(run.id), data={"reason": "crashkernel_requires_kdump", "method": method.value}
        )
    return None


async def _in_flight_job(conn: AsyncConnection, run_id: UUID, step: str) -> Job | None:
    """The queued or running job for this step, if there is one.

    Deliberately narrow, and not the same question as "would a repeat return a prior job".
    ``runs.install`` uses this as an early return that short-circuits the whole re-stage path,
    so a *settled* job must not answer it: a ``succeeded`` install is a re-stage candidate, not
    something to poll. Broadening this disables re-staging.

    Whether the guard may be skipped is the other question, and :func:`_settled_replay` answers
    it — a call that re-enqueues nothing must not be refused just because an activation appeared.
    """
    prior = await queue.get_by_dedup_key(conn, f"{run_id}:{step}")
    if prior is None or prior.state not in {JobState.QUEUED, JobState.RUNNING}:
        return None
    return prior


async def _step_in_progress(conn: AsyncConnection, run_id: UUID, step: str) -> ToolResponse:
    """Refuse a call that cannot begin before the install or boot of the Run has ended."""
    job = await _in_flight_job(conn, run_id, step)
    data: dict[str, JsonValue] = {"reason": "step_in_progress", "step": step}
    if job is None:
        detail = (
            f"the {step} job of this Run has ended, but its call is still running or its result is "
            "not known yet; call again when data.recovery is gone from systems.get"
        )
        return ToolResponse.failure(
            str(run_id),
            ErrorCategory.CONFIGURATION_ERROR,
            detail=detail,
            suggested_next_actions=["systems.get"],
            data=data,
        )
    return ToolResponse.failure(
        str(run_id),
        ErrorCategory.CONFIGURATION_ERROR,
        detail=f"the {step} of this Run has not finished; wait for its job, then call again",
        suggested_next_actions=["jobs.wait"],
        data={**data, "job_id": str(job.id)},
    )


async def _settled_replay(
    conn: AsyncConnection, run_id: UUID, step: str, *, policy: queue.JobRecyclePolicy
) -> Job | None:
    """The job this call would return unchanged, given the policy its enqueue will use.

    Gates the external-boot guard at both step sites (ADR-0583): when this is not ``None`` the
    call commits nothing, so denying it would refuse work that was already admitted and enqueued
    while telling the agent something the System will not do.

    ``policy`` is passed rather than derived because the caller knows what the enqueue will
    actually see — a ``force`` boot and an install re-stage both delete the ``run_steps`` row
    first, which changes the policy from ``NEVER`` to one that recycles (#2117 review).
    """
    return await dedup_replay(conn, f"{run_id}:{step}", recycle=policy)


async def _restage_and_enqueue_install(
    conn: AsyncConnection,
    ctx: RequestContext,
    run: Run,
    cmdline: str | None,
    crashkernel: str | None,
    binding: ProviderBinding,
    authority_instance: str | None,
) -> ToolResponse:
    """Enqueue install under Investigation→Run locks, re-staging changed variants.

    The whole decision — read the step ledger, delete the settled ``install``/``boot`` rows on a
    re-stage, generation deadline check, and enqueue — runs inside one transaction taking the
    Investigation advisory lock before the Run lock. Concurrent install, completion, and reclaim
    operations therefore cannot interleave read→delete→enqueue or form a lock cycle
    (ADR-0299/0300/0531). The shared ledger-driven recycle (``_locked_enqueue``) carries the new
    cmdline + crashkernel into the recycled job.
    """
    # Omit → default 256M (recorded as ``None``): each install fully specifies its variant, so an
    # omitted reservation reverts to the platform default, like the cmdline's build-baked anchor.
    requested_crashkernel = crashkernel.strip() if crashkernel is not None else None
    # Fold both fields into the audit args so a re-stage to a new variant is not audited the same as
    # the prior install (the args_digest is one-way — this distinguishes the operations without
    # making the values reverse-readable). Omitted when the field was not supplied.
    audit_args = {"run_id": str(run.id)}
    if cmdline is not None:
        audit_args["cmdline"] = cmdline.strip()
    if crashkernel is not None:
        audit_args["crashkernel"] = crashkernel.strip()
    # SYSTEM leads the block: the total co-hold order is SYSTEM -> INVESTIGATION -> RUN
    # (locks.py), and peers already hold ALLOCATION -> SYSTEM. `install_run` returns
    # `_not_bound` for an unbound Run, so `run.system_id` is set by the time this runs.
    # `conn` has already read the Run, so this is a SAVEPOINT: every lock here releases at
    # end-of-request. Only the envelope render follows the block.
    #
    # `require_system_id()` raises rather than returning, and that raise is uncaught here — it is
    # unreachable because the reasoning that rules it out lives two frames up, in `install_run`'s
    # `_not_bound` early return, not at this call.
    system_id = run.require_system_id()
    async with (
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
        advisory_xact_lock(conn, LockScope.INVESTIGATION, run.investigation_id),
        advisory_xact_lock(conn, LockScope.RUN, run.id),
    ):
        locked_run = await RUNS.get(conn, run.id)
        if (
            locked_run is None
            or locked_run.investigation_id != run.investigation_id
            or locked_run.system_id != system_id
        ):
            return _config_error(str(run.id))
        try:
            if await admit_authority_route(conn, system_id, binding) != authority_instance:
                return _config_error(str(run.id), data={"reason": "authority_route_changed"})
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(str(run.id), exc)
        requested_cmdline = (
            cmdline.strip()
            if cmdline is not None
            else await build_baked_cmdline_extra(conn, locked_run.id)
        )
        progress = await step_progress(conn, run.id)
        refusal = await kernel_refusal(conn, run.id)
        for step, state in (("install", progress.install), ("boot", progress.boot)):
            if state == RUN_STEP_RUNNING:
                return await _step_in_progress(conn, run.id, step)
        prior = await _in_flight_job(conn, run.id, "install")
        if prior is not None:
            return run_job_envelope(prior, run.id)
        # The saved steps are not reused for another variant, or if the guest lost this kernel.
        repeat = (
            progress.installed_cmdline != requested_cmdline
            or progress.installed_crashkernel != requested_crashkernel
            or refusal not in (None, KernelRefusal.INSTALL_FIRST)
        )
        # A settled install that still counts re-enqueues nothing: no row is deleted, so
        # `_locked_enqueue` runs under the `NEVER` the present `run_steps` row selects and returns
        # the prior job as it stands. A repeat deletes the row below and recycles, which is fresh
        # work the matrix must decide — so only the unchanged case skips the guard.
        settled = (
            None
            if repeat
            else await _settled_replay(
                conn, run.id, "install", policy=await _step_recycle(conn, run.id, "install")
            )
        )
        # After the replay returns, so a poll of an install admitted and enqueued before the
        # activation appeared still gets its own job back; only a fresh enqueue is guarded.
        if settled is None:
            try:
                await check_external_boot_admission(
                    conn,
                    system_id,
                    ExternalBootOperation.RUN_INSTALL,
                    project=run.project,
                    run_id=run.id,
                )
            except ExternalBootDenied as exc:
                return _external_boot_denial(str(run.id), exc, ctx)
            # The job would fail, and with it the Run, which could then not be installed again.
            system = await SYSTEMS.get(conn, system_id)
            if system is not None:
                no_guest = guest_refusal(system.state)
                if no_guest is None and authority_instance is None:
                    no_guest = crash_refusal(system.state)
                if no_guest is not None:
                    return _kernel_refusal(str(run.id), no_guest)
        if refusal in GUEST_UNKNOWN:
            return _kernel_refusal(str(run.id), refusal)
        root_spec = None
        if settled is None and authority_instance is not None:
            try:
                root_spec = await read_root_spec(conn, system_id)
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(str(run.id), exc)
            if root_spec is None:
                return _config_error(
                    str(run.id),
                    detail=(
                        "external-boot install requires immutable root provenance; re-stage the "
                        "System root image"
                    ),
                    data={"reason": "root_provenance_missing"},
                )
        if progress.install != RUN_STEP_SUCCEEDED or repeat:
            build_error = await _reusable_build_install_error(conn, locked_run)
            if build_error is not None:
                return build_error
        if progress.install == RUN_STEP_SUCCEEDED and repeat:
            if await _in_flight_job(conn, run.id, "boot") is not None:
                return await _step_in_progress(conn, run.id, "boot")
            await _drop_steps(conn, ctx, run)
        # The install envelope carries no ``replayed`` marker (boot-only, #1063); discard it.
        job, _ = await _locked_enqueue(
            conn,
            ctx,
            locked_run,
            JobKind.INSTALL,
            "install",
            "runs.install",
            InstallPayload(
                run_id=str(run.id),
                cmdline=cmdline,
                crashkernel=crashkernel,
                authority_instance=authority_instance,
                root_spec=root_spec,
            ),
            audit_args,
        )
    return run_job_envelope(job, run.id)


async def _drop_steps(conn: AsyncConnection, ctx: RequestContext, run: Run) -> None:
    """Delete the saved install and boot steps, which the next install replaces.

    Console logs and other evidence of the old boot are artifacts of the Run and stay.
    """
    await delete_run_step(conn, run.id, "install")
    await delete_run_step(conn, run.id, "boot")
    await audit.record(
        conn,
        ctx,
        audit.AuditEvent(
            tool="runs.install",
            object_kind="runs",
            object_id=run.id,
            transition="steps_dropped",
            args={"run_id": str(run.id)},
            project=run.project,
        ),
    )


async def _reusable_build_install_error(conn: AsyncConnection, run: Run) -> ToolResponse | None:
    """Fence a new artifact-consuming install at its generation deadline (ADR-0531)."""
    if run.build_ref is None:
        return None
    build = await resolve_build(conn, run.investigation_id, run.build_ref)
    if build is None or build.state != "active":
        expires_at = await resolve_build_expiry(
            conn,
            run_id=run.id,
            investigation_id=run.investigation_id,
            build_ref=run.build_ref,
        )
        server_time = await _database_time(conn)
        if expires_at is not None and expires_at <= server_time:
            return _expired_build_response(run, expires_at, server_time)
        return ToolResponse.failure(
            str(run.id),
            ErrorCategory.CONFIGURATION_ERROR,
            suggested_next_actions=["runs.create"],
            data={"reason": "build_ref_not_found"},
        )
    server_time = await _database_time(conn)
    if build.expires_at <= server_time:
        return _expired_build_response(run, build.expires_at, server_time)
    return None


async def _database_time(conn: AsyncConnection) -> datetime:
    row = await (await conn.execute("SELECT clock_timestamp()")).fetchone()
    if row is None:
        raise RuntimeError("SELECT clock_timestamp() returned no row")
    return row[0]


def _expired_build_response(run: Run, expires_at: datetime, server_time: datetime) -> ToolResponse:
    return ToolResponse.failure(
        str(run.id),
        ErrorCategory.CONFIGURATION_ERROR,
        suggested_next_actions=["runs.create"],
        data={
            "reason": "build_ref_expired",
            "expires_at": expires_at.isoformat(),
            "server_time": server_time.isoformat(),
        },
    )


async def boot_run(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    run_id: str,
    *,
    force: bool = False,
    idempotency_key: str | None = None,
    resolver: ProviderResolver | None = None,
) -> ToolResponse:
    """Admit an idempotent boot for a built, installed Run.

    Absent ``force``, a repeat call on an already-booted Run returns the prior job unchanged
    (``data.replayed=true``) and does not re-boot. ``force`` recycles the settled ``boot`` step
    so a fresh boot of the same installed variant runs without a re-stage (#1063). A ``force``
    call that reuses a prior ``idempotency_key`` replays the stored envelope — pass a distinct
    or no key to actually re-boot.
    """
    uid = _as_uuid(run_id)
    if uid is None:
        return _invalid_uuid_error("run_id", run_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            run = await RUNS.get(conn, uid)
            if run is None or run.project not in ctx.projects:
                return _config_error(run_id)
            require_role(ctx, run.project, Role.CONTRIBUTOR)
            if run.state is not RunState.SUCCEEDED:
                return _config_error(run_id, data={"current_status": run.state.value})
            if run.system_id is None:
                return _not_bound(run_id)
            if not await _has_succeeded_step(conn, uid, "install"):
                refusal = await kernel_refusal(conn, uid, ends_process=True)
                return _kernel_refusal(run_id, refusal or KernelRefusal.INSTALL_FIRST)
            if resolver is not None:
                try:
                    binding = await resolver.binding_for_system(
                        conn, run.system_id, invocation=ProviderInvocation.synchronous()
                    )
                    authority_instance = await admit_authority_route(conn, run.system_id, binding)
                except CategorizedError as exc:
                    return ToolResponse.failure_from_error(run_id, exc)
                if authority_instance is not None:
                    return await keyed_mutation(
                        conn,
                        idempotency_key=idempotency_key,
                        principal=ctx.principal,
                        project=run.project,
                        kind="runs.boot",
                        do_work=lambda: _enqueue_external_boot(
                            conn, ctx, run, authority_instance, resolver, force=force
                        ),
                    )
            return await keyed_mutation(
                conn,
                idempotency_key=idempotency_key,
                principal=ctx.principal,
                project=run.project,
                kind="runs.boot",
                do_work=lambda: _enqueue_step(
                    conn,
                    ctx,
                    run,
                    JobKind.BOOT,
                    "boot",
                    "runs.boot",
                    payload=BootPayload(run_id=str(run.id)),
                    force=force,
                ),
            )


async def _enqueue_external_boot(
    conn: AsyncConnection,
    ctx: RequestContext,
    run: Run,
    authority_instance: str,
    resolver: ProviderResolver,
    *,
    force: bool,
) -> ToolResponse:
    system_id = run.require_system_id()
    async with (
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
        advisory_xact_lock(conn, LockScope.RUN, run.id),
    ):
        locked_run = await RUNS.get(conn, run.id)
        if locked_run is None or locked_run.system_id != system_id:
            return _config_error(str(run.id), data={"reason": "run_binding_changed"})
        binding = await resolver.binding_for_system(
            conn, system_id, invocation=ProviderInvocation.synchronous()
        )
        try:
            if await admit_authority_route(conn, system_id, binding) != authority_instance:
                return _config_error(str(run.id), data={"reason": "authority_route_changed"})
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(str(run.id), exc)
        policy = (
            queue.JobRecyclePolicy.TERMINAL
            if force
            else await _step_recycle(conn, run.id, "boot", fresh=queue.JobRecyclePolicy.TERMINAL)
        )
        replay = await _settled_replay(conn, run.id, "boot", policy=policy)
        if replay is not None:
            return run_job_envelope(replay, run.id, replayed=True)
        if locked_run.state is not RunState.SUCCEEDED:
            return _config_error(str(run.id), data={"current_status": locked_run.state.value})
        if not await _has_succeeded_step(conn, locked_run.id, "install"):
            return _kernel_refusal(str(run.id), KernelRefusal.INSTALL_FIRST)
        try:
            await check_external_boot_admission(
                conn,
                system_id,
                ExternalBootOperation.RUN_BOOT,
                project=locked_run.project,
                run_id=locked_run.id,
            )
        except ExternalBootDenied as exc:
            return _external_boot_denial(str(run.id), exc, ctx)
        if force:
            progress = await step_progress(conn, run.id)
            if progress.boot == RUN_STEP_RUNNING:
                return await _step_in_progress(conn, run.id, "boot")
        return await _enqueue_external_boot_locked(
            conn, ctx, locked_run, binding, authority_instance, resolver, force=force
        )


async def _enqueue_external_boot_locked(
    conn: AsyncConnection,
    ctx: RequestContext,
    run: Run,
    binding: ProviderBinding,
    authority_instance: str,
    resolver: ProviderResolver,
    *,
    force: bool,
) -> ToolResponse:
    system_id = run.require_system_id()
    system = await SYSTEMS.get(conn, system_id)
    root = await read_root_spec(conn, system_id)
    build = (
        None
        if run.build_ref is None
        else await resolve_build(conn, run.investigation_id, run.build_ref)
    )
    if root is None or build is None or system is None:
        return _config_error(str(run.id), data={"reason": "external_boot_provenance_missing"})
    progress = await step_progress(conn, run.id)
    method = install_method_for(system, binding.runtime.profile_policy)
    try:
        root_arguments = external_boot_root_arguments(
            build, root, binding.runtime.platform_root_cmdline
        )
    except CategorizedError as exc:
        return _config_error(
            str(run.id), detail=str(exc), data={"reason": str(exc.details["reason"])}
        )
    platform = tuple(
        system_required_cmdline(
            method,
            " ".join(root_arguments),
            arch=system_arch(system),
            crashkernel=progress.installed_crashkernel,
        ).split()
    )
    plan = construct_external_boot_plan(
        build=build,
        system_id=system_id,
        run_id=run.id,
        root=root,
        platform_arguments=platform,
        debug_cmdline=progress.installed_cmdline,
    )
    geometry = authority_reservation_geometry(binding)
    seed = f"{system_id}/{run.id}/{plan.identity}"
    activation_id = uuid5(NAMESPACE_URL, f"kdive/external-boot/activation/{seed}")
    owner_id = uuid5(NAMESPACE_URL, f"kdive/external-boot/owner/{seed}")
    now = await _database_time(conn)
    activation = ExternalBootActivation(
        id=activation_id,
        system_id=system_id,
        run_id=run.id,
        plan_identity=plan.identity,
        operation_owner_id=owner_id,
        authority_generation=1,
        state=ExternalBootActivationState.PREPARING,
        created_at=now,
        updated_at=now,
    )
    owner_key = "external-boot/" + hashlib.sha256(seed.encode()).hexdigest()
    reservation = ExternalBootReservation(
        activation_id=activation_id,
        store_identity=geometry.store_identity,
        owner_key=owner_key,
        reserved_bytes=geometry.reserve_bytes,
        state=ExternalBootReservationState.PENDING,
        created_at=now,
        updated_at=now,
    )
    try:
        persisted = await ExternalBootActivationRepository().create(conn, activation, reservation)
    except ExternalBootTeardownInProgress:
        return ToolResponse.failure(
            str(run.id),
            ErrorCategory.CONFLICT,
            detail="System teardown is already in progress",
            suggested_next_actions=["systems.get"],
            data={"reason": "external_boot_teardown_in_progress"},
        )
    if persisted.state is not ExternalBootActivationState.PREPARING:
        return ToolResponse.failure(
            str(run.id),
            ErrorCategory.CONFIGURATION_ERROR,
            detail="the terminal external-boot activation cannot be reused",
            suggested_next_actions=["runs.create"],
            data={"reason": "external_boot_activation_not_reusable"},
        )
    kind, payload = await build_external_boot_payload(
        conn,
        activation_id=activation_id,
        purpose="activate",
        operation="activate",
        provider_kind=binding.kind.value,
        authority_instance=authority_instance,
        operation_identity=f"external-boot/{activation_id}/activate",
        resolver=resolver,
        preparation_plan=plan,
    )
    if not isinstance(payload, BootPayload):
        raise AssertionError("activate admission must construct a boot payload")
    if force and progress.boot == RUN_STEP_SUCCEEDED:
        await delete_run_step(conn, run.id, "boot")
    job, replayed = await _locked_enqueue(
        conn,
        ctx,
        run,
        kind,
        "boot",
        "runs.boot",
        payload,
        {"run_id": str(run.id)},
        fresh=queue.JobRecyclePolicy.TERMINAL,
    )
    return run_job_envelope(job, run.id, replayed=replayed)


def _not_bound(run_id: str) -> ToolResponse:
    """Reject install/boot of an unbound Run, pointing the agent at runs.bind (ADR-0169)."""
    return ToolResponse.failure(
        run_id,
        ErrorCategory.CONFIGURATION_ERROR,
        detail="run is not bound to a system",
        suggested_next_actions=["runs.bind"],
        data={"reason": "run_not_bound"},
    )


def _kernel_refusal(run_id: str, refusal: KernelRefusal) -> ToolResponse:
    """Reject a call because of the kernel in the guest, naming the next one (ADR-0404)."""
    return ToolResponse.failure(
        run_id,
        ErrorCategory.CONFIGURATION_ERROR,
        detail=refusal.detail,
        suggested_next_actions=refusal.next_actions,
        data={"reason": refusal.value},
    )


async def _has_succeeded_step(conn: AsyncConnection, run_id: UUID, step: str) -> bool:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT 1 FROM run_steps WHERE run_id = %s AND step = %s AND state = %s",
            (run_id, step, RUN_STEP_SUCCEEDED),
        )
        return await cur.fetchone() is not None


async def _has_step_row(conn: AsyncConnection, run_id: UUID, step: str) -> bool:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT 1 FROM run_steps WHERE run_id = %s AND step = %s", (run_id, step))
        return await cur.fetchone() is not None


async def _step_recycle(
    conn: AsyncConnection,
    run_id: UUID,
    step: str,
    *,
    fresh: queue.JobRecyclePolicy = _FRESH_ATTEMPT,
) -> queue.JobRecyclePolicy:
    """The recycle policy this step's enqueue uses — ledger-driven, per ADR-0299.

    One expression, read by :func:`_locked_enqueue` for ``queue.enqueue_with_status`` and
    :func:`_settled_replay` to ask what a repeat call would return under it. They must
    not drift: a probe narrower than the policy turns an idempotent replay into a refusal, which
    is what a hand-listed state set did here.
    """
    if await _has_step_row(conn, run_id, step):
        return queue.JobRecyclePolicy.NEVER
    return fresh


async def _locked_enqueue(
    conn: AsyncConnection,
    ctx: RequestContext,
    run: Run,
    kind: JobKind,
    step: str,
    tool: str,
    payload: RunPayload,
    audit_args: dict[str, str],
    *,
    fresh: queue.JobRecyclePolicy = _FRESH_ATTEMPT,
) -> tuple[Job, bool]:
    """Enqueue a step job + record its audit, assuming the caller holds the per-Run lock.

    The recycle decision is ledger-driven (ADR-0299): a terminal job is recycled iff the step's
    ``run_steps`` row is absent. A present ``succeeded`` row is an idempotent no-op (the existing
    job is returned); a failed or canceled step saved no row, so a retry recycles it; a re-stage
    (which deletes the row) likewise recycles, carrying the new payload.

    Returns the enqueued/returned :class:`Job` and ``replayed`` — ``True`` when admission
    returned a pre-existing job unchanged, ``False`` for a new insert or terminal recycle.
    The boot path surfaces this as ``data.replayed`` (#1063). Use the actual admission result:
    the ledger is written only when a job succeeds, so a queued job with no step row is still a
    replay on a repeat call.
    """
    dedup_key = f"{run.id}:{step}"
    policy = await _step_recycle(conn, run.id, step, fresh=fresh)
    job, admitted = await queue.enqueue_with_status(
        conn,
        kind,
        payload,
        job_authorizing(ctx, run.project),
        dedup_key,
        recycle=policy,
    )
    await audit.record(
        conn,
        ctx,
        audit.AuditEvent(
            tool=tool,
            object_kind="runs",
            object_id=run.id,
            transition=step,
            args=audit_args,
            project=run.project,
        ),
    )
    return job, not admitted


async def _enqueue_step(
    conn: AsyncConnection,
    ctx: RequestContext,
    run: Run,
    kind: JobKind,
    step: str,
    tool: str,
    *,
    payload: RunPayload,
    force: bool = False,
) -> ToolResponse:
    """Enqueue a boot step job under the per-Run lock (the install path re-stages separately).

    ``force`` recycles a settled ``succeeded`` boot step so a fresh boot of the same installed
    variant runs without a re-stage (#1063): it deletes the ``run_steps`` row so the shared
    ledger-driven recycle resets the terminal boot job to a fresh ``queued`` attempt. A ``running``
    boot is rejected (``step_in_progress``) rather than recycled mid-flight, mirroring the
    ``runs.install`` re-stage guard. The returned envelope carries ``data.replayed``: ``True`` when
    a pre-existing job was returned unchanged (no fresh boot enqueued), ``False`` for a fresh or
    recycled boot.
    """
    # SYSTEM leads the block (locks.py total order). `boot_run` returns `_not_bound` for an
    # unbound Run, so `run.system_id` is set by the time this runs. `conn` has already read the
    # Run, so this is a SAVEPOINT: the locks release at end-of-request, and only the envelope
    # render follows the block.
    #
    # `require_system_id()` raises rather than returning, and that raise is uncaught here — it is
    # unreachable because the reasoning that rules it out lives two frames up, in `boot_run`'s
    # `_not_bound` early return, not at this call.
    system_id = run.require_system_id()
    async with (
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
        advisory_xact_lock(conn, LockScope.RUN, run.id),
    ):
        # Behind the replay lookup, so a poll of a boot enqueued before the activation appeared
        # still gets its own job back from `_locked_enqueue`; only a fresh enqueue is guarded.
        # It stays ahead of the `force` re-stage, whose `delete_run_step` is a write.
        #
        # `force` deletes the `run_steps` row below, so the enqueue that follows runs under
        # `_FRESH_ATTEMPT` rather than what the present row selects — a forced re-boot of a settled
        # step really is fresh work and must be decided, while a forced call landing on a job
        # that is still queued re-enqueues nothing and must not be.
        boot_policy = _FRESH_ATTEMPT if force else await _step_recycle(conn, run.id, step)
        if await _settled_replay(conn, run.id, step, policy=boot_policy) is None:
            try:
                await check_external_boot_admission(
                    conn,
                    system_id,
                    ExternalBootOperation.RUN_BOOT,
                    project=run.project,
                    run_id=run.id,
                )
            except ExternalBootDenied as exc:
                return _external_boot_denial(str(run.id), exc, ctx)
        progress = await step_progress(conn, run.id)
        # Without `force`, a Run that is booted already gets its old job back and nothing is booted.
        boots = force or progress.boot != RUN_STEP_SUCCEEDED
        refusal = await kernel_refusal(conn, run.id, ends_process=boots)
        if refusal is KernelRefusal.UNFINISHED:
            prior = await _in_flight_job(conn, run.id, step)
            if prior is not None:  # it waits for that install, and then decides again
                return run_job_envelope(prior, run.id, replayed=True)
        system = await SYSTEMS.get(conn, system_id)
        if system is not None:
            refusal = crash_refusal(system.state) or refusal
        if refusal is not None:
            return _kernel_refusal(str(run.id), refusal)
        if progress.boot == RUN_STEP_RUNNING and (
            force or await _in_flight_job(conn, run.id, step) is None
        ):
            return await _step_in_progress(conn, run.id, step)
        if force and progress.boot == RUN_STEP_SUCCEEDED:
            await delete_run_step(conn, run.id, step)
        job, replayed = await _locked_enqueue(
            conn, ctx, run, kind, step, tool, payload, {"run_id": str(run.id)}
        )
    return run_job_envelope(job, run.id, replayed=replayed)
