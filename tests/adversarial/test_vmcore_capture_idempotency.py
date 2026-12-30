"""Adversarial: a Run keeps one vmcore, and two Runs keep two (ADR-0244).

The change that holds the System lets only one capture run at a time (#3943, ADR 0902). What an
interrupted one leaves behind is tested in ``integration/ownership/test_converted_capture.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import psycopg
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import HeadResult, StoredArtifact
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.handlers.artifacts import vmcore as vmcore_plane
from kdive.jobs.handlers.console.capture_telemetry import CaptureTelemetry
from kdive.jobs.payloads import Authorizing, CaptureVmcorePayload
from kdive.jobs.provider_context import take_provider_kind
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.security.audit import args_digest
from tests.capture_store import WrittenObjects
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.systems_support import provider_resolver
from tests.support.worker_fence import (
    dequeue_as_current_worker,
    enqueue_and_claim,
    run_claimed,
)

_AUTH = Authorizing(principal="alice", agent_session="s", project="proj")

_RAW_CORE_SQL = (
    "SELECT count(*) AS n FROM artifacts WHERE owner_kind = 'runs' AND owner_id = %s "
    "AND object_key LIKE '%%/vmcore-%%' AND object_key NOT LIKE '%%-redacted'"
)


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=2, max_size=6, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


def _core(run_id: str, method: CaptureMethod, execution_id: UUID) -> CaptureOutput:
    raw = StoredArtifact(
        f"local/runs/{run_id}/vmcore-{method.value}-{execution_id}",
        "e1",
        Sensitivity.SENSITIVE,
        "vmcore",
        version_id="test-version",
        sha256_b64="raw-digest",
    )
    red = StoredArtifact(
        f"local/runs/{run_id}/vmcore-{method.value}-{execution_id}-redacted",
        "e2",
        Sensitivity.REDACTED,
        "vmcore",
        version_id="test-version",
        sha256_b64="redacted-digest",
    )
    return CaptureOutput(
        raw=raw, redacted=red, vmcore_build_id="deadbeef", raw_size_bytes=512, core_written_at=None
    )


class _CaptureDouble:
    """Base for this module's capture fakes: also the store ``capture_handler`` verifies through.

    ADR-0497 makes a retriever double incomplete on its own — the handler heads both objects the
    ``CaptureOutput`` names before committing. Recording them here keeps the double self-consistent
    without any test having to restate the keys and etags ``_core`` already chose.
    """

    def __init__(self, run_id: str) -> None:
        self._run_id = run_id
        self._objects = WrittenObjects()

    def _output(self, method: CaptureMethod, execution_id: UUID) -> CaptureOutput:
        return self._objects.record(
            _core(self._run_id, method, execution_id), execution_id=execution_id
        )

    def head(self, key: str) -> HeadResult | None:
        return self._objects.head(key)


async def _raw_core_count(pool: AsyncConnectionPool, run_id: str) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_RAW_CORE_SQL, (run_id,))
        row = await cur.fetchone()
    assert row is not None
    return int(row["n"])


def test_two_runs_on_one_system_retain_distinct_cores(migrated_url: str) -> None:
    # Two distinct Runs each capturing a core retain two distinct Run-owned cores — the artifact
    # multiplicity ADR-0244 delivers (asserted at the ownership level; one system_id crashes at
    # most once today, so this seeds two Runs on the same crashed System directly).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_a = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            run_b = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            for run_id in (run_a, run_b):
                async with pool.connection() as conn:
                    job = await queue.enqueue(
                        conn,
                        JobKind.CAPTURE_VMCORE,
                        CaptureVmcorePayload(run_id=run_id, method=CaptureMethod.HOST_DUMP),
                        _AUTH,
                        f"{run_id}:capture_vmcore:host_dump",
                    )
                    if job.state.value == "queued":
                        claimed = await dequeue_as_current_worker(conn, "vmcore-test-worker")
                        assert claimed is not None and claimed.id == job.id
                        job = claimed
                retriever = _PlainRetriever(run_id)
                resolver = provider_resolver(retriever=retriever)
                async with pool.connection() as conn:
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=resolver,
                        artifact_store=retriever,
                    )
            count_a = await _raw_core_count(pool, run_a)
            count_b = await _raw_core_count(pool, run_b)

        assert count_a == 1 and count_b == 1, "each Run keeps its own core, neither shadows"
        assert run_a != run_b

    asyncio.run(_run())


class _PlainRetriever(_CaptureDouble):
    """A retriever that returns a deterministic Run-owned core with no rendezvous."""

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        return self._output(method, execution_id)


# --- handler collaborator args / audit / telemetry -------------------------------------------


class _RecordingRetriever(_CaptureDouble):
    """A retriever recording the (system_id, run_id, method) it was driven with."""

    def __init__(self, run_id: str) -> None:
        super().__init__(run_id)
        self.calls: list[tuple[UUID, UUID, CaptureMethod]] = []

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        self.calls.append((system_id, run_id, method))
        return self._output(method, execution_id)


async def _audit_rows(pool: AsyncConnectionPool, run_id: str) -> list[dict[str, Any]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT tool, object_kind, transition, args_digest FROM audit_log "
            "WHERE object_id = %s ORDER BY ts",
            (run_id,),
        )
        return list(await cur.fetchall())


async def _artifact_owner_kinds(pool: AsyncConnectionPool, run_id: str) -> list[str]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT owner_kind FROM artifacts WHERE owner_id = %s "
            "AND object_key LIKE '%%/vmcore-%%'",
            (run_id,),
        )
        return sorted(row[0] for row in await cur.fetchall())


async def _redacted_core_id(pool: AsyncConnectionPool, run_id: str) -> str:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT id FROM artifacts WHERE owner_id = %s "
            "AND object_key LIKE '%%/vmcore-%%' AND object_key LIKE '%%-redacted'",
            (run_id,),
        )
        rows = await cur.fetchall()
    assert len(rows) == 1
    return str(rows[0][0])


def _duration_points(reader: InMemoryMetricReader, name: str) -> list[Any]:
    data = reader.get_metrics_data()
    assert data is not None
    out: list[Any] = []
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    out.extend(metric.data.data_points)
    return out


def test_capture_handler_threads_args_records_audit_and_telemetry(migrated_url: str) -> None:
    async def _run() -> dict[str, Any]:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.CAPTURE_VMCORE,
                    CaptureVmcorePayload(run_id=run_id, method=CaptureMethod.HOST_DUMP),
                    _AUTH,
                    f"{run_id}:capture_vmcore:host_dump",
                )
                if job.state.value == "queued":
                    claimed = await dequeue_as_current_worker(conn, "vmcore-test-worker")
                    assert claimed is not None and claimed.id == job.id
                    job = claimed
            retriever = _RecordingRetriever(run_id)
            resolver = provider_resolver(retriever=retriever)
            reader = InMemoryMetricReader()
            meter = MeterProvider(metric_readers=[reader]).get_meter("t")
            telemetry = CaptureTelemetry(meter=meter)
            async with pool.connection() as conn:
                result = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=resolver,
                    artifact_store=retriever,
                    telemetry=telemetry,
                )
                # Same task as the handler: the provider-kind tag it set is still readable.
                provider_kind = take_provider_kind()
            return {
                "result": result,
                "calls": retriever.calls,
                "audit": await _audit_rows(pool, run_id),
                "owners": await _artifact_owner_kinds(pool, run_id),
                "redacted_id": await _redacted_core_id(pool, run_id),
                "reader": reader,
                "provider_kind": provider_kind,
                "sys_id": sys_id,
                "run_id": run_id,
            }

    out = asyncio.run(_run())
    run_id = out["run_id"]

    # The retriever is driven with the resolved (system.id, run.id, method) — none swapped to None.
    assert out["calls"] == [(UUID(out["sys_id"]), UUID(run_id), CaptureMethod.HOST_DUMP)]
    # ADR-0466: the handler's return — the job's result_ref — is the redacted artifact's id.
    assert out["result"] == out["redacted_id"]
    # Both the raw and the redacted rows are Run-owned.
    assert out["owners"] == ["runs", "runs"]
    # Exactly one audit row with the exact tool/object/transition/args.
    assert out["audit"] == [
        {
            "tool": "vmcore.fetch",
            "object_kind": "runs",
            "transition": "capture_vmcore",
            "args_digest": args_digest({"run_id": run_id}),
        }
    ]
    # A success emits a duration point tagged ok + the method, and a byte-size point.
    reader = out["reader"]
    dur = _duration_points(reader, "kdive.vmcore.capture.duration")
    assert dur and dur[0].attributes["outcome"] == "ok"
    assert dur[0].attributes["capture_method"] == "host_dump"
    assert dur[0].sum < 60.0  # a real elapsed, not a boot-clock timestamp
    assert _duration_points(reader, "kdive.vmcore.capture.bytes"), "size_bytes recorded on success"
    # The handler tags the provider kind for metrics and stamps the same kind on the telemetry
    # point — both must be the real binding kind, neither swapped to None.
    provider_kind = out["provider_kind"]
    assert provider_kind is not None
    assert dur[0].attributes["provider"] == provider_kind


def test_capture_handler_missing_run_fails_closed(migrated_url: str) -> None:
    # A capture job whose Run does not exist must fail closed with a CONFIGURATION/INFRASTRUCTURE
    # CategorizedError under the lock (the `run is None or ...` guard), never an AttributeError
    # from dereferencing a None run.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            missing_run_id = str(UUID(int=0))
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.CAPTURE_VMCORE,
                    CaptureVmcorePayload(run_id=missing_run_id, method=CaptureMethod.HOST_DUMP),
                    _AUTH,
                    f"{missing_run_id}:capture_vmcore:host_dump",
                )
                if job.state.value == "queued":
                    claimed = await dequeue_as_current_worker(conn, "vmcore-test-worker")
                    assert claimed is not None and claimed.id == job.id
                    job = claimed
            retriever = _PlainRetriever(missing_run_id)
            resolver = provider_resolver(retriever=retriever)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as excinfo:
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=resolver,
                        artifact_store=retriever,
                    )
            assert excinfo.value.details["run_id"] == missing_run_id

    asyncio.run(_run())


def test_capture_handler_idempotent_recapture_returns_existing_core(migrated_url: str) -> None:
    # A second capture of the same Run+method returns the existing core without re-driving the
    # retriever — precheck_run must carry the real method (a None method would crash the re-check).
    async def _run() -> tuple[str | None, str | None, int, int, int]:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)

            async def _capture(key: str) -> tuple[str | None, int]:
                async with pool.connection() as conn:
                    job = await queue.enqueue(
                        conn,
                        JobKind.CAPTURE_VMCORE,
                        CaptureVmcorePayload(run_id=run_id, method=CaptureMethod.HOST_DUMP),
                        _AUTH,
                        key,
                    )
                    claimed = await dequeue_as_current_worker(conn, "vmcore-test-worker")
                    assert claimed is not None and claimed.id == job.id
                retriever = _RecordingRetriever(run_id)
                resolver = provider_resolver(retriever=retriever)
                async with pool.connection() as conn:
                    res = await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        claimed,
                        resolver=resolver,
                        artifact_store=retriever,
                    )
                return res, len(retriever.calls)

            first, first_calls = await _capture("first")
            second, second_calls = await _capture("second")
            count = await _raw_core_count(pool, run_id)
            return first, second, first_calls, second_calls, count

    first, second, first_calls, second_calls, count = asyncio.run(_run())
    assert first == second, (
        "the re-capture replays the same redacted artifact id (ADR-0466), not the raw key the "
        "dedup guard matched on"
    )
    assert first_calls == 1, "the first capture drives the retriever"
    assert second_calls == 0, "the idempotent re-capture short-circuits before the retriever"
    assert count == 1, "no duplicate core row"


def test_a_capture_that_returns_after_the_retirement_is_not_published(migrated_url: str) -> None:
    async def check() -> None:
        async with _pool(migrated_url) as pool:
            system_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, system_id, debuginfo_ref=None, build_id=None)
            async with pool.connection() as conn:
                job = await enqueue_and_claim(
                    conn,
                    JobKind.CAPTURE_VMCORE,
                    CaptureVmcorePayload(run_id=run_id, method=CaptureMethod.HOST_DUMP),
                    _AUTH,
                    f"{run_id}:capture_vmcore:host_dump",
                )

            class Retired(_PlainRetriever):
                def capture(self, *args: Any, **kwargs: Any) -> CaptureOutput:
                    with psycopg.connect(migrated_url) as outside:
                        outside.execute(
                            "UPDATE runs SET vmcore_retired_at=now() WHERE id=%s", (run_id,)
                        )
                    return super().capture(*args, **kwargs)

            retriever = Retired(run_id)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as caught:
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=provider_resolver(retriever=retriever),
                        artifact_store=retriever,
                    )
            assert caught.value.details["reason"] == "vmcore_retired"
            assert await _raw_core_count(pool, run_id) == 0

    asyncio.run(check())
