"""Job-row repair for the reconciler."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import RUNS
from kdive.domain.capacity.state import JobState
from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import JobKind, run_failure_eligible_states
from kdive.jobs.payloads import PayloadValidationError, TeardownPayload, run_id_from_payload
from kdive.services.systems.reclaim import (
    RetiredKeyBatchDeleter,
    reclaim_system_core_after_provider_teardown,
)

_log = logging.getLogger(__name__)

_FAILED_JOB_STATE_VALUE = JobState.FAILED.value
_RUNNING_JOB_STATE_VALUE = JobState.RUNNING.value
_LEASE_EXPIRED_CATEGORY_VALUE = ErrorCategory.LEASE_EXPIRED.value
_TERMINAL_AUTHORITY_SYSTEM_REPAIR_LIMIT = 100

# Only commit_external_boot_authority_result may terminalize an authority-marked job
# (0122_external_boot_authority.sql:731), which writes the jobs row under SECURITY DEFINER.
# 0122 also fenced the generic finalizers, but this sweep is raw SQL and was never fenced --
# it was simply unreachable, because a marked job could not be claimed and so never held a
# lease that could lapse. 0127_reopen_external_boot_claim_lane.sql makes it reachable, so the
# predicate has to be explicit here: failing one of these jobs would drive its Run to failed
# from outside the commit that owns authority state.
_EXTERNAL_BOOT_AUTHORITY_MARKER = "external_boot_authority_v1"
_AUTHORITY_SYSTEM_MARKER = "authority_system_v1"


async def _repair_terminal_authority_system_provisions(conn: AsyncConnection) -> int:
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "SELECT public.repair_terminal_authority_system_attempts(%s)",
            (_TERMINAL_AUTHORITY_SYSTEM_REPAIR_LIMIT,),
        )
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError("authority System terminal provision repair returned no result")
    return int(row[0])


async def _discharge_exhausted_authority_system_provisions(conn: AsyncConnection) -> int:
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "SELECT public.discharge_exhausted_authority_system_provisions(%s)",
            (_TERMINAL_AUTHORITY_SYSTEM_REPAIR_LIMIT,),
        )
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError("authority System exhausted provision discharge returned no result")
    return int(row[0])


async def _authority_system_teardown_candidates(
    conn: AsyncConnection,
) -> list[tuple[UUID, int, UUID, int, str, str]]:
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "SELECT * FROM public.list_authority_system_teardown_repairs(%s)",
            (_TERMINAL_AUTHORITY_SYSTEM_REPAIR_LIMIT,),
        )
        rows = await cur.fetchall()
    return [
        (authority_id, generation, system_id, sequence, journal_digest, receipt_digest)
        for authority_id, generation, system_id, sequence, journal_digest, receipt_digest in rows
    ]


async def _finalize_authority_system_teardown(
    conn: AsyncConnection,
    candidate: tuple[UUID, int, UUID, int, str, str],
) -> str:
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "SELECT public.finalize_authority_system_teardown_repair(%s,%s,%s,%s,%s,%s)",
            candidate,
        )
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError("authority System terminal teardown repair returned no result")
    return str(row[0])


async def _mark_authority_system_teardown_retry(
    conn: AsyncConnection,
    candidate: tuple[UUID, int, UUID, int, str, str],
) -> None:
    try:
        async with conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                "SELECT public.mark_authority_system_teardown_repair_retry(%s,%s,%s,%s,%s,%s)",
                candidate,
            )
            if await cur.fetchone() is None:
                raise RuntimeError("authority System teardown retry marker returned no result")
    except Exception:  # noqa: BLE001 - a retry-ordering failure must not stop healthy siblings
        _log.warning(
            "reconciler: authority System teardown retry ordering failed for attempt %s "
            "(System %s); retaining its selection priority",
            candidate[0],
            candidate[2],
            exc_info=True,
        )


async def repair_terminal_authority_system_attempts(
    conn: AsyncConnection, artifact_store: RetiredKeyBatchDeleter
) -> int:
    """Consume a bounded batch of durable authority-System terminal receipts.

    Provision receipts can commit entirely in SQL. A preactivation-absence receipt first runs the
    idempotent core cleanup; its exact SQL finalizer refuses success until the durable cleanup facts
    are absent. Per-System failures retain the candidate and rotate its retry priority behind
    untouched receipts.
    Last, an exhausted provision job whose System that receipt proved absent is canceled
    (ADR-0754), so a teardown finalized here or by its worker settles its stranded predecessor.
    """
    repaired = await _repair_terminal_authority_system_provisions(conn)
    for candidate in await _authority_system_teardown_candidates(conn):
        authority_id, _generation, system_id, _sequence, _journal_digest, _receipt_digest = (
            candidate
        )
        try:
            await reclaim_system_core_after_provider_teardown(
                conn,
                artifact_store,
                system_id,
                reclaim_snapshot_ledger=True,
                reclaim_device_ledger=True,
                discharge_mutation_obligations=True,
            )
            status = await _finalize_authority_system_teardown(conn, candidate)
        except Exception:  # noqa: BLE001 - retain this candidate and continue the bounded batch
            _log.warning(
                "reconciler: authority System teardown repair failed for attempt %s (System %s); "
                "retrying next pass",
                authority_id,
                system_id,
                exc_info=True,
            )
            await _mark_authority_system_teardown_retry(conn, candidate)
            continue
        if status == "applied":
            repaired += 1
        elif status == "cleanup-required":
            _log.warning(
                "reconciler: authority System teardown attempt %s still has core cleanup "
                "(System %s); retrying next pass",
                authority_id,
                system_id,
            )
            await _mark_authority_system_teardown_retry(conn, candidate)
        elif status == "superseded":
            _log.info(
                "reconciler: authority System teardown attempt %s was superseded (System %s)",
                authority_id,
                system_id,
            )
        elif status == "conflict":
            _log.error(
                "reconciler: authority System teardown attempt %s conflicts with consumed "
                "receipt (System %s)",
                authority_id,
                system_id,
            )
        else:
            raise RuntimeError("authority System teardown repair returned an invalid status")
    return repaired + await _discharge_exhausted_authority_system_provisions(conn)


def _lease_expiry_evidence(kind: str, payload: object, dedup_key: str) -> dict[str, str]:
    """Only an ordinary same-System teardown can earn the ADR-0872 replay allowance."""
    if kind != JobKind.TEARDOWN.value:
        return {}
    try:
        teardown = TeardownPayload.model_validate(payload)
    except ValidationError:
        return {}
    if dedup_key != f"{UUID(teardown.system_id)}:teardown":
        return {}
    reason = (
        "teardown_automatic_replay_exhausted"
        if teardown.automatic_teardown_replay_v1 is not None
        else "teardown_automatic_replay_available"
    )
    return {"teardown_recovery_reason": reason}


async def repair_abandoned_jobs(conn: AsyncConnection) -> int:
    """Dead-letter zombie jobs the worker can never reclaim, compensating their Run.

    Authority-marked jobs are skipped because their receipt-specific SQL commit or repair path
    exclusively owns terminalization. Writing one here would split the job transition from its
    authority ownership and receipt consumption. The exception is an external-boot job no
    receipt can ever finish — a non-teardown job with no `allocating` or `current` authority, or
    one past the acknowledged-retry grant bound whose head proves no mutation, whose authority it
    retires or supersedes first — which `dead_letter_unowned_external_boot_jobs` (migrations 0162
    and 0165, ADR-0620, ADR-0711) ends under the job-row lock the receipt paths also take.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, attempt, worker_id, created_at, kind, payload, dedup_key FROM jobs "
            "WHERE state = %s AND lease_expires_at < now() "
            "  AND attempt >= max_attempts "
            "  AND NOT (payload ? %s) "
            "  AND NOT (payload ? %s)",
            (
                _RUNNING_JOB_STATE_VALUE,
                _EXTERNAL_BOOT_AUTHORITY_MARKER,
                _AUTHORITY_SYSTEM_MARKER,
            ),
        )
        candidates = await cur.fetchall()
    swept = 0
    for candidate in candidates:
        job_id = candidate["id"]
        payload_error = None
        try:
            run_id = run_id_from_payload(JobKind(candidate["kind"]), candidate["payload"])
        except PayloadValidationError as exc:
            run_id = None
            payload_error = exc
        run_lock = (
            advisory_xact_lock(conn, LockScope.RUN, run_id) if run_id is not None else nullcontext()
        )
        async with conn.transaction(), run_lock, conn.cursor(row_factory=dict_row) as cur:
            evidence = _lease_expiry_evidence(
                candidate["kind"], candidate["payload"], candidate["dedup_key"]
            )
            await cur.execute(
                "UPDATE jobs SET state = %s, error_category = %s, "
                "failure_context = failure_context || %s "
                "WHERE id = %s AND state = %s AND attempt = %s AND created_at = %s "
                "  AND worker_id IS NOT DISTINCT FROM %s AND kind = %s AND payload = %s "
                "  AND dedup_key = %s AND lease_expires_at < clock_timestamp() "
                "  AND attempt >= max_attempts "
                "  AND NOT (payload ? %s) AND NOT (payload ? %s) RETURNING id, kind",
                (
                    _FAILED_JOB_STATE_VALUE,
                    _LEASE_EXPIRED_CATEGORY_VALUE,
                    Jsonb(evidence),
                    job_id,
                    _RUNNING_JOB_STATE_VALUE,
                    candidate["attempt"],
                    candidate["created_at"],
                    candidate["worker_id"],
                    candidate["kind"],
                    Jsonb(candidate["payload"]),
                    candidate["dedup_key"],
                    _EXTERNAL_BOOT_AUTHORITY_MARKER,
                    _AUTHORITY_SYSTEM_MARKER,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                continue
            if run_id is not None:
                await RUNS.record_terminal_failure(
                    conn,
                    run_id,
                    ErrorCategory.LEASE_EXPIRED,
                    row["id"],
                    eligible_states=run_failure_eligible_states(JobKind(row["kind"])),
                )
        if payload_error is not None:
            _log.warning(
                "reconciler: abandoned job %s has invalid payload; skipping Run compensation: %s",
                job_id,
                payload_error,
            )
        swept += 1
        _log.info("reconciler: abandoned job %s -> failed (lease_expired)", job_id)
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM dead_letter_unowned_external_boot_jobs() AS job(id)")
        unowned_ids = [row["id"] for row in await cur.fetchall()]
    for job_id in unowned_ids:
        _log.info("reconciler: external-boot job %s -> failed (lease_expired)", job_id)
    return swept + len(unowned_ids)
