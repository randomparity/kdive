"""System-row repair for the reconciler."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.remote_module_attempt_obligations import RemoteModuleAttemptObligationRepository
from kdive.db.repositories import (
    SNAPSHOTS,
    SYSTEMS,
    mark_attached_devices_lost,
    record_system_failure_category,
    settle_device,
)
from kdive.domain.capacity.state import (
    AllocationState,
    JobState,
    SnapshotState,
    SystemDeviceState,
    SystemState,
)
from kdive.domain.errors import ErrorCategory, retryable_category
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import (
    EXTERNAL_BOOT_AUTHORITY_MARKER_KEY,
    Authorizing,
    TeardownPayload,
    load_payload,
)
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL
from kdive.security import audit
from kdive.services.debug.detach import detach_audit_event, detach_system_debug_sessions
from kdive.services.effects import EffectOperation, EffectResult, is_held, last_change
from kdive.services.systems.authority_owned import (
    enqueue_control_teardown,
)

_log = logging.getLogger(__name__)

_ACTIVE_JOB_STATE_VALUES = (JobState.QUEUED.value, JobState.RUNNING.value)
_STALLED_TEARING_DOWN_BLOCKING_JOB_STATE_VALUES = (
    *_ACTIVE_JOB_STATE_VALUES,
    JobState.CANCELED.value,
)

_TERMINAL_ALLOCATION_STATES = (
    AllocationState.RELEASED,
    AllocationState.EXPIRED,
    AllocationState.FAILED,
)
_ORPHANED_SYSTEM_TERMINAL_STATES = (SystemState.TORN_DOWN, SystemState.FAILED)
_TERMINAL_ALLOCATION_STATE_VALUES = tuple(state.value for state in _TERMINAL_ALLOCATION_STATES)
_ORPHANED_SYSTEM_TERMINAL_STATE_VALUES = tuple(
    state.value for state in _ORPHANED_SYSTEM_TERMINAL_STATES
)
# A reprovisioning System is left to a later pass: its job or `settle_systems_of_ended_jobs` always
# moves it on. A teardown queued here could wait out the reprovision's own teardown and then repeat
# it after an unknown result, which only an explicit request may do (#3941). Once the System is
# `ready` the lane enqueues, unless a `{uid}:teardown` row already exists. The
# lane never recycles (`NEVER`): a failed or canceled row is left alone for an operator
# `systems.teardown`, and `report_stranded_orphan_teardowns` warns about it once per write (#2978).
_ORPHAN_TEARDOWN_SKIPPED_STATE_VALUES = (
    *_ORPHANED_SYSTEM_TERMINAL_STATE_VALUES,
    SystemState.REPROVISIONING.value,
)

# `tearing_down` is left to `repair_stalled_tearing_down_systems`, which recycles its failed row.
_STRANDED_TEARDOWN_EXCLUDED_STATE_VALUES = (
    *_ORPHAN_TEARDOWN_SKIPPED_STATE_VALUES,
    SystemState.TEARING_DOWN.value,
)
_STRANDED_TEARDOWN_SQL = (
    "SELECT s.id, j.id AS job_id, j.state, j.error_category, j.updated_at, "
    "       (j.payload ? 'authority_system_v1' OR j.payload ? %s) AS authority_marked "
    "FROM systems s "
    "JOIN allocations a ON a.id = s.allocation_id "
    "JOIN jobs j ON j.dedup_key = s.id::text || ':teardown' "
    "WHERE s.state <> ALL(%s) AND a.state = ANY(%s) AND j.state = ANY(%s)"
)
_STUCK_TEARING_DOWN_RUNBOOK = "docs/operating/runbooks/stuck-tearing-down-system.md"
_EXTERNAL_BOOT_ACTIVATIONS = ExternalBootActivationRepository()
_AUTHORITY_TEARDOWN_PAYLOAD_KEYS = frozenset(
    {"authority_system_v1", EXTERNAL_BOOT_AUTHORITY_MARKER_KEY}
)

# Pacing with a stated limit, not a fence (ADR-0634). An operator `jobs.cancel` takes a teardown
# job out of `queued`/`running` while its handler keeps running to completion, so job state alone
# does not bound the window; the teardown job's own `updated_at` does, because nothing but that
# teardown writes it.
_TEARDOWN_SETTLE = timedelta(minutes=15)
# Shared, because the candidate query and the locked re-read have to defer on the same thing. It
# contributes the active-state list and the settle window, in that order, as the last two
# parameters of whichever query embeds it. Both teardown families enqueue at
# `_teardown_dedup_key(system_id)` and `jobs.dedup_key` is UNIQUE, so the one row either query
# matches carries that System's whole teardown history.
_TEARDOWN_IN_FLIGHT = "(j.state = ANY(%s) OR j.updated_at > now() - %s)"
# Candidates per pass, matching the sibling repairs' bound (`repairs/jobs.py:28`,
# `repairs/external_boot.py:46`). The lane is self-draining, so a bound costs passes rather than
# coverage, and it keeps a first pass over an unmeasured backlog from delaying the rest of the
# catalog -- `module_volume_reap_jobs_enqueued`, the sweep that consumes these discharges, most of
# all. `ORDER BY` is what makes each pass a stable prefix instead of an arbitrary subset.
_LEAKED_MUTATION_REPAIR_LIMIT = 100
_STALLED_TEARING_DOWN_REPAIR_LIMIT = 100
_STALLED_REPROVISIONING_REPAIR_LIMIT = 100
# A reprovision job row blocks the stalled-reprovisioning lane while a handler may still write the
# provider disk behind it (#2980, ADR-0435). `queued`/`running` block at any age. A non-capture
# handler is not cancelled when its heartbeat stops (`jobs/worker.py` `_dispatch`), so three
# terminal rows can hide a live one and block for `_TEARDOWN_SETTLE` after their last write: a
# `canceled` row (`jobs.cancel` leaves the handler running), `failed`/`lease_expired` (written by
# `repair_abandoned_jobs` over a lapsed attempt), and `failed` at `attempt > 1` (a reclaimed
# attempt that failed while the lapsed one may still run). A `failed` row at `attempt = 1` without
# `lease_expired` was written after the only handler returned, so it settles at once. Matched on
# kind and payload because the dedup key `{uid}:reprovision:{digest}` is per profile.
_REPROVISION_BLOCKING = (
    "EXISTS ( "
    "    SELECT 1 FROM jobs j "
    "    WHERE j.kind = %s "
    "      AND j.payload->>'system_id' = s.id::text "
    "      AND (j.state = ANY(%s) "
    "           OR ((j.state = %s OR (j.state = %s AND (j.error_category = %s OR j.attempt > 1))) "
    "               AND j.updated_at > now() - %s)) "
    "  )"
)
_REPROVISION_BLOCKING_PARAMS = (
    JobKind.REPROVISION.value,
    list(_ACTIVE_JOB_STATE_VALUES),
    JobState.CANCELED.value,
    JobState.FAILED.value,
    ErrorCategory.LEASE_EXPIRED.value,
    _TEARDOWN_SETTLE,
)
_STALLED_REPROVISIONING_CANDIDATES_SQL = (
    "SELECT s.id FROM systems s "
    f"WHERE s.state = %s AND NOT {_REPROVISION_BLOCKING} "
    "AND (%s::uuid IS NULL OR s.id > %s) "
    "ORDER BY s.id "
    "LIMIT %s"
)
_STALLED_REPROVISIONING_RECHECK_SQL = (
    "SELECT s.project FROM systems s "
    f"WHERE s.id = %s AND s.state = %s AND NOT {_REPROVISION_BLOCKING}"
)
# An activation that is neither terminal-and-cleaned nor absent still owns a recovery path. This
# exact predicate matches `ExternalBootActivationRepository.get_restricting_for_system`; repair
# must not discharge the remote-module mutation while that owner remains (ADR-0652).
_NO_RESTRICTING_EXTERNAL_BOOT_ACTIVATION = (
    "NOT EXISTS ( "
    "    SELECT 1 FROM external_boot_activations activation "
    "    WHERE activation.system_id = s.id "
    "      AND (activation.state NOT IN ('recovered', 'abandoned', 'torn_down') "
    "           OR NOT activation.cleanup_complete) "
    "  )"
)
_LEAKED_MUTATION_CANDIDATES_SQL = (
    "SELECT DISTINCT o.system_id "
    "FROM remote_module_attempt_obligations o "
    "JOIN systems s ON s.id = o.system_id "
    "WHERE o.mutation_discharged_at IS NULL "
    "  AND s.state = ANY(%s) "
    f"  AND {_NO_RESTRICTING_EXTERNAL_BOOT_ACTIVATION} "
    "  AND NOT EXISTS ( "
    "    SELECT 1 FROM jobs j "
    "    WHERE j.dedup_key = s.id::text || ':teardown' "
    f"      AND {_TEARDOWN_IN_FLIGHT} "
    "  ) "
    "AND (%s::uuid IS NULL OR o.system_id > %s) "
    "ORDER BY o.system_id "
    "LIMIT %s"
)
_LEAKED_MUTATION_CANDIDATE_RECHECK_SQL = (
    "SELECT 1 FROM systems s "
    "WHERE s.id = %s "
    "  AND s.state = ANY(%s) "
    f"  AND {_NO_RESTRICTING_EXTERNAL_BOOT_ACTIVATION} "
    "  AND NOT EXISTS ( "
    "    SELECT 1 FROM jobs j "
    "    WHERE j.dedup_key = s.id::text || ':teardown' "
    f"      AND {_TEARDOWN_IN_FLIGHT} "
    "  )"
)


@dataclass(slots=True)
class TeardownWarningHistory:
    """One runner's current warning observations, pruned by each repair (ADR-0841)."""

    stranded: dict[UUID, datetime] = field(default_factory=dict)
    stalled: dict[UUID, str] = field(default_factory=dict)


