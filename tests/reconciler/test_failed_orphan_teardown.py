"""The one automatic teardown after the lease: of a failed System, or after a cancel (ADR 0435)."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.reconciler.repairs import systems as repairs
from kdive.services.systems.authority_owned import CANCELED_DURING_LEASE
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
        state: SystemState = SystemState.FAILED,
        during_lease: bool = False,
        payload: dict[str, str] | None = None,
        repeated: bool = False,
    ) -> UUID:
        """Seed a System with its recorded ``changes`` and its earlier teardown ``job``.

        The job was requested before the changes, or after them if it is ``repeated``.
        """
        system = await seed_system(self.conn, system_state=state, alloc_state=lease)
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
                "INSERT INTO jobs (kind, state, max_attempts, authorizing, dedup_key, payload, "
                "failure_context, created_at) VALUES ('teardown', %s, 1, %s, %s, %s, %s, "
                "clock_timestamp() - %s * interval '1 hour')",
                (
                    job,
                    Jsonb({"principal": "user-1", "agent_session": None, "project": "proj"}),
                    f"{system}:teardown",
                    Jsonb({"system_id": str(system)} | (payload or {})),
                    Jsonb({CANCELED_DURING_LEASE: True} if during_lease else {}),
                    0 if repeated else 1,
                ),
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
    monkeypatch.setattr(repairs, "_ONE_TEARDOWN_LIMIT", 2)
    for _ in range(3):
        await host.failed(("provision", "partial"))
    assert [await host.repair() for _ in range(3)] == [2, 1, 0]


async def test_a_change_that_begins_before_the_lock_stops_it(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list is read without a lock, so each System is checked again under it."""
    for _ in range(2):
        await host.failed(("provision", "partial"))
    listed = repairs._due_one_teardown
    held: list[UUID] = []

    async def then_begin(conn: psycopg.AsyncConnection, only: UUID | None = None) -> list[UUID]:
        found = await listed(conn, only)
        if only is None:
            held.append(found[0])
            await hold_system(host.conn, found[0])
        return found

    monkeypatch.setattr(repairs, "_due_one_teardown", then_begin)
    assert await host.repair() == 1
    jobs = await host.conn.execute("SELECT dedup_key FROM jobs WHERE kind = 'teardown'")
    assert f"{held[0]}:teardown" not in [row[0] for row in await jobs.fetchall()]


STATES = pytest.mark.parametrize(
    "state", [SystemState.READY, SystemState.TEARING_DOWN, SystemState.FAILED]
)


@STATES
async def test_a_teardown_canceled_during_the_lease_runs_once_after_it(
    host: Host, state: SystemState
) -> None:
    system = await host.failed(
        ("provision", "completed"), state=state, job="canceled", during_lease=True
    )
    assert await host.repair() == 1
    cursor = await host.conn.execute(
        "SELECT j.state, j.failure_context, j.payload->>'automatic_teardown_replay_v1', s.state, "
        "l.principal, l.transition FROM jobs j, systems s JOIN audit_log l ON l.object_id = s.id "
        "WHERE j.dedup_key = s.id::text || ':teardown' AND s.id = %s",
        (system,),
    )
    assert await cursor.fetchall() == [
        ("queued", {}, "consumed", state.value, "system:reconciler", "teardown:recycled")
    ]
    assert await host.repair() == 0
    for ended in ("canceled", "failed"):
        await host.conn.execute(
            "UPDATE jobs SET state = %s, attempt = max_attempts, error_category = %s, "
            "failure_context = %s",
            (
                ended,
                None if ended == "canceled" else "lease_expired",
                Jsonb(
                    {}
                    if ended == "canceled"
                    else {"teardown_recovery_reason": "teardown_automatic_replay_available"}
                ),
            ),
        )
        assert await host.repair() == 0, "restarted again"
        assert await run_repair(host.pool, repairs.repair_stalled_tearing_down_systems) == 0
        assert await host.teardowns() == [ended]


@STATES
@pytest.mark.parametrize(
    ("changes", "seed"),
    [
        pytest.param([("provision", "completed")], {"during_lease": False}, id="after-the-lease"),
        pytest.param([("provision", "completed")], {"job": "failed"}, id="failed"),
        pytest.param([("provision", "completed")], {"lease": AllocationState.ACTIVE}, id="live"),
        pytest.param([("teardown", None)], {}, id="unfinished"),
        pytest.param([("teardown", "completed")], {}, id="gone-but-not-saved"),
        pytest.param([("teardown", "unknown")], {}, id="unknown"),
        pytest.param(
            [("teardown", "unknown"), ("teardown", "nothing")], {}, id="unknown-then-nothing"
        ),
        pytest.param(
            [("provision", "completed")],
            {"payload": {"external_boot_authority_v1": "x"}},
            id="authority-owned",
        ),
    ],
)
async def test_a_canceled_teardown_that_must_not_run_again_does_not(
    host: Host, state: SystemState, changes: list[tuple[str, str | None]], seed: dict[str, Any]
) -> None:
    given: dict[str, Any] = {"job": "canceled", "during_lease": True} | seed
    await host.failed(*changes, state=state, **given)
    assert await host.repair() == 0
    assert await host.teardowns() == [seed.get("job", "canceled")]


@STATES
async def test_a_requested_repeat_of_an_unknown_teardown_runs_after_a_cancel(
    host: Host, state: SystemState
) -> None:
    """The request authorized the repeat, so a cancel during the lease cannot keep the slot."""
    await host.failed(
        ("teardown", "unknown"), state=state, job="canceled", during_lease=True, repeated=True
    )
    assert await host.repair() == 1
    assert await host.teardowns() == ["queued"]


@STATES
@pytest.mark.parametrize("result", ["partial", "unknown"])
async def test_only_an_unknown_teardown_stops_the_restart(
    host: Host, state: SystemState, result: str
) -> None:
    """The last change counts, and an unknown provision leaves a guest that must be removed."""
    await host.failed(
        ("teardown", "unknown"),
        ("provision", result),
        state=state,
        job="canceled",
        during_lease=True,
    )
    assert await host.repair() == 1
    assert await host.teardowns() == ["queued"]


async def test_a_canceled_teardown_waits_for_the_change_and_for_a_rebuild(host: Host) -> None:
    system = await host.failed(
        ("provision", "completed"),
        state=SystemState.REPROVISIONING,
        job="canceled",
        during_lease=True,
    )
    assert await host.repair() == 0
    change, _worker = await hold_system(host.conn, system, operation="provision")
    await host.conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
    assert await host.repair() == 0
    await release_hold(host.conn, change, result="completed")
    assert await host.repair() == 1
