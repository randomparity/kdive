"""Worker boot handler for the `runs.*` plane."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.db.idempotency import claim_run_step, complete_run_step
from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Run
from kdive.domain.lifecycle.run_steps import BOOT_OUTCOME_READY, BootStepResult
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.handlers.runs import boot_evidence
from kdive.jobs.handlers.runs.boot_console import BootConsole
from kdive.jobs.handlers.runs.common import abandon_run_step_best_effort
from kdive.jobs.payloads import BootPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.profiles.provider_policy import ProfilePolicy
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import SystemHandleResolver
from kdive.providers.ports.console import ConsoleSnapshotReadError
from kdive.providers.ports.lifecycle import (
    Booter,
    Connector,
)
from kdive.security.authz.context import RequestContext
from kdive.serialization import JsonValue
from kdive.services.effects import SystemHeld, locked_target, require_free
from kdive.services.runs.guest_kernel import kernel_refusal
from kdive.store.objectstore import ObjectStore

_log = logging.getLogger(__name__)


async def _resolve_system_accel(conn: AsyncConnection, system_id: UUID) -> str | None:
    """Read the System's persisted accelerator for boot-deadline scaling (ADR-0341, #1143).

    A vanished System yields ``None`` — the TCG-safe (scaled) boot window — rather than
    crashing the boot; the accelerator is a hint, and ``None`` degrades to the generous
    deadline (`tcg_deadline_multiplier`).
    """
    system = await SYSTEMS.get(conn, system_id)
    return system.accel if system is not None else None


async def _run_boot_and_capture_outcome(
    conn: AsyncConnection,
    job_ctx: RequestContext,
    run: Run,
    booter: Booter,
    connector: Connector,
    profile_policy: ProfilePolicy,
    console: BootConsole,
    *,
    accel: str | None,
    system_handle: SystemHandleResolver,
) -> BootStepResult:
    system_id = run.require_system_id()
    try:
        await asyncio.to_thread(booter.boot, system_id, accel=accel)
    except CategorizedError as exc:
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
                job_ctx,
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
                job_ctx,
                run,
                system_id=system_id,
                connector=connector,
                profile_policy=profile_policy,
                system_handle=system_handle,
                console=console,
            )
            if crash is not None:
                return crash
        raise
    text = await console.read()
    artifact = await console.save(text)
    downgraded = await boot_evidence.evaluate_expected_failure_after_ready(
        conn,
        job_ctx,
        run,
        system_id=system_id,
        profile_policy=profile_policy,
        system_handle=system_handle,
        text=text,
        artifact=artifact,
    )
    if downgraded is not None:
        return downgraded
    await boot_evidence.record_boot_audit(conn, job_ctx, run)
    result: BootStepResult = {
        "system_id": str(system_id),
        "boot_outcome": BOOT_OUTCOME_READY,
    }
    if artifact is not None:
        result["evidence_artifact_id"] = str(artifact.id)
    return result


@asynccontextmanager
async def _bootable(conn: AsyncConnection, run_id: UUID, system_id: UUID) -> AsyncGenerator[None]:
    """Lock the System and the Run, and refuse if the guest does not hold this Run's kernel."""
    async with locked_target(conn, system_id, run_id):
        refusal = await kernel_refusal(conn, run_id)
        if refusal is not None:
            raise refusal.error()
        yield


@asynccontextmanager
async def _startable(conn: AsyncConnection, run_id: UUID, system_id: UUID) -> AsyncGenerator[None]:
    """Also refuse while another change of the System is open."""
    async with locked_target(conn, system_id, run_id):
        await require_free(conn, system_id)
        async with _bootable(conn, run_id, system_id):
            yield


async def boot_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    artifact_store: ObjectStore,
    incarnation_credential: SecretStr,
) -> str | None:
    """Boot the installed kernel and confirm run-readiness, recording the `boot` step.

    The guest must hold this Run's kernel both when the boot starts and when its result is saved. A
    boot is not a recorded change yet, so a reprovision or an install can still begin while the
    provider call runs. The result is then dropped. Each attempt saves its console text on its own.
    """
    run_id = UUID(load_payload(job, BootPayload).run_id)
    run = await RUNS.get(conn, run_id)
    if run is None:
        raise CategorizedError(
            "boot target run is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"run_id": str(run_id)},
        )
    job_ctx = job_context_from_job(job, run.project)
    system_id = run.require_system_id()
    startable = functools.partial(_startable, conn, run_id, system_id)
    try:
        claim = await claim_run_step(conn, run_id, "boot", admit=startable)
    except SystemHeld:
        raise  # the job runs again later
    except CategorizedError:
        # No attempt follows that could replace a claim left by a worker that died.
        await abandon_run_step_best_effort(conn, run_id, "boot")
        raise
    if not claim.claimed:
        return str(run_id)
    binding = await resolver.binding_for_run(conn, run_id, invocation=invocation_from_job(job))
    set_provider_kind(binding.kind.value)
    booter = binding.runtime.booter
    snapshotter = None if binding.runtime.console is None else binding.runtime.console.snapshotter
    console = BootConsole(
        conn=conn,
        job=job,
        system_id=system_id,
        run_id=run_id,
        snapshotter=snapshotter,
        store=artifact_store,
        credential=incarnation_credential,
        mark=await boot_evidence.mark_boot_window(system_id, snapshotter),
    )
    accel = await _resolve_system_accel(conn, system_id)

    try:
        result = await _run_boot_and_capture_outcome(
            conn,
            job_ctx,
            run,
            booter,
            binding.runtime.connector,
            binding.runtime.profile_policy,
            console,
            accel=accel,
            system_handle=binding.runtime.system_handle,
        )
    except Exception as failure:
        await abandon_run_step_best_effort(conn, run_id, "boot")
        try:
            await console.read_and_save()
        except ConsoleSnapshotReadError:
            if isinstance(failure, CategorizedError):
                raise  # it tells the operator what to repair
            _log.warning("reading the console of run %s failed", run_id, exc_info=True)
        raise
    try:
        async with _bootable(conn, run_id, system_id):
            await complete_run_step(conn, run_id, "boot", cast(JsonValue, result))
    except CategorizedError:
        await abandon_run_step_best_effort(conn, run_id, "boot")
        raise
    return str(run_id)