@dataclass(slots=True)
class SystemRepairProgress:
    """One runner's independent last-inspected System IDs (ADR-0842, ADR-0852).

    ``after`` retains the historical stalled-teardown constructor and field contract.
    """

    after: UUID | None = None
    leaked_mutation_after: UUID | None = None
    stalled_reprovision_after: UUID | None = None
    unsettled_after: UUID | None = None


# Preserve the existing standalone progress import and constructor identity.
StalledTeardownProgress = SystemRepairProgress


async def repair_orphaned_systems(conn: AsyncConnection) -> int:
    """Enqueue an idempotent GC teardown for each System whose Allocation is gone."""
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT s.id, s.project FROM systems s "
            "JOIN allocations a ON a.id = s.allocation_id "
            "WHERE s.state <> ALL(%s) "
            "  AND a.state = ANY(%s)",
            (
                list(_ORPHAN_TEARDOWN_SKIPPED_STATE_VALUES),
                list(_TERMINAL_ALLOCATION_STATE_VALUES),
            ),
        )
        candidates = await cur.fetchall()
    enqueued = 0
    for candidate in candidates:
        system_id: UUID = candidate["id"]
        dedup_key = f"{system_id}:teardown"
        try:
            async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute("SELECT state FROM systems WHERE id = %s", (system_id,))
                    fresh = await cur.fetchone()
                    if fresh is None or fresh["state"] in _ORPHAN_TEARDOWN_SKIPPED_STATE_VALUES:
                        continue
                    await cur.execute("SELECT 1 FROM jobs WHERE dedup_key = %s", (dedup_key,))
                    already_queued = await cur.fetchone() is not None
                authorizing = Authorizing(
                    principal=SYSTEM_RECONCILER_PRINCIPAL,
                    agent_session=None,
                    project=candidate["project"],
                )
                system = await SYSTEMS.get(conn, system_id)
                if system is not None:
                    await enqueue_control_teardown(
                        conn, system, authorizing, recycle=queue.JobRecyclePolicy.NEVER
                    )
        except Exception:  # noqa: BLE001 - one malformed System must not starve sibling cleanup
            _log.warning(
                "reconciler: orphaned system teardown admission failed",
                extra={"system_id": str(system_id)},
                exc_info=True,
            )
            continue
        if not already_queued:
            enqueued += 1
            _log.info("reconciler: orphaned system %s -> teardown job enqueued", system_id)
    return enqueued


