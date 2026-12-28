"""Plain async handlers for the vmcore and postmortem MCP surface."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

import psycopg
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.vmcore_retention import (
    await_vmcore_io,
    require_vmcore_available,
    vmcore_retention_view,
)
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.capture import KDUMP_FAMILY, CaptureMethod, capture_methods_for_arch
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import CaptureVmcorePayload
from kdive.kernel_config.gate import crash_capture_refusal
from kdive.log import bind_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools._common import ConfigErrorReason, job_envelope
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import authorizing as job_authorizing
from kdive.mcp.tools._common import capability_unsupported as _capability_unsupported
from kdive.mcp.tools._common import config_error as _config_error
from kdive.mcp.tools._common import config_error_reason as _config_error_reason
from kdive.mcp.tools._common import external_boot_denial as _external_boot_denial
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools._common import kdump_capability_refusal as _kdump_capability_refusal
from kdive.mcp.tools.lifecycle.support._idempotency import dedup_replay, keyed_mutation
from kdive.mcp.tools.lifecycle.support._runtime_resolution import with_runtime_for_run
from kdive.mcp.tools.lifecycle.vmcore._vmcore_kdump_gate import refusing_kdump_capability
from kdive.mcp.tools.lifecycle.vmcore._vmcore_targets import (
    resolve_run_vmcore_target,
    vmcore_target_failure,
)
from kdive.mcp.tools.lifecycle.vmcore.view import (
    console_crash_redirect,
    postmortem_success_response,
)
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.ports.retrieve import CrashPostmortem
from kdive.security import audit
from kdive.security.artifacts.crash_commands import validate_crash_commands
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, require_role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from kdive.services.runs.steps import system_arch

# The standard first-pass crash(8) batch `postmortem.crash` runs when the caller omits
# `commands` — the panic reason and the faulting context, and nothing else.
DEFAULT_CRASH_COMMANDS: tuple[str, ...] = ("log", "bt")

# Idempotency-store kind for vmcore.fetch (the registered tool name); ADR-0193.
_VMCORE_FETCH_KIND = "vmcore.fetch"
_RESTART = queue.JobRecyclePolicy.FAILED_OR_CANCELED

# The core-producing methods valid for vmcore.fetch (excludes console/gdbstub). fadump produces a
# core through the shared kdump retrieve path (ADR-0349).
VMCORE_METHODS: frozenset[CaptureMethod] = frozenset(
    {CaptureMethod.HOST_DUMP, CaptureMethod.KDUMP, CaptureMethod.FADUMP}
)


@dataclass(frozen=True, slots=True)
class VmcoreHandlers:
    """vmcore/postmortem MCP handlers with provider seams bound at construction."""

    resolver: ProviderResolver
    secret_registry: SecretRegistry

    async def fetch_vmcore(
        self,
        pool: AsyncConnectionPool,
        ctx: RequestContext,
        *,
        run_id: str,
        method: CaptureMethod | str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolResponse:
        return await with_runtime_for_run(
            pool,
            self.resolver,
            ctx,
            run_id,
            lambda runtime: _fetch_vmcore(
                pool,
                ctx,
                run_id=run_id,
                method=method,
                runtime=runtime,
                idempotency_key=idempotency_key,
            ),
            required_role=Role.CONTRIBUTOR,
        )

    async def postmortem_crash(
        self,
        pool: AsyncConnectionPool,
        ctx: RequestContext,
        *,
        run_id: str,
        commands: list[str] | None = None,
    ) -> ToolResponse:
        """Run ``commands`` over the Run's core, or ``DEFAULT_CRASH_COMMANDS`` when omitted."""
        batch = list(DEFAULT_CRASH_COMMANDS) if commands is None else commands
        return await self._with_postmortem_crash_port(
            pool,
            ctx,
            run_id,
            lambda crash, secret_registry: _postmortem_crash(
                pool,
                ctx,
                run_id=run_id,
                commands=batch,
                crash=crash,
                secret_registry=secret_registry,
            ),
        )

    async def _with_postmortem_crash_port(
        self,
        pool: AsyncConnectionPool,
        ctx: RequestContext,
        run_id: str,
        invoke_postmortem: Callable[[CrashPostmortem, SecretRegistry], Awaitable[ToolResponse]],
    ) -> ToolResponse:
        return await with_runtime_for_run(
            pool,
            self.resolver,
            ctx,
            run_id,
            lambda runtime: invoke_postmortem(runtime.crash_postmortem, self.secret_registry),
            required_role=Role.CONTRIBUTOR,
        )


