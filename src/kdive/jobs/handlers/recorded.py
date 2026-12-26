"""Save the end of a recorded change together with the end of its job (#3940)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.domain.operations.jobs import Job
from kdive.jobs import queue
from kdive.jobs.failures import JobFailure, fail_job_and_run
from kdive.jobs.models import Finalized
from kdive.services.effects import (
    Effect,
    EffectResult,
    ReturnUnsaved,
    finish,
    finish_without_change,
    record_return,
)

type SaveJob = Callable[[], Awaitable[Job | None]]


async def save_end(
    conn: AsyncConnection,
    job: Job,
    change: Effect | UUID,
    result: EffectResult,
    save: SaveJob,
    *,
    credential: SecretStr,
    failure: Exception | None = None,
    run_id: UUID | None = None,
) -> Finalized:
    """Run ``save`` with the end of ``change``, or of the job if its System needed no new change.

    ``run_id`` names the Run that ``save`` writes, which is then locked first.

    If the job has already ended, only the change's own result is saved, which releases its hold;
    the reconciler then settles the System.

    Raises:
        ReturnUnsaved: Nothing was saved. The next attempt settles the System from ``result``.
    """
    saved: Job | None = None

    async def settle() -> None:
        nonlocal saved
        saved = await save()

    if isinstance(change, UUID):
        await finish_without_change(conn, job, change, settle, credential=credential, run_id=run_id)
    else:
        try:
            if not await finish(conn, change, result, settle, credential=credential, run_id=run_id):
                await record_return(conn, change, result, credential=credential)
        except Exception as exc:
            raise ReturnUnsaved(change, result) from exc
    return Finalized(saved, failure)


async def fail_job(
    conn: AsyncConnection, job: Job, failure: JobFailure, *, credential: SecretStr
) -> Job:
    return await fail_job_and_run(conn, job, failure, incarnation_credential=credential)


async def complete_job(
    conn: AsyncConnection, job: Job, result_ref: str | None, *, credential: SecretStr
) -> Job | None:
    return await queue.complete(
        conn,
        job.id,
        result_ref,
        claim_number=job.claim_number,
        incarnation_credential=credential,
    )
