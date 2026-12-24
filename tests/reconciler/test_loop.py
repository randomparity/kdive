"""Tests for the reconciler loop (ADR-0021, issue #12)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import fields
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.capacity.state import AllocationState, DebugSessionState, RunState, SystemState
from kdive.domain.operations.jobs import JobKind
from kdive.health.heartbeat import Heartbeat
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, InstallPayload
from kdive.providers.infra.reaping import DumpVolume, InfraReaper, NullReaper
from kdive.reconciler import loop
from kdive.reconciler.cleanup.artifacts.artifact_retention import ArtifactObjectDeleter
from kdive.reconciler.cleanup.provider_resources.console_reaping import reap_console_collectors
from kdive.reconciler.cleanup.provider_resources.dump_volume_reaping import (
    reap_orphaned_dump_volumes,
)
from kdive.reconciler.cleanup.provider_resources.provider_domain_reaping import (
    repair_leaked_domains,
)
from kdive.reconciler.cleanup.provider_resources.reaping_common import ReapLaneOutcome
from kdive.reconciler.loop import (
    Reconciler,
    ReconcileReport,
    reconcile_once,
)
from kdive.reconciler.repairs import jobs as job_repairs
from kdive.reconciler.repairs import systems as system_repairs
from kdive.reconciler.repairs.allocations import has_active_capture_job
from kdive.reconciler.repairs.debug_sessions import repair_dead_sessions
from kdive.reconciler.repairs.jobs import (
    repair_abandoned_jobs,
    repair_terminal_authority_system_attempts,
)
from kdive.reconciler.repairs.systems import repair_orphaned_systems
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import (
    FakeReaper,
    FakeResetter,
    _FakeDomain,
    connect,
    run_repair,
    seed_debug_session,
    seed_run,
    seed_running_job,
    seed_system,
)
from tests.support.worker_fence import dequeue_as_current_worker, register_worker


def test_null_reaper_is_an_infra_reaper() -> None:
    assert isinstance(NullReaper(), InfraReaper)


def test_reconcile_config_upload_store_supports_retired_key_batches() -> None:
    """Configured reconciliation must expose every artifact-GC store capability."""

    def _needs_retired_key_batches(_store: ArtifactObjectDeleter) -> None:
        return None

    _needs_retired_key_batches(make_reconcile_config().upload_store)


def test_null_reaper_lists_nothing_and_destroy_is_noop() -> None:
    async def _run() -> None:
        reaper = NullReaper()
        assert await reaper.list_owned() == []
        assert await reaper.destroy("anything") is None

    asyncio.run(_run())


def test_reconcile_report_holds_counts_and_failures() -> None:
    report = ReconcileReport.from_counts(
        {
            "expired_allocations": 5,
            "orphaned_systems": 1,
            "abandoned_jobs": 2,
            "dead_sessions": 3,
            "leaked_domains": 4,
            "idempotency_keys_gc_count": 6,
            "reconcile_inventory": 7,
        },
        ["abandoned_jobs"],
    )
    assert report.expired_allocations == 5
    assert report.orphaned_systems == 1
    assert report.idempotency_keys_gc_count == 6
    assert report.reconciled_inventory == 7
    assert report.local_system_object_versions_deleted == 0
    assert report.remote_system_object_versions_deleted == 0
    assert report.failures == ("abandoned_jobs",)
    assert tuple(report.repair_counts) == loop.ALL_REPAIR_KINDS
    assert report.repair_counts["abandoned_uploads"] == 0


def test_reconcile_report_fields_are_catalog_backed() -> None:
    scalar_fields = {
        field.name
        for field in fields(ReconcileReport)
        if field.name
        not in {
            "failures",
            "repair_counts",
            "repair_failures",
            "captures_budget_unattempted",
            "dump_volumes_budget_unattempted",
        }
    }
    catalog_fields = {
        entry.report_field for entry in loop._REPAIR_CATALOG if entry.report_field is not None
    }
    assert catalog_fields == scalar_fields
    assert catalog_fields == set(loop._REPORT_FIELD_TO_REPAIR_KIND)


def test_the_report_carries_the_lanes_budget_unattempted_counts() -> None:
    """Budget-unattempted candidates land on their own fields, never on reaped (#1982)."""
    report = ReconcileReport.from_counts(
        {},
        [],
        {
            "reaped_captures": ReapLaneOutcome("capture", reaped=2, budget_unattempted=5),
            "reaped_dump_volumes": ReapLaneOutcome("dump-volume", reaped=1, budget_unattempted=3),
        },
    )
    assert (report.captures_budget_unattempted, report.dump_volumes_budget_unattempted) == (5, 3)
    assert (report.reaped_captures, report.reaped_dump_volumes) == (0, 0)
    assert report.lane_budget_unattempted() == {"capture": 5, "dump-volume": 3}
    # A pass with no lane outcomes at all reads as fully drained.
    drained = ReconcileReport.from_counts({}, [])
    assert drained.lane_budget_unattempted() == {"capture": 0, "dump-volume": 0}


def test_orphaned_system_enqueues_gc_teardown(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_orphaned_systems)
        assert count == 1
        async with await connect(migrated_url) as check:
            cur = await check.execute("SELECT state FROM systems WHERE id = %s", (system_id,))
            row = await cur.fetchone()
            assert row is not None and row[0] == "ready"  # System untouched
            cur = await check.execute(
                "SELECT kind, authorizing FROM jobs WHERE dedup_key = %s",
                (f"{system_id}:teardown",),
            )
            job = await cur.fetchone()
            assert job is not None
            assert job[0] == "teardown"
            assert job[1]["principal"] == "system:reconciler"  # GC attribution

    asyncio.run(_run())


def test_multiple_orphaned_systems_all_counted(migrated_url: str) -> None:
    # Each orphaned System enqueues a teardown and increments the tally: the return is the
    # number enqueued, not a fixed 1.
    async def _run() -> None:
        ids: list[UUID] = []
        async with await connect(migrated_url) as seed:
            for _ in range(3):
                ids.append(
                    await seed_system(
                        seed,
                        system_state=SystemState.READY,
                        alloc_state=AllocationState.RELEASED,
                    )
                )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_orphaned_systems)
        assert count == 3  # every orphaned System counted, not a fixed 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT count(*) FROM jobs WHERE kind = 'teardown' AND dedup_key = ANY(%s)",
                ([f"{sid}:teardown" for sid in ids],),
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == 3

    asyncio.run(_run())


def test_orphaned_system_failure_does_not_starve_sibling(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            failed_id = await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
            sibling_id = await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        original = system_repairs.enqueue_control_teardown

        async def _enqueue(conn: psycopg.AsyncConnection, system, authorizing, **kwargs):
            if system.id == failed_id:
                raise RuntimeError("injected admission failure")
            return await original(conn, system, authorizing, **kwargs)

        monkeypatch.setattr(system_repairs, "enqueue_control_teardown", _enqueue)
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_orphaned_systems)
        assert count == 1
        async with await connect(migrated_url) as check:
            rows = await (
                await check.execute("SELECT dedup_key FROM jobs WHERE kind='teardown'")
            ).fetchall()
        assert rows == [(f"{sibling_id}:teardown",)]

    asyncio.run(_run())


