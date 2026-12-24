"""Adversarial: the durable job queue under concurrent workers.

Invariants (ADR-0018, `jobs/queue.py`):
  * mutual exclusion — `FOR UPDATE SKIP LOCKED` gives each queued job to exactly
    one concurrent `dequeue`, never two;
  * bounded execution — charging an attempt on every claim caps total claims of a
    job at `max_attempts`, even across worker death (lease lapse → reclaim);
  * the post-claim fence (`worker_id` + `state='running'`) stops a worker that
    lost its lease from finalizing a job another worker now owns;
  * `enqueue` is idempotent on `dedup_key` even when calls race on distinct
    connections.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kdive.domain.capacity.state import JobState
from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, InstallPayload
from tests.adversarial.conftest import count_rows, open_conn, open_conns
from tests.support.worker_fence import dequeue_as_current_worker, incarnation_credential

_AUTHORIZING = Authorizing(principal="p", agent_session=None, project="a")


def _install_payload() -> InstallPayload:
    return InstallPayload(run_id=str(uuid4()))


async def _expire_lease(conn: psycopg.AsyncConnection, job_id: object) -> None:
    """Force ``job_id``'s lease into the past so the next dequeue may reclaim it."""
    await conn.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 hour' WHERE id = %s",
        (job_id,),
    )


@pytest.mark.parametrize(("jobs", "workers"), [(5, 12), (10, 10), (20, 4)])
def test_concurrent_dequeue_claims_each_job_once(
    migrated_url: str, jobs: int, workers: int
) -> None:
    async def _run() -> None:
        async with open_conn(migrated_url) as seed:
            for i in range(jobs):
                await queue.enqueue(
                    seed, JobKind.INSTALL, _install_payload(), _AUTHORIZING, f"dk-{i}"
                )
        async with open_conns(migrated_url, workers) as conns:
            claimed = await asyncio.gather(
                *(dequeue_as_current_worker(c, f"w{i}") for i, c in enumerate(conns))
            )
        won = [j for j in claimed if j is not None]
        ids = [j.id for j in won]
        assert len(ids) == min(jobs, workers)
        assert len(set(ids)) == len(ids), "a job was claimed by more than one worker"
        assert all(j.state is JobState.RUNNING and j.attempt == 1 for j in won)

    asyncio.run(_run())


def test_attempt_charging_caps_total_claims_across_reclaim(migrated_url: str) -> None:
    # A job claimed, abandoned (lease lapses), reclaimed — repeated — must become
    # unclaimable after exactly max_attempts claims, never an unbounded redelivery.
    max_attempts = 3

    async def _run() -> None:
        async with open_conn(migrated_url) as conn:
            job = await queue.enqueue(
                conn,
                JobKind.INSTALL,
                _install_payload(),
                _AUTHORIZING,
                "dk",
                max_attempts=max_attempts,
            )
            claims = 0
            for _ in range(max_attempts + 5):  # try well past the cap
                got = await dequeue_as_current_worker(conn, "w")
                if got is None:
                    break
                claims += 1
                await _expire_lease(conn, job.id)
            assert claims == max_attempts, f"claimed {claims} times, cap is {max_attempts}"
            assert await dequeue_as_current_worker(conn, "w") is None

    asyncio.run(_run())


