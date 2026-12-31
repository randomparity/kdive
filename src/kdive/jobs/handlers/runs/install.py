"""Worker install handler for the `runs.*` plane."""

from __future__ import annotations

import asyncio
import functools
import logging
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.build_artifacts.limits import MAX_LEGACY_INSTALL_MODULE_BYTES
from kdive.db.idempotency import delete_run_step, run_step
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.capture import KDUMP_FAMILY, CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import RootSpecV1
from kdive.domain.lifecycle.records import Run, System
from kdive.domain.operations.jobs import Job
from kdive.jobs import queue
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.failures import JobFailure, describe_failure
from kdive.jobs.handlers.change_guard import require_recoverable
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.models import Finalized
from kdive.jobs.payloads import InstallPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.kernel_config.gate import crash_capture_refusal
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery
from kdive.providers.ports.lifecycle import InstallRequest, UnchangedGuestError
from kdive.security import audit
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.serialization import JsonValue
from kdive.services.effects import (
    Effect,
    EffectOperation,
    EffectResult,
    ReturnUnsaved,
    before_call,
    begin,
    require_free,
)
from kdive.services.external_boot.routing import require_worker_authority_route
from kdive.services.runs.build_catalog import keep_active_build, resolve_build
from kdive.services.runs.guest_kernel import (
    GUEST_UNKNOWN,
    WITHOUT_GUEST,
    KernelRefusal,
    crash_refusal,
    kernel_refusal,
)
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
    system: System
    binding: ProviderBinding
    request: InstallRequest
    applied_extra: str | None
    crashkernel: str | None
    staging_only: bool = False


async def install_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
) -> Finalized:
    """Stage the built kernel for direct-kernel boot, recording the `install` step.

    The provider call is one recorded change (#3942), finished with the step, job and audit in one
    transaction. While it is open it holds the System and keeps the build. Every step of the call
    may be repeated with the same inputs. So a retry repeats them all, even if the last call is
    known to have completed, because another Run may have installed its kernel since. An install
    that the provider-host authority will apply makes no call here, so only its step is saved.

    Accepts only ``JobKind.INSTALL`` payloads. The retired ``build_install_boot`` composite no
    longer has a registered worker handler, so compatibility decoding stays out of this boundary.
    """
    payload = _install_payload_context(job)
    plan = await _resolve_install_plan(conn, payload, resolver, invocation=invocation_from_job(job))
    end = functools.partial(
        save_end, conn, job, credential=incarnation_credential, run_id=payload.run_id
    )
    installed = functools.partial(_installed, conn, job, plan, credential=incarnation_credential)
    if plan.staging_only:
        return await end(plan.system.id, EffectResult.COMPLETED, installed)
    recovery = await require_recoverable(
        conn, plan.binding, job.kind, credential=incarnation_credential
    )
    change = await _begin(conn, job, plan, recovery, credential=incarnation_credential)
    if isinstance(change, KernelRefusal):
        # Another call spoiled the guest, not this Run. After a reprovision it can be installed.
        refused = change.error()
        fail_only_job = functools.partial(
            _fail_only_job,
            conn,
            job,
            describe_failure(job, refused, secret_registry),
            credential=incarnation_credential,
        )
        return await end(plan.system.id, EffectResult.NOTHING, fail_only_job, failure=refused)
    if change is None:
        done = functools.partial(
            complete_job, conn, job, str(payload.run_id), credential=incarnation_credential
        )
        return await end(plan.system.id, EffectResult.COMPLETED, done)
    try:
        await asyncio.to_thread(plan.binding.runtime.installer.install, plan.request)
    except Exception as exc:
        if recovery.reply_lost(exc):
            raise ReturnUnsaved(change, None) from exc
        failure = describe_failure(job, exc, secret_registry)
        if isinstance(exc, UnchangedGuestError):
            # The guest is as before, so the kernel that was installed before stays bootable.
            fail_only_job = functools.partial(
                _fail_only_job, conn, job, failure, credential=incarnation_credential
            )
            return await end(change, EffectResult.NOTHING, fail_only_job, failure=exc)
        fail = functools.partial(fail_job, conn, job, failure, credential=incarnation_credential)
        return await end(change, EffectResult.PARTIAL, fail, failure=exc)
    return await end(change, EffectResult.COMPLETED, installed)


