"""Test identities for credential-gated worker claims."""

from __future__ import annotations

import hashlib
import inspect
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import JobState
from kdive.domain.errors import CategorizedError
from kdive.domain.operations.jobs import Job, JobAuthorizing, JobKind
from kdive.jobs import queue
from kdive.jobs.models import Finalized
from kdive.jobs.payloads import ActivePayloadModel, Authorizing
from kdive.jobs.worker import DEFAULT_ACCEPTED_LANES
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import ReturnUnsaved, record_return
from kdive.worker_lifecycle.authority_store import CURRENT_WORKER_FENCE_PROTOCOL
from tests.support.effects import local_binding


def incarnation_credential(worker_id: str) -> SecretStr:
    """Return a deterministic current-test credential for one worker identity."""
    return SecretStr(hashlib.sha256(f"kdive-test:{worker_id}".encode()).hexdigest())


async def register_worker(
    conn: psycopg.AsyncConnection,
    worker_id: str,
    *,
    credential: SecretStr | None = None,
) -> SecretStr:
    """Register an active current-protocol test worker and return its credential."""
    credential = credential or incarnation_credential(worker_id)
    await conn.execute(
        "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
        "fence_protocol, credential_hash) VALUES "
        "(%s, 'local', %s, %s, sha256(convert_to(%s, 'UTF8'))) "
        "ON CONFLICT (incarnation) DO NOTHING",
        (
            worker_id,
            Jsonb(local_binding()),
            CURRENT_WORKER_FENCE_PROTOCOL,
            credential.get_secret_value(),
        ),
    )
    return credential


async def dequeue_as_current_worker(
    conn: psycopg.AsyncConnection,
    worker_id: str,
    *,
    lease: timedelta = queue.DEFAULT_LEASE,
    accepted_lanes: Sequence[str] = DEFAULT_ACCEPTED_LANES,
) -> Job | None:
    """Register and claim as one active current-protocol test worker.

    Accepts **every** routed lane by default, matching the production worker's default
    (ADR-0550). A one-lane default would silently claim nothing for the state-fenced kinds,
    which reads as "the job was never enqueued" rather than "this worker does not take that
    lane". Tests exercising the lane boundary itself pass an explicit set.
    """
    credential = await register_worker(conn, worker_id)
    return await queue.dequeue(
        conn,
        worker_id,
        incarnation_credential=credential,
        lease=lease,
        accepted_lanes=accepted_lanes,
    )


async def claim_job(conn: psycopg.AsyncConnection, queued: Job) -> Job:
    """Claim ``queued`` as a new worker through the production claim, and return the claimed job.

    ``conn`` must be allowed to register workers, so it is the database owner's. A claim takes the
    oldest job in the lane, so claim jobs in the order they were enqueued.
    """
    async with conn.transaction():
        claimed = await dequeue_as_current_worker(
            conn, f"test-worker-{uuid4()}", accepted_lanes=(queued.dispatch_lane,)
        )
    assert claimed is not None, f"no worker could claim {queued.kind} job {queued.id}"
    assert claimed.id == queued.id, f"claimed {claimed.kind} job {claimed.id}, not {queued.id}"
    return claimed


async def enqueue_and_claim(
    conn: psycopg.AsyncConnection,
    kind: JobKind,
    payload: ActivePayloadModel,
    authorizing: Authorizing | JobAuthorizing,
    dedup_key: str,
) -> Job:
    """Enqueue a job and claim it with :func:`claim_job`."""
    return await claim_job(conn, await queue.enqueue(conn, kind, payload, authorizing, dedup_key))


async def fail_claimed(conn: psycopg.AsyncConnection, job: Job, error: CategorizedError) -> Job:
    """Record a handler's failure as its worker does, and return the requeued or failed job.

    A handler that already saved the failure with its change leaves the worker nothing to record.
    """
    assert job.worker_id is not None
    failed = await JOBS.get(conn, job.id)
    assert failed is not None
    if failed.state is JobState.RUNNING:
        failed = await queue.fail(
            conn,
            job,
            error.category,
            incarnation_credential=incarnation_credential(job.worker_id),
            terminal=error.terminal,
        )
    assert failed.state is not JobState.RUNNING, f"job {job.id} is no longer held by its worker"
    return failed


async def run_claimed(
    handler: Callable[..., Awaitable[Any]],
    conn: psycopg.AsyncConnection,
    job: Job,
    **ports: Any,
) -> Any:
    """Run ``handler`` for a job whose claim is live, in autocommit as the worker does.

    A handler that ends its own job gets the worker's credential. Its saved failure is raised and
    its saved result returned, as for a handler whose job the worker ends.
    """
    accepted = inspect.signature(handler).parameters
    if "credential" in accepted:
        ports.setdefault("credential", incarnation_credential(job.worker_id or ""))
        ports.setdefault("secret_registry", SecretRegistry())
    autocommit = conn.autocommit
    await conn.set_autocommit(True)
    try:
        held = await conn.execute(
            "SELECT 1 FROM jobs WHERE id = %s AND state = 'running' AND worker_id = %s "
            "AND claim_number = %s AND lease_expires_at > clock_timestamp()",
            (job.id, job.worker_id, job.claim_number),
        )
        assert held.rowcount == 1, f"no worker holds {job.kind} job {job.id} with this claim"
        result = await handler(conn, job, **ports)
    except ReturnUnsaved as unsaved:
        await record_return(
            conn,
            unsaved.effect,
            unsaved.result,
            credential=incarnation_credential(job.worker_id or ""),
        )
        assert unsaved.__cause__ is not None
        raise unsaved.__cause__ from None
    finally:
        await conn.set_autocommit(autocommit)
    if not isinstance(result, Finalized):
        return result
    if result.failure is not None:
        raise result.failure
    assert result.job is not None, f"{job.kind} job {job.id} ended before its change finished"
    return result.job.result_ref