async def report_stranded_orphan_teardowns(
    conn: AsyncConnection, *, warnings: TeardownWarningHistory | None = None
) -> int:
    """Warn once per stop about an orphaned System whose teardown failed or was canceled (#2978).

    `repair_orphaned_systems` never recycles a failed or canceled `{uid}:teardown` row, so without
    this the System would sit with its Allocation gone and no log line. Read-only: the remedy is the
    operator's `systems.teardown` (or `systems.get` for an authority-marked row, whose re-run
    belongs to the authority path). Returns the number of new warnings, which the loop feeds to
    the repairs counter. Repeated standalone callers supply their own warning history;
    omitting it makes this a one-shot observation.
    """
    history = TeardownWarningHistory() if warnings is None else warnings
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _STRANDED_TEARDOWN_SQL,
            (
                EXTERNAL_BOOT_AUTHORITY_MARKER_KEY,
                list(_STRANDED_TEARDOWN_EXCLUDED_STATE_VALUES),
                list(_TERMINAL_ALLOCATION_STATE_VALUES),
                [JobState.FAILED.value, JobState.CANCELED.value],
            ),
        )
        rows = await cur.fetchall()
    new = [row for row in rows if history.stranded.get(row["id"]) != row["updated_at"]]
    history.stranded.clear()
    history.stranded.update({row["id"]: row["updated_at"] for row in rows})
    for row in new:
        _log.warning(
            "reconciler: orphaned system %s has a %s teardown job %s (%s); it needs an operator %s",
            row["id"],
            row["state"],
            row["job_id"],
            row["error_category"] or "no error category",
            "systems.get" if row["authority_marked"] else "systems.teardown",
        )
    return len(new)


async def _leaked_mutation_candidates(
    conn: AsyncConnection, *, after: UUID | None = None
) -> list[UUID]:
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _LEAKED_MUTATION_CANDIDATES_SQL,
            (
                list(_ORPHANED_SYSTEM_TERMINAL_STATE_VALUES),
                list(_ACTIVE_JOB_STATE_VALUES),
                _TEARDOWN_SETTLE,
                after,
                after,
                _LEAKED_MUTATION_REPAIR_LIMIT,
            ),
        )
        return [row["system_id"] for row in await cur.fetchall()]


async def _repair_leaked_mutation_candidate(
    conn: AsyncConnection, system_id: UUID, obligations: RemoteModuleAttemptObligationRepository
) -> int:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        # The terminal state, teardown window, and recovery-owner absence are re-read
        # together under the System lock. Activation creation uses the same lock, so a
        # recovery owner cannot appear between this check and the discharge below.
        async with conn.cursor() as cur:
            await cur.execute(
                _LEAKED_MUTATION_CANDIDATE_RECHECK_SQL,
                (
                    system_id,
                    list(_ORPHANED_SYSTEM_TERMINAL_STATE_VALUES),
                    list(_ACTIVE_JOB_STATE_VALUES),
                    _TEARDOWN_SETTLE,
                ),
            )
            if await cur.fetchone() is None or await is_held(conn, system_id):
                return 0
        discharged = await obligations.worker_discharge_system_mutation_obligations(conn, system_id)
    return discharged


