"""Worker install handler for the `runs.*` plane."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.build_artifacts.limits import MAX_LEGACY_INSTALL_MODULE_BYTES
from kdive.db.idempotency import claim_run_step, complete_run_step
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.capture import KDUMP_FAMILY, CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import RootSpecV1
from kdive.domain.lifecycle.records import Run, System
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.handlers.runs.common import abandon_run_step_best_effort
from kdive.jobs.payloads import InstallPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.kernel_config.gate import crash_capture_refusal
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.ports.lifecycle import Installer, InstallRequest
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.services.effects import require_free
from kdive.services.external_boot.routing import require_worker_authority_route
from kdive.services.runs.build_catalog import resolve_build
from kdive.services.runs.build_use import acquire_build_use, release_build_use
from kdive.services.runs.steps import (
    cmdline_for,
    existing_build_result,
    install_method_for,
    system_arch,
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _InstallPayloadContext:
    run_id: UUID
    override: str | None
    crashkernel: str | None
    authority_instance: str | None
    root_spec: RootSpecV1 | None


@dataclass(frozen=True, slots=True)
class _InstallPlan:
    run: Run
    installer: Installer
    request: InstallRequest
    applied_extra: str | None
    crashkernel: str | None
    staging_only: bool = False


@dataclass(frozen=True, slots=True)
class _SettledTask:
    cancelled: bool
    error: BaseException | None = None


async def install_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    incarnation_credential: SecretStr,
) -> str | None:
    """Stage the built kernel for direct-kernel boot, recording the `install` step.

    Accepts only ``JobKind.INSTALL`` payloads. The retired ``build_install_boot`` composite no
    longer has a registered worker handler, so compatibility decoding stays out of this boundary.
    """
    payload = _install_payload_context(job)
    plan = await _resolve_install_plan(conn, payload, resolver, invocation=invocation_from_job(job))
    job_ctx = job_context_from_job(job, plan.run.project)
    claimed = await _execute_install_plan(
        conn,
        plan,
        job_id=job.id,
        attempt=job.attempt,
        incarnation_credential=incarnation_credential,
    )
    if not claimed:
        return str(payload.run_id)
    await _complete_install_step(conn, job_ctx, plan)
    return str(payload.run_id)


async def _execute_install_plan(
    conn: AsyncConnection,
    plan: _InstallPlan,
    *,
    job_id: UUID,
    attempt: int,
    incarnation_credential: SecretStr,
) -> bool:
    if plan.staging_only:
        return (await claim_run_step(conn, plan.run.id, "install")).claimed
    return await _run_install_step(
        conn,
        plan.run.id,
        plan.installer,
        plan.request,
        job_id=job_id,
        attempt=attempt,
        incarnation_credential=incarnation_credential,
    )


def _install_payload_context(job: Job) -> _InstallPayloadContext:
    install_payload = load_payload(job, InstallPayload)
    return _InstallPayloadContext(
        run_id=UUID(install_payload.run_id),
        override=install_payload.cmdline,
        crashkernel=install_payload.crashkernel,
        authority_instance=install_payload.authority_instance,
        root_spec=install_payload.root_spec,
    )


async def _resolve_install_plan(
    conn: AsyncConnection,
    payload: _InstallPayloadContext,
    resolver: ProviderResolver,
    *,
    invocation: ProviderInvocation,
) -> _InstallPlan:
    run_id = payload.run_id
    run = await RUNS.get(conn, run_id)
    if run is None:
        raise CategorizedError(
            "install target run is gone or unbuilt (no kernel_ref)",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"run_id": str(run_id)},
        )
    kernel_ref = run.kernel_ref
    if kernel_ref is None:
        raise CategorizedError(
            "install target run is gone or unbuilt (no kernel_ref)",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"run_id": str(run_id)},
        )
    system_id = run.require_system_id()
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            "install target system is gone",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"run_id": str(run_id), "system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    binding = await resolver.binding_for_system(conn, system_id, invocation=invocation)
    set_provider_kind(binding.kind.value)
    runtime = binding.runtime
    root_cmdline = runtime.platform_root_cmdline
    staging_only = payload.authority_instance is not None
    if staging_only:
        require_worker_authority_route(binding, payload.authority_instance)
        if payload.root_spec is None:
            raise CategorizedError(
                "authority-marked install lacks its server-validated root snapshot; call "
                "runs.install again to re-enqueue the failed job",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "authority_install_root_snapshot_missing"},
            )
        root_cmdline = " ".join(payload.root_spec.arguments)
    method = install_method_for(system, runtime.profile_policy)
    await _validate_crashkernel(conn, run_id, method, payload.crashkernel, arch=system_arch(system))
    return await _build_install_plan(
        conn,
        run,
        system,
        runtime.installer,
        method,
        provider_kind=binding.kind,
        kernel_ref=kernel_ref,
        root_cmdline=root_cmdline,
        payload=payload,
        staging_only=staging_only,
    )


async def _validate_crashkernel(
    conn: AsyncConnection,
    run_id: UUID,
    method: CaptureMethod,
    crashkernel: str | None,
    *,
    arch: str,
) -> None:
    if crashkernel is None:
        return
    if method not in KDUMP_FAMILY:
        # Backstop for the tool-boundary gate (ADR-0300): a crashkernel reservation is a
        # kdump-family token (KDUMP/FADUMP, ADR-0349). Fail loudly rather than compose a cmdline
        # that silently drops it — this covers a hand-crafted payload or an accept-then-reprovision
        # skew after the boundary accepted it.
        raise CategorizedError(
            "crashkernel reservation requires a kdump-capture system",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "crashkernel_requires_kdump", "method": method.value},
        )
    # Kernel-config gate (ADR-0318): a crashkernel reservation is useless if the uploaded
    # kernel cannot kdump. Refuse loudly rather than reserve memory for a dump that can never
    # happen; the helper fails open (None) on no upload / read error / degenerate config.
    # `arch` is the System's provisioning-profile arch, which scopes the clauses that only
    # exist on one of them (FW_CFG_SYSFS, #1875).
    refusal = await crash_capture_refusal(conn, run_id, arch=arch)
    if refusal is not None:
        raise CategorizedError(
            "uploaded kernel config lacks symbols required for kdump crash capture",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details=dict(refusal),
        )


async def _build_install_plan(
    conn: AsyncConnection,
    run: Run,
    system: System,
    installer: Installer,
    method: CaptureMethod,
    *,
    provider_kind: ResourceKind,
    kernel_ref: str,
    root_cmdline: str | None,
    payload: _InstallPayloadContext,
    staging_only: bool = False,
) -> _InstallPlan:
    run_id = payload.run_id
    # One read of the build step result feeds the cmdline, initrd, and debuginfo below.
    build_result = await existing_build_result(conn, run_id)
    build_extra = build_result.cmdline if build_result is not None else None
    # The applied client extra (ADR-0299): the install override when supplied, else the build-baked
    # extra. Both are already-normalized (payload/build validators strip), so re-stage's equality
    # check against this recorded value is exact. Passing it as the override composes the boot
    # cmdline without cmdline_for re-reading the build result.
    applied_extra = payload.override if payload.override is not None else build_extra
    cmdline = await cmdline_for(
        conn,
        run,
        method,
        root_cmdline=root_cmdline,
        arch=system_arch(system),
        override=applied_extra,
        crashkernel=payload.crashkernel,
    )
    _log.info("install: run %s resolved cmdline %r (method %s)", run_id, cmdline, method.value)
    initrd_ref = build_result.initrd_ref if build_result is not None else None
    debuginfo_ref = build_result.debuginfo_ref if build_result is not None else None
    if (
        not staging_only
        and provider_kind is ResourceKind.LOCAL_LIBVIRT
        and (method in KDUMP_FAMILY or debuginfo_ref is not None)
        and run.build_ref is not None
    ):
        build = await resolve_build(conn, run.investigation_id, run.build_ref)
        if build is None:
            raise CategorizedError(
                "install build record is missing; rebuild the Run before installing",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"reason": "install_build_record_missing"},
            )
        evidence = build.canonical_document.get("external_boot_evidence")
        if isinstance(evidence, dict):
            module_bytes = evidence.get("module_uncompressed_bytes")
            if isinstance(module_bytes, int) and module_bytes > MAX_LEGACY_INSTALL_MODULE_BYTES:
                raise CategorizedError(
                    "installed modules exceed the 2 GiB uncompressed limit; rebuild with "
                    "INSTALL_MOD_STRIP=1 and upload again",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    details={"max_uncompressed_bytes": MAX_LEGACY_INSTALL_MODULE_BYTES},
                )
    refs = {"kernel": kernel_ref}
    if initrd_ref is not None:
        refs["initrd"] = initrd_ref
    if debuginfo_ref is not None:
        refs["vmlinux"] = debuginfo_ref
    artifact_versions = _validated_artifact_versions(
        run.build_ref,
        refs,
        build_result.artifact_versions if build_result is not None else None,
    )
    return _InstallPlan(
        run=run,
        installer=installer,
        request=InstallRequest(
            system_id=system.id,
            run_id=run_id,
            kernel_ref=kernel_ref,
            cmdline=cmdline,
            method=method,
            initrd_ref=initrd_ref,
            debuginfo_ref=debuginfo_ref,
            artifact_versions=artifact_versions,
            accel=system.accel,
        ),
        applied_extra=applied_extra,
        crashkernel=payload.crashkernel,
        staging_only=staging_only,
    )


def _validated_artifact_versions(
    build_ref: str | None,
    refs: dict[str, str],
    versions: dict[str, str] | None,
) -> dict[str, str] | None:
    """Require exact immutable versions for every reusable-build provider input."""
    if build_ref is None:
        return versions
    missing = [name for name in refs if not versions or not versions.get(name)]
    if missing:
        raise CategorizedError(
            "reusable build is missing immutable artifact versions",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"reason": "reusable_build_versions_incomplete", "missing": missing},
        )
    assert versions is not None  # The missing-version guard above proves the reusable map exists.
    return {name: versions[name] for name in refs}


async def _drain_through_cancellation(task: asyncio.Task[object]) -> bool:
    """Drain a task while preserving its outcome for ordered cleanup."""
    if task.done():
        return False
    # Python 3.14 reports failures of cancelled shield waiters; drain a non-raising future.
    drain = asyncio.gather(task, return_exceptions=True)
    cancelled = False
    while not drain.done():
        try:
            await asyncio.shield(drain)
        except asyncio.CancelledError:
            if not task.cancelled():
                cancelled = True
    return cancelled


async def _wait_through_cancellation(task: asyncio.Task[object]) -> bool:
    """Wait for a task to finish, retaining cancellation for its caller."""
    cancelled = await _drain_through_cancellation(task)
    task.result()
    return cancelled


async def _settle_task(
    task: asyncio.Task[object], *, preserve_task_cancellation: bool = False
) -> _SettledTask:
    """Drain a cleanup-sensitive task and retain its caller-visible outcome."""
    cancelled = await _drain_through_cancellation(task)
    try:
        task.result()
    except asyncio.CancelledError as exc:
        if not preserve_task_cancellation:
            raise
        return _SettledTask(cancelled=cancelled, error=exc)
    except Exception as exc:
        return _SettledTask(cancelled=cancelled, error=exc)
    return _SettledTask(cancelled=cancelled)


async def _abandon_claim_through_cancellation(conn: AsyncConnection, run_id: UUID) -> bool:
    cleanup = asyncio.create_task(abandon_run_step_best_effort(conn, run_id, "install"))
    return await _wait_through_cancellation(cleanup)


async def _run_install_step(
    conn: AsyncConnection,
    run_id: UUID,
    installer: Installer,
    request: InstallRequest,
    *,
    job_id: UUID,
    attempt: int,
    incarnation_credential: SecretStr,
) -> bool:
    claim = await claim_run_step(conn, run_id, "install")
    if not claim.claimed:
        return False
    try:
        use_id = await acquire_build_use(
            conn,
            run_id,
            job_id=job_id,
            attempt=attempt,
            incarnation_credential=incarnation_credential,
        )
    except Exception, asyncio.CancelledError:
        await _abandon_claim_through_cancellation(conn, run_id)
        raise
    try:
        provider_task = asyncio.create_task(asyncio.to_thread(installer.install, request))
        provider = await _settle_task(provider_task)
        claim_abandoned = provider.cancelled or provider.error is not None
        abandon_cancelled = (
            await _abandon_claim_through_cancellation(conn, run_id) if claim_abandoned else False
        )
    finally:
        release_task = asyncio.create_task(
            release_build_use(
                conn,
                use_id,
                incarnation_credential=incarnation_credential,
            )
        )
        release = await _settle_task(release_task, preserve_task_cancellation=True)
    cancelled = provider.cancelled or abandon_cancelled or release.cancelled
    if (release.cancelled or release.error is not None) and not claim_abandoned:
        cancelled = await _abandon_claim_through_cancellation(conn, run_id) or cancelled

    if cancelled:
        if provider.error is not None and release.error is not None:
            _log.warning(
                "build-use release failed after provider failure for run %s; "
                "preserving cancellation outcome (%s, %s)",
                run_id,
                type(provider.error).__name__,
                type(release.error).__name__,
            )
        raise asyncio.CancelledError
    if provider.error is not None:
        if release.error is not None:
            _log.warning(
                "build-use release failed after provider failure for run %s; "
                "preserving provider outcome (%s)",
                run_id,
                type(release.error).__name__,
            )
        raise provider.error
    if release.error is not None:
        raise release.error
    return True


async def _complete_install_step(
    conn: AsyncConnection, job_ctx: RequestContext, plan: _InstallPlan
) -> None:
    run = plan.run
    run_id = run.id
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.RUN, run_id):
        await complete_run_step(
            conn,
            run_id,
            "install",
            {
                "system_id": str(plan.request.system_id),
                "cmdline": plan.applied_extra,
                "crashkernel": plan.crashkernel,
                "exact_cmdline": plan.request.cmdline,
                "authority_instance": (None if not plan.staging_only else "configured"),
            },
        )
        await audit.record(
            conn,
            job_ctx,
            audit.AuditEvent(
                tool="runs.install",
                object_kind="runs",
                object_id=run_id,
                transition="install",
                args={"run_id": str(run_id)},
                project=run.project,
            ),
        )
