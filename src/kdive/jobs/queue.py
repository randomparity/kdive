"""Connection-scoped operations over the durable ``jobs`` queue.

Implements ADR-0018, ADR-0533, ADR-0550 and ADR-0858.

``enqueue`` admits a job idempotently on ``dedup_key``; ``dequeue`` claims the oldest
eligible job with ``FOR UPDATE SKIP LOCKED``, charging an attempt and reclaiming a
lapsed lease; ``heartbeat`` renews a lease; ``complete`` and ``fail`` finalize a
claimed job. Every worker write goes through a credential-bound database function
that derives the active incarnation. ``heartbeat``, ``complete``, ``fail`` and the external-boot
result commit also check the claim number, which every claim raises and nothing lowers, so a
recycled job refuses its earlier holder (#3940). Each worker write uses ``conn.transaction()``;
read helpers follow the caller's transaction context. All assume READ COMMITTED (psycopg's
default).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TypedDict
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.domain.capacity.state import JobState
from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import (
    ACTIVE_JOB_KINDS,
    DEFAULT_JOB_DISPATCH_LANE,
    PLATFORM_INTERNAL_JOB_KINDS,
    RETIRED_JOB_KINDS,
    SYSTEM_FAILING_JOB_KINDS,
    Job,
    JobAuthorizing,
    JobKind,
    dispatch_lane_for_kind,
)
from kdive.jobs.external_boot_models import (
    DeadlineResult,
    ExternalBootAuthorityConflictV1,
    ExternalBootAuthorityFailureV1,
    ExternalBootAuthorityResultV1,
    ExternalBootAuthoritySuccessV1,
    RecoveryAttemptResult,
)
from kdive.jobs.payloads import (
    ActivePayloadModel,
    Authorizing,
    dump_authorizing,
    dump_payload,
)

_log = logging.getLogger(__name__)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_LEASE = timedelta(minutes=5)
DEFAULT_DISPATCH_LANES = (DEFAULT_JOB_DISPATCH_LANE,)


class JobRecyclePolicy(StrEnum):
    """Rows an enqueue may reset under an existing deduplication key.

    ``FAILED`` resets only a ``failed`` row, so a ``succeeded`` job still replays (#2929).
    ``FAILED_OR_CANCELED`` lets a new admin request also restart a canceled job (#3940).
    ``FAILED_OR_LAPSED_EXHAUSTED`` resets a ``failed`` row, or requeues a ``running`` row whose
    final charged attempt's lease lapsed on the database clock (ADR-0620, #2889).
    """

    NEVER = "never"
    FAILED = "failed"
    FAILED_OR_CANCELED = "failed_or_canceled"
    TERMINAL = "terminal"
    TERMINAL_OR_CANCELED = "terminal_or_canceled"
    FAILED_OR_LAPSED_EXHAUSTED = "failed_or_lapsed_exhausted"


# Running lease eligibility remains exclusively in enqueue's database-clock predicate.
_RECYCLED_STATES: dict[JobRecyclePolicy, frozenset[JobState]] = {
    JobRecyclePolicy.NEVER: frozenset(),
    JobRecyclePolicy.FAILED: frozenset({JobState.FAILED}),
    JobRecyclePolicy.FAILED_OR_CANCELED: frozenset({JobState.FAILED, JobState.CANCELED}),
    JobRecyclePolicy.TERMINAL: frozenset({JobState.FAILED, JobState.SUCCEEDED}),
    JobRecyclePolicy.TERMINAL_OR_CANCELED: frozenset(
        {JobState.FAILED, JobState.SUCCEEDED, JobState.CANCELED}
    ),
    JobRecyclePolicy.FAILED_OR_LAPSED_EXHAUSTED: frozenset({JobState.FAILED}),
}


class ExternalBootCommitStatus(StrEnum):
    """A non-applied authority-result outcome classified by the database transaction."""

    SUPERSEDED = "superseded"
    OBSERVED_IDENTITY_STALE = "observed_identity_stale"
    RESERVATION_NOT_READY = "reservation_not_ready"
    AUTHORITY_SUPERSEDED = "authority_superseded"


@dataclass(frozen=True, slots=True)
class ExternalBootCommitOutcome:
    """A committed/classified row and its same-claim continuation decision (ADR-0853)."""

    job: Job
    continue_claim: bool


async def enqueue(
    conn: AsyncConnection,
    kind: JobKind,
    payload: ActivePayloadModel,
    authorizing: Authorizing | JobAuthorizing,
    dedup_key: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    recycle: JobRecyclePolicy = JobRecyclePolicy.NEVER,
) -> Job:
    """Admit a job idempotently and return its durable row."""
    job, _inserted = await enqueue_with_status(
        conn,
        kind,
        payload,
        authorizing,
        dedup_key,
        max_attempts=max_attempts,
        recycle=recycle,
    )
    return job


async def enqueue_with_status(
    conn: AsyncConnection,
    kind: JobKind,
    payload: ActivePayloadModel,
    authorizing: Authorizing | JobAuthorizing,
    dedup_key: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    recycle: JobRecyclePolicy = JobRecyclePolicy.NEVER,
) -> tuple[Job, bool]:
    """Admit a job idempotently, returning the row for ``dedup_key``.

    Recycling resets eligible terminal rows to a fresh queued attempt with the new payload and
    kind-derived dispatch lane. It preserves slot metadata (kind, authorizing principal, and
    ``max_attempts``), never replaces an in-flight row, and does not resurrect canceled work unless
    explicitly requested. ``created_at`` uses the wall clock so recycled jobs return to the back of
    the queue even when the caller's transaction waited on a lock (ADR-0447, ADR-0550).

    The one exception is ``FAILED_OR_LAPSED_EXHAUSTED``'s ``running`` row, whose lease the
    ``UPDATE`` itself judges, so a heartbeat that renewed it first keeps the row. Its dead attempt
    may still be running, so the row keeps its attempt counter and gains another ``max_attempts``
    budget: provider work and external-boot results are still identified by attempt number.

    Raises:
        ValueError: ``max_attempts < 1`` (a job that ``dequeue`` could never claim).
        ValueError: ``kind`` is a retired historical kind without an active handler.
    """
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1, got {max_attempts}")
    if kind in RETIRED_JOB_KINDS:
        raise ValueError(f"job kind {kind.value!r} is retired and cannot be enqueued")
    dispatch_lane = dispatch_lane_for_kind(kind)
    payload_json = dump_payload(kind, payload)
    authorizing = dump_authorizing(authorizing)
    recycled_id: UUID | None = None
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO jobs "
            "(kind, dispatch_lane, payload, state, max_attempts, authorizing, dedup_key, "
            " created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp()) "
            "ON CONFLICT (dedup_key) DO NOTHING RETURNING id",
            (
                kind,
                dispatch_lane,
                Jsonb(payload_json),
                JobState.QUEUED.value,
                max_attempts,
                Jsonb(authorizing),
                dedup_key,
            ),
        )
        inserted = await cur.fetchone() is not None
        if recycle is not JobRecyclePolicy.NEVER:
            recyclable = [state.value for state in _RECYCLED_STATES[recycle]]
            await cur.execute(
                "UPDATE jobs SET state = %s, payload = %s, "
                "    attempt = CASE WHEN state = %s THEN attempt ELSE 0 END, "
                "    max_attempts = CASE WHEN state = %s THEN attempt + max_attempts "
                "        ELSE max_attempts END, "
                "    worker_id = NULL, "
                "    lease_expires_at = NULL, heartbeat_at = NULL, error_category = NULL, "
                "    result_ref = NULL, failure_context = '{}'::jsonb, "
                "    dispatch_lane = %s, created_at = clock_timestamp() "
                "WHERE dedup_key = %s AND (state = ANY(%s) OR (%s AND state = %s "
                "    AND attempt >= max_attempts AND lease_expires_at < clock_timestamp())) "
                "RETURNING id",
                (
                    JobState.QUEUED.value,
                    Jsonb(payload_json),
                    JobState.RUNNING.value,
                    JobState.RUNNING.value,
                    dispatch_lane,
                    dedup_key,
                    recyclable,
                    recycle is JobRecyclePolicy.FAILED_OR_LAPSED_EXHAUSTED,
                    JobState.RUNNING.value,
                ),
            )
            if (recycled := await cur.fetchone()) is not None:
                recycled_id = recycled["id"]
        await cur.execute("SELECT * FROM jobs WHERE dedup_key = %s", (dedup_key,))
        row = await cur.fetchone()
    # This records an attempted recycle; an outer transaction may still roll it back.
    if recycled_id is not None:
        _log.info(
            "recycled job %s (kind %s, dedup_key %s) to a fresh queued attempt",
            recycled_id,
            kind.value,
            dedup_key,
        )
    if row is None:  # Invariant: we just inserted the row, or it already existed.
        raise RuntimeError(f"enqueue found no job for dedup_key {dedup_key!r}")
    return Job.model_validate(row), inserted or recycled_id is not None


async def get_by_dedup_key(conn: AsyncConnection, dedup_key: str) -> Job | None:
    """Return the job for ``dedup_key`` (the unique natural key), or ``None``.

    A read-only lookup on the ``jobs_dedup_key_key`` UNIQUE column — at most one row.
    Used to reach a System's terminal ``provision`` job (``f"{allocation_id}:provision"``)
    from the admission path so a retry can surface the original redacted reason (ADR-0149).
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM jobs WHERE dedup_key = %s", (dedup_key,))
        row = await cur.fetchone()
    return None if row is None else Job.model_validate(row)


async def dedup_replay(
    conn: AsyncConnection,
    dedup_key: str,
    *,
    recycle: JobRecyclePolicy = JobRecyclePolicy.NEVER,
) -> Job | None:
    """The job a repeat ``enqueue`` on ``dedup_key`` would return unchanged, else ``None``.

    ``None`` means the call would commit fresh work — a new row, or a recycled terminal one.

    This is what an unkeyed repeat call replays on. ``keyed_mutation`` short-circuits to
    ``do_work()`` when ``idempotency_key is None``, so on that path there is no stored envelope
    and the dedup key is the only replay there is. Sites that admit against the external-boot
    matrix (ADR-0583) must consult this *before* their guard, or an activation that appeared
    after the work was enqueued turns an agent's poll into a refusal while the job it is
    polling stays queued and runs.

    This observes the current row; a concurrent update may change a later enqueue outcome.

    Pass the same ``recycle`` the site's own ``enqueue`` passes; the states are derived from it.

    Raises:
        ValueError: ``recycle`` depends on the database clock (``FAILED_OR_LAPSED_EXHAUSTED``).
    """
    if recycle is JobRecyclePolicy.FAILED_OR_LAPSED_EXHAUSTED:
        raise ValueError(
            f"recycle policy {recycle.value!r} is decided on the database clock at enqueue; "
            "read the prior row with queue.get_by_dedup_key instead"
        )
    prior = await get_by_dedup_key(conn, dedup_key)
    if prior is None or prior.state in _RECYCLED_STATES[recycle]:
        return None
    return prior


async def dequeue(
    conn: AsyncConnection,
    worker_id: str,
    *,
    incarnation_credential: SecretStr,
    lease: timedelta = DEFAULT_LEASE,
    accepted_lanes: Sequence[str] = DEFAULT_DISPATCH_LANES,
) -> Job | None:
    """Claim the oldest eligible job in an accepted lane, charging one attempt.

    The database authenticates the exact worker incarnation and owns lease-clock validation.
    An empty lane set or a queue with no eligible work returns ``None``.
    """
    if not accepted_lanes:
        return None
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM public.claim_worker_job("
            "%s, sha256(convert_to(%s, 'UTF8')), %s, %s::text[])",
            (
                worker_id,
                incarnation_credential.get_secret_value(),
                lease,
                list(accepted_lanes),
            ),
        )
        row = await cur.fetchone()
    return None if row is None else Job.model_validate(row)


async def count_claimable(
    conn: AsyncConnection, *, accepted_lanes: Sequence[str] = DEFAULT_DISPATCH_LANES
) -> int:
    """Return the number of jobs a ``dequeue`` could currently claim (the queue depth).

    Mirrors :func:`dequeue`'s eligibility predicate for ``accepted_lanes`` without locking or
    claiming — a read-only depth sample for the ``kdive.job.queue.depth`` gauge (ADR-0090 §5).
    It does not include jobs paused by ``queue_paused`` state because pausing is a separate
    operator gate.
    """
    if not accepted_lanes:
        return 0
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT public.count_claimable_worker_jobs(%s::text[])",
            (list(accepted_lanes),),
        )
        row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def heartbeat(
    conn: AsyncConnection,
    job_id: UUID,
    *,
    claim_number: int,
    incarnation_credential: SecretStr,
    lease: timedelta = DEFAULT_LEASE,
) -> bool:
    """Renew ``job_id`` when the credential holds its current claim.

    ``lease`` is applied to the PostgreSQL ``clock_timestamp()`` captured after the blocking
    incarnation fence and current-claim row lock. Its computed deadline must be after that
    post-lock reference and no more than one hour later. This is a per-heartbeat limit, not a total
    job runtime limit. SQLSTATE ``22023`` leaves the row unchanged; retry with an interval whose
    computed deadline is valid.

    Returns:
        ``True`` when a row matched; ``False`` when the job is no longer this worker's
        running job (reclaimed, completed, failed, or canceled).
    """
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "SELECT public.heartbeat_worker_job(%s, sha256(convert_to(%s, 'UTF8')), %s, %s)",
            (job_id, incarnation_credential.get_secret_value(), claim_number, lease),
        )
        row = await cur.fetchone()
    return row == (True,)