async def _begin(
    conn: AsyncConnection,
    job: Job,
    plan: _InstallPlan,
    recovery: ChangeRecovery,
    *,
    credential: SecretStr,
) -> Effect | KernelRefusal | None:
    """Record the change, or return ``None`` if the kernel of this Run is already installed.

    A refusal that must not fail the Run is returned, and nothing is recorded: an earlier change has
    an unknown result, or the guest was asked to crash.

    The build's row stays locked until the change is saved, so cleanup cannot retire it in between.
    """
    run, system = plan.run, plan.system
    async with before_call(conn, job, system.id):
        await require_free(conn, system.id)
        refusal = await kernel_refusal(conn, run.id)
        if refusal is None:
            return None
        now = await SYSTEMS.get(conn, system.id)
        crashed = None if now is None else crash_refusal(now.state)
        if crashed is not None or refusal in GUEST_UNKNOWN:
            return crashed or refusal
        await _require_unchanged(conn, run, system)
        for step in ("install", "boot"):  # saved for a kernel that this install replaces
            await delete_run_step(conn, run.id, step)
        return await begin(
            conn,
            job,
            system.id,
            plan.binding.runtime.system_handle(system.id, system.domain_name),
            EffectOperation.INSTALL,
            local_endpoint=recovery.local_endpoint,
            credential=credential,
        )


async def _fail_only_job(
    conn: AsyncConnection, job: Job, failure: JobFailure, *, credential: SecretStr
) -> Job:
    return await queue.fail(
        conn,
        job,
        failure.category,
        incarnation_credential=credential,
        terminal=failure.terminal,
        failure_context=failure.context,
    )


async def _require_unchanged(conn: AsyncConnection, run: Run, system: System) -> None:
    """Refuse an install whose guest or build has gone since it was planned."""
    now = await SYSTEMS.get(conn, system.id)
    if now is None or now.state in WITHOUT_GUEST:
        raise CategorizedError(
            "the System of this Run has no guest to install a kernel in",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "reason": "system_not_ready",
                "current_status": None if now is None else now.state.value,
            },
        )
    if run.build_ref is None:
        return
    if not await keep_active_build(conn, run.investigation_id, run.build_ref):
        raise CategorizedError(
            "the build of this Run is no longer available; create a new Run",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "build_ref_not_found"},
        )


async def _installed(
    conn: AsyncConnection, job: Job, plan: _InstallPlan, *, credential: SecretStr
) -> Job | None:
    """Save the `install` step, its audit and the job. The caller holds the transaction."""
    run = plan.run
    step: JsonValue = {
        "system_id": str(plan.request.system_id),
        "cmdline": plan.applied_extra,
        "crashkernel": plan.crashkernel,
        "exact_cmdline": plan.request.cmdline,
        "authority_instance": "configured" if plan.staging_only else None,
    }

    async def result() -> JsonValue:
        return step

    await run_step(conn, run.id, "install", result)
    await audit.record(
        conn,
        job_context_from_job(job, run.project),
        audit.AuditEvent(
            tool="runs.install",
            object_kind="runs",
            object_id=run.id,
            transition="install",
            args={"run_id": str(run.id)},
            project=run.project,
        ),
    )
    return await complete_job(conn, job, str(run.id), credential=credential)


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
        binding,
        method,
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
    binding: ProviderBinding,
    method: CaptureMethod,
    *,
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
        and binding.kind is ResourceKind.LOCAL_LIBVIRT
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
        system=system,
        binding=binding,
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
