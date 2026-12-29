"""The reconciler's side of a requested pass (ADR-0785 amendment, #4090)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import LiteralString
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.db import reconcile_requests
from kdive.providers.infra.reaping import NullReaper
from kdive.reconciler import loop
from kdive.reconciler.loop import Reconciler
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import connect


@asynccontextmanager
async def _running(
    url: str, monkeypatch: pytest.MonkeyPatch, one_pass: Callable[[], Awaitable[None]]
) -> AsyncGenerator[Reconciler]:
    """A reconciler with an hour between periodic passes, so only a request starts another one."""
    monkeypatch.setattr(loop, "_REQUEST_POLL_SECONDS", 0.01)
    original = loop.reconcile_once

    async def _observed(*args: object, **kwargs: object) -> object:
        await one_pass()
        return await original(*args, **kwargs)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(loop, "reconcile_once", _observed)
    async with AsyncConnectionPool(url, min_size=1, max_size=4) as pool:
        reconciler = Reconciler(
            pool, NullReaper(), config=make_reconcile_config(interval=timedelta(hours=1))
        )
        stop = asyncio.Event()
        task = asyncio.create_task(reconciler.run(stop))
        try:
            yield reconciler
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=10)


async def _request(url: str) -> None:
    async with await connect(url) as conn:
        await reconcile_requests.add(conn, uuid4())


async def _count(url: str, where: LiteralString = "true") -> int:
    async with await connect(url) as conn:
        cur = await conn.execute("SELECT count(*) FROM reconcile_requests WHERE " + where)
        row = await cur.fetchone()
    assert row is not None
    return int(row[0])


async def _until(predicate: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(10):
        while not await predicate():
            await asyncio.sleep(0.01)


def test_requests_during_each_pass_run_back_to_back_one_at_a_time(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes: list[int] = []
    active = 0

    async def _run() -> None:
        async def one_pass() -> None:
            nonlocal active
            active += 1
            passes.append(active)
            if len(passes) <= 3:
                await _request(migrated_url)
            await asyncio.sleep(0.05)
            active -= 1

        async with _running(migrated_url, monkeypatch, one_pass):
            open_none = lambda: _count(migrated_url, "finished_at IS NULL")  # noqa: E731

            async def _done() -> bool:
                return len(passes) == 4 and await open_none() == 0

            await _until(_done)
            await asyncio.sleep(0.2)
        assert passes == [1, 1, 1, 1]

    asyncio.run(_run())


@pytest.mark.parametrize("failing", ["report", "pass"])
def test_a_request_that_stays_open_waits_for_the_periodic_schedule(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    passes = 0

    async def _run() -> None:
        async def one_pass() -> None:
            nonlocal passes
            passes += 1
            if failing == "pass" and passes > 1:
                raise RuntimeError("no connection")

        async def _no_report(*args: object) -> None:
            raise RuntimeError("cannot store")

        if failing == "report":
            monkeypatch.setattr(reconcile_requests, "finish", _no_report)
        async with _running(migrated_url, monkeypatch, one_pass):
            await _until(lambda: _is(passes == 1))
            await _request(migrated_url)
            await _until(lambda: _is(passes == 2))
            await asyncio.sleep(0.2)
        assert passes == 2
        assert await _count(migrated_url, "finished_at IS NULL") == 1

    async def _is(value: bool) -> bool:
        return value

    asyncio.run(_run())


def test_old_requests_are_deleted_though_none_is_open(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as conn:
            for age in ("25 hours", "23 hours"):
                await conn.execute(
                    "INSERT INTO reconcile_requests (id, requested_at, finished_at, report) "
                    "VALUES (%s, now() - %s::interval, now(), '{}')",
                    (uuid4(), age),
                )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            await Reconciler(pool, NullReaper(), config=make_reconcile_config()).run_once()
        assert await _count(migrated_url) == 1

    asyncio.run(_run())


def test_only_the_first_failed_read_of_a_run_is_logged(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = reconcile_requests.open_ids
    fails = [True, True, False, True]

    async def _open_ids(conn: AsyncConnection) -> list[UUID]:
        if fails.pop(0):
            raise RuntimeError("no table")
        return await real(conn)

    monkeypatch.setattr(reconcile_requests, "open_ids", _open_ids)

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool:
            reconciler = Reconciler(pool, NullReaper(), config=make_reconcile_config())
            for _ in range(4):
                await reconciler.run_once()

    with caplog.at_level("WARNING"):
        asyncio.run(_run())

    assert not fails
    assert caplog.text.count("could not read pass requests") == 2
