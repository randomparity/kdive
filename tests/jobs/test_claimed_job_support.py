"""The shared claimed-job helpers refuse a job that no worker holds (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest
from psycopg import AsyncConnection

from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, TeardownPayload
from tests.support.worker_fence import claim_job, enqueue_and_claim, run_claimed

_AUTH = Authorizing(principal="user-1", project="proj")


def _payload() -> TeardownPayload:
    return TeardownPayload(system_id=str(uuid4()))


def _run(url: str, check: Callable[[AsyncConnection], Awaitable[None]]) -> None:
    async def drive() -> None:
        async with await AsyncConnection.connect(url) as conn:
            await check(conn)

    asyncio.run(drive())


def test_claim_job_refuses_no_job_and_a_different_job(migrated_url: str) -> None:
    async def check(conn: AsyncConnection) -> None:
        claimed = await enqueue_and_claim(conn, JobKind.TEARDOWN, _payload(), _AUTH, "first")
        with pytest.raises(AssertionError, match="no worker could claim"):
            await claim_job(conn, claimed)
        await queue.enqueue(conn, JobKind.TEARDOWN, _payload(), _AUTH, "older")
        with pytest.raises(AssertionError, match="claimed teardown job"):
            await enqueue_and_claim(conn, JobKind.TEARDOWN, _payload(), _AUTH, "newer")

    _run(migrated_url, check)


def test_run_claimed_runs_only_a_job_with_a_live_claim(migrated_url: str) -> None:
    ran: list[int] = []

    async def handler(conn: AsyncConnection, job: Job) -> None:
        assert conn.autocommit
        ran.append(job.claim_number)

    async def check(conn: AsyncConnection) -> None:
        queued = await queue.enqueue(conn, JobKind.TEARDOWN, _payload(), _AUTH, "job")
        with pytest.raises(AssertionError, match="no worker holds"):
            await run_claimed(handler, conn, queued)

        first = await claim_job(conn, queued)
        await run_claimed(handler, conn, first)

        await conn.execute("UPDATE jobs SET lease_expires_at = now() - interval '1 second'")
        await conn.commit()
        with pytest.raises(AssertionError, match="no worker holds"):
            await run_claimed(handler, conn, first)

        await run_claimed(handler, conn, await claim_job(conn, first))
        with pytest.raises(AssertionError, match="no worker holds"):
            await run_claimed(handler, conn, first)
        assert ran == [1, 2]

    _run(migrated_url, check)