async def repair_leaked_mutation_obligations(
    conn: AsyncConnection, *, progress: SystemRepairProgress | None = None
) -> int:
    """Discharge eligible terminal-System obligations (ADR-0634, ADR-0652).

    The teardown handler commits `torn_down` before the discharge that follows it, and a failed
    System can similarly retain an open obligation after its lifecycle work ends. Both terminal
    states otherwise leave `retained_owners` holding the attempt's volumes out of the module-volume
    sweep. A failed System is eligible only after its external-boot recovery owner is absent.
    Returns the number of obligation rows discharged.

    A candidate is deferred while its teardown job is active *or* terminal within
    `_TEARDOWN_SETTLE`; ADR-0634 carries why job state alone is not enough and what the window
    does not cover. Bounded at `_LEAKED_MUTATION_REPAIR_LIMIT` candidates per pass, so a backlog
    drains over several passes rather than holding up the rest of the catalog in one.

    Repeated callers may supply runner-owned progress (ADR-0852). Handled failures and
    guarded skips advance the hint; cancellation leaves the interrupted candidate retryable.
    """
    if progress is None:
        progress = SystemRepairProgress()
    candidates = await _leaked_mutation_candidates(conn, after=progress.leaked_mutation_after)
    if not candidates and progress.leaked_mutation_after is not None:
        candidates = await _leaked_mutation_candidates(conn)
    if not candidates:
        progress.leaked_mutation_after = None
    obligations = RemoteModuleAttemptObligationRepository()
    discharged_rows = 0
    failures = 0
    for system_id in candidates:
        try:
            discharged = await _repair_leaked_mutation_candidate(conn, system_id, obligations)
        except Exception:  # noqa: BLE001 - one System must not starve the rest of the batch
            failures += 1
            _log.warning(
                "reconciler: leaked mutation obligation discharge failed for system %s; "
                "retrying on a later pass",
                system_id,
                exc_info=True,
            )
            discharged = 0
        progress.leaked_mutation_after = system_id
        if discharged:
            discharged_rows += discharged
            _log.info(
                "reconciler: terminal system %s had %d leaked mutation obligation(s) discharged",
                system_id,
                discharged,
            )
    if failures:
        # Per-candidate isolation keeps a failure out of `ReconcileReport.failures`, and a pass
        # that discharged nothing returns 0 — byte-identical to a database with nothing to repair,
        # so without this line a systematic cause is silent (ADR-0634). Fires on any failure, not
        # only a total one: a denial that begins mid-batch is the same defect caught earlier.
        _log.error(
            "reconciler: %d of %d leaked mutation obligation candidates failed this pass; "
            "the repair count of %d is a floor, not a measure of what needed repairing",
            failures,
            len(candidates),
            discharged_rows,
        )
    return discharged_rows


def gone_system_state_values() -> tuple[str, ...]:
    """Return terminal System states used by collector GC."""
    return _ORPHANED_SYSTEM_TERMINAL_STATE_VALUES


def _warn_stalled_teardown_once(
    history: TeardownWarningHistory, system_id: UUID, cause: str, message: str, *args: object
) -> None:
    if history.stalled.get(system_id) == cause:
        return
    history.stalled[system_id] = cause
    _log.warning(message, system_id, *args)


def _warn_marked_stalled_teardown(
    history: TeardownWarningHistory, system_id: UUID, existing: Job
) -> None:
    if EXTERNAL_BOOT_AUTHORITY_MARKER_KEY in existing.payload:
        cause, remedy = (
            "authority_marked",
            "this lane never replaces it, so re-run systems.teardown",
        )
    else:
        cause, remedy = "authority_system_marked", "no supported exit exists for it"
    _warn_stalled_teardown_once(
        history,
        system_id,
        cause,
        "reconciler: system %s is stuck in tearing_down behind authority-marked teardown job %s "
        "(%s); %s (%s)",
        existing.id,
        existing.state.value,
        remedy,
        _STUCK_TEARING_DOWN_RUNBOOK,
    )


async def _stalled_teardown_candidates(
    conn: AsyncConnection, *, after: UUID | None = None
) -> list[UUID]:
    """Read one bounded System-ID page without changing its durable eligibility."""
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT s.id FROM systems s "
            "WHERE s.state = %s "
            "  AND NOT EXISTS ( "
            "    SELECT 1 FROM jobs j "
            "    WHERE j.dedup_key = s.id::text || ':teardown' "
            "      AND j.state = ANY(%s) "
            "  ) "
            "AND (%s::uuid IS NULL OR s.id > %s) "
            "ORDER BY s.id "
            "LIMIT %s",
            (
                SystemState.TEARING_DOWN.value,
                list(_STALLED_TEARING_DOWN_BLOCKING_JOB_STATE_VALUES),
                after,
                after,
                _STALLED_TEARING_DOWN_REPAIR_LIMIT,
            ),
        )
        candidates: list[UUID] = [row["id"] for row in await cur.fetchall()]
    return candidates


def _stalled_teardown_replay_denial(existing: Job, system_id: UUID) -> str | None:
    """Require positive finalizer evidence and an unused allowance (ADRs 0843, 0872)."""
    try:
        payload = load_payload(existing, TeardownPayload)
        if UUID(payload.system_id) != system_id:
            return "teardown_replay_evidence_invalid"
    except ValueError:  # Typed payload decoding and UUID parsing fail closed to operator recovery.
        return "teardown_replay_evidence_invalid"
    if payload.automatic_teardown_replay_v1 is not None:
        return "teardown_automatic_replay_exhausted"
    if (
        existing.state is not JobState.FAILED
        or existing.attempt < existing.max_attempts
        or existing.error_category is None
        or (
            existing.error_category is not ErrorCategory.LEASE_EXPIRED
            and not retryable_category(existing.error_category)
        )
        or existing.failure_context.get("teardown_recovery_reason")
        != "teardown_automatic_replay_available"
    ):
        return "teardown_terminal_failure"
    return None