def test_orphaned_system_second_pass_is_idempotent(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.FAILED
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            first = await run_repair(pool, repair_orphaned_systems)
            second = await run_repair(pool, repair_orphaned_systems)
        assert first == 1
        assert second == 0  # already queued: a re-pass enqueues nothing new
        async with await connect(migrated_url) as check:
            cur = await check.execute("SELECT count(*) FROM jobs WHERE kind = 'teardown'")
            row = await cur.fetchone()
            assert row is not None and row[0] == 1  # exactly one job

    asyncio.run(_run())


def test_active_allocation_system_not_touched(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.ACTIVE
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_orphaned_systems)
        assert count == 0
        async with await connect(migrated_url) as check:
            cur = await check.execute("SELECT count(*) FROM jobs")
            row = await cur.fetchone()
            assert row is not None and row[0] == 0

    asyncio.run(_run())


def test_terminal_system_on_released_allocation_not_touched(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.TORN_DOWN, alloc_state=AllocationState.RELEASED
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_orphaned_systems)
        assert count == 0

    asyncio.run(_run())


def test_zombie_job_dead_lettered_with_lease_expired(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            job_id = await seed_running_job(
                seed, "dk-zombie", lease_seconds=-60, attempt=3, max_attempts=3
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_abandoned_jobs)
        assert count == 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state, error_category FROM jobs WHERE id = %s", (job_id,)
            )
            row = await cur.fetchone()
            assert row is not None
            assert row[0] == "failed"
            assert row[1] == "lease_expired"

    asyncio.run(_run())


def test_zombie_authority_marked_job_is_left_for_the_authority_path(migrated_url: str) -> None:
    """An authority-marked job is never terminalized by this sweep.

    ``commit_external_boot_authority_result`` writes the jobs row under SECURITY DEFINER and
    is the only path permitted to terminalize one. This sweep is raw SQL that 0122 never
    fenced, because a marked job could not be claimed and so never held a lapsing lease;
    0127_reopen_external_boot_claim_lane.sql makes that reachable (#2201). Reaping one here
    would fail the job and drive its Run to failed from outside that commit.

    The marked job is left ``running`` with an expired lease. Migration 0150 permits a worker
    claim only for an exact acknowledged no-mutation authority proof; this deliberately malformed
    marker has no such proof and remains fenced for authority-specific repair. The one marked
    shape this sweep does end, a ``boot`` job no receipt can finish (migration 0162), is proven in
    ``tests/db/test_exhausted_authority_job.py``.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            marked = await seed_running_job(
                seed,
                "dk-zombie-marked",
                payload={"external_boot_authority_v1": {"purpose": "activate"}},
                lease_seconds=-60,
                attempt=3,
                max_attempts=3,
            )
            system_marked = await seed_running_job(
                seed,
                "dk-zombie-system-marked",
                payload={"authority_system_v1": {"operation": "provision"}},
                lease_seconds=-60,
                attempt=3,
                max_attempts=3,
            )
            unmarked = await seed_running_job(
                seed, "dk-zombie-unmarked", lease_seconds=-60, attempt=3, max_attempts=3
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_abandoned_jobs)
        assert count == 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT id, state, error_category FROM jobs WHERE id = ANY(%s) ORDER BY dedup_key",
                ([marked, system_marked, unmarked],),
            )
            rows = await cur.fetchall()
        assert rows == [
            (marked, "running", None),
            (system_marked, "running", None),
            (unmarked, "failed", "lease_expired"),
        ]

    asyncio.run(_run())


def test_terminal_authority_system_receipts_are_repaired_after_generic_abandoned_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_reconcile_config()
    seen: list[tuple[object, object]] = []

    async def repair(conn: object, store: object) -> int:
        seen.append((conn, store))
        return 4

    monkeypatch.setattr(loop, "_repair_terminal_authority_system_attempts", repair)
    plan = loop._repair_plan(
        reaper=NullReaper(),
        config=config,
        image_publish_grace=timedelta(hours=1),
    )
    names = [spec.name for spec in plan]

    assert "terminal_authority_system_attempts" in names
    assert names.index("abandoned_jobs") < names.index("terminal_authority_system_attempts")
    conn = object()
    selected = next(spec for spec in plan if spec.name == "terminal_authority_system_attempts")
    assert asyncio.run(selected.repair(cast(Any, conn))) == 4
    assert seen == [(conn, config.upload_store)]


def test_terminal_authority_system_receipt_repair_uses_the_fixed_batch_limit() -> None:
    authority_id, system_id = uuid4(), uuid4()
    digest = "sha256:" + "a" * 64
    candidate = (authority_id, 2, system_id, 7, digest, digest)
    events: list[str] = []

    class Connection:
        statement = ""
        statements: list[tuple[str, tuple[object, ...]]] = []

        @asynccontextmanager
        async def transaction(self):
            yield

        @asynccontextmanager
        async def cursor(self):
            yield self

        async def execute(self, query: str, params: tuple[object, ...]) -> None:
            self.statement = query
            self.statements.append((query, params))
            events.append(
                "list"
                if "list_authority_system" in query
                else "finalize"
                if "finalize_authority_system" in query
                else "discharge"
                if "discharge_exhausted_authority_system" in query
                else "provision"
            )

        async def fetchone(self) -> tuple[int] | tuple[str]:
            return ("applied",) if "finalize_authority_system" in self.statement else (2,)

        async def fetchall(self) -> list[tuple[UUID, int, UUID, int, str, str]]:
            return [candidate]

    async def _run() -> None:
        conn = Connection()
        store = object()

        async def reclaim(*args: object, **kwargs: object) -> None:
            assert args[1:3] == (store, system_id)
            assert kwargs == {
                "reclaim_snapshot_ledger": True,
                "reclaim_device_ledger": True,
                "discharge_mutation_obligations": True,
            }
            events.append("cleanup")

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(job_repairs, "reclaim_system_core_after_provider_teardown", reclaim)
            assert (
                await repair_terminal_authority_system_attempts(cast(Any, conn), cast(Any, store))
                == 5
            )
        assert events == ["provision", "list", "cleanup", "finalize", "discharge"]
        assert conn.statements[0][1] == (100,)
        assert conn.statements[1][1] == (100,)
        assert conn.statements[2][1] == candidate
        assert conn.statements[3][1] == (100,)

    asyncio.run(_run())


def test_terminal_authority_system_cleanup_interruption_retries_without_finalizing() -> None:
    authority_id, system_id = uuid4(), uuid4()
    digest = "sha256:" + "b" * 64
    candidate = (authority_id, 3, system_id, 8, digest, digest)

    class Connection:
        statement = ""
        finalize_calls = 0

        @asynccontextmanager
        async def transaction(self):
            yield

        @asynccontextmanager
        async def cursor(self):
            yield self

        async def execute(self, query: str, _params: tuple[object, ...]) -> None:
            self.statement = query
            if "finalize_authority_system" in query:
                self.finalize_calls += 1

        async def fetchone(self) -> tuple[int] | tuple[str]:
            return ("applied",) if "finalize_authority_system" in self.statement else (0,)

        async def fetchall(self) -> list[tuple[UUID, int, UUID, int, str, str]]:
            return [candidate]

    async def _run() -> None:
        conn = Connection()
        interrupted = True
        cleanups = 0

        async def reclaim(*_args: object, **_kwargs: object) -> None:
            nonlocal cleanups
            cleanups += 1
            if interrupted:
                raise RuntimeError("interrupted cleanup")

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(job_repairs, "reclaim_system_core_after_provider_teardown", reclaim)
            assert (
                await repair_terminal_authority_system_attempts(
                    cast(Any, conn), cast(Any, object())
                )
                == 0
            )
            assert conn.finalize_calls == 0
            interrupted = False
            assert (
                await repair_terminal_authority_system_attempts(
                    cast(Any, conn), cast(Any, object())
                )
                == 1
            )
            assert conn.finalize_calls == 1
            # An exact duplicate repair remains idempotent: cleanup and finalization may replay.
            assert (
                await repair_terminal_authority_system_attempts(
                    cast(Any, conn), cast(Any, object())
                )
                == 1
            )
        assert cleanups == 3
        assert conn.finalize_calls == 2

    asyncio.run(_run())


def test_terminal_authority_system_cleanup_preserves_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authority_id, system_id = uuid4(), uuid4()
    digest = "sha256:" + "c" * 64
    candidate = (authority_id, 4, system_id, 9, digest, digest)
    finalize = AsyncMock()

    async def cancel(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(
        job_repairs, "_repair_terminal_authority_system_provisions", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        job_repairs, "_authority_system_teardown_candidates", AsyncMock(return_value=[candidate])
    )
    monkeypatch.setattr(job_repairs, "reclaim_system_core_after_provider_teardown", cancel)
    monkeypatch.setattr(job_repairs, "_finalize_authority_system_teardown", finalize)

    async def _run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await repair_terminal_authority_system_attempts(
                cast(Any, object()), cast(Any, object())
            )
        finalize.assert_not_awaited()

    asyncio.run(_run())


@pytest.mark.parametrize("status", ["raised", "cleanup-required", "superseded", "conflict"])
def test_terminal_authority_system_teardown_logs_name_the_system(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: str
) -> None:
    authority_id, system_id = uuid4(), uuid4()
    digest = "sha256:" + "c" * 64
    candidate = (authority_id, 4, system_id, 9, digest, digest)
    reclaim = AsyncMock(side_effect=RuntimeError("reclaim") if status == "raised" else None)
    monkeypatch.setattr(
        job_repairs, "_repair_terminal_authority_system_provisions", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        job_repairs, "_authority_system_teardown_candidates", AsyncMock(return_value=[candidate])
    )
    monkeypatch.setattr(job_repairs, "reclaim_system_core_after_provider_teardown", reclaim)
    monkeypatch.setattr(
        job_repairs, "_finalize_authority_system_teardown", AsyncMock(return_value=status)
    )
    monkeypatch.setattr(
        job_repairs, "_discharge_exhausted_authority_system_provisions", AsyncMock(return_value=0)
    )

    # This connection models the log path; real DB tests cover retry marking.
    marker = AsyncMock()
    monkeypatch.setattr(job_repairs, "_mark_authority_system_teardown_retry", marker)

    with caplog.at_level(logging.INFO, logger=job_repairs.__name__):
        asyncio.run(
            repair_terminal_authority_system_attempts(cast(Any, object()), cast(Any, object()))
        )

    [record] = [r for r in caplog.records if "authority System teardown" in r.getMessage()]
    assert str(authority_id) in record.getMessage()
    assert f"System {system_id}" in record.getMessage()

    if status in {"raised", "cleanup-required"}:
        marker.assert_awaited_once()
        assert marker.await_args is not None
        assert marker.await_args.args[1] == candidate
    else:
        marker.assert_not_awaited()


def test_terminal_authority_system_retry_marker_preserves_cancellation() -> None:
    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        @asynccontextmanager
        async def cursor(self):
            yield self

        async def execute(self, _query: str, _params: tuple[object, ...]) -> None:
            raise asyncio.CancelledError

    candidate = (uuid4(), 1, uuid4(), 2, "sha256:" + "a" * 64, "sha256:" + "b" * 64)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            job_repairs._mark_authority_system_teardown_retry(cast(Any, Connection()), candidate)
        )


@pytest.mark.parametrize(
    ("run_state", "kind", "expected_state"),
    [
        (RunState.CREATED, JobKind.BOOT, "failed"),
        (RunState.RUNNING, JobKind.INSTALL, "failed"),
        (RunState.SUCCEEDED, JobKind.INSTALL, "failed"),
        (RunState.SUCCEEDED, JobKind.BOOT, "succeeded"),
    ],
)
def test_zombie_job_compensates_owning_run(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    run_state: RunState,
    kind: JobKind,
    expected_state: str,
) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id, run_state=run_state)
            job_id = await seed_running_job(
                seed,
                "dk-run-zombie",
                kind=kind.value,
                payload={"run_id": str(run_id)},
                lease_seconds=-60,
                attempt=3,
                max_attempts=3,
            )
        async with await connect(authority_role_dsns("kdive_reconciler")) as repair:
            assert await repair_abandoned_jobs(repair) == 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state, error_category FROM jobs WHERE id = %s", (job_id,)
            )
            assert await cur.fetchone() == ("failed", "lease_expired")
            cur = await check.execute(
                "SELECT state, failure_category, failing_job_id FROM runs WHERE id = %s",
                (run_id,),
            )
            expected = (
                (expected_state, "lease_expired", job_id)
                if expected_state == "failed"
                else (expected_state, None, None)
            )
            assert await cur.fetchone() == expected

    asyncio.run(_run())


@pytest.mark.parametrize("mutation", ["heartbeat", "recycle"])
def test_abandoned_job_selection_cannot_fail_changed_work(
    migrated_url: str, authority_role_dsns: Callable[[str], str], mutation: str
) -> None:
    async def _run() -> None:
        async with (
            await connect(migrated_url) as holder,
            await connect(migrated_url) as mutator,
            await connect(authority_role_dsns("kdive_reconciler")) as repair,
        ):
            system_id = await seed_system(holder)
            run_id = await seed_run(holder, system_id, run_state=RunState.RUNNING)
            credential = await register_worker(holder, "w-dead")
            job_id = await seed_running_job(
                holder,
                "dk-zombie-race",
                kind="install",
                payload={"run_id": str(run_id)},
                lease_seconds=-60,
                attempt=1,
                max_attempts=1,
            )
            task = None
            try:
                async with holder.transaction(), advisory_xact_lock(holder, LockScope.RUN, run_id):
                    task = asyncio.create_task(repair_abandoned_jobs(repair))
                    async with asyncio.timeout(5):
                        while True:
                            assert not task.done(), "repair did not wait for the Run lock"
                            cur = await holder.execute(
                                "SELECT pg_blocking_pids(%s)", (repair.info.backend_pid,)
                            )
                            row = await cur.fetchone()
                            assert row is not None
                            if holder.info.backend_pid in row[0]:
                                break
                            await asyncio.sleep(0.01)
                    async with mutator.transaction():
                        if mutation == "heartbeat":
                            assert await queue.heartbeat(
                                mutator,
                                job_id,
                                claim_number=1,
                                incarnation_credential=credential,
                            )
                        else:
                            recycled = await queue.enqueue(
                                mutator,
                                JobKind.INSTALL,
                                InstallPayload(run_id=str(run_id)),
                                Authorizing(principal="p", agent_session=None, project="test"),
                                "dk-zombie-race",
                                max_attempts=1,
                                recycle=queue.JobRecyclePolicy.FAILED_OR_LAPSED_EXHAUSTED,
                            )
                            assert recycled.id == job_id
                            claimed = await dequeue_as_current_worker(mutator, "w-replacement")
                            assert claimed is not None and claimed.id == job_id
                            assert claimed.attempt == claimed.max_attempts == 2
                            await mutator.execute(
                                "UPDATE jobs SET lease_expires_at = "
                                "clock_timestamp() - interval '1 minute' WHERE id = %s",
                                (job_id,),
                            )
                        cur = await mutator.execute(
                            "SELECT state, attempt, worker_id, lease_expires_at, created_at, "
                            "payload FROM jobs WHERE id = %s",
                            (job_id,),
                        )
                        current = await cur.fetchone()
                        assert current is not None and current[0] == "running"
                assert await asyncio.wait_for(task, 5) == 0
            finally:
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
            cur = await holder.execute(
                "SELECT state, attempt, worker_id, lease_expires_at, created_at, payload "
                "FROM jobs WHERE id = %s",
                (job_id,),
            )
            assert await cur.fetchone() == current
            cur = await holder.execute(
                "SELECT state, failure_category, failing_job_id FROM runs WHERE id = %s", (run_id,)
            )
            assert await cur.fetchone() == ("running", None, None)

    asyncio.run(_run())


def test_zombie_without_run_id_leaves_runs_untouched(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id, run_state=RunState.RUNNING)
            await seed_running_job(
                seed,
                "dk-sys-zombie",
                payload={"system_id": str(system_id)},
                lease_seconds=-60,
                attempt=3,
                max_attempts=3,
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            await run_repair(pool, repair_abandoned_jobs)
        async with await connect(migrated_url) as check:
            cur = await check.execute("SELECT state FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
            assert row is not None and row[0] == "running"  # untouched

    asyncio.run(_run())


def test_zombie_with_malformed_run_payload_still_dead_letters_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id, run_state=RunState.RUNNING)
            job_id = await seed_running_job(
                seed,
                "dk-bad-run-zombie",
                kind="install",
                payload={"run_id": "not-a-uuid"},
                lease_seconds=-60,
                attempt=3,
                max_attempts=3,
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_abandoned_jobs)
        assert count == 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state, error_category FROM jobs WHERE id = %s", (job_id,)
            )
            job = await cur.fetchone()
            assert job is not None
            assert job[0] == "failed"
            assert job[1] == "lease_expired"
            cur = await check.execute("SELECT state FROM runs WHERE id = %s", (run_id,))
            run = await cur.fetchone()
            assert run is not None and run[0] == "running"

    asyncio.run(_run())


def test_multiple_zombie_jobs_all_counted(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            job_ids = [
                await seed_running_job(
                    seed, f"dk-zombie-{i}", lease_seconds=-60, attempt=3, max_attempts=3
                )
                for i in range(3)
            ]
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_abandoned_jobs)
        assert count == 3  # each zombie increments swept, not a fixed 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT count(*) FROM jobs WHERE state = 'failed' AND id = ANY(%s)",
                (job_ids,),
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == 3

    asyncio.run(_run())


def test_live_lease_and_attempts_remaining_not_swept(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_running_job(
                seed, "dk-live", lease_seconds=300, attempt=3, max_attempts=3
            )  # future lease
            await seed_running_job(
                seed, "dk-retryable", lease_seconds=-60, attempt=1, max_attempts=3
            )  # lapsed but attempts remain -> dequeue's job, not the reconciler's
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, repair_abandoned_jobs)
        assert count == 0
        async with await connect(migrated_url) as check:
            cur = await check.execute("SELECT count(*) FROM jobs WHERE state = 'failed'")
            row = await cur.fetchone()
            assert row is not None and row[0] == 0

    asyncio.run(_run())


def _detach(stale_after: timedelta, resetter=None):
    from kdive.providers.core.transport_reset import NullResetter

    r = resetter if resetter is not None else NullResetter()
    return lambda conn: repair_dead_sessions(conn, stale_after, r)


def test_stale_live_session_detached(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id)
            session_id = await seed_debug_session(
                seed, run_id, state=DebugSessionState.LIVE, heartbeat_ago=timedelta(hours=1)
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _detach(loop.DEFAULT_DEBUG_SESSION_STALE_AFTER))
        assert count == 1
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state FROM debug_sessions WHERE id = %s", (session_id,)
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == "detached"

    asyncio.run(_run())


def test_recent_heartbeat_session_not_touched(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id)
            session_id = await seed_debug_session(
                seed, run_id, state=DebugSessionState.LIVE, heartbeat_ago=timedelta(seconds=1)
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _detach(loop.DEFAULT_DEBUG_SESSION_STALE_AFTER))
        assert count == 0
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state FROM debug_sessions WHERE id = %s", (session_id,)
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == "live"

    asyncio.run(_run())


def test_null_heartbeat_session_not_touched(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id)
            session_id = await seed_debug_session(
                seed, run_id, state=DebugSessionState.LIVE, heartbeat_ago=None
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _detach(loop.DEFAULT_DEBUG_SESSION_STALE_AFTER))
        assert count == 0
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state FROM debug_sessions WHERE id = %s", (session_id,)
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == "live"  # NULL heartbeat never swept

    asyncio.run(_run())


def test_stale_gdbstub_session_triggers_a_reset(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            await seed.execute(
                "UPDATE systems SET domain_name = %s WHERE id = %s", ("kdive-sys", system_id)
            )
            run_id = await seed_run(seed, system_id)
            await seed_debug_session(
                seed,
                run_id,
                state=DebugSessionState.LIVE,
                heartbeat_ago=timedelta(hours=1),
                transport="gdbstub",
                transport_handle="gdbstub://10.0.0.5:1234",
            )
        resetter = FakeResetter()
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool, _detach(loop.DEFAULT_DEBUG_SESSION_STALE_AFTER, resetter)
            )
        assert count == 1
        assert resetter.calls == [
            {
                "transport": "gdbstub",
                "transport_handle": "gdbstub://10.0.0.5:1234",
                "domain_name": "kdive-sys",
            }
        ]

    asyncio.run(_run())


def test_live_holder_guard_skips_reset(migrated_url: str) -> None:
    """A System with a fresh live gdbstub session is not reset (no eviction)."""

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            await seed.execute(
                "UPDATE systems SET domain_name = %s WHERE id = %s", ("kdive-sys", system_id)
            )
            stale_run = await seed_run(seed, system_id)
            await seed_debug_session(
                seed,
                stale_run,
                state=DebugSessionState.LIVE,
                heartbeat_ago=timedelta(hours=1),
                transport="gdbstub",
                transport_handle="gdbstub://10.0.0.5:1234",
            )
            fresh_run = await seed_run(seed, system_id)
            await seed_debug_session(
                seed,
                fresh_run,
                state=DebugSessionState.LIVE,
                heartbeat_ago=timedelta(seconds=1),
                transport="gdbstub",
                transport_handle="gdbstub://10.0.0.5:1234",
            )
        resetter = FakeResetter()
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool, _detach(loop.DEFAULT_DEBUG_SESSION_STALE_AFTER, resetter)
            )
        assert count == 1  # the one stale session is still detached
        assert resetter.calls == []  # but the fresh live gdbstub holder => reset skipped

    asyncio.run(_run())


def test_reset_failure_does_not_strand_the_detach(migrated_url: str) -> None:
    """A raising resetter is swallowed; the session is still detached and the count stands."""

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            await seed.execute(
                "UPDATE systems SET domain_name = %s WHERE id = %s", ("kdive-sys", system_id)
            )
            run_id = await seed_run(seed, system_id)
            session_id = await seed_debug_session(
                seed,
                run_id,
                state=DebugSessionState.LIVE,
                heartbeat_ago=timedelta(hours=1),
                transport="gdbstub",
                transport_handle="gdbstub://10.0.0.5:1234",
            )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool, _detach(loop.DEFAULT_DEBUG_SESSION_STALE_AFTER, FakeResetter(fail=True))
            )
        assert count == 1  # the reset raised but the detach stands
        async with await connect(migrated_url) as check:
            cur = await check.execute(
                "SELECT state FROM debug_sessions WHERE id = %s", (session_id,)
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == "detached"

    asyncio.run(_run())


def _reap(reaper: FakeReaper):
    return lambda conn: repair_leaked_domains(conn, reaper)


def test_leaked_domain_with_no_row_is_reaped(migrated_url: str) -> None:
    async def _run() -> None:
        reaper = FakeReaper(_FakeDomain(name="vm-leak", system_id=uuid4()))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 1
        assert reaper.destroyed == ["vm-leak"]

    asyncio.run(_run())


def test_domain_with_ready_row_not_reaped(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.READY)
        reaper = FakeReaper(_FakeDomain(name="vm-ready", system_id=system_id))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 0
        assert reaper.destroyed == []

    asyncio.run(_run())


def test_untagged_domain_not_reaped(migrated_url: str) -> None:
    async def _run() -> None:
        reaper = FakeReaper(_FakeDomain(name="vm-untagged", system_id=None))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 0
        assert reaper.destroyed == []

    asyncio.run(_run())


def test_name_orphaned_domain_with_no_row_is_reaped(migrated_url: str) -> None:
    # #372: a kdive-<uuid> domain with no metadata tag (system_id=None) and no DB row is a
    # genuine orphan; the name resolves the owning System so the sweep reaps it.
    async def _run() -> None:
        sid = uuid4()
        reaper = FakeReaper(_FakeDomain(name=f"kdive-{sid}", system_id=None))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 1
        assert reaper.destroyed == [f"kdive-{sid}"]

    asyncio.run(_run())


def test_foreign_domain_with_no_row_not_reaped(migrated_url: str) -> None:
    # #372 safety: a name that does not match kdive-<uuid> is foreign/unmanaged and untouched,
    # even with no DB row backing it.
    async def _run() -> None:
        reaper = FakeReaper(_FakeDomain(name="someone-elses-vm", system_id=None))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 0
        assert reaper.destroyed == []

    asyncio.run(_run())


def test_name_orphan_with_live_provisioning_row_is_preserved(migrated_url: str) -> None:
    # #372 mid-creation guard: a live (state <> torn_down) systems row for the name-resolved
    # id protects the domain — a System mid-creation is never reaped.
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            sid = await seed_system(seed, system_state=SystemState.PROVISIONING)
        reaper = FakeReaper(_FakeDomain(name=f"kdive-{sid}", system_id=None))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 0
        assert reaper.destroyed == []

    asyncio.run(_run())


def test_metadata_tag_wins_over_domain_name_for_resolution(migrated_url: str) -> None:
    # #372: when a domain carries a metadata tag, it stays authoritative — the guards apply to
    # the tagged System (B), not the System encoded in the name (A).
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            sid_b = await seed_system(seed, system_state=SystemState.READY)
        sid_a = uuid4()
        reaper = FakeReaper(_FakeDomain(name=f"kdive-{sid_a}", system_id=sid_b))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        # B has a live ready row → protected; A's name is ignored because the tag wins.
        assert count == 0
        assert reaper.destroyed == []

    asyncio.run(_run())


def test_name_orphan_reaping_is_idempotent(migrated_url: str) -> None:
    # #372: a second pass with the domain gone reaps nothing.
    async def _run() -> None:
        sid = uuid4()
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            first = FakeReaper(_FakeDomain(name=f"kdive-{sid}", system_id=None))
            assert await run_repair(pool, _reap(first)) == 1
            second = FakeReaper()  # domain gone → provider lists nothing
            assert await run_repair(pool, _reap(second)) == 0
            assert second.destroyed == []

    asyncio.run(_run())


def test_torn_down_row_without_teardown_job_is_reaped(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.TORN_DOWN)
        reaper = FakeReaper(_FakeDomain(name="vm-leftover", system_id=system_id))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 1
        assert reaper.destroyed == ["vm-leftover"]

    asyncio.run(_run())


def test_torn_down_row_with_inflight_teardown_not_reaped(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.TORN_DOWN)
            await seed_running_job(
                seed,
                f"{system_id}:teardown",
                kind="teardown",
                payload={"system_id": str(system_id)},
                lease_seconds=300,
                attempt=1,
                max_attempts=3,
            )
        reaper = FakeReaper(_FakeDomain(name="vm-mid-teardown", system_id=system_id))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 0
        assert reaper.destroyed == []  # a live teardown is mid-destroy (guard b)

    asyncio.run(_run())


def test_leaked_domain_destroy_failure_does_not_strand_others(migrated_url: str) -> None:
    async def _run() -> None:
        reaper = FakeReaper(
            _FakeDomain(name="vm-bad", system_id=uuid4()),
            _FakeDomain(name="vm-good", system_id=uuid4()),
            fail_on=frozenset({"vm-bad"}),
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        # vm-bad's destroy raised but did not abort the pass; vm-good was still reaped.
        assert reaper.destroyed == ["vm-bad", "vm-good"]
        assert count == 1  # only the successful destroy is counted

    asyncio.run(_run())


def test_multiple_leaked_domains_all_counted(migrated_url: str) -> None:
    # Two rowless leaked domains must each increment the reaped tally: the return is the count
    # of domains reaped, not a fixed 1.
    async def _run() -> None:
        reaper = FakeReaper(
            _FakeDomain(name="vm-leak-a", system_id=uuid4()),
            _FakeDomain(name="vm-leak-b", system_id=uuid4()),
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 2  # both reaped, not a fixed 1
        assert reaper.destroyed == ["vm-leak-a", "vm-leak-b"]

    asyncio.run(_run())


def test_foreign_domain_skip_does_not_halt_reaping(migrated_url: str) -> None:
    # A foreign (non-kdive, untagged) domain is skipped, but the sweep must CONTINUE to the
    # reapable domain that follows it — not break out of the loop on the first skip.
    async def _run() -> None:
        reaper = FakeReaper(
            _FakeDomain(name="someone-elses-vm", system_id=None),  # skipped: unmanaged
            _FakeDomain(name="vm-leak", system_id=uuid4()),  # rowless leak after the skip
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 1
        assert reaper.destroyed == ["vm-leak"]  # reached despite the earlier foreign skip

    asyncio.run(_run())


def test_live_row_domain_skip_does_not_halt_reaping(migrated_url: str) -> None:
    # A domain whose owning System still has a live row is skipped, but the sweep must CONTINUE
    # to the reapable domain that follows it.
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            live_id = await seed_system(seed, system_state=SystemState.READY)
        reaper = FakeReaper(
            _FakeDomain(name="vm-live", system_id=live_id),  # skipped: live row protects it
            _FakeDomain(name="vm-leak", system_id=uuid4()),  # rowless leak after the skip
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 1
        assert reaper.destroyed == ["vm-leak"]  # reached despite the earlier live-row skip

    asyncio.run(_run())


def test_mid_provision_domain_not_reaped(migrated_url: str) -> None:
    async def _run() -> None:
        # Headline acceptance: a provisioning row protects the domain (guard a),
        # independent of any provision job (which keys on allocation_id, not system_id).
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.PROVISIONING)
        reaper = FakeReaper(_FakeDomain(name="vm-provisioning", system_id=system_id))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, _reap(reaper))
        assert count == 0
        assert reaper.destroyed == []

    asyncio.run(_run())


def test_reconcile_once_counts_a_mixed_pass(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )  # orphan
            await seed_running_job(
                seed, "dk-z", lease_seconds=-60, attempt=3, max_attempts=3
            )  # zombie
            sys2 = await seed_system(seed)
            run2 = await seed_run(seed, sys2)
            await seed_debug_session(
                seed, run2, state=DebugSessionState.LIVE, heartbeat_ago=timedelta(hours=1)
            )  # dead session
        reaper = FakeReaper(_FakeDomain(name="vm-leak", system_id=uuid4()))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            report = await reconcile_once(pool, reaper, config=make_reconcile_config())
        assert report == ReconcileReport(
            expired_allocations=0,
            orphaned_systems=1,
            abandoned_jobs=1,
            dead_sessions=1,
            leaked_domains=1,
            idempotency_keys_gc_count=0,
            failures=(),
            module_volume_reap_jobs_enqueued=1,
        )
        assert tuple(report.repair_counts) == loop.ALL_REPAIR_KINDS
        assert report.repair_counts["orphaned_systems"] == 1
        assert report.repair_counts["abandoned_uploads"] == 0
        assert reaper.destroyed == ["vm-leak"]

    asyncio.run(_run())


def test_reconcile_once_isolates_a_failing_repair(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed)
            run_id = await seed_run(seed, system_id)
            await seed_debug_session(
                seed, run_id, state=DebugSessionState.LIVE, heartbeat_ago=timedelta(hours=1)
            )

        async def _boom(conn: object) -> int:
            raise RuntimeError("abandoned-jobs repair blew up")

        monkeypatch.setattr(loop, "_repair_abandoned_jobs", _boom)
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            report = await reconcile_once(pool, NullReaper(), config=make_reconcile_config())
        assert report.dead_sessions == 1  # other repairs still ran
        assert report.failures == ("abandoned_jobs",)

    asyncio.run(_run())


def test_reconciler_run_survives_a_failing_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        stop = asyncio.Event()
        calls = 0

        async def _run_once(self: Reconciler) -> ReconcileReport:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient pass failure")
            stop.set()
            return ReconcileReport(0, 0, 0, 0, 0, 0, ())

        monkeypatch.setattr(Reconciler, "run_once", _run_once)
        # run_once is monkeypatched, so the pool is never used; a cast keeps ty happy.
        pool = cast(AsyncConnectionPool, object())
        reconciler = Reconciler(
            pool,
            NullReaper(),
            config=make_reconcile_config(interval=timedelta(milliseconds=5)),
        )
        await asyncio.wait_for(reconciler.run(stop), timeout=2.0)
        assert calls == 2  # raised once, retried, then stopped

    asyncio.run(_run())


def test_reconciler_run_wakes_promptly_when_stopped_during_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        stop = asyncio.Event()
        first_pass_done = asyncio.Event()

        async def _run_once(self: Reconciler) -> ReconcileReport:
            first_pass_done.set()
            return ReconcileReport(0, 0, 0, 0, 0, 0, ())

        monkeypatch.setattr(Reconciler, "run_once", _run_once)
        pool = cast(AsyncConnectionPool, object())
        reconciler = Reconciler(
            pool,
            NullReaper(),
            config=make_reconcile_config(interval=timedelta(seconds=30)),
        )
        task = asyncio.create_task(reconciler.run(stop))
        await asyncio.wait_for(first_pass_done.wait(), timeout=1.0)

        stop.set()

        await asyncio.wait_for(task, timeout=1.0)

    asyncio.run(_run())


def test_reconciler_heartbeat_ticks_during_long_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        stop = asyncio.Event()
        pass_can_finish = asyncio.Event()
        now = 0.0
        waits: list[float] = []

        heartbeat = Heartbeat(stale_after=1.5, now=lambda: now)

        async def _run_once(self: Reconciler) -> ReconcileReport:
            await pass_can_finish.wait()
            stop.set()
            return ReconcileReport(0, 0, 0, 0, 0, 0, ())

        async def _sleep_until_stop(stop: asyncio.Event, timeout: float) -> None:
            nonlocal now
            waits.append(timeout)
            now += timeout
            if len(waits) == 3:
                pass_can_finish.set()
                await stop.wait()
                return
            await asyncio.sleep(0)

        monkeypatch.setattr(Reconciler, "run_once", _run_once)
        pool = cast(AsyncConnectionPool, object())
        reconciler = Reconciler(
            pool,
            NullReaper(),
            config=make_reconcile_config(
                interval=timedelta(seconds=30),
                heartbeat=heartbeat,
                heartbeat_tick=timedelta(seconds=1),
                heartbeat_sleep_until_stop=_sleep_until_stop,
            ),
        )

        await asyncio.wait_for(reconciler.run(stop), timeout=1.0)

        assert waits == [1.0, 1.0, 1.0]
        assert heartbeat.is_live() is True

    asyncio.run(_run())


# --- console collector reap (ADR-0095, #303) -----------------------------------------------


class _FakeConsoleCollector:
    """A console collector double for the reap class: records finalize/close."""

    def __init__(self, system_id: UUID) -> None:
        self.system_id = system_id
        self.finalized = False
        self.closed = False

    def pump_once(self) -> bool:
        return True

    def finalize(self) -> None:
        self.finalized = True

    def close(self) -> None:
        self.closed = True


class _FakeSystemObjectHostingGate:
    def __init__(self, registry: object, *, is_leader: bool = True) -> None:
        self.registry = registry
        self.is_leader = is_leader


def test_console_reap_finalizes_and_drops_gone_system(migrated_url: str) -> None:
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            gone = await seed_system(seed, system_state=SystemState.TORN_DOWN)
        registry = CollectorRegistry()
        collector = _FakeConsoleCollector(gone)
        registry.add(collector)
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, lambda c: reap_console_collectors(c, registry))
        assert count == 1
        # Finalize ran (artifact persisted) BEFORE the drop — reap never races finalize (AC7).
        assert collector.finalized is True
        assert registry.has(gone) is False

    asyncio.run(_run())


def test_console_reap_leaves_live_system_collector(migrated_url: str) -> None:
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            live = await seed_system(seed, system_state=SystemState.READY)
        registry = CollectorRegistry()
        collector = _FakeConsoleCollector(live)
        registry.add(collector)
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, lambda c: reap_console_collectors(c, registry))
        assert count == 0
        assert collector.finalized is False  # a live System keeps streaming
        assert registry.has(live) is True

    asyncio.run(_run())


def test_console_reap_drops_vanished_system_collector(migrated_url: str) -> None:
    # A System row deleted out from under the collector (no row at all) is "gone" and reaped.
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        registry = CollectorRegistry()
        vanished = uuid4()
        collector = _FakeConsoleCollector(vanished)
        registry.add(collector)
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, lambda c: reap_console_collectors(c, registry))
        assert count == 1
        assert collector.finalized is True
        assert registry.has(vanished) is False

    asyncio.run(_run())


def test_console_reap_with_empty_registry_is_noop(migrated_url: str) -> None:
    # A non-leader replica hosts no collectors (AC5): the reap class touches nothing.
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        registry = CollectorRegistry()
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, lambda c: reap_console_collectors(c, registry))
        assert count == 0

    asyncio.run(_run())


def test_reconcile_once_wires_console_hosting_gate_into_the_repairs(migrated_url: str) -> None:
    # reconcile_once must pass the configured registry AND the pooled connection into the
    # console-collector repair. A mis-wired arg (None conn/registry, or a no-op lambda) makes
    # the repair raise -> the pass records a failure and the count is wrong.
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            gone = await seed_system(seed, system_state=SystemState.TORN_DOWN)
        registry = CollectorRegistry()
        registry.add(_FakeConsoleCollector(gone))
        config = make_reconcile_config(
            system_object_hosting_gate=_FakeSystemObjectHostingGate(registry)
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            report = await reconcile_once(pool, NullReaper(), config=config)
        assert report.failures == ()  # every repair, including the console reap, ran cleanly
        assert report.console_collectors_reaped == 1  # the gone collector was reaped
        assert registry.has(gone) is False

    asyncio.run(_run())


def test_image_publish_grace_reflects_configured_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The grace comes from KDIVE_IMAGE_PUBLISH_GRACE_SECONDS, not a hard-coded fallback: a
    # non-default value must flow through unchanged.
    monkeypatch.setenv("KDIVE_IMAGE_PUBLISH_GRACE_SECONDS", "7200")
    assert loop._image_publish_grace() == timedelta(seconds=7200)


def test_console_reap_counts_every_gone_collector(migrated_url: str) -> None:
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            gone_ids = [
                await seed_system(seed, system_state=SystemState.TORN_DOWN) for _ in range(3)
            ]
        registry = CollectorRegistry()
        for gid in gone_ids:
            registry.add(_FakeConsoleCollector(gid))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, lambda c: reap_console_collectors(c, registry))
        assert count == 3  # every gone collector counted, not a fixed 1
        for gid in gone_ids:
            assert registry.has(gid) is False

    asyncio.run(_run())


def test_console_reap_live_skip_does_not_halt_gone_reap(migrated_url: str) -> None:
    # A live System's collector is skipped, but the reap must CONTINUE to the gone collectors
    # that follow it. The live collector is registered first so a `break` would drop the gone one.
    from kdive.providers.infra.console_hosting import CollectorRegistry

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            live = await seed_system(seed, system_state=SystemState.READY)
            gone = await seed_system(seed, system_state=SystemState.TORN_DOWN)
        registry = CollectorRegistry()
        registry.add(_FakeConsoleCollector(live))  # skipped, registered first
        registry.add(_FakeConsoleCollector(gone))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(pool, lambda c: reap_console_collectors(c, registry))
        assert count == 1  # the gone collector was reaped despite the earlier live skip
        assert registry.has(live) is True  # a live System keeps streaming (state not in gone)
        assert registry.has(gone) is False

    asyncio.run(_run())


# --- host_dump orphaned-volume reap (ADR-0094, #301) ---------------------------------------


class _FakeDumpVolumeReaper:
    """Records delete calls; returns scripted volumes; structurally a DumpVolumeReaper."""

    def __init__(
        self,
        *volumes: DumpVolume,
        fail_on: frozenset[str] = frozenset(),
        decline_on: frozenset[str] = frozenset(),
    ) -> None:
        self._volumes = list(volumes)
        self._fail_on = fail_on
        #: Names the port reports as *not reclaimed* — a real reaper's identity refusal (ADR-0562).
        self._decline_on = decline_on
        self.deleted: list[str] = []
        #: The identity each delete was addressed to (ADR-0562), so a test can pin that the sweep
        #: hands the provider the mtime it sampled rather than an unqualified name.
        self.deleted_identities: list[tuple[str, float]] = []

    async def list_dump_volumes(self) -> list[DumpVolume]:
        return list(self._volumes)

    async def delete_dump_volume(self, name: str, *, expected_mtime_epoch_s: float) -> bool:
        self.deleted.append(name)
        self.deleted_identities.append((name, expected_mtime_epoch_s))
        if name in self._fail_on:
            raise RuntimeError(f"libvirt vol delete of {name} failed")
        return name not in self._decline_on


def test_null_dump_volume_reaper_is_a_dump_volume_reaper() -> None:
    from kdive.providers.infra.reaping import DumpVolumeReaper, NullDumpVolumeReaper

    async def _run() -> None:
        reaper = NullDumpVolumeReaper()
        assert isinstance(reaper, DumpVolumeReaper)
        assert await reaper.list_dump_volumes() == []
        # It owns nothing, so it deletes nothing — `False` is "not a reap", not an error.
        assert await reaper.delete_dump_volume("anything", expected_mtime_epoch_s=1.0) is False

    asyncio.run(_run())


async def _seed_capture_job(
    conn: psycopg.AsyncConnection,
    system_id: UUID,
    *,
    state: str,
    payload_run_id: str | None = None,
) -> None:
    from psycopg.types.json import Jsonb

    run_id = payload_run_id or str(await seed_run(conn, system_id))
    await conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key) "
        "VALUES ('capture_vmcore', %s, %s, 0, 5, %s, %s)",
        (
            Jsonb({"run_id": run_id, "method": "host_dump"}),
            state,
            Jsonb({"principal": "p", "agent_session": None, "project": "proj"}),
            f"{system_id}:capture_vmcore:host_dump:{state}",
        ),
    )


def test_active_capture_job_resolves_system_through_run(migrated_url: str) -> None:
    """A running Run-addressed capture is a live holder for its bound System (ADR-0557)."""

    async def _run() -> None:
        async with await connect(migrated_url) as conn:
            system_id = await seed_system(conn, system_state=SystemState.CRASHED)
            await _seed_capture_job(conn, system_id, state="running")
            assert await has_active_capture_job(conn, system_id) is True

    asyncio.run(_run())


async def _seed_now_epoch(conn: psycopg.AsyncConnection) -> float:
    cur = await conn.execute("SELECT extract(epoch from now())")
    row = await cur.fetchone()
    assert row is not None
    return float(row[0])


def _vol(system_id: UUID | None, *, age_s: float, now_epoch: float) -> DumpVolume:
    suffix = str(system_id) if system_id is not None else "stray"
    return DumpVolume(
        name=f"kdive-host-dump-{suffix}.kdump",
        system_id=system_id,
        mtime_epoch_s=now_epoch - age_s,
    )


def test_reaps_old_orphan_without_active_capture(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{system_id}.kdump"]

    asyncio.run(_run())


def test_does_not_reap_a_volume_younger_than_the_grace_window(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        # 60s old, grace 30m: a fresh volume a live capture may still be writing.
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=60, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 0
        assert reaper.deleted == []  # live-holder guard #1 (mtime)

    asyncio.run(_run())


def test_does_not_reap_a_volume_with_an_active_capture_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_capture_job(seed, system_id, state="running")
            now_epoch = await _seed_now_epoch(seed)
        # Old enough to clear the mtime guard, but a running capture holds it live.
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 0
        assert reaper.deleted == []  # live-holder guard #2 (active capture job)

    asyncio.run(_run())


def test_reaps_a_volume_with_a_queued_capture_job(migrated_url: str) -> None:
    """Queued work has not started provider capture and cannot pin an old volume (ADR-0557)."""

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_capture_job(seed, system_id, state="queued")
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{system_id}.kdump"]

    asyncio.run(_run())


def test_malformed_capture_payload_does_not_abort_reaping(migrated_url: str) -> None:
    """A malformed Run identity is a non-match, not a sweep-wide database error (ADR-0557)."""

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            await seed_run(seed, system_id)
            await _seed_capture_job(
                seed,
                system_id,
                state="running",
                payload_run_id="not-a-uuid",
            )
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{system_id}.kdump"]

    asyncio.run(_run())


def test_reaps_when_capture_job_is_terminal(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_capture_job(seed, system_id, state="succeeded")
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1  # a finished capture no longer holds the volume

    asyncio.run(_run())


def test_reaps_multiple_orphan_volumes_all_counted(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            ids = [await seed_system(seed, system_state=SystemState.CRASHED) for _ in range(3)]
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(*(_vol(sid, age_s=3600, now_epoch=now_epoch) for sid in ids))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 3  # every orphan volume counted, not a fixed 1
        assert len(reaper.deleted) == 3

    asyncio.run(_run())


def test_fresh_volume_skip_does_not_halt_older_reap(migrated_url: str) -> None:
    # A within-grace (fresh) volume is skipped, but the sweep must CONTINUE to the older volume
    # that follows it — the fresh one is listed first so a `break` would drop the older one.
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            fresh_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            old_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(
            _vol(fresh_sys, age_s=60, now_epoch=now_epoch),  # within grace → skipped, first
            _vol(old_sys, age_s=3600, now_epoch=now_epoch),  # past grace → reaped
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{old_sys}.kdump"]  # reached after the skip

    asyncio.run(_run())


def test_active_capture_skip_does_not_halt_older_reap(migrated_url: str) -> None:
    # A volume held by an active capture job is skipped, but the sweep must CONTINUE to the next
    # reapable volume — the held one is listed first so a `break` would drop the reapable one.
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            held_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_capture_job(seed, held_sys, state="running")
            free_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(
            _vol(held_sys, age_s=3600, now_epoch=now_epoch),  # active capture → skipped, first
            _vol(free_sys, age_s=3600, now_epoch=now_epoch),  # reapable
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{free_sys}.kdump"]  # reached after the skip

    asyncio.run(_run())


def test_one_volume_delete_failure_does_not_starve_the_rest(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            sid_a = await seed_system(seed, system_state=SystemState.CRASHED)
            sid_b = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(
            _vol(sid_a, age_s=3600, now_epoch=now_epoch),
            _vol(sid_b, age_s=3600, now_epoch=now_epoch),
            fail_on=frozenset({f"kdive-host-dump-{sid_a}.kdump"}),
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1  # a's delete raised; b still got reaped
        assert len(reaper.deleted) == 2  # both attempted

    asyncio.run(_run())


def test_reaps_a_stray_named_volume_with_no_system(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(_vol(None, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1  # no System => no live capture possible => age-reap

    asyncio.run(_run())


# --- the ADR-0562 exclusion boundary ---------------------------------------------------------


async def _seed_dump_volume_lease(
    conn: psycopg.AsyncConnection, system_id: UUID, *, job_state: str, job_lease: timedelta
) -> None:
    """A lease row plus the ``jobs`` row whose liveness the fence tests.

    ``job_lease`` is an offset from ``now()`` **evaluated by Postgres** — the fence's own clock is
    ``jobs.lease_expires_at > now()``, and this tree's ``now()`` is session-TZ rather than UTC, so a
    Python-side timestamp would be comparing against the wrong clock.
    """
    from psycopg.types.json import Jsonb

    run_id = str(await seed_run(conn, system_id))
    cur = await conn.execute(
        "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, dedup_key, "
        "                  lease_expires_at) "
        "VALUES ('capture_vmcore', %s, %s, 0, 5, %s, %s, now() + %s) "
        "RETURNING id",
        (
            Jsonb({"run_id": run_id, "method": "host_dump"}),
            job_state,
            Jsonb({"principal": "p", "agent_session": None, "project": "proj"}),
            f"{system_id}:capture_vmcore:host_dump:lease:{job_state}:{job_lease}",
            job_lease,
        ),
    )
    row = await cur.fetchone()
    assert row is not None
    await conn.execute(
        "INSERT INTO host_dump_volume_leases (system_id, job_id) VALUES (%s, %s)",
        (system_id, row[0]),
    )


def test_a_live_lease_fences_a_volume_whose_job_state_does_not_match(migrated_url: str) -> None:
    """The lease's own contribution, isolated from ADR-0557's job-state predicate.

    Both guards fence a plainly-running capture, so a test that seeds one cannot tell which one
    refused. Here the volume names a *different* System from the one the running job's Run is bound
    to, so ``has_active_capture_job`` does not match it and only the lease row can account for the
    refusal — the case a live capture whose ``runs`` row vanished mid-operation falls into.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            leased_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_dump_volume_lease(
                seed, leased_sys, job_state="running", job_lease=timedelta(minutes=5)
            )
            now_epoch = await _seed_now_epoch(seed)
            # Prove the other guard is genuinely inert for this System: the lease's holder is a
            # running job, but its Run belongs to `leased_sys`, so the predicate that resolves
            # System through Run is the same one that is being kept out of the way here.
            await seed.execute("DELETE FROM runs WHERE system_id = %s", (leased_sys,))
            assert await has_active_capture_job(seed, leased_sys) is False
        reaper = _FakeDumpVolumeReaper(_vol(leased_sys, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 0
        assert reaper.deleted == []

    asyncio.run(_run())


def test_a_lease_whose_holder_is_not_live_fences_nothing(migrated_url: str) -> None:
    """The falsifier: identical row, identical volume, a holder the queue no longer renews.

    Without this the test above passes against a fence that honours *any* lease row, which would
    make every failed capture's leftover row a permanent pin on its System's volume — the failure
    mode ADR-0557 rejected for queued jobs, reintroduced through the lease.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_dump_volume_lease(
                seed, system_id, job_state="running", job_lease=timedelta(minutes=-5)
            )
            now_epoch = await _seed_now_epoch(seed)
            await seed.execute("DELETE FROM runs WHERE system_id = %s", (system_id,))
        reaper = _FakeDumpVolumeReaper(_vol(system_id, age_s=3600, now_epoch=now_epoch))
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{system_id}.kdump"]

    asyncio.run(_run())


def test_the_sweep_collects_stale_leases_even_with_no_volumes(migrated_url: str) -> None:
    """The collection runs ahead of the volume list, so an owner-less reaper still drains rows.

    A deployment whose dump-volume reaper owns nothing returns early from the sweep. If the
    collection sat after that return, every failed capture's row would accumulate forever with
    nothing to remove it, which is the whole reason the collection exists.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            await _seed_dump_volume_lease(
                seed, system_id, job_state="succeeded", job_lease=timedelta(minutes=5)
            )
        reaper = _FakeDumpVolumeReaper()  # lists nothing at all
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 0  # the counter still means "volumes reaped"
        async with await connect(migrated_url) as check:
            cur = await check.execute("SELECT count(*) FROM host_dump_volume_leases")
            row = await cur.fetchone()
        assert row is not None and row[0] == 0

    asyncio.run(_run())


def test_the_sweep_refuses_a_connection_already_in_a_transaction(migrated_url: str) -> None:
    """The precondition is checked before the stale-lease collection, not only per volume.

    On a connection already in a transaction every ``conn.transaction()`` below is a savepoint that
    commits nothing and every ``pg_advisory_xact_lock`` is held until the caller commits. With an
    empty volume list the pass would return ``0`` having silently discarded the lease collection and
    never reaching the per-volume assertion — a clean-looking pass that did nothing.
    """

    async def _run() -> None:
        reaper = _FakeDumpVolumeReaper()  # lists nothing, so only the head guard can fire
        # A pool connection, because that is what the repair runner hands every repair and because
        # only a non-autocommit connection has this failure mode: a bare read on it opens a
        # transaction that lives until the pool takes the connection back.
        async with (
            AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool,
            pool.connection() as conn,
        ):
            await conn.execute("SELECT 1")
            with pytest.raises(RuntimeError, match="savepoint"):
                await reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30))

    asyncio.run(_run())


def test_the_sweep_admits_a_transaction_free_connection(migrated_url: str) -> None:
    """The counterpart, so the guard above is not merely "always raises".

    Without this the ``pytest.raises`` would pass against a guard that rejected the connection the
    reconciler's repair runner actually hands it, and the whole sweep would be dead in production.
    """

    async def _run() -> None:
        reaper = _FakeDumpVolumeReaper()
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool:
            assert (
                await run_repair(
                    pool,
                    lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
                )
                == 0
            )

    asyncio.run(_run())


def test_a_contended_system_lock_defers_the_volume(migrated_url: str) -> None:
    """A System an operation holds is skipped rather than waited on, and is not a counted fault.

    The lock is the boundary the mint contends for, so the sweep's refusal to queue behind it is
    load-bearing: a blocking acquire would let one holder stall a reconciler pass that also owes
    allocation expiry and orphaned-System repair.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            held_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            free_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        reaper = _FakeDumpVolumeReaper(
            _vol(held_sys, age_s=3600, now_epoch=now_epoch),  # locked → deferred, listed first
            _vol(free_sys, age_s=3600, now_epoch=now_epoch),  # reached after the skip
        )
        async with (
            await connect(migrated_url) as holder,
            holder.transaction(),
            advisory_xact_lock(holder, LockScope.SYSTEM, held_sys),
            AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool,
        ):
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted == [f"kdive-host-dump-{free_sys}.kdump"]

    asyncio.run(_run())


def test_a_volume_the_provider_declines_is_not_counted_as_reaped(migrated_url: str) -> None:
    """An identity refusal leaves the volume in place, so the count must not claim it.

    ``reaped_dump_volumes`` is what an operator reads to see reclamation happening. Counting a
    decline would report a volume as reclaimed while it is still on the host — and would do so
    exactly in the case the identity guard fires, which is a live capture's volume.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            declined_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            reaped_sys = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        declined = f"kdive-host-dump-{declined_sys}.kdump"
        reaper = _FakeDumpVolumeReaper(
            _vol(declined_sys, age_s=3600, now_epoch=now_epoch),  # declined, listed first
            _vol(reaped_sys, age_s=3600, now_epoch=now_epoch),  # reached after it
            decline_on=frozenset({declined}),
        )
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1  # the declined volume is not counted; the sweep continues past it
        assert reaper.deleted == [declined, f"kdive-host-dump-{reaped_sys}.kdump"]  # both attempted

    asyncio.run(_run())


def test_the_delete_is_addressed_to_the_identity_the_sweep_sampled(migrated_url: str) -> None:
    """The sampled mtime reaches the provider, which is what lets it refuse a recreated volume.

    The provider's own refusal is covered in
    ``tests/providers/remote_libvirt/retrieve/test_dump_volume_reaper.py``; what can only be checked
    here is that the reconciler passes the identity at all. An unqualified name would leave that
    guard unable to do anything.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(seed, system_state=SystemState.CRASHED)
            now_epoch = await _seed_now_epoch(seed)
        volume = _vol(system_id, age_s=3600, now_epoch=now_epoch)
        reaper = _FakeDumpVolumeReaper(volume)
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4) as pool:
            count = await run_repair(
                pool,
                lambda conn: reap_orphaned_dump_volumes(conn, reaper, timedelta(minutes=30)),
            )
        assert count == 1
        assert reaper.deleted_identities == [(volume.name, volume.mtime_epoch_s)]

    asyncio.run(_run())


def test_all_repair_kinds_matches_a_fully_populated_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """ALL_REPAIR_KINDS must equal the names a plan with every optional port emits.

    The repairs counter labels ``repair_kind`` with the ``_RepairSpec.name`` strings, so the
    declared bound must stay in lock-step with the plan or the cardinality guard drifts.
    """
    monkeypatch.setenv("KDIVE_VMCORE_RETENTION_DAYS", "30")
    config = make_reconcile_config(
        upload_store=cast(loop.ReconcileUploadStore, object()),
        image_store=cast(loop.ImageSweepStore, object()),
        system_object_hosting_gate=cast(loop.SystemObjectHostingGate, object()),
        resource_probe=cast(loop.ResourceProbe, object()),
        provider_resolver=cast(loop.ProviderResolver, object()),
        external_boot_authority_instance="authority-1",
    )
    plan = loop._repair_plan(
        reaper=NullReaper(), config=config, image_publish_grace=timedelta(seconds=1)
    )
    assert tuple(spec.name for spec in plan) == loop.ALL_REPAIR_KINDS


def test_system_object_sweeps_are_named_and_ordered_after_collector_reaping() -> None:
    config = make_reconcile_config(
        system_object_hosting_gate=cast(loop.SystemObjectHostingGate, object())
    )
    names = tuple(
        spec.name
        for spec in loop._repair_plan(
            reaper=NullReaper(), config=config, image_publish_grace=timedelta(seconds=1)
        )
    )

    assert "local_system_object_versions_deleted" in loop.ALL_REPAIR_KINDS
    assert "remote_system_object_versions_deleted" in loop.ALL_REPAIR_KINDS
    assert "system_artifact_rows_gc_count" in loop.ALL_REPAIR_KINDS
    assert names.index("system_artifact_rows_gc_count") < names.index(
        "local_system_object_versions_deleted"
    )
    assert names.index("console_collectors_reaped") < names.index(
        "remote_system_object_versions_deleted"
    )


def test_remote_system_object_sweep_is_absent_without_hosting_gate() -> None:
    names = tuple(
        spec.name
        for spec in loop._repair_plan(
            reaper=NullReaper(),
            config=make_reconcile_config(),
            image_publish_grace=timedelta(seconds=1),
        )
    )

    assert "local_system_object_versions_deleted" in names
    assert "remote_system_object_versions_deleted" not in names


def test_build_artifact_repairs_are_in_all_repair_kinds() -> None:
    """The two build-artifact GC sweeps emit their own repair kinds (#768)."""
    assert "investigation_artifacts_gc_count" in loop.ALL_REPAIR_KINDS
    assert "expired_build_artifacts_gc_count" in loop.ALL_REPAIR_KINDS


def test_vmcore_retention_is_disabled_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KDIVE_VMCORE_RETENTION_DAYS", raising=False)
    names = [
        spec.name
        for spec in loop._repair_plan(
            reaper=NullReaper(),
            config=make_reconcile_config(),
            image_publish_grace=timedelta(seconds=1),
        )
    ]
    assert "vmcore_executions_retired_count" not in names