def test_reclaimed_worker_cannot_finalize(migrated_url: str) -> None:
    # Worker A claims, loses its lease, worker B reclaims. A's complete/heartbeat/fail
    # must all no-op against B's running job; only B may finalize it.
    async def _run() -> None:
        async with open_conn(migrated_url) as conn:
            job = await queue.enqueue(
                conn, JobKind.INSTALL, _install_payload(), _AUTHORIZING, "dk", max_attempts=5
            )
            claimed_a = await dequeue_as_current_worker(conn, "A")
            assert claimed_a is not None and claimed_a.worker_id == "A"
            await _expire_lease(conn, job.id)
            claimed_b = await dequeue_as_current_worker(conn, "B")
            assert claimed_b is not None and claimed_b.worker_id == "B"

            # A lost the lease: every A-fenced write must miss. complete/heartbeat
            # signal the miss directly; fail() signals it by returning the *unchanged*
            # input job (worker_id still 'A') rather than a post-write row.
            assert (
                await queue.heartbeat(
                    conn,
                    job.id,
                    claim_number=claimed_a.claim_number,
                    incarnation_credential=incarnation_credential("A"),
                )
                is False
            )
            assert (
                await queue.complete(
                    conn,
                    job.id,
                    "ref-from-A",
                    claim_number=claimed_a.claim_number,
                    incarnation_credential=incarnation_credential("A"),
                )
                is None
            )
            failed_by_a = await queue.fail(
                conn,
                claimed_a,
                ErrorCategory.BUILD_FAILURE,
                incarnation_credential=incarnation_credential("A"),
            )
            assert failed_by_a is claimed_a, "fail() returns the input unchanged on a fence miss"

            # The row itself is untouched by A: still B's running job.
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT state, worker_id, result_ref FROM jobs WHERE id = %s", (job.id,)
                )
                row = await cur.fetchone()
            assert row == ("running", "B", None), f"A mutated B's job: {row}"

            # B still owns it and can finalize.
            done = await queue.complete(
                conn,
                job.id,
                "ref-from-B",
                claim_number=claimed_b.claim_number,
                incarnation_credential=incarnation_credential("B"),
            )
            assert done is not None and done.state is JobState.SUCCEEDED
            assert done.result_ref == "ref-from-B"

    asyncio.run(_run())


@pytest.mark.parametrize("racers", [4, 12])
def test_concurrent_enqueue_same_dedup_key_makes_one_row(migrated_url: str, racers: int) -> None:
    async def _run() -> None:
        async with open_conns(migrated_url, racers) as conns:
            jobs = await asyncio.gather(
                *(
                    queue.enqueue(c, JobKind.INSTALL, _install_payload(), _AUTHORIZING, "dk-shared")
                    for i, c in enumerate(conns)
                )
            )
        ids = {j.id for j in jobs}
        assert len(ids) == 1, f"dedup_key race created {len(ids)} distinct jobs"
        async with open_conn(migrated_url) as check:
            assert await count_rows(check, "jobs") == 1

    asyncio.run(_run())


@pytest.mark.parametrize("racers", [4, 12])
def test_concurrent_retry_terminal_failed_resets_once(migrated_url: str, racers: int) -> None:
    # Concurrent step retries (ADR-0185) recycle a dead-lettered job exactly once: the
    # UPDATE … WHERE state='failed' fence re-checks under the row lock, so the row ends up
    # in a single queued/attempt-0 state with no duplicate.
    async def _run() -> None:
        async with open_conn(migrated_url) as seed:
            await seed.execute(
                "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, "
                "    error_category, authorizing, dedup_key) "
                "VALUES ('install', '{}', 'failed', 3, 3, 'transport_failure', %s, 'dk-failed')",
                (Jsonb(_AUTHORIZING.model_dump(mode="json")),),
            )
        async with open_conns(migrated_url, racers) as conns:
            jobs = await asyncio.gather(
                *(
                    queue.enqueue(
                        c,
                        JobKind.INSTALL,
                        _install_payload(),
                        _AUTHORIZING,
                        "dk-failed",
                        recycle=queue.JobRecyclePolicy.TERMINAL,
                    )
                    for c in conns
                )
            )
        ids = {j.id for j in jobs}
        assert len(ids) == 1, f"recycle race created {len(ids)} distinct jobs"
        async with open_conn(migrated_url) as check:
            assert await count_rows(check, "jobs") == 1
            row = await (
                await check.execute("SELECT state, attempt FROM jobs WHERE dedup_key = 'dk-failed'")
            ).fetchone()
            assert row == ("queued", 0)

    asyncio.run(_run())