async def complete(
    conn: AsyncConnection,
    job_id: UUID,
    result_ref: str | None,
    *,
    claim_number: int,
    incarnation_credential: SecretStr,
) -> Job | None:
    """Complete ``job_id`` when the credential holds its current claim.

    Returns:
        The updated :class:`Job`, or ``None`` if the fence did not match (the worker
        lost the job to a reclaim; the caller logs and drops the result).
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM public.complete_worker_job(%s, sha256(convert_to(%s, 'UTF8')), %s, %s)",
            (
                job_id,
                incarnation_credential.get_secret_value(),
                claim_number,
                result_ref,
            ),
        )
        row = await cur.fetchone()
    return None if row is None else Job.model_validate(row)


async def commit_external_boot_authority_result(
    conn: AsyncConnection,
    job: Job,
    result: ExternalBootAuthorityResultV1,
    *,
    incarnation_credential: SecretStr,
) -> ExternalBootCommitOutcome | ExternalBootCommitStatus:
    """Commit an authority result or return its database-classified losing outcome."""
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT status, job_state FROM public.commit_external_boot_authority_result("
            "sha256(convert_to(%s, 'UTF8')), %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                incarnation_credential.get_secret_value(),
                job.id,
                job.claim_number,
                result.authority_id,
                result.generation,
                result.activation_id,
                result.run_id,
                result.system_id,
                result.plan_identity,
                result.purpose,
                result.provider_kind,
                result.authority_instance,
                result.operation_identity,
                result.operation_digest,
                result.journal_sequence,
                result.journal_digest,
                result.admitted_operation,
                Jsonb(result.result.model_dump(mode="json", by_alias=True, exclude_none=True)),
            ),
        )
        status_row = await cur.fetchone()
        if status_row is None:
            return ExternalBootCommitStatus.SUPERSEDED
        if status_row["job_state"] in {JobState.FAILED.value, JobState.QUEUED.value}:
            await cur.execute("SELECT * FROM jobs WHERE id = %s", (job.id,))
            classified_row = await cur.fetchone()
            if classified_row is not None:
                return ExternalBootCommitOutcome(
                    Job.model_validate(classified_row), continue_claim=False
                )
        if status_row["status"] != "applied":
            return ExternalBootCommitStatus(status_row["status"])
        await cur.execute("SELECT * FROM jobs WHERE id = %s", (job.id,))
        row = await cur.fetchone()
    if row is None:
        return ExternalBootCommitStatus.SUPERSEDED
    committed = Job.model_validate(row)
    return ExternalBootCommitOutcome(
        committed,
        continue_claim=(
            isinstance(result, ExternalBootAuthoritySuccessV1)
            and isinstance(result.result, (DeadlineResult, RecoveryAttemptResult))
            and committed.state is JobState.RUNNING
        ),
    )


async def complete_external_boot(
    conn: AsyncConnection,
    job: Job,
    result: ExternalBootAuthoritySuccessV1,
    *,
    incarnation_credential: SecretStr,
) -> ExternalBootCommitOutcome | ExternalBootCommitStatus:
    """Complete an external boot only through its exact authority binding."""
    return await commit_external_boot_authority_result(
        conn, job, result, incarnation_credential=incarnation_credential
    )


async def fail_external_boot(
    conn: AsyncConnection,
    job: Job,
    result: ExternalBootAuthorityFailureV1,
    *,
    incarnation_credential: SecretStr,
) -> Job | ExternalBootCommitStatus:
    """Fail or requeue an external boot only through its exact authority binding."""
    committed = await commit_external_boot_authority_result(
        conn, job, result, incarnation_credential=incarnation_credential
    )
    return committed.job if isinstance(committed, ExternalBootCommitOutcome) else committed


async def record_external_boot_conflict(
    conn: AsyncConnection,
    job: Job,
    result: ExternalBootAuthorityConflictV1,
    *,
    incarnation_credential: SecretStr,
) -> Job | ExternalBootCommitStatus:
    """Record ``recovery_conflict`` only from the authority's terminal conflict head (ADR-0805)."""
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT public.record_external_boot_conflict_from_head("
            "sha256(convert_to(%s, 'UTF8')), %s, %s, %s, %s, %s) AS status",
            (
                incarnation_credential.get_secret_value(),
                job.id,
                job.attempt,
                result.authority_id,
                result.generation,
                Jsonb(result.result.model_dump(mode="json", by_alias=True)["evidence"]),
            ),
        )
        status_row = await cur.fetchone()
        if status_row is None or status_row["status"] != "applied":
            return ExternalBootCommitStatus.SUPERSEDED
        await cur.execute("SELECT * FROM jobs WHERE id = %s", (job.id,))
        row = await cur.fetchone()
    return ExternalBootCommitStatus.SUPERSEDED if row is None else Job.model_validate(row)