def _method_values(methods: frozenset[CaptureMethod]) -> list[str]:
    """Capture methods as sorted tokens for an error's ``supported``/``accepted_values`` set."""
    return sorted(m.value for m in methods)


def _resolve_capture_method(
    object_id: str,
    method: CaptureMethod | str | None,
    system: System,
    runtime: ProviderRuntime,
) -> CaptureMethod | ToolResponse:
    """Resolve the capture method to admit, or a typed rejection (ADR-0209).

    ``object_id`` is the Run id the envelope is keyed on (ADR-0244). An explicit method must parse,
    be core-producing (``VMCORE_METHODS``), and be advertised by the bound provider's descriptor
    (else ``capability_unsupported``). An omitted method resolves through the System profile's
    ``capture_method`` clamped to the core-producing set; if that yields no descriptor-supported
    core method the call needs an explicit ``method`` (``missing_required_field`` — the provider may
    support core methods, the caller omitted one). Both paths narrow the descriptor to the System's
    profile architecture (ADR-0757), so an x86_64 System never admits fadump.
    """
    if method is not None:
        try:
            explicit = method if isinstance(method, CaptureMethod) else CaptureMethod(method)
        except ValueError:
            return _config_error(
                object_id, data={"method": method, "reason": "unknown capture method"}
            )
        if explicit not in VMCORE_METHODS:
            return _config_error(
                object_id, data={"method": method, "reason": "method does not produce a vmcore"}
            )
        supported = runtime.support.capture_methods
        if explicit is CaptureMethod.FADUMP and explicit in supported:
            # Only fadump is architecture-gated, so other explicit methods skip the profile parse.
            try:
                supported = capture_methods_for_arch(supported, system_arch(system))
            except CategorizedError as exc:
                return ToolResponse.failure_from_error(object_id, exc)
        if explicit not in supported:
            return _capability_unsupported(
                object_id,
                capability=f"capture_method:{explicit.value}",
                provider=runtime.support.component_sources.provider,
                supported=_method_values(supported),
            )
        return explicit
    try:
        profile = ProvisioningProfile.parse(system.provisioning_profile)
        supported = capture_methods_for_arch(runtime.support.capture_methods, profile.arch)
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(object_id, exc)
    resolved = runtime.profile_policy.capture_method(profile)
    if resolved in VMCORE_METHODS and resolved in supported:
        return resolved
    return _config_error_reason(
        object_id,
        ConfigErrorReason.MISSING_REQUIRED_FIELD,
        accepted_values=_method_values(supported),
        detail=(
            "this System's profile resolves to no implicit core capture method; "
            "pass an explicit core-producing method"
        ),
    )