async def _repair_stalled_teardown_candidate(
    conn: AsyncConnection, system_id: UUID, history: TeardownWarningHistory
) -> bool:
    """Inspect one System, returning admission after its transaction context exits."""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None or system.state is not SystemState.TEARING_DOWN:
            return False
        if await is_held(conn, system_id):
            return False  # its one automatic replay is kept until the hold is released (#3940)
        existing = await queue.get_by_dedup_key(conn, f"{system_id}:teardown")
        if existing is not None and existing.state in {
            JobState.QUEUED,
            JobState.RUNNING,
            JobState.CANCELED,
        }:
            return False
        if existing is not None and _AUTHORITY_TEARDOWN_PAYLOAD_KEYS & existing.payload.keys():
            _warn_marked_stalled_teardown(history, system_id, existing)
            return False
        activation = await _EXTERNAL_BOOT_ACTIVATIONS.get_latest_for_system(conn, system_id)
        # A settled activation's ordinary teardown is the worker's (ADR-0816, #3551).
        if activation is not None and not await _EXTERNAL_BOOT_ACTIVATIONS.is_settled(
            conn, activation.id
        ):
            _warn_stalled_teardown_once(
                history,
                system_id,
                "external_boot_history",
                "reconciler: system %s is stuck in tearing_down with external-boot "
                "activation %s; the ordinary teardown is refused "
                "(external_boot_teardown_not_supported), so no job is requeued; run "
                "systems.teardown (%s)",
                activation.id,
                _STUCK_TEARING_DOWN_RUNBOOK,
            )
            return False
        reason = None if existing is None else _stalled_teardown_replay_denial(existing, system_id)
        last = await last_change(conn, system_id)
        if (
            last is not None
            and last.operation == EffectOperation.TEARDOWN
            and last.result == EffectResult.UNKNOWN
        ):
            reason = "teardown_result_unknown"  # Only an admin may repeat it (#3940).
        if existing is not None and reason is not None:
            _warn_stalled_teardown_once(
                history,
                system_id,
                reason,
                "reconciler: system %s is stuck in tearing_down behind teardown job %s "
                "(%s); %s; inspect jobs.get and systems.get; after correcting a failed job's "
                "cause, re-run systems.teardown with a new or omitted idempotency key (%s)",
                existing.id,
                existing.state.value,
                reason,
                _STUCK_TEARING_DOWN_RUNBOOK,
            )
            return False
        _, admitted = await queue.enqueue_with_status(
            conn,
            JobKind.TEARDOWN,
            TeardownPayload(system_id=str(system_id), automatic_teardown_replay_v1="consumed"),
            Authorizing(
                principal=SYSTEM_RECONCILER_PRINCIPAL,
                agent_session=None,
                project=system.project,
            ),
            f"{system_id}:teardown",
            recycle=queue.JobRecyclePolicy.FAILED,
        )
    return admitted


async def repair_stalled_tearing_down_systems(
    conn: AsyncConnection,
    *,
    warnings: TeardownWarningHistory | None = None,
    progress: SystemRepairProgress | None = None,
) -> int:
    """Requeue ordinary teardown when its durable fence outlives its retryable job.

    The `tearing_down` marker stays put until the worker proves provider absence, discharges
    mutation obligations, and commits `torn_down` in one transaction. A failed or missing job
    would otherwise strand that marker on a live Allocation. Allow one automatic admission per
    current request, consuming its durable payload allowance with enqueue (ADR-0843). Only explicit
    worker retry exhaustion or reaper lease-expiry evidence permits a failed-job recycle; other
    outcomes need systems.teardown with a new or omitted idempotency key. A canceled
    job is an operator stop, and queued/running jobs remain owned by the normal worker retry path.

    A System with an unsettled external-boot activation is skipped: the worker refuses its
    unmarked teardown as a terminal conflict, so recycling it would only produce another failed
    attempt. An authority-marked prior row is never overwritten (#3015, ADR-0620).
    Each skip, including a non-active authority-marked prior row, logs one WARNING per System
    and cause. The stalled warning map is pruned to the selected page (#3026), so page eviction
    can allow another warning after wrap.
    Repeated standalone callers supply warning history and progress; omitted state is one-shot.
    Each pass inspects at most 100 candidates, advancing after ordinary results or handled errors;
    cancellation retries the interrupted candidate (ADR-0842).
    """
    history = TeardownWarningHistory() if warnings is None else warnings
    if progress is None:
        progress = SystemRepairProgress()
    candidates = await _stalled_teardown_candidates(conn, after=progress.after)
    if not candidates and progress.after is not None:
        candidates = await _stalled_teardown_candidates(conn)
    if not candidates:
        progress.after = None
    for gone in history.stalled.keys() - set(candidates):
        del history.stalled[gone]
    requeued = 0
    for system_id in candidates:
        try:
            admitted = await _repair_stalled_teardown_candidate(conn, system_id, history)
        except Exception:  # noqa: BLE001 - one stuck System must not starve the repair lane
            _log.warning(
                "reconciler: stalled teardown replay failed for system %s; "
                "retrying on a later pass",
                system_id,
                exc_info=True,
            )
            admitted = False
        progress.after = system_id
        if admitted:
            requeued += 1
            _log.info(
                "reconciler: stalled tearing-down system %s -> teardown job queued", system_id
            )
    return requeued