async def external_boot_attempt_is_running(conn: AsyncConnection, job: Job) -> bool:
    """Whether ``job`` is still running under its own claim, after a commit was superseded.

    Advisory only: ``False`` means a newer claim took the job or it was finalized; ``True`` means
    the commit function refused this claim's result.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT EXISTS (SELECT 1 FROM jobs WHERE id = %s AND claim_number = %s "
            "AND state = 'running')",
            (job.id, job.claim_number),
        )
        row = await cur.fetchone()
    return bool(row and row[0])


async def fail(
    conn: AsyncConnection,
    job: Job,
    error_category: ErrorCategory,
    *,
    incarnation_credential: SecretStr,
    terminal: bool = False,
    failure_context: Mapping[str, str] | None = None,
) -> Job:
    """Dead-letter or requeue ``job`` through its credential and claim number.

    Dead-letters (``running → failed`` with ``error_category``) when ``terminal`` is
    set (a non-retryable failure, e.g. no handler for the kind) or the already-charged
    ``job.attempt`` has reached ``job.max_attempts``; otherwise requeues
    (``running → queued``, clearing the lease) for another attempt.

    The worker calls this from inside a transaction that also carries the owning Run's terminal
    transition (ADR-0500), so the ``conn.transaction()`` below nests as a SAVEPOINT there and the
    two writes commit together. The fence is what keeps that safe: a reclaimed job's stale worker
    gets no row back, so the caller sees the job still ``running`` and leaves the Run alone.

    Returns:
        The job's post-write state, or the unchanged ``job`` when the fence missed
        (another worker reclaimed it).
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM public.fail_worker_job("
            "%s, sha256(convert_to(%s, 'UTF8')), %s, %s, %s, %s)",
            (
                job.id,
                incarnation_credential.get_secret_value(),
                job.claim_number,
                error_category,
                Jsonb(dict(failure_context or {})),
                terminal,
            ),
        )
        row = await cur.fetchone()
    return job if row is None else Job.model_validate(row)


