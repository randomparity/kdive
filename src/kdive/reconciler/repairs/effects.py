"""Close recorded changes whose worker or service run did not finish them (#3940)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import class_row, dict_row
from psycopg.types.json import Jsonb

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import (
    RUNS,
    SYSTEMS,
    mark_attached_devices_lost,
    record_system_failure_category,
)
from kdive.domain.capacity.state import JobState, SystemState
from kdive.domain.errors import ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import JobKind, run_failure_eligible_states
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, TeardownPayload, run_id_from_payload
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.ports.work_status import ChangeTarget, WorkFound, WorkState
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL
from kdive.reconciler.repairs.systems import SystemRepairProgress
from kdive.security import audit
from kdive.services.effects import (
    ENDS_WITH_ITS_WORKER,
    UNKNOWN_RESULT_REASON,
    Effect,
    EffectOperation,
    EffectResult,
    Hold,
    is_held,
    last_change_of_request,
    locked_target,
    made_in_boot,
    save_lost_devices,
    with_proofs,
)
from kdive.services.systems.reclaim import (
    RetiredKeyBatchDeleter,
    reclaim_system_core_after_provider_teardown,
    settle_torn_down,
    teardown_completed,
)

_log = logging.getLogger(__name__)

_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_UNSETTLED_LIMIT = 100
_AUDIT_TOOLS = {
    "install": "runs.install",
    "boot": "runs.boot",
    "debug_attach": "debug.attach",
    "debug_continue": "debug.continue",
    "debug_interrupt": "debug.interrupt",
    "debug_step": "debug.advance",
    "debug_breakpoint": "debug.breakpoint",
    "debug_watchpoint": "debug.watchpoint",
    "debug_detach": "debug.end_session",
    "power_on": "control.power",
    "power_off": "control.power",
    "power_cycle": "control.power",
    "power_reset": "control.power",
    "force_crash": "control.force_crash",
    "diagnostic_sysrq": "control.diagnostic_sysrq",
    "capture_vmcore": "vmcore.fetch",
}
_BUILDS = {
    SystemState.PROVISIONING: JobKind.PROVISION,
    SystemState.REPROVISIONING: JobKind.REPROVISION,
}
# The advice is read long after it was saved, so it must stay true whatever has run since.
_UNKNOWN_POWER_ADVICE = (
    "the guest may be on, off or restarted; call systems.reprovision to replace it, or "
    "systems.teardown to remove it"
)
_UNKNOWN_ADVICE = {
    EffectOperation.PROVISION: "recovery fails the System and queues a teardown of what is left, "
    "unless one was already requested; call systems.teardown only if that job fails or is canceled",
    EffectOperation.TEARDOWN: "call systems.teardown to repeat it",
    EffectOperation.INSTALL: "the guest may hold parts of the kernel; call systems.reprovision to "
    "replace the guest, or systems.teardown to remove it",
    EffectOperation.BOOT: "the guest may be off or only partly started; call "
    "systems.reprovision to replace it, or systems.teardown to remove it",
    EffectOperation.POWER_ON: _UNKNOWN_POWER_ADVICE,
    EffectOperation.POWER_OFF: _UNKNOWN_POWER_ADVICE,
    EffectOperation.POWER_CYCLE: _UNKNOWN_POWER_ADVICE,
    EffectOperation.POWER_RESET: _UNKNOWN_POWER_ADVICE,
    EffectOperation.FORCE_CRASH: "the System becomes crashed if a crash is seen; otherwise "
    "systems.reprovision or systems.teardown removes the guest and all evidence on it",
    EffectOperation.DIAGNOSTIC_SYSRQ: "the guest may have run the command; call "
    "systems.reprovision to replace it, or systems.teardown to remove it",
}
_UNKNOWN_REPLACEMENT_ADVICE = (
    "recovery fails the System and queues no teardown; call systems.teardown to remove it"
)


async def recover_unfinished_effects(
    conn: AsyncConnection, resolver: ProviderResolver, *, boot_id_path: Path = _BOOT_ID
) -> int:
    """Close each unfinished change that has both proofs; return how many were closed.

    The proofs are that the worker or service run which made the call is finished or dead, and that
    the provider can no longer act on it. Without both, the change stays open and keeps its System
    held. An SSH key change needs only the first (ADR 0902, amendment of 2026-12-26); its next
    attempt adds the key again.
    """
    async with conn.transaction(), conn.cursor(row_factory=class_row(Effect)) as cur:
        await cur.execute("SELECT * FROM effects WHERE closed_at IS NULL ORDER BY begun_at, id")
        effects = await cur.fetchall()
    closed = 0
    for effect in effects:
        hold = await with_proofs(conn, effect)
        if not hold.worker_ended:
            continue
        try:
            if effect.operation == ENDS_WITH_ITS_WORKER:
                result = EffectResult.PARTIAL
            else:
                result = await _ask_provider(conn, resolver, hold, boot_id_path)
            if result is None or not await _close(conn, effect, result):
                continue
        except Exception:  # noqa: BLE001 - one unreachable System must not block the others
            _log.warning(
                "reconciler: system %s stays held; its unfinished %s could not be recovered",
                effect.system_id,
                effect.operation,
                exc_info=True,
            )
            continue
        closed += 1
        _log.info(
            "reconciler: %s of system %s recovered as %s",
            effect.operation,
            effect.system_id,
            result.value,
        )
    return closed


async def _ask_provider(
    conn: AsyncConnection, resolver: ProviderResolver, hold: Hold, boot_id_path: Path
) -> EffectResult | None:
    effect = hold.effect
    async with conn.transaction():
        binding = await resolver.binding_for_system(
            conn, effect.system_id, invocation=ProviderInvocation.synchronous()
        )
    recovery = binding.runtime.change_recovery
    # The same path on another host, or after a reboot, leads to another daemon.
    same_daemon = (
        recovery is not None
        and recovery.local_endpoint == effect.local_endpoint
        and await made_in_boot(conn, effect, boot_id_path.read_text(encoding="utf-8").strip())
    )
    return await asyncio.to_thread(_inspect, binding.runtime, hold, same_daemon)


def _inspect(runtime: ProviderRuntime, hold: Hold, same_daemon: bool) -> EffectResult | None:
    """Return what the change did, or ``None`` while the provider may still act on it."""
    effect = hold.effect
    answer = runtime.check_work(
        effect.call,
        ChangeTarget(effect.system_id, effect.domain_name),
    )
    # Another host, or this one after a reboot, says nothing about how the old QEMU was.
    if answer.found is not None and (same_daemon or answer.found is not WorkFound.UNKNOWN):
        return EffectResult(answer.found.value)
    if answer.state in (WorkState.RUNNING, WorkState.WRONG_TARGET):
        return None
    if answer.detail:
        _log.warning(
            "reconciler: system %s stays held by its %s: %s",
            effect.system_id,
            effect.operation,
            answer.detail,
        )
    presence = runtime.domain_presence
    # A fault here propagates: a target that cannot be reached stays held.
    gone = presence is not None and not presence.is_defined(effect.domain_name)
    if gone and same_daemon and effect.operation == EffectOperation.TEARDOWN:
        # Teardown removes the domain before its files, so files may remain.
        return EffectResult.PARTIAL
    return EffectResult.UNKNOWN if hold.host_rebooted else None


async def _close(conn: AsyncConnection, effect: Effect, result: EffectResult) -> bool:
    """Close the change. If it was a job's and its result is unknown, also fail the job.

    A capture is the exception: the next attempt writes other objects, and it changes nothing of the
    crash that it reads (ADR 0902, amendment of 2026-12-28).
    """
    run_id = await _installed_run(conn, effect)
    async with locked_target(conn, effect.system_id, run_id):
        await conn.execute("SELECT 1 FROM jobs WHERE id = %s FOR UPDATE", (effect.job_id,))
        cursor = await conn.execute(
            "UPDATE effects SET closed_at = clock_timestamp(), result = %s, "
            "closed_by = 'recovery' WHERE id = %s AND closed_at IS NULL",
            (result.value, effect.id),
        )
        if cursor.rowcount != 1:
            return False
        if result in (EffectResult.COMPLETED, EffectResult.PARTIAL):  # the provider said so
            await save_lost_devices(conn, effect)
        if (
            result is EffectResult.UNKNOWN
            and effect.job_id is not None
            and effect.operation != EffectOperation.CAPTURE_VMCORE
        ):
            await _fail_job(conn, effect, effect.job_id, run_id)
        system = await SYSTEMS.get(conn, effect.system_id)
        if system is not None:
            transition = f"held->recovered:{result.value}"
            await _audit(conn, system, effect.operation, transition, effect)
    return True


async def _installed_run(conn: AsyncConnection, effect: Effect) -> UUID | None:
    if effect.operation != EffectOperation.INSTALL:
        return None
    job = await _one(conn, "SELECT payload FROM jobs WHERE id = %s", (effect.job_id,))
    return run_id_from_payload(JobKind.INSTALL, job["payload"])


async def _fail_job(
    conn: AsyncConnection, effect: Effect, job_id: UUID, run_id: UUID | None
) -> None:
    """Fail the job whose change has an unknown result, so that no attempt repeats the change.

    An install's Run ``run_id`` fails with its job, as it does when a worker fails the job. The Run
    of a boot keeps its state in both cases.

    A job that already failed keeps its category and message but gets the reason, so that its reader
    learns that no retry follows. A canceled job, or one that a new request has restarted since, is
    left alone. A later claim is not: while the change is unfinished, none can be a new request.
    """
    operation = EffectOperation(effect.operation)
    advice = _UNKNOWN_ADVICE[operation]
    context: dict[str, str] = {"failure_detail_reason": UNKNOWN_RESULT_REASON}
    if operation is EffectOperation.TEARDOWN:
        job = await _one(conn, "SELECT kind FROM jobs WHERE id = %s", (job_id,))
        if job["kind"] == JobKind.REPROVISION.value:
            advice = _UNKNOWN_REPLACEMENT_ADVICE
        else:
            context["teardown_recovery_reason"] = "teardown_result_unknown"
    message = (
        f"the {operation} was interrupted and its result is unknown; "
        f"it is not repeated automatically; {advice}"
    )
    cursor = await conn.execute(
        "UPDATE jobs SET state = 'failed', failure_context = failure_context || %s "
        "|| jsonb_build_object('failure_message', "
        "concat_ws('; ', failure_context->>'failure_message', %s::text)), "
        "error_category = CASE state WHEN 'failed' THEN error_category ELSE %s END "
        "WHERE id = %s AND attempt > 0 AND state = ANY(%s)",
        (
            Jsonb(context),
            message,
            ErrorCategory.INFRASTRUCTURE_FAILURE.value,
            job_id,
            [JobState.QUEUED.value, JobState.RUNNING.value, JobState.FAILED.value],
        ),
    )
    if cursor.rowcount == 1 and run_id is not None:
        await RUNS.record_terminal_failure(
            conn,
            run_id,
            ErrorCategory.INFRASTRUCTURE_FAILURE,
            job_id,
            eligible_states=run_failure_eligible_states(JobKind.INSTALL),
        )


async def settle_systems_of_ended_jobs(
    conn: AsyncConnection,
    artifact_store: RetiredKeyBatchDeleter,
    *,
    progress: SystemRepairProgress | None = None,
) -> int:
    """Settle each System whose job ended before it could; return how many.

    That happens when a provision, reprovision or teardown job is canceled, or loses its last
    attempt, while its change is running or between its changes. An on-demand pass has the server
    role, which may settle all but a teardown; the next scheduled pass settles that.

    Each pass inspects at most 100 Systems and the next pass goes on after them, so that Systems
    which cannot be settled do not hide the others (ADR-0852).
    """
    if progress is None:
        progress = SystemRepairProgress()
    candidates = await _unsettled_systems(conn, after=progress.unsettled_after)
    if not candidates and progress.unsettled_after is not None:
        candidates = await _unsettled_systems(conn)
        progress.unsettled_after = None
    settled = 0
    for system_id in candidates:
        try:
            settled += await _settle(conn, system_id, artifact_store)
        except Exception:  # noqa: BLE001 - one stuck System must not block the others
            _log.warning(
                "reconciler: system %s could not be settled after its job ended",
                system_id,
                exc_info=True,
            )
        progress.unsettled_after = system_id
    return settled


async def _unsettled_systems(conn: AsyncConnection, *, after: UUID | None = None) -> list[UUID]:
    rows = await _all(
        conn,
        "SELECT s.id FROM systems s WHERE s.state = ANY(%s) "
        "AND NOT EXISTS (SELECT 1 FROM effects e WHERE e.system_id = s.id AND e.closed_at IS NULL) "
        "AND EXISTS (SELECT 1 FROM jobs j WHERE j.payload->>'system_id' = s.id::text "
        "  AND j.kind = CASE s.state WHEN 'provisioning' THEN 'provision' "
        "    WHEN 'reprovisioning' THEN 'reprovision' ELSE 'teardown' END "
        "  AND j.state IN ('failed', 'canceled') AND NOT (j.payload ? 'authority_system_v1')) "
        "AND (s.state <> 'tearing_down' OR EXISTS (SELECT 1 FROM effects e "
        "  WHERE e.system_id = s.id AND e.operation = 'teardown' AND e.result = 'completed')) "
        "AND (%s::uuid IS NULL OR s.id > %s) ORDER BY s.id LIMIT %s",
        (
            [*(state.value for state in _BUILDS), SystemState.TEARING_DOWN.value],
            after,
            after,
            _UNSETTLED_LIMIT,
        ),
    )
    return [row["id"] for row in rows]


async def _settle(
    conn: AsyncConnection, system_id: UUID, artifact_store: RetiredKeyBatchDeleter
) -> bool:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None or await is_held(conn, system_id):
            return False
        if system.state in _BUILDS:
            return await _fail_build(conn, system)
        if (
            await _ended_job(conn, system_id, JobKind.TEARDOWN) is None
            or not await teardown_completed(conn, system)
            or not await settle_torn_down(conn, system_id)
        ):
            return False
        await _audit(conn, system, "teardown", "tearing_down->torn_down")
    await reclaim_system_core_after_provider_teardown(
        conn,
        artifact_store,
        system_id,
        reclaim_snapshot_ledger=False,
        reclaim_device_ledger=False,
        discharge_mutation_obligations=False,
    )
    return True


async def _fail_build(conn: AsyncConnection, system: System) -> bool:
    """Fail a System whose provision or reprovision ended, and queue the teardown it may need.

    The teardown carries the ended job's authorization, which for a repeated reprovision names its
    first requester (ADR-0447). Repair admits it, so it has no automatic retry (ADR-0843). An
    existing teardown job, whatever its state, is left as it is.
    """
    kind = _BUILDS[system.state]
    job = await _ended_job(conn, system.id, kind)
    if job is None:
        return False
    last = await last_change_of_request(conn, job["id"], skip_nothing=True)
    category = _build_failure(kind, job["error_category"], last)
    await SYSTEMS.update_state(conn, system.id, SystemState.FAILED)
    await record_system_failure_category(conn, system.id, category)
    if kind is JobKind.REPROVISION:
        await mark_attached_devices_lost(conn, system.id)
    await _audit(conn, system, kind.value, f"{system.state.value}->failed")
    if last is not None and _needs_teardown(last):
        await _queue_teardown(conn, system, job)
    return True


def _build_failure(kind: JobKind, recorded: str | None, last: Effect | None) -> ErrorCategory:
    unexplained = recorded in (None, ErrorCategory.LEASE_EXPIRED.value)
    if kind is JobKind.REPROVISION and (
        unexplained
        or (
            recorded == ErrorCategory.INFRASTRUCTURE_FAILURE.value
            and last is not None
            and last.result == EffectResult.UNKNOWN
        )
    ):
        return ErrorCategory.REPROVISION_INCOMPLETE
    return ErrorCategory.INFRASTRUCTURE_FAILURE if unexplained else ErrorCategory(recorded)


def _needs_teardown(last: Effect) -> bool:
    """Return whether the last change that did something left what may be removed unasked.

    A completed teardown left nothing, and an unknown one is repeated only on request (#3941).
    """
    return last.operation == EffectOperation.PROVISION or last.result == EffectResult.PARTIAL


async def _queue_teardown(conn: AsyncConnection, system: System, job: dict[str, Any]) -> None:
    teardown, queued = await queue.enqueue_with_status(
        conn,
        JobKind.TEARDOWN,
        TeardownPayload(system_id=str(system.id), automatic_teardown_replay_v1="consumed"),
        Authorizing.model_validate(job["authorizing"]),
        f"{system.id}:teardown",
    )
    if queued:
        await _audit(conn, system, "teardown", "teardown:queued")
    elif teardown.state in (JobState.FAILED, JobState.CANCELED):
        _log.warning(
            "reconciler: failed system %s was not torn down, because its teardown job %s had "
            "already ended as %s; run systems.teardown to remove what is left",
            system.id,
            teardown.id,
            teardown.state.value,
        )


async def _ended_job(
    conn: AsyncConnection, system_id: UUID, kind: JobKind
) -> dict[str, Any] | None:
    """Return the System's latest ``kind`` job if it failed or was canceled."""
    job = await _one(
        conn,
        "SELECT id, state, error_category, authorizing, payload ? 'authority_system_v1' AS marked "
        "FROM jobs WHERE kind = %s AND payload->>'system_id' = %s "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (kind.value, str(system_id)),
    )
    ended = (JobState.FAILED.value, JobState.CANCELED.value)
    return job if job and job["state"] in ended and not job["marked"] else None


async def _audit(
    conn: AsyncConnection,
    system: System,
    operation: str,
    transition: str,
    change: Effect | None = None,
) -> None:
    event = audit.AuditEvent(
        tool=_AUDIT_TOOLS.get(operation, f"systems.{operation}"),
        object_kind="systems",
        object_id=system.id,
        transition=transition,
        args={"system_id": str(system.id)},
        project=system.project,
    )
    if change is None or change.service_run is None:  # a job names its requester itself
        await audit.record_system(conn, principal=SYSTEM_RECONCILER_PRINCIPAL, event=event)
        return
    await audit.record_change(
        conn,
        principal=SYSTEM_RECONCILER_PRINCIPAL,
        agent_session=None,
        event=event,
        change_id=change.id,
        on_behalf_of=change.requested_by,
    )


async def _all(
    conn: AsyncConnection, query: LiteralString, params: tuple[Any, ...]
) -> list[dict[str, Any]]:
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, params)
        return await cur.fetchall()


async def _one(
    conn: AsyncConnection, query: LiteralString, params: tuple[Any, ...]
) -> dict[str, Any]:
    rows = await _all(conn, query, params)
    return rows[0] if rows else {}