async def repair_stalled_crashing_systems(conn: AsyncConnection) -> int:
    """Recover a `crashing` System whose force_crash job can never run again -> `crashed`.

    A `crashing` System's force_crash NMI has (overwhelmingly) already fired; if no force_crash
    job is still active (`queued`/`running`) — dead-lettered `failed`, operator-`canceled`, or the
    invariant-only absent row — the handler stopped before finalize, so the System would strand
    forever with power blocked (the R3 limbo). Resolve it evidence-first to `crashed` (ADR-0325):
    the crash workflow (`capture_vmcore` -> teardown) can then proceed. A still-active job — a
    `running` job (valid or lapsed lease with attempts remaining, which a worker re-dequeues) or a
    `queued` job mid-retry — is left to the normal retry path. Runs after `repair_abandoned_jobs`,
    which dead-letters a lease-lapsed-and-exhausted running job to `failed`.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT s.id FROM systems s "
            "WHERE s.state = %s "
            "  AND NOT EXISTS ( "
            "    SELECT 1 FROM jobs j "
            "    WHERE j.dedup_key = s.id::text || ':force_crash' "
            "      AND j.state = ANY(%s) "
            "  )",
            (SystemState.CRASHING.value, list(_ACTIVE_JOB_STATE_VALUES)),
        )
        candidates = [row["id"] for row in await cur.fetchall()]
    recovered = 0
    for system_id in candidates:
        async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
            system = await SYSTEMS.get(conn, system_id)
            if system is None or system.state is not SystemState.CRASHING:
                continue
            if await is_held(conn, system_id):
                continue
            await SYSTEMS.update_state(conn, system_id, SystemState.CRASHED)
            await audit.record_system(
                conn,
                principal=SYSTEM_RECONCILER_PRINCIPAL,
                event=audit.AuditEvent(
                    tool="control.force_crash",
                    object_kind="systems",
                    object_id=system_id,
                    transition="crashing->crashed",
                    args={"system_id": str(system_id)},
                    project=system.project,
                ),
            )
            await _detach_sessions_reconciler(conn, system)
        recovered += 1
        _log.info("reconciler: stalled crashing system %s -> crashed", system_id)
    return recovered


async def repair_stalled_restoring_systems(conn: AsyncConnection) -> int:
    """Recover a `restoring` System whose restore job can never run again -> `failed` (ADR-0378).

    A `restoring` System is fenced (reprovision/power/teardown/snapshot all require `ready`), so a
    restore whose worker died mid-revert, dead-lettered, or was canceled would strand the System in
    `restoring` forever — the R3 limbo. If no `restore` job for this System is still active
    (`queued`/`running`), the handler stopped before committing, and a half-reverted guest is
    indeterminate, so resolve to `failed` (never back to `ready`). A still-active job is left to the
    normal retry path. Runs after `repair_abandoned_jobs`, which dead-letters an exhausted job.

    The `failed` transition carries `restore_incomplete` on `systems.failure_category`, written in
    this transaction (ADR-0513). Without it the System reported the flattened
    `infrastructure_failure` default — and its `retryable: true`, which invites an agent to
    re-drive a System whose disk is indeterminate and which is fenced from every lifecycle op
    anyway. It is stamped only when the restore job explains nothing itself; see
    `_limbo_category`.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT s.id, s.project FROM systems s "
            "WHERE s.state = %s "
            "  AND NOT EXISTS ( "
            "    SELECT 1 FROM jobs j "
            "    WHERE j.kind = %s "
            "      AND j.payload->>'system_id' = s.id::text "
            "      AND j.state = ANY(%s) "
            "  )",
            (SystemState.RESTORING.value, JobKind.RESTORE.value, list(_ACTIVE_JOB_STATE_VALUES)),
        )
        candidates = [(row["id"], row["project"]) for row in await cur.fetchall()]
    recovered = 0
    for system_id, project in candidates:
        async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
            system = await SYSTEMS.get(conn, system_id)
            if system is None or system.state is not SystemState.RESTORING:
                continue
            if await is_held(conn, system_id):
                continue
            await SYSTEMS.update_state(conn, system_id, SystemState.FAILED)
            category = await _limbo_category(
                conn, system_id, JobKind.RESTORE, ErrorCategory.RESTORE_INCOMPLETE
            )
            if category is not None:
                await record_system_failure_category(conn, system_id, category)
            await audit.record_system(
                conn,
                principal=SYSTEM_RECONCILER_PRINCIPAL,
                event=audit.AuditEvent(
                    tool="systems.restore",
                    object_kind="systems",
                    object_id=system_id,
                    transition="restoring->failed",
                    args={"system_id": str(system_id)},
                    project=project,
                ),
            )
        recovered += 1
        _log.info("reconciler: stalled restoring system %s -> failed", system_id)
    return recovered