async def requeue_held(
    conn: AsyncConnection, job: Job, *, incarnation_credential: SecretStr
) -> bool:
    """Return a job to the queue because its System is held, giving its attempt back (#3940).

    The claim query skips it until the hold is released. ``False`` means the claim was taken over.
    """
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "SELECT public.requeue_held_worker_job(%s, %s, sha256(convert_to(%s, 'UTF8')), %s)",
            (
                job.id,
                job.worker_id or "",
                incarnation_credential.get_secret_value(),
                job.claim_number,
            ),
        )
        row = await cur.fetchone()
    return row == (True,)


async def is_queue_paused(conn: AsyncConnection) -> bool:
    """Return the worker's ``queue_paused`` flag from the single-row ``ops_control``.

    Read before each ``dequeue`` (``Worker.run_once``): while paused the worker claims
    no new job but keeps heart-beating any job already in flight. ``ops_control`` is
    seeded with one row at migration time, so the read always finds it; a missing row is
    an unexpected schema state and **fails closed** (treated as paused) rather than
    silently claiming while the control row is absent.
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT queue_paused FROM ops_control WHERE singleton = true")
        row = await cur.fetchone()
    return True if row is None else bool(row[0])


async def set_queue_paused(conn: AsyncConnection, paused: bool) -> None:
    """Set the worker's ``queue_paused`` flag on the single-row ``ops_control``.

    ``ops.set_queue_paused`` calls this. Wraps the ``UPDATE`` in
    ``conn.transaction()`` so it self-commits on any connection.
    """
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "UPDATE ops_control SET queue_paused = %s WHERE singleton = true",
            (paused,),
        )


async def all_recent_jobs(
    conn: AsyncConnection,
    limit: int,
    *,
    states: Sequence[JobState] | None = None,
    before: tuple[datetime, UUID] | None = None,
) -> list[Job]:
    """Return the most recent jobs across **every** project, newest first, capped.

    The platform view (``ops.jobs_list``, ADR-0062): unlike :func:`recent_jobs` this is
    **not** project-scoped — it spans all tenants for an operator's cross-project queue
    inspection, so its only caller must already hold ``platform_operator``. ``states``,
    when given, filters to those job states (e.g. ``[JobState.QUEUED]``); an empty
    sequence yields no rows. ``before`` is an exclusive ``(created_at, id)`` keyset
    boundary. The ``id`` tiebreaker totals the order on a shared ``created_at`` so pages
    neither skip nor repeat a tied row.
    """
    predicates: list[sql.Composable] = []
    params: dict[str, object] = {"limit": limit}
    if states is not None:
        predicates.append(sql.SQL("state = ANY(%(states)s::text[])"))
        params["states"] = [state.value for state in states]
    if before is not None:
        predicates.append(sql.SQL("(created_at, id) < (%(before_ts)s, %(before_id)s)"))
        params["before_ts"], params["before_id"] = before
    where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(predicates) if predicates else sql.SQL("")
    query = (
        sql.SQL("SELECT * FROM jobs")
        + where
        + sql.SQL(" ORDER BY created_at DESC, id DESC LIMIT %(limit)s")
    )
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, params)
        rows = await cur.fetchall()
    return [Job.model_validate(row) for row in rows]


async def latest_succeeded_job_for_system(
    conn: AsyncConnection, kind: JobKind, system_id: UUID
) -> Job | None:
    """Return the most recent ``succeeded`` ``kind`` job for ``system_id``, or ``None``.

    Matches on the job payload's ``system_id`` (the system-scoped kinds carry it) and
    ``state = succeeded`` so only a job that actually ran — and therefore carries a
    ``result_ref`` verdict — is returned. Newest first by ``(created_at, id)``. Used by the
    ``runs.get`` liveness read to fold in the latest ``check_ssh_reachable`` verdict (ADR-0373).
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM jobs WHERE kind = %s AND payload->>'system_id' = %s "
            "AND state = %s ORDER BY created_at DESC, id DESC LIMIT 1",
            (kind.value, str(system_id), JobState.SUCCEEDED.value),
        )
        row = await cur.fetchone()
    return Job.model_validate(row) if row is not None else None


