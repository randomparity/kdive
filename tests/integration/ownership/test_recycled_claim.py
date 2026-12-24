"""An earlier holder of a recycled job cannot renew or finish it (#3940)."""

import asyncio
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import JobState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import Authorizing, TeardownPayload
from kdive.jobs.worker import Worker
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.support.worker_fence import register_worker

AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")


@pytest.mark.parametrize("late", ["complete", "retry", "fail"])
def test_recycled_job_refuses_its_earlier_holder(migrated_url: str, late: str) -> None:
    """Both claims have the same worker and attempt, so only the claim number differs."""

    async def drive() -> None:
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]
        claims: list[Job] = []

        async def handler(_conn: AsyncConnection, job: Job) -> str:
            turn = len(claims)
            claims.append(job)
            entered[turn].set()
            await release[turn].wait()
            if turn == 0 and late != "complete":
                raise CategorizedError(
                    "late failure",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    terminal=late == "fail",
                )
            return f"claim-{turn}"

        registry = HandlerRegistry()
        registry.register(JobKind.TEARDOWN, handler)
        system = str(uuid4())

        async def enqueue(conn: AsyncConnection) -> Job:
            return await queue.enqueue(
                conn,
                JobKind.TEARDOWN,
                TeardownPayload(system_id=system),
                AUTH,
                f"{system}:teardown",
                recycle=queue.JobRecyclePolicy.TERMINAL_OR_CANCELED,
            )

        async with (
            AsyncConnectionPool(migrated_url, min_size=2, max_size=8) as pool,
            asyncio.timeout(30),
            asyncio.TaskGroup() as tg,
        ):
            async with pool.connection() as conn:
                credential = await register_worker(conn, "worker")
                queued = await enqueue(conn)
            assert queued.claim_number == 0
            worker = Worker(
                pool,
                registry,
                worker_id="worker",
                incarnation_credential=credential,
                secret_registry=SecretRegistry(),
            )
            first = tg.create_task(worker.run_once(queued.dispatch_lane))
            await entered[0].wait()
            async with pool.connection() as conn:
                await JOBS.update_state(conn, queued.id, JobState.CANCELED)
            async with pool.connection() as conn:
                recycled = await enqueue(conn)
            assert (recycled.id, recycled.attempt, recycled.claim_number) == (queued.id, 0, 1)
            second = tg.create_task(worker.run_once(queued.dispatch_lane))
            await entered[1].wait()
            old, current = claims
            assert (old.worker_id, old.attempt) == (current.worker_id, current.attempt)
            assert (old.claim_number, current.claim_number) == (1, 2)

            async with pool.connection() as conn:
                before = await JOBS.get(conn, queued.id)
                assert not await queue.heartbeat(
                    conn,
                    old.id,
                    claim_number=old.claim_number,
                    incarnation_credential=credential,
                )
            release[0].set()
            await first
            async with pool.connection() as conn:
                assert await JOBS.get(conn, queued.id) == before, "the earlier holder changed it"
            release[1].set()
            await second
            async with pool.connection() as conn:
                done = await JOBS.get(conn, queued.id)
            assert done is not None
            assert (done.state, done.result_ref) == (JobState.SUCCEEDED, "claim-1")

    asyncio.run(drive())