async def _stalled_reprovision_candidates(
    conn: AsyncConnection, *, after: UUID | None = None
) -> list[UUID]:
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _STALLED_REPROVISIONING_CANDIDATES_SQL,
            (
                SystemState.REPROVISIONING.value,
                *_REPROVISION_BLOCKING_PARAMS,
                after,
                after,
                _STALLED_REPROVISIONING_REPAIR_LIMIT,
            ),
        )
        return [row["id"] for row in await cur.fetchall()]


async def _repair_stalled_reprovision_candidate(conn: AsyncConnection, system_id: UUID) -> bool:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _STALLED_REPROVISIONING_RECHECK_SQL,
                (
                    system_id,
                    SystemState.REPROVISIONING.value,
                    *_REPROVISION_BLOCKING_PARAMS,
                ),
            )
            row = await cur.fetchone()
        if row is None or await is_held(conn, system_id):
            return False
        await SYSTEMS.update_state(conn, system_id, SystemState.FAILED)
        # A stalled reprovision leaves the device set indeterminate (the handler frees
        # backing storage before the provider call), so `attached` no longer holds (#3732).
        await mark_attached_devices_lost(conn, system_id)
        category = await _limbo_category(
            conn, system_id, JobKind.REPROVISION, ErrorCategory.REPROVISION_INCOMPLETE
        )
        if category is not None:
            await record_system_failure_category(conn, system_id, category)
        await audit.record_system(
            conn,
            principal=SYSTEM_RECONCILER_PRINCIPAL,
            event=audit.AuditEvent(
                tool="systems.reprovision",
                object_kind="systems",
                object_id=system_id,
                transition="reprovisioning->failed",
                args={"system_id": str(system_id)},
                project=row["project"],
            ),
        )
    return True


async def repair_stalled_reprovisioning_systems(
    conn: AsyncConnection, *, progress: SystemRepairProgress | None = None
) -> int:
    """Settle a `reprovisioning` System no reprovision job can finish -> `failed` (#2980).

    `reprovisioning` leaves only through the reprovision handler, and since #2928
    `systems.teardown` refuses it and `repair_orphaned_systems` skips it, so a dead-lettered,
    canceled, or absent job strands the System. A half-rebuilt disk is indeterminate, so the
    System goes to `failed` (never back to `ready`), which makes `systems.teardown` reachable.
    `_REPROVISION_BLOCKING` defines which job rows still defer it. The category follows the
    restore lane's ADR-0513 §1a rule (`_limbo_category`). Runs after `repair_abandoned_jobs`.

    Each pass inspects at most 100 candidates using runner-owned progress (ADR-0852).
    Handled failures and guarded skips advance; cancellation retries the interrupted System.
    """
    if progress is None:
        progress = SystemRepairProgress()
    candidates = await _stalled_reprovision_candidates(
        conn, after=progress.stalled_reprovision_after
    )
    if not candidates and progress.stalled_reprovision_after is not None:
        candidates = await _stalled_reprovision_candidates(conn)
    if not candidates:
        progress.stalled_reprovision_after = None
    settled = 0
    for system_id in candidates:
        try:
            repaired = await _repair_stalled_reprovision_candidate(conn, system_id)
        except Exception:  # noqa: BLE001 - one stuck System must not starve the repair lane
            _log.warning(
                "reconciler: stalled reprovision settle failed for system %s; "
                "retrying on a later pass",
                system_id,
                exc_info=True,
            )
            repaired = False
        progress.stalled_reprovision_after = system_id
        if repaired:
            settled += 1
            _log.info("reconciler: stalled reprovisioning system %s -> failed", system_id)
    return settled


