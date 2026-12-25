"""Close recorded changes whose worker did not finish them (#3940)."""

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
from kdive.db.repositories import SYSTEMS, record_system_failure_category
from kdive.domain.capacity.state import JobState, SystemState
from kdive.domain.errors import ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, TeardownPayload
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.ports.work_status import ChangeTarget, RecordedChange, WorkState
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL
from kdive.security import audit
from kdive.services.effects import (
    UNKNOWN_RESULT_REASON,
    Effect,
    EffectOperation,
    EffectResult,
    Hold,
    is_held,
    last_change,
    made_in_boot,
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
# The advice is read long after it was saved, so it must stay true whatever has run since.
_UNKNOWN_ADVICE = {
    EffectOperation.PROVISION: "recovery fails the System and queues a teardown of what is left, "
    "unless one was already requested; call systems.teardown only if that job fails or is canceled",
    EffectOperation.TEARDOWN: "call systems.teardown to repeat it",
}


async def recover_unfinished_effects(
    conn: AsyncConnection, resolver: ProviderResolver, *, boot_id_path: Path = _BOOT_ID
) -> int:
    """Close each unfinished change that has both proofs; return how many were closed.

    The proofs are that the worker which made the call is finished or dead, and that the provider
    can no longer act on it. Without both, the change stays open and keeps its System held.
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
        RecordedChange(effect.job_id, effect.claim_number, effect.operation),
        ChangeTarget(effect.system_id, effect.domain_name),
    )
    if answer.found is not None:
        return EffectResult(answer.found.value)
    if answer.state is not WorkState.UNKNOWN:
        return None
    presence = runtime.domain_presence
    # A fault here propagates: a target that cannot be reached stays held.
    gone = presence is not None and not presence.is_defined(effect.domain_name)
    if gone and same_daemon and effect.operation == EffectOperation.TEARDOWN:
        # Teardown removes the domain before its files, so files may remain.
        return EffectResult.PARTIAL
    return EffectResult.UNKNOWN if hold.host_rebooted else None


async def _close(conn: AsyncConnection, effect: Effect, result: EffectResult) -> bool:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, effect.system_id):
        await conn.execute("SELECT 1 FROM jobs WHERE id = %s FOR UPDATE", (effect.job_id,))
        cursor = await conn.execute(
            "UPDATE effects SET closed_at = clock_timestamp(), result = %s, "
            "closed_by = 'recovery' WHERE id = %s AND closed_at IS NULL",
            (result.value, effect.id),
        )
        if cursor.rowcount != 1:
            return False
        if result is EffectResult.UNKNOWN:
            await _fail_job(conn, effect)
        system = await SYSTEMS.get(conn, effect.system_id)
        if system is not None:
            await _audit(conn, system, effect.operation, f"held->recovered:{result.value}")
    return True


async def _fail_job(conn: AsyncConnection, effect: Effect) -> None:
    """Fail the job whose change has an unknown result, so that no attempt repeats the change.

    A job that already failed keeps its category and message but gets the reason, so that its reader
    learns that no retry follows. A canceled job, or one that a new request has restarted since, is
    left alone. A later claim is not: while the change is unfinished, none can be a new request.
    """
    operation = EffectOperation(effect.operation)
    message = (
        f"the {operation} was interrupted and its result is unknown; "
        f"it is not repeated automatically; {_UNKNOWN_ADVICE[operation]}"
    )
    context: dict[str, str] = {"failure_detail_reason": UNKNOWN_RESULT_REASON}
    if operation is EffectOperation.TEARDOWN:
        context["teardown_recovery_reason"] = "teardown_result_unknown"
    await conn.execute(
        "UPDATE jobs SET state = 'failed', failure_context = failure_context || %s "
        "|| jsonb_build_object('failure_message', "
        "concat_ws('; ', failure_context->>'failure_message', %s::text)), "
        "error_category = CASE state WHEN 'failed' THEN error_category ELSE %s END "
        "WHERE id = %s AND attempt > 0 AND state = ANY(%s)",
        (
            Jsonb(context),
            message,
            ErrorCategory.INFRASTRUCTURE_FAILURE.value,
            effect.job_id,
            [JobState.QUEUED.value, JobState.RUNNING.value, JobState.FAILED.value],
        ),
    )


async def settle_systems_of_ended_jobs(
    conn: AsyncConnection, artifact_store: RetiredKeyBatchDeleter
) -> int:
    """Settle each System whose provision or teardown job ended before it could; return how many.

    That happens when a job is canceled, or loses its last attempt, while its change is running.
    An on-demand pass has the server role, which may settle a provision but not a teardown; the
    next scheduled pass settles that.
    """
    rows = await _all(
        conn,
        "SELECT s.id FROM systems s WHERE s.state = ANY(%s) "
        "AND NOT EXISTS (SELECT 1 FROM effects e WHERE e.system_id = s.id AND e.closed_at IS NULL) "
        "AND EXISTS (SELECT 1 FROM jobs j WHERE j.payload->>'system_id' = s.id::text "
        "  AND j.kind = CASE s.state WHEN 'provisioning' THEN 'provision' ELSE 'teardown' END "
        "  AND j.state IN ('failed', 'canceled') AND NOT (j.payload ? 'authority_system_v1')) "
        "AND (s.state = 'provisioning' OR EXISTS (SELECT 1 FROM effects e "
        "  WHERE e.system_id = s.id AND e.operation = 'teardown' AND e.result = 'completed')) "
        "ORDER BY s.updated_at LIMIT %s",
        (
            [SystemState.PROVISIONING.value, SystemState.TEARING_DOWN.value],
            _UNSETTLED_LIMIT,
        ),
    )
    settled = 0
    for row in rows:
        try:
            settled += await _settle(conn, row["id"], artifact_store)
        except Exception:  # noqa: BLE001 - one stuck System must not block the others
            _log.warning(
                "reconciler: system %s could not be settled after its job ended",
                row["id"],
                exc_info=True,
            )
    return settled


async def _settle(
    conn: AsyncConnection, system_id: UUID, artifact_store: RetiredKeyBatchDeleter
) -> bool:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None or await is_held(conn, system_id):
            return False
        if system.state is SystemState.PROVISIONING:
            return await _fail_provision(conn, system)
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


async def _fail_provision(conn: AsyncConnection, system: System) -> bool:
    """Fail a System whose provision ended, and queue the teardown of anything it may have left.

    The teardown belongs to the provision's own request. Repair admits it, so it has no automatic
    retry (ADR-0843). An existing teardown job, whatever its state, is left as it is.
    """
    job = await _ended_job(conn, system.id, JobKind.PROVISION)
    if job is None:
        return False
    recorded = job["error_category"]
    category = (
        ErrorCategory.INFRASTRUCTURE_FAILURE
        if recorded in (None, ErrorCategory.LEASE_EXPIRED.value)
        else ErrorCategory(recorded)
    )
    await SYSTEMS.update_state(conn, system.id, SystemState.FAILED)
    await record_system_failure_category(conn, system.id, category)
    await _audit(conn, system, "provision", "provisioning->failed")
    last = await last_change(conn, system.id)
    if last is not None and last.result != EffectResult.NOTHING:
        _, queued = await queue.enqueue_with_status(
            conn,
            JobKind.TEARDOWN,
            TeardownPayload(system_id=str(system.id), automatic_teardown_replay_v1="consumed"),
            Authorizing.model_validate(job["authorizing"]),
            f"{system.id}:teardown",
        )
        if queued:
            await _audit(conn, system, "teardown", "teardown:queued")
    return True


async def _ended_job(
    conn: AsyncConnection, system_id: UUID, kind: JobKind
) -> dict[str, Any] | None:
    """Return the System's latest ``kind`` job if it failed or was canceled."""
    job = await _one(
        conn,
        "SELECT state, error_category, authorizing, payload ? 'authority_system_v1' AS marked "
        "FROM jobs WHERE kind = %s AND payload->>'system_id' = %s "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (kind.value, str(system_id)),
    )
    ended = (JobState.FAILED.value, JobState.CANCELED.value)
    return job if job and job["state"] in ended and not job["marked"] else None


async def _audit(conn: AsyncConnection, system: System, operation: str, transition: str) -> None:
    await audit.record_system(
        conn,
        principal=SYSTEM_RECONCILER_PRINCIPAL,
        event=audit.AuditEvent(
            tool=f"systems.{operation}",
            object_kind="systems",
            object_id=system.id,
            transition=transition,
            args={"system_id": str(system.id)},
            project=system.project,
        ),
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