async def _fetch_vmcore(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    run_id: str,
    method: CaptureMethod | str | None = None,
    runtime: ProviderRuntime,
    idempotency_key: str | None = None,
) -> ToolResponse:
    """Admit a `capture_vmcore` job for a Run whose bound System is `crashed` (contributor).

    Run-addressed (ADR-0244): the core is owned by the crashing Run. The handler resolves the Run,
    derives its bound System, and applies the unchanged precondition — the System must be `CRASHED`.
    The capture method is admitted against the bound provider's ADR-0208 descriptor (ADR-0209): an
    explicit method the provider does not support is rejected with ``capability_unsupported``; an
    omitted method resolves through the System profile's ``ProfilePolicy.capture_method`` clamped to
    the core-producing set, and a profile yielding no implicit core method requires an explicit
    ``method``. No job row is created on any rejection.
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
            try:
                await require_vmcore_available(conn, uid)
            except CategorizedError as exc:
                return vmcore_target_failure(run_id, exc)
            if run.system_id is None:
                return _config_error(
                    run_id,
                    detail="run is not bound to a system; cannot capture a vmcore",
                    data={"reason": "run_unbound"},
                )
            system = await SYSTEMS.get(conn, run.system_id)
            if system is None:
                return _config_error(run_id)
            if system.state is not SystemState.CRASHED:
                return _config_error(
                    run_id,
                    detail=(
                        "system must be in CRASHED state to capture a vmcore; current state = "
                        f"{system.state.value}"
                    ),
                    data={"current_status": system.state.value},
                )

            resolved = _resolve_capture_method(run_id, method, system, runtime)
            if isinstance(resolved, ToolResponse):
                return resolved
            capture_method = resolved

            if capture_method in KDUMP_FAMILY:
                # Kernel-config gate (ADR-0318): a kdump/fadump vmcore is produced by the guest
                # kernel, so it needs the crash_capture symbols (ADR-0349 shares the gate; it stays
                # kdump-symbol-only — the fadump-active runtime signal, not a static config check,
                # distinguishes fadump from a silent kdump fallback). host_dump is host-side (QEMU)
                # and never gates. crash_capture_refusal fails open (None) on no upload / error.
                # `arch` comes off the System already loaded above, and scopes the clauses that
                # only exist on one arch (FW_CFG_SYSFS, #1875).
                try:
                    arch = system_arch(system)
                except CategorizedError as exc:
                    # An explicit `method` short-circuits _resolve_capture_method before it parses
                    # the profile, so this is the first parse on that path - and an unparsable
                    # profile must stay the typed configuration_error the implicit path already
                    # returns, never a 500 escaping the handler.
                    return ToolResponse.failure_from_error(run_id, exc)
                try:
                    refusal = await crash_capture_refusal(conn, uid, arch=arch)
                except CategorizedError as exc:
                    return ToolResponse.failure_from_error(run_id, exc)
                if refusal is not None:
                    return _config_error(
                        run_id,
                        detail="uploaded kernel config lacks symbols required for a kdump vmcore",
                        data=refusal,
                    )
                # Image-capability gate (ADR-0361): the booted rootfs image's own makedumpfile
                # must be new enough for the kernel (or ship kdump tooling at all). Refuses only a
                # confident negative (incapable/not_applicable); every uncertainty fails open.
                capability = await refusing_kdump_capability(conn, system)
                if capability is not None:
                    return _kdump_capability_refusal(run_id, capability=capability)

            dedup_key = f"{uid}:capture_vmcore:{capture_method.value}"

            async def _enqueue() -> ToolResponse:
                # Inside the closure, so `keyed_mutation`'s replay lookup runs first and only a
                # fresh enqueue is guarded: an activation must not un-idempotent a retry.
                #
                # That covers the keyed path only. `idempotency_key` is optional on this tool and
                # `keyed_mutation` calls `do_work()` straight through when it is `None`, so the
                # unkeyed — default — path has no envelope replay at all. Its replay is the fixed
                # dedup key below, which `queue.enqueue` returns unchanged, so the same rule needs
                # its own probe here. A succeeded or unfinished job replays. A failed or canceled
                # one is restarted (#3943): the System is still crashed, and the admission below
                # refuses while its call may still be running.
                #
                # Which control tools need this varies, and the difference is load-bearing:
                # `control.power`, `control.diagnostic_sysrq` and `control.capture_traffic` mix a
                # `uuid4()` into their unkeyed dedup suffix, so an unkeyed call there is always
                # genuinely fresh work and needs no probe. `control.force_crash` and
                # `control.watch_for_crash` use stable keys with no suffix and do need one.
                #
                # Unconditional, and against the exact key the enqueue uses. `dedup_key` here
                # does not vary with `idempotency_key`, so a fresh key never makes a second job.
                # The state of the prior row alone decides, and denying a replay would be the
                # same divergence as denying an unkeyed repeat (#2117 review).
                replay = await dedup_replay(conn, dedup_key, recycle=_RESTART)
                if replay is not None:
                    return job_envelope(replay, "run_id", uid)
                try:
                    await check_external_boot_admission(
                        conn,
                        system.id,
                        ExternalBootOperation.CAPTURE_VMCORE,
                        project=run.project,
                        run_id=uid,
                    )
                except ExternalBootDenied as exc:
                    return _external_boot_denial(run_id, exc, ctx)
                job = await queue.enqueue(
                    conn,
                    JobKind.CAPTURE_VMCORE,
                    CaptureVmcorePayload(run_id=str(uid), method=capture_method),
                    job_authorizing(ctx, run.project),
                    dedup_key,
                    recycle=_RESTART,
                )
                # A job that starts again keeps its first requester, so record this one.
                await audit.record(
                    conn,
                    ctx,
                    audit.AuditEvent(
                        tool=_VMCORE_FETCH_KIND,
                        object_kind="runs",
                        object_id=uid,
                        transition=f"capture_vmcore:queued:{capture_method.value}",
                        args={"run_id": str(uid), "job_id": str(job.id)},
                        project=run.project,
                    ),
                )
                return job_envelope(job, "run_id", uid)

            # SAVEPOINT, not a top-level transaction: `conn` already read the Run and System
            # above, so this block defers to the request's own commit and holds the SYSTEM lock
            # until then. Nothing follows it in this handler, so the lock never spans later work.
            async with (
                conn.transaction(),
                advisory_xact_lock(conn, LockScope.SYSTEM, system.id),
                advisory_xact_lock(conn, LockScope.RUN, uid),
            ):
                try:
                    await require_vmcore_available(conn, uid)
                except CategorizedError as exc:
                    return vmcore_target_failure(run_id, exc)
                return await keyed_mutation(
                    conn,
                    idempotency_key=idempotency_key,
                    principal=ctx.principal,
                    project=run.project,
                    kind=_VMCORE_FETCH_KIND,
                    do_work=_enqueue,
                )


async def _postmortem_crash(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    run_id: str,
    commands: list[str],
    crash: CrashPostmortem,
    secret_registry: SecretRegistry,
) -> ToolResponse:
    """Run the crash command batch over the viewer-authorized Run's captured core."""
    with bind_context(principal=ctx.principal):
        rejection = validate_crash_commands(commands)
        if rejection is not None:
            return _config_error(
                run_id,
                detail=f"crash command rejected: {rejection}",
                data={"reason": rejection},
            )
        try:
            async with pool.connection() as conn, conn.transaction():
                uid = _as_uuid(run_id)
                if uid is None:
                    return _config_error(run_id)
                await resolve_run_vmcore_target(conn, ctx, run_id)
                async with advisory_xact_lock(conn, LockScope.RUN, uid):
                    resolved = await resolve_run_vmcore_target(conn, ctx, run_id)
                    output = await await_vmcore_io(
                        conn,
                        partial(
                            crash.run_crash_postmortem,
                            vmcore_ref=resolved.vmcore_ref,
                            vmcore_version_id=resolved.vmcore_version_id,
                            debuginfo_ref=resolved.debuginfo_ref,
                            debuginfo_version_id=resolved.debuginfo_version_id,
                            expected_build_id=resolved.build_id,
                            commands=commands,
                        ),
                    )
                    retention = await vmcore_retention_view(conn, uid)
                    response = postmortem_success_response(
                        run_id,
                        transcript=output.transcript,
                        truncated=output.truncated,
                        secret_registry=secret_registry,
                    )
                    response.data["vmcore_retention"] = retention
            return response
        except CategorizedError as exc:
            redirect = console_crash_redirect(run_id, exc)
            return redirect if redirect is not None else vmcore_target_failure(run_id, exc)
        except psycopg.Error:
            return ToolResponse.failure_from_error(
                run_id,
                CategorizedError(
                    "vmcore analysis lost database authority; retry the read",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                ),
            )