async def _limbo_category(
    conn: AsyncConnection, system_id: UUID, kind: JobKind, verdict: ErrorCategory
) -> ErrorCategory | None:
    """Return the verdict to record for a stalled System, or ``None`` to record none (ADR-0513).

    A stalled-state repair's evidence is an **absence** — no `kind` job can run again — so unlike
    the job handler, which classifies a caught exception, it can be holding strictly weaker
    information than the job row. `_resolve_failure_verdict` gives a recorded category precedence
    over the job's, so stamping unconditionally would let `verdict` displace a real reason. Two
    live paths produce one: `restore_handler` binds its snapshotter (and loads its payload)
    *before* the `try` that routes `restoring -> failed`, so a `CategorizedError` there dead-letters
    the job with its own category and never touches System state (`reprovision_handler` resolves
    its binding the same way); and `_record_system_failure` is best-effort, so a swallowed write
    leaves the System in its fenced state beside a job holding both the category and the redacted
    message.

    So record `verdict` only when the newest terminal `kind` job explains nothing: absent, or
    carrying no category, or carrying `lease_expired` — which `repair_abandoned_jobs` stamps
    unconditionally over a job that never recorded a reason of its own, and is a statement about
    the lease rather than about the guest. Otherwise return ``None`` and leave the column NULL,
    which is exactly the ADR-0454 job fallback this repair should defer to.

    The lookup is keyed by the ``jobs.payload->>'system_id'`` expression index (migration 0082) and
    runs once per System actually recovered, inside the transaction that already holds its lock.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT j.error_category FROM jobs j "
            "WHERE j.kind = %s "
            "  AND j.payload->>'system_id' = %s "
            "  AND j.state <> ALL(%s) "
            "ORDER BY j.created_at DESC, j.id DESC LIMIT 1",
            (kind.value, str(system_id), list(_ACTIVE_JOB_STATE_VALUES)),
        )
        row = await cur.fetchone()
    recorded = row["error_category"] if row is not None else None
    if recorded is not None and recorded != ErrorCategory.LEASE_EXPIRED.value:
        _log.info(
            "reconciler: stalled %s system %s has a job category (%s); recording none",
            kind.value,
            system_id,
            recorded,
        )
        return None
    return verdict


async def repair_stalled_creating_snapshots(conn: AsyncConnection) -> int:
    """Recover a `creating` snapshot row whose capture job can never finish -> `failed` (ADR-0378).

    A `SNAPSHOT` worker that died (or a cancel that raced the handler) can strand a `snapshots` row
    in `creating` with no active job. Resolve it to `failed` so the failed-row recycle path can
    reclaim the name; the orphaned libvirt snapshot (if the create materialized) is reaped by a
    same-name re-create's defensive pre-delete, `systems.delete_snapshot`, or teardown's
    `delete_all`. A still-active `snapshot` job is left to the normal retry path.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT sn.id FROM snapshots sn "
            "WHERE sn.state = %s "
            "  AND NOT EXISTS ( "
            "    SELECT 1 FROM jobs j "
            "    WHERE j.kind = %s "
            "      AND j.payload->>'snapshot_id' = sn.id::text "
            "      AND j.state = ANY(%s) "
            "  )",
            (SnapshotState.CREATING.value, JobKind.SNAPSHOT.value, list(_ACTIVE_JOB_STATE_VALUES)),
        )
        candidates = [row["id"] for row in await cur.fetchall()]
    recovered = 0
    for snapshot_id in candidates:
        async with conn.transaction():
            snapshot = await SNAPSHOTS.get(conn, snapshot_id)
            if snapshot is None or snapshot.state is not SnapshotState.CREATING:
                continue
            if await is_held(conn, snapshot.system_id):
                continue
            await SNAPSHOTS.update_state(conn, snapshot_id, SnapshotState.FAILED)
        recovered += 1
        _log.info("reconciler: stalled creating snapshot %s -> failed", snapshot_id)
    return recovered


# The transient device state each job kind owns; a row in one with no active job of any owning
# kind can never settle (ADR-0823). An `unplugging` row is owned by either un-plug kind (ADR-0828).
_DEVICE_OP_KINDS = (
    (SystemDeviceState.PLUGGING, (JobKind.PLUG_DEVICE,)),
    (SystemDeviceState.UNPLUGGING, (JobKind.UNPLUG_DEVICE, JobKind.FORCE_UNPLUG_DEVICE)),
)
_STALLED_DEVICE_DETAIL = (
    "the worker ended before the device operation settled; the device may or may not be in the "
    "guest. Retry systems.unplug_device or systems.force_unplug_device, or plug again."
)

_STALLED_DEVICE_PREDICATE = (
    "d.state = %s "
    "AND NOT EXISTS ( "
    "  SELECT 1 FROM jobs j "
    "  WHERE j.kind = ANY(%s) "
    "    AND j.payload->>'device_id' = d.id::text "
    "    AND j.state = ANY(%s) "
    ")"
)


async def repair_stalled_device_ops(conn: AsyncConnection) -> int:
    """Fail a `plugging`/`unplugging` device row whose job can never finish (ADR-0823).

    A worker that died mid-call, or an operator `jobs.cancel`, strands the row with no active job of
    an owning kind. Move it to `failed` so an un-plug retry can clear it. No provider call
    is made: the state of the device is unknown, and the retry path asks the provider. A row whose
    job is still queued or running is left alone.
    """
    recovered = 0
    for state, kinds in _DEVICE_OP_KINDS:
        parameters = (state.value, [kind.value for kind in kinds], list(_ACTIVE_JOB_STATE_VALUES))
        async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT d.id, d.system_id FROM system_devices d WHERE " + _STALLED_DEVICE_PREDICATE,
                parameters,
            )
            candidates = await cur.fetchall()
        for candidate in candidates:
            device_id, system_id = candidate["id"], candidate["system_id"]
            async with (
                conn.transaction(),
                advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT d.id FROM system_devices d WHERE "
                    + _STALLED_DEVICE_PREDICATE
                    + " AND d.id = %s AND d.system_id = %s",
                    (*parameters, device_id, system_id),
                )
                if await cur.fetchone() is None or await is_held(conn, system_id):
                    continue
                await settle_device(
                    conn, device_id, SystemDeviceState.FAILED, detail=_STALLED_DEVICE_DETAIL
                )
            recovered += 1
            _log.info("reconciler: stalled %s device %s -> failed", state.value, device_id)
    return recovered


async def _detach_sessions_reconciler(conn: AsyncConnection, system: System) -> None:
    """Drive every non-terminal DebugSession of ``system`` to detached (reconciler principal).

    Reuses the shared DebugSession detach transition SQL; audits under the system principal
    because the reconciler has no request context.
    """
    for session_id, old_state in await detach_system_debug_sessions(conn, system):
        await audit.record_system(
            conn,
            principal=SYSTEM_RECONCILER_PRINCIPAL,
            event=detach_audit_event(system, session_id, old_state),
        )
