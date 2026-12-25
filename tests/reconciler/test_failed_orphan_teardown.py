"""A failed System is torn down once, automatically, when its lease has ended (#3941, ADR 0435)."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from uuid import UUID

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.reconciler.repairs import systems as repairs
from tests.reconciler.conftest import connect, run_repair, seed_system
from tests.support.effects import hold_system, release_hold

pytestmark = pytest.mark.anyio


@dataclass
class Host:
    conn: psycopg.AsyncConnection
    pool: AsyncConnectionPool

    async def failed(
        self,
        *changes: tuple[str, str | None],
        lease: AllocationState = AllocationState.RELEASED,
        ready_once: bool = False,
        job: str | None = None,
    ) -> UUID:
        """Seed a failed System with its recorded ``changes`` and its earlier teardown ``job``."""
        system = await seed_system(self.conn, system_state=SystemState.FAILED, alloc_state=lease)
        await self.conn.execute(
            "UPDATE systems SET failure_category = 'provisioning_failure' WHERE id = %s", (system,)
        )
        if ready_once:
            await self.conn.execute(
                "UPDATE allocations SET active_started_at = now() WHERE id = "
                "(SELECT allocation_id FROM systems WHERE id = %s)",
                (system,),
            )
        for operation, result in changes:
            change, _worker = await hold_system(self.conn, system, operation=operation)
            if result is not None:
                await release_hold(self.conn, change, result=result)
        if job is not None:
            await self.conn.execute(
                "INSERT INTO jobs (kind, state, max_attempts, authorizing, dedup_key, payload) "
                "VALUES ('teardown', %s, 1, '{}', %s, '{}')",
                (job, f"{system}:teardown"),
            )
        return system

    async def repair(self) -> int:
        return await run_repair(self.pool, repairs.repair_orphaned_systems)

    async def teardowns(self) -> list[str]:
        cursor = await self.conn.execute(
            "SELECT state FROM jobs WHERE dedup_key LIKE '%:teardown' ORDER BY id"
        )
        return [row[0] for row in await cursor.fetchall()]


@pytest.fixture
async def host(migrated_url: str) -> AsyncGenerator[Host]:
    async with (
        await connect(migrated_url) as conn,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool,
    ):
        yield Host(conn, pool)


@pytest.mark.parametrize(
    ("changes", "ready_once"),
    [
        pytest.param([("provision", "partial")], False, id="part-of-a-guest"),
        pytest.param([("provision", "unknown")], False, id="unknown-provision"),
        pytest.param([("provision", "completed")], True, id="failed-later"),
        pytest.param([("provision", "completed"), ("teardown", "partial")], True, id="half-gone"),
        pytest.param(
            [("teardown", "unknown"), ("provision", "partial")], True, id="rebuilt-after-an-unknown"
        ),
        pytest.param([], True, id="before-changes-were-recorded"),
    ],
)
async def test_what_may_be_left_is_removed(
    host: Host, changes: list[tuple[str, str | None]], ready_once: bool
) -> None:
    system = await host.failed(*changes, ready_once=ready_once)
    assert await host.repair() == 1
    assert await host.teardowns() == ["queued"]
    cursor = await host.conn.execute(
        "SELECT s.state, s.failure_category, l.principal, l.transition FROM systems s "
        "JOIN audit_log l ON l.object_id = s.id WHERE s.id = %s",
        (system,),
    )
    assert await cursor.fetchall() == [
        ("failed", "provisioning_failure", "system:reconciler", "teardown:queued")
    ]
    assert await host.repair() == 0


@pytest.mark.parametrize(
    ("changes", "ready_once", "lease"),
    [
        pytest.param([("provision", "partial")], True, AllocationState.ACTIVE, id="lease-runs"),
        pytest.param([("provision", None)], True, AllocationState.EXPIRED, id="unfinished"),
        pytest.param([("teardown", "unknown")], True, AllocationState.EXPIRED, id="unknown"),
        pytest.param(
            [("teardown", "unknown"), ("teardown", "nothing")],
            True,
            AllocationState.EXPIRED,
            id="unknown-then-nothing",
        ),
        pytest.param([("teardown", "completed")], True, AllocationState.EXPIRED, id="gone"),
        pytest.param([("provision", "nothing")], False, AllocationState.EXPIRED, id="never-was"),
    ],
)
async def test_what_must_not_be_repeated_or_has_nothing_left_is_not(
    host: Host, changes: list[tuple[str, str | None]], ready_once: bool, lease: AllocationState
) -> None:
    await host.failed(*changes, ready_once=ready_once, lease=lease)
    assert await host.repair() == 0
    assert await host.teardowns() == []


@pytest.mark.parametrize("ended", ["failed", "canceled", "succeeded"])
async def test_there_is_only_one_attempt(
    host: Host, ended: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot stays held after it, so the operator is told once."""
    caplog.set_level(logging.WARNING, logger=repairs.__name__)
    system = await host.failed(("provision", "partial"), job=ended)
    assert await host.repair() == 0
    assert await host.teardowns() == [ended]
    warned = await run_repair(host.pool, repairs.report_stranded_orphan_teardowns)
    assert warned == (ended != "succeeded")
    assert (f"orphaned system {system} has a {ended} teardown job" in caplog.text) == bool(warned)


@pytest.mark.parametrize(
    ("result", "lease", "warned"),
    [("unknown", AllocationState.RELEASED, 1), ("unknown", AllocationState.ACTIVE, 0)]
    + [("partial", AllocationState.RELEASED, 0), ("completed", AllocationState.RELEASED, 0)],
)
async def test_an_unknown_teardown_without_a_job_is_reported_once(
    host: Host, result: str, lease: AllocationState, warned: int, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed reprovision leaves it: nothing repeats the teardown, and the slot stays held."""
    system = await host.failed(("provision", "completed"), ("teardown", result), lease=lease)
    history = repairs.TeardownWarningHistory()
    for expected in (warned, 0):
        async with host.pool.connection() as conn:
            found = await repairs.report_stranded_orphan_teardowns(conn, warnings=history)
        assert found == expected
    text = f"failed system {system} was torn down with an unknown result"
    assert caplog.text.count(text) == warned


async def test_a_failed_job_of_a_system_that_is_gone_is_not_reported(host: Host) -> None:
    await host.failed(("provision", "partial"), ("teardown", "completed"), job="failed")
    assert await run_repair(host.pool, repairs.report_stranded_orphan_teardowns) == 0


async def test_a_pass_queues_a_limited_number(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """An upgrade can find many at once; the next pass goes on with the others."""
    monkeypatch.setattr(repairs, "_FAILED_ORPHAN_LIMIT", 2)
    for _ in range(3):
        await host.failed(("provision", "partial"))
    assert [await host.repair() for _ in range(3)] == [2, 1, 0]


async def test_a_change_that_begins_before_the_lock_stops_it(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list is read without a lock, so each System is checked again under it."""
    for _ in range(2):
        await host.failed(("provision", "partial"))
    listed = repairs._failed_orphans
    held: list[UUID] = []

    async def then_begin(conn: psycopg.AsyncConnection, only: UUID | None = None) -> list[UUID]:
        found = await listed(conn, only)
        if only is None:
            held.append(found[0])
            await hold_system(host.conn, found[0])
        return found

    monkeypatch.setattr(repairs, "_failed_orphans", then_begin)
    assert await host.repair() == 1
    jobs = await host.conn.execute("SELECT dedup_key FROM jobs WHERE kind = 'teardown'")
    assert f"{held[0]}:teardown" not in [row[0] for row in await jobs.fetchall()]
