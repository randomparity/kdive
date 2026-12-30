"""Worker boot handler for the `runs.*` plane."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from typing import cast
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.db.idempotency import run_step
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Run, System
from kdive.domain.lifecycle.run_steps import (
    BOOT_OUTCOME_READY,
    RUN_STEP_SUCCEEDED,
    BootStepResult,
)
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.failures import describe_failure
from kdive.jobs.handlers.change_guard import require_recoverable
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.handlers.runs import boot_evidence
from kdive.jobs.handlers.runs.boot_console import BootConsole
from kdive.jobs.models import Finalized
from kdive.jobs.payloads import BootPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.profiles.provider_policy import ProfilePolicy
from kdive.providers.core.availability import CAPTURE_METHOD_FEATURES, Feature
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery, SystemHandleResolver
from kdive.providers.ports.console import ConsoleSnapshotReadError
from kdive.providers.ports.lifecycle import Booter, Connector
from kdive.providers.ports.running_kernel import RunningKernel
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
from kdive.services.runs.guest_kernel import crash_refusal, kernel_refusal
from kdive.services.runs.steps import step_progress
from kdive.services.systems.reclaim import guest_is_leaving
from kdive.store.objectstore import ObjectStore

_log = logging.getLogger(__name__)


class _ReplyLost(Exception):
    """The answer to the boot call was lost, so the call may still be running."""


async def _run_boot_and_capture_outcome(
    conn: AsyncConnection,
    run: Run,
    booter: Booter,
    connector: Connector,
    profile_policy: ProfilePolicy,
    console: BootConsole,
    *,
    reply_lost: Callable[[BaseException], bool],
    accel: str | None,
    system_handle: SystemHandleResolver,
) -> BootStepResult:
    system_id = run.require_system_id()
    try:
        await asyncio.to_thread(booter.boot, system_id, accel=accel)
    except Exception as exc:
        if reply_lost(exc):
            raise _ReplyLost from exc
        if not isinstance(exc, CategorizedError):
            raise
        text = None
        if (
            exc.category is ErrorCategory.READINESS_FAILURE
            and run.expected_boot_failure is not None
        ):
            text = await console.read()
        matched_line = (
            boot_evidence.expected_crash_matched_line(run, text) if text is not None else None
        )
        artifact = await console.save(text) if matched_line is not None else None
        if artifact is not None and matched_line is not None:
            return await boot_evidence.record_expected_crash(
                conn,
                run,
                system_id=system_id,
                profile_policy=profile_policy,
                system_handle=system_handle,
                artifact=artifact,
                matched_line=matched_line,
                # Only this call site probes the stub (ADR-0628): the boot raised
                # READINESS_FAILURE, so the guest never reached the readiness marker. The
                # ready-path downgrade below passes no connector.
                connector=connector,
            )
        if exc.category is ErrorCategory.READINESS_FAILURE:
            crash = await boot_evidence.record_crash_halted_live(
                conn,
                run,
                system_id=system_id,
                connector=connector,
                profile_policy=profile_policy,
                system_handle=system_handle,
                console=console,
            )
            if crash is not None:
                return crash
        if matched_line is not None:
            raise boot_evidence.crash_not_saved(run, exc) from exc
        raise
    text = await console.read()
    artifact = await console.save(text)
    downgraded = await boot_evidence.evaluate_expected_failure_after_ready(
        conn,
        run,
        system_id=system_id,
        profile_policy=profile_policy,
        system_handle=system_handle,
        text=text,
        artifact=artifact,
    )
    if downgraded is not None:
        return downgraded
    result: BootStepResult = {
        "system_id": str(system_id),
        "boot_outcome": BOOT_OUTCOME_READY,
    }
    if artifact is not None:
        result["evidence_artifact_id"] = str(artifact.id)
    return result


async def boot_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    artifact_store: ObjectStore,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
) -> Finalized:
    """Boot the installed kernel and confirm run-readiness, recording the `boot` step.

    The provider call is one recorded change (#3942). It stays open while the console is read and
    the debugger is probed, and is finished with the step, job and audit in one transaction. So
    nothing else changes the System until the result is saved. A boot starts by powering the guest
    off, so an attempt whose result is known may be repeated.
    """
    run, system = await _boot_target(conn, UUID(load_payload(job, BootPayload).run_id))
    await require_free(conn, system.id)
    binding = await resolver.binding_for_run(conn, run.id, invocation=invocation_from_job(job))
    set_provider_kind(binding.kind.value)
    recovery = await require_recoverable(conn, binding, job.kind, credential=incarnation_credential)
    end = functools.partial(save_end, conn, job, credential=incarnation_credential, run_id=run.id)
    change = await _begin(
        conn, job, run, system, binding, recovery, credential=incarnation_credential
    )
    if change is None:
        done = functools.partial(
            complete_job, conn, job, str(run.id), credential=incarnation_credential
        )
        return await end(system.id, EffectResult.COMPLETED, done)
    snapshotter = None if binding.runtime.console is None else binding.runtime.console.snapshotter
    console = BootConsole(
        conn=conn,
        job=job,
        system_id=system.id,
        run_id=run.id,
        snapshotter=snapshotter,
        store=artifact_store,
        credential=incarnation_credential,
        mark=await boot_evidence.mark_boot_window(system.id, snapshotter),
    )
    try:
        result = await _run_boot_and_capture_outcome(
            conn,
            run,
            binding.runtime.booter,
            binding.runtime.connector,
            binding.runtime.profile_policy,
            console,
            reply_lost=recovery.reply_lost,
            accel=system.accel,
            system_handle=binding.runtime.system_handle,
        )
    except _ReplyLost as lost:
        await _save_console_of_failure(console, lost)
        raise ReturnUnsaved(change, None) from lost.__cause__
    except Exception as exc:
        reported = await _save_console_of_failure(console, exc)
    else:
        reported = await _kernel_failure(binding, run, system.id)
        _drop_switched_off_captures(result, binding.switched_off)
    if reported is not None:
        failure = describe_failure(job, reported, secret_registry)
        fail = functools.partial(fail_job, conn, job, failure, credential=incarnation_credential)
        return await end(change, EffectResult.PARTIAL, fail, failure=reported)
    booted = functools.partial(_booted, conn, job, run, result, credential=incarnation_credential)
    return await end(change, EffectResult.COMPLETED, booted)


def _drop_switched_off_captures(result: BootStepResult, off: frozenset[Feature]) -> None:
    """Keep boot evidence from suggesting a capture method that would be refused."""
    methods = {m.value for m, feature in CAPTURE_METHOD_FEATURES.items() if feature in off}
    for key in ("available_capture", "inert_capture"):
        if key in result:
            result[key] = [method for method in result[key] if method not in methods]


async def _boot_target(conn: AsyncConnection, run_id: UUID) -> tuple[Run, System]:
    run = await RUNS.get(conn, run_id)
    system = None if run is None else await SYSTEMS.get(conn, run.require_system_id())
    if run is None or system is None:
        raise CategorizedError(
            "boot target run or its System is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"run_id": str(run_id)},
        )
    return run, system


async def _begin(
    conn: AsyncConnection,
    job: Job,
    run: Run,
    system: System,
    binding: ProviderBinding,
    recovery: ChangeRecovery,
    *,
    credential: SecretStr,
) -> Effect | None:
    """Record the change, or return ``None`` if this Run is already booted.

    Raises:
        SystemHeld: Another change is open. The job runs again later.
        CategorizedError: The guest does not hold the kernel of this Run, or a teardown waits.
    """
    async with before_call(conn, job, system.id):
        await require_free(conn, system.id)
        current = await SYSTEMS.get(conn, system.id)
        crashed = None if current is None else crash_refusal(current.state)
        refusal = crashed or await kernel_refusal(conn, run.id, ends_process=True)
        if refusal is not None:
            raise refusal.error()
        progress = await step_progress(conn, run.id)
        if progress.boot == RUN_STEP_SUCCEEDED:
            return None
        # Each attempt holds the System, so a boot that keeps failing would delay a teardown.
        if await guest_is_leaving(conn, system):
            raise CategorizedError(
                "this System is about to be torn down, so the guest was not booted",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "system_not_ready"},
                terminal=True,
            )
        return await begin(
            conn,
            job,
            system.id,
            binding.runtime.system_handle(system.id, system.domain_name),
            EffectOperation.BOOT,
            local_endpoint=recovery.local_endpoint,
            credential=credential,
        )


async def _kernel_failure(binding: ProviderBinding, run: Run, system_id: UUID) -> Exception | None:
    """Return why the boot does not count: another kernel runs, or the question itself failed."""
    port = binding.runtime.running_kernel
    if port is None:
        return None
    try:
        answer = await asyncio.to_thread(port.running_kernel, system_id, run.id)
    except Exception as exc:  # noqa: BLE001 - reported as the failure of the boot
        return exc
    if answer is not RunningKernel.OTHER:
        return None
    return CategorizedError(
        "the guest came up with another kernel than the one this Run installed; read the "
        "console, then call runs.boot to try again, or systems.reprovision to replace the "
        "guest",
        category=ErrorCategory.INSTALL_FAILURE,
        details={"reason": "unexpected_kernel", "run_id": str(run.id)},
    )


async def _save_console_of_failure(console: BootConsole, failure: Exception) -> Exception:
    """Save the console of a failed boot and return the failure to report."""
    try:
        await console.read_and_save()
    except ConsoleSnapshotReadError as unreadable:
        if isinstance(failure, CategorizedError):
            return unreadable  # it tells the operator what to repair
        _log.warning("reading the console of run %s failed", console.run_id, exc_info=True)
    return failure


async def _booted(
    conn: AsyncConnection, job: Job, run: Run, result: BootStepResult, *, credential: SecretStr
) -> Job | None:
    """Save the `boot` step, its audit and the job. The caller holds the transaction."""

    async def step() -> JsonValue:
        return cast(JsonValue, result)

    await run_step(conn, run.id, "boot", step)
    await audit.record(
        conn,
        job_context_from_job(job, run.project),
        audit.AuditEvent(
            tool="runs.boot",
            object_kind="runs",
            object_id=run.id,
            transition="boot",
            args={"run_id": str(run.id)},
            project=run.project,
        ),
    )
    return await complete_job(conn, job, str(run.id), credential=credential)
