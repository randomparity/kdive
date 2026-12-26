"""How a handler's error is recorded on its job, for the worker and for handlers that save it."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.errors import InsufficientPrivilege
from pydantic import SecretStr

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import RUNS
from kdive.domain.capacity.state import JobState
from kdive.domain.errors import CategorizedError, ErrorCategory, retryable_category
from kdive.domain.operations.jobs import Job, JobKind, run_failure_eligible_states
from kdive.jobs import queue
from kdive.jobs.payloads import PayloadValidationError, run_id_from_payload
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry

_log = logging.getLogger(__name__)

_CONTEXT_VALUE_MAX = 1000
_CONTEXT_KEY = re.compile(r"[^a-zA-Z0-9_.-]+")


@dataclass(frozen=True, slots=True)
class JobFailure:
    category: ErrorCategory
    terminal: bool
    context: dict[str, str]


def describe_failure(job: Job, exc: Exception, registry: SecretRegistry) -> JobFailure:
    """Classify ``exc`` and redact what is saved about it."""
    category = failure_category(exc)
    terminal = _is_terminal(exc, category)
    context = failure_context(exc, registry)
    if job.kind is JobKind.TEARDOWN:
        # Category alone loses terminal escalation; persist the actual decision (ADR-0843).
        reason = "teardown_terminal_failure" if terminal else teardown_replay_reason(job.payload)
        context["teardown_recovery_reason"] = reason
    return JobFailure(category, terminal, context)


def teardown_replay_reason(payload: Mapping[str, object]) -> str:
    """Say whether this teardown request still has its one automatic retry (ADR-0843)."""
    if payload.get("automatic_teardown_replay_v1") is not None:
        return "teardown_automatic_replay_exhausted"
    return "teardown_automatic_replay_available"


def failure_category(exc: Exception) -> ErrorCategory:
    if isinstance(exc, CategorizedError):
        return exc.category
    if isinstance(exc, PayloadValidationError):
        return ErrorCategory.CONFIGURATION_ERROR
    if isinstance(exc, InsufficientPrivilege):
        # A missing role grant is operator-fixable, not a transient fault (#2329): retrying
        # cannot succeed until the grant is added, so this must not fall through to the
        # retryable INFRASTRUCTURE_FAILURE default below.
        return ErrorCategory.CONFIGURATION_ERROR
    return ErrorCategory.INFRASTRUCTURE_FAILURE


def _is_terminal(exc: Exception, category: ErrorCategory) -> bool:
    """Return whether to dead-letter; an explicit terminal flag overrides retryability."""
    if isinstance(exc, CategorizedError) and exc.terminal:
        return True
    return not retryable_category(category)


def failure_context(exc: Exception, registry: SecretRegistry) -> dict[str, str]:
    redactor = Redactor(registry=registry)
    context = {"failure_message": _redacted(redactor, str(exc))}
    if isinstance(exc, CategorizedError):
        for key, value in exc.details.items():
            if _safe_detail(value):
                context[f"failure_detail_{_context_key(str(key))}"] = _redacted(
                    redactor, "" if value is None else str(value)
                )
    elif isinstance(exc, InsufficientPrivilege):
        # Postgres's own message — already in failure_message above — names the denied
        # object (e.g. "permission denied for table jobs"); a bare ACL-check failure leaves
        # diag.table_name/schema_name unset (verified against a live grant denial, #2329), so
        # the fix stays generic rather than guessing a role or grant it cannot see.
        context["failure_detail_fix"] = _redacted(
            redactor,
            "grant the missing privilege named above to the role this worker incarnation "
            "runs as, then retry",
        )
    return context


def _safe_detail(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool | UUID)


def _context_key(key: str) -> str:
    cleaned = _CONTEXT_KEY.sub("_", key).strip("_.-")
    return cleaned or "value"


def _redacted(redactor: Redactor, value: str) -> str:
    return redactor.redact_text(value)[:_CONTEXT_VALUE_MAX]


async def fail_job_and_run(
    conn: AsyncConnection,
    job: Job,
    failure: JobFailure,
    *,
    incarnation_credential: SecretStr,
) -> Job:
    """Finalize a failed ``job`` and its owning Run as one transaction (ADR-0500).

    ``queue.fail`` dead-letters or requeues the job; :func:`_mark_run_failed` transitions the
    Run the payload names. Splitting those across two transactions is the #1684 defect: a
    dead-lettered job whose Run transition never landed leaves the Run in ``created``/
    ``running`` **permanently**, because the worker is the only writer of ``RunState.FAILED``
    besides ``repair_abandoned_jobs``, and that sweep selects on ``jobs.state = 'running'`` —
    which an already-``failed`` job can never satisfy. Committing them together means a
    torn-down worker or a faulting statement rolls **both** back, leaving the job ``running``
    with its lease still set: the state ``dequeue`` reclaims and the reconciler sweeps.

    The Run's advisory lock is taken **before** ``queue.fail``, not after it, because
    ``runs.boot``/``runs.install`` hold ``LockScope.RUN`` and then row-lock this very job
    (``queue.enqueue``'s terminal recycle on ``dedup_key = f"{run_id}:{step}"``).
    Row-locking the job first and then waiting on that lock would be an ABBA deadlock; this
    order matches every other RUN-scoped writer. Non-run-bearing kinds take no lock and open no
    outer transaction — ``queue.fail`` self-commits as it does for every other caller.

    Args:
        conn: A fresh finalize connection, not the handler's (ADR-0018 decision 7).
        job: The claimed job as this worker last saw it; its ``worker_id`` is the fence.
        failure: What :func:`describe_failure` returned; its context is ignored on a requeue.
        incarnation_credential: Authority for this worker incarnation.

    Returns:
        The job's post-write state, or the unchanged ``job`` when ``queue.fail``'s
        ``worker_id`` fence missed — in which case the Run is left alone, because a worker
        that lost its lease must not fail the Run another worker now owns.
    """
    run_id = _compensation_run_id(job)
    if run_id is None:
        return await queue.fail(
            conn,
            job,
            failure.category,
            incarnation_credential=incarnation_credential,
            terminal=failure.terminal,
            failure_context=failure.context,
        )
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.RUN, run_id):
        failed_job = await queue.fail(
            conn,
            job,
            failure.category,
            incarnation_credential=incarnation_credential,
            terminal=failure.terminal,
            failure_context=failure.context,
        )
        await _mark_run_failed(conn, failed_job, failure.category, run_id)
        return failed_job


def _compensation_run_id(job: Job) -> UUID | None:
    """Return the Run this job's failure transitions, or ``None`` when there is none.

    ``None`` covers both a kind that carries no ``run_id`` and a persisted payload that no
    longer validates — the latter is logged rather than raised, so a malformed payload
    degrades to "the job is finalized, the Run is not reached" instead of escaping the
    ``except`` block and leaving the job unfinalized too.
    """
    try:
        return run_id_from_payload(job.kind, job.payload)
    except PayloadValidationError as exc:
        _log.warning(
            "job %s has invalid payload; skipping Run compensation: %s",
            job.id,
            exc,
        )
        return None


async def _mark_run_failed(
    conn: AsyncConnection, job: Job, category: ErrorCategory, run_id: UUID
) -> None:
    """Transition ``run_id`` to ``failed`` with ``category``, if ``job`` dead-lettered.

    Assumes the caller holds the transaction and the Run's advisory lock
    (:func:`fail_job_and_run`). A requeued job — or one whose ``worker_id`` fence missed, which
    ``queue.fail`` reports by returning it still ``running`` — leaves the Run untouched. The
    repository guard keeps an already-terminal Run terminal. A terminal install may
    transition a build-succeeded Run, while a terminal boot preserves that Run for ADR-0230's
    boot-readiness read path.
    """
    if job.state is not JobState.FAILED:
        return
    changed = await RUNS.record_terminal_failure(
        conn,
        run_id,
        category,
        job.id,
        eligible_states=run_failure_eligible_states(job.kind),
    )
    if changed:
        _log.info("job %s terminal failure compensated run %s", job.id, run_id)