_TERMINAL_JOB_STATES: frozenset[JobState] = frozenset(
    {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELED}
)
# Terminal states considered when attributing a System lifecycle outcome.


async def latest_failed_job_for_system(conn: AsyncConnection, system_id: UUID) -> Job | None:
    """Return the newest failed attributable lifecycle job, else ``None`` (ADR-0454).

    Only System-failing kinds qualify. The newest terminal row by ``(created_at, id)`` wins, so a
    newer success or cancellation masks an older failure rather than attributing it.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT * FROM jobs WHERE kind = ANY(%s::text[]) AND payload->>'system_id' = %s "
            "AND state = ANY(%s::text[]) ORDER BY created_at DESC, id DESC LIMIT 1",
            (
                sorted(kind.value for kind in SYSTEM_FAILING_JOB_KINDS),
                str(system_id),
                sorted(state.value for state in _TERMINAL_JOB_STATES),
            ),
        )
        row = await cur.fetchone()
        if row is not None and row["state"] != JobState.FAILED.value:
            return None
    return Job.model_validate(row) if row is not None else None


async def queue_depth(conn: AsyncConnection) -> dict[str, int]:
    """Return the cross-project job count per state (the platform queue depth).

    Spans every project (the platform view); states with no jobs are omitted. Used by
    ``ops.jobs_list`` to report queue depth alongside the per-job rows.
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT state, count(*) FROM jobs GROUP BY state")
        rows = await cur.fetchall()
    return {str(state): int(count) for state, count in rows}


class QueuedLaneBacklog(TypedDict):
    """Persisted queued work in one dispatch lane."""

    queued_count: int
    oldest_queued_age_seconds: float | None


async def queued_backlog_by_lane(conn: AsyncConnection) -> dict[str, QueuedLaneBacklog]:
    """Return all queued rows by lane, independent of eligibility and worker coverage (ADR-0840).

    Age is seconds from the oldest queued creation timestamp to database statement start.
    Routed lanes with no queued rows are retained with zero count and null age.
    """
    lanes = {dispatch_lane_for_kind(kind) for kind in ACTIVE_JOB_KINDS}
    backlog: dict[str, QueuedLaneBacklog] = {
        lane: {"queued_count": 0, "oldest_queued_age_seconds": None} for lane in sorted(lanes)
    }
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT dispatch_lane, COUNT(*), "
            "EXTRACT(EPOCH FROM statement_timestamp() - MIN(created_at)) "
            "FROM jobs WHERE state = 'queued' GROUP BY dispatch_lane ORDER BY dispatch_lane"
        )
        rows = await cur.fetchall()
    for lane, count, age in rows:
        backlog[str(lane)] = {
            "queued_count": int(count),
            "oldest_queued_age_seconds": float(age),
        }
    return backlog


async def recent_jobs(
    conn: AsyncConnection,
    limit: int,
    projects: Sequence[str],
    *,
    after: tuple[datetime, UUID] | None = None,
    state: JobState | None = None,
    kind: JobKind | None = None,
    investigation_id: UUID | None = None,
    system_id: UUID | None = None,
) -> list[Job]:
    """Return the caller's most recent jobs, newest first, capped at ``limit``.

    Scoped to ``projects``: only jobs whose ``authorizing->>'project'`` is one of the
    caller's granted projects are returned. An empty ``projects`` yields no rows,
    and a job whose ``authorizing`` carries no ``project`` belongs to no one (fail
    closed). The cap applies after the project filter, so the caller gets up to ``limit``
    of *their* jobs. The ``id`` tiebreaker makes the order total when two jobs share a
    ``created_at`` microsecond, so the cap never drops an arbitrary one of a tied pair.

    ``after`` is the ``(created_at, id)`` keyset boundary from a prior page's cursor
    (ADR-0192); when set, only rows strictly older than it (in ``created_at DESC, id DESC``
    order) are returned. The caller fetches ``limit`` already incremented by one so it can
    detect truncation.

    Optional filters (ADR-0197), applied before the keyset seek so the cursor stays a pure
    boundary across pages:

    - ``state`` / ``kind`` are equality predicates on the corresponding columns.
    - ``investigation_id`` filters to jobs whose Run belongs to that Investigation. The
      ``jobs`` table has no Run/Investigation column, so the query joins ``runs`` on
      ``jobs.payload->>'run_id'``; only run-bearing kinds (``build``/``install``/``boot``)
      carry a ``run_id``, so non-run-bearing jobs never match. The project predicate still
      gates every row, so an Investigation in an unreadable project yields no rows.
    - ``system_id`` filters to the system-scoped jobs carrying that System in their payload
      (``authorize_ssh_key``/``check_ssh_reachable``/provision/…), an equality predicate on
      ``j.payload->>'system_id'`` — the same key ``latest_succeeded_job_for_system`` matches.
      These jobs carry no ``run_id``, so ``investigation_id`` never reaches them; ``system_id``
      is how an agent lists them (ADR-0376).
    """
    # Qualify every job column so the optional `runs` join cannot make `created_at`/`id`
    # ambiguous, and so `j.*` returns only `jobs` columns (a bare `*` would pull `runs`
    # columns into the row and break `Job.model_validate`). Composed via psycopg.sql so the
    # statically-built fragments stay type-safe and the values bind as parameters.
    join = sql.SQL("")
    clauses = [
        sql.SQL("j.authorizing->>'project' = ANY(%s::text[])"),
        sql.SQL("j.kind <> ALL(%s::text[])"),
    ]
    internal_kinds = sorted(kind.value for kind in PLATFORM_INTERNAL_JOB_KINDS)
    params: list[object] = [list(projects), internal_kinds]
    if investigation_id is not None:
        join = sql.SQL(" JOIN runs r ON r.id::text = j.payload->>'run_id'")
        clauses.append(sql.SQL("r.investigation_id = %s"))
        params.append(investigation_id)
    if state is not None:
        clauses.append(sql.SQL("j.state = %s"))
        params.append(state.value)
    if kind is not None:
        clauses.append(sql.SQL("j.kind = %s"))
        params.append(kind.value)
    if system_id is not None:
        clauses.append(sql.SQL("j.payload->>'system_id' = %s"))
        params.append(str(system_id))
    if after is not None:
        clauses.append(sql.SQL("(j.created_at, j.id) < (%s, %s)"))
        params.extend(after)
    params.append(limit)
    query = sql.SQL(
        "SELECT j.* FROM jobs j{join} WHERE {where} ORDER BY j.created_at DESC, j.id DESC LIMIT %s"
    ).format(join=join, where=sql.SQL(" AND ").join(clauses))
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, params)
        rows = await cur.fetchall()
    return [Job.model_validate(row) for row in rows]
