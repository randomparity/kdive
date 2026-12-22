"""Worker handler for capture_traffic: poll loop and publication wiring (ADR-0385)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from kdive.domain.capacity.state import JobState
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.capture_operations.protocol import CaptureRequest
from kdive.jobs.capture_operations.supervisor import (
    CaptureAuthorityLost,
    CaptureSnapshot,
    capture_authority_scope,
)
from kdive.jobs.handlers.control import capture_traffic
from kdive.jobs.handlers.control.capture_traffic import (
    POLL_INTERVAL_SECONDS,
    LoopResult,
    run_capture_loop,
)
from kdive.providers.core.invocation import ProviderInvocation


def _run(sizes, *, canceled_at=None, max_bytes=10_000, max_polls=5):
    sleeps: list[float] = []

    async def stat():
        i = min(len(sleeps), len(sizes) - 1)
        return sizes[i]

    async def sleep(seconds):
        sleeps.append(seconds)

    async def canceled():
        return canceled_at is not None and len(sleeps) >= canceled_at

    result = asyncio.run(
        run_capture_loop(
            stat=stat, sleep=sleep, canceled=canceled, max_bytes=max_bytes, max_polls=max_polls
        )
    )
    return result, {"sleeps": sleeps}


def test_loop_stops_at_duration() -> None:
    result, calls = _run([100, 200, 300], max_polls=3)
    assert result == LoopResult(truncated=False, canceled=False)
    # Every poll sleeps for exactly the poll interval before re-checking size/cancel.
    assert calls["sleeps"] == [POLL_INTERVAL_SECONDS] * 3


def test_loop_stops_at_max_bytes() -> None:
    result, _ = _run([100, 5000, 20000], max_bytes=10_000, max_polls=9)
    assert result.truncated is True
    assert result.canceled is False


def test_loop_truncates_at_exact_max_bytes() -> None:
    # The size guard is ``>=``: a file that reaches max_bytes exactly counts as truncated.
    result, _ = _run([10_000], max_bytes=10_000, max_polls=9)
    assert result.truncated is True
    assert result.canceled is False


def test_loop_stops_on_cancel() -> None:
    result, _ = _run([100, 100, 100], canceled_at=2, max_polls=9)
    assert result.canceled is True
    assert result.truncated is False


def test_handler_delegates_provider_phase_and_publisher_to_supervisor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run_handler() -> None:
        run_id = uuid4()
        job = Job(
            id=uuid4(),
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            kind=JobKind.CAPTURE_TRAFFIC,
            payload={
                "run_id": str(run_id),
                "duration_s": 1,
                "max_bytes": 1_048_576,
                "snaplen": 128,
            },
            state=JobState.RUNNING,
            attempt=1,
            max_attempts=3,
            worker_id="worker-a",
            authorizing={"principal": "p", "agent_session": None, "project": "proj"},
            dedup_key="capture-supervised",
        )
        snapshot = CaptureSnapshot(
            provider_kind="local-libvirt",
            resource_id=uuid4(),
            system_id=uuid4(),
            domain_name="guest",
            project="proj",
            write_remediation="fix permissions",
            configuration=lambda: b"config",
            quiescence=cast(Any, lambda _config: SimpleNamespace()),
        )
        observed: list[object] = []

        async def snapshot_run(*args: object, invocation: ProviderInvocation) -> CaptureSnapshot:
            return snapshot

        async def recover_publication(*args: object) -> object:
            return args[-1]

        class _Supervisor:
            async def execute(
                self,
                conn: object,
                supplied_job: Job,
                supplied_snapshot: CaptureSnapshot,
                request: CaptureRequest,
                *,
                publisher: object,
                publication_recoverer: object,
            ) -> object | None:
                observed.extend(
                    (
                        conn,
                        supplied_job,
                        supplied_snapshot,
                        request,
                        publisher,
                        publication_recoverer,
                    )
                )
                return None

        monkeypatch.setattr(capture_traffic, "_snapshot", snapshot_run)
        result = await capture_traffic.capture_traffic_handler(
            cast(Any, SimpleNamespace()),
            job,
            resolver=cast(Any, SimpleNamespace()),
            publication=cast(Any, SimpleNamespace(recover=recover_publication)),
            supervisor=cast(Any, _Supervisor()),
        )
        assert result is None
        request = cast(CaptureRequest, observed[3])
        assert request.job_id == job.id
        assert request.max_polls == 2
        assert request.resource_id == snapshot.resource_id
        assert callable(observed[4])
        assert observed[5] is recover_publication

    asyncio.run(_run_handler())


def test_handler_does_not_publish_when_worker_authority_ends_with_supervisor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run_handler() -> list[str]:
        authority_lost = asyncio.Event()
        events: list[str] = []
        run_id = uuid4()
        job = Job(
            id=uuid4(),
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            kind=JobKind.CAPTURE_TRAFFIC,
            payload={
                "run_id": str(run_id),
                "duration_s": 1,
                "max_bytes": 1_048_576,
                "snaplen": 128,
            },
            state=JobState.RUNNING,
            attempt=1,
            max_attempts=3,
            worker_id="worker-a",
            authorizing={"principal": "p", "agent_session": None, "project": "proj"},
            dedup_key="capture-authority-publication",
        )
        snapshot = CaptureSnapshot(
            provider_kind="local-libvirt",
            resource_id=uuid4(),
            system_id=uuid4(),
            domain_name="guest",
            project="proj",
            write_remediation="fix permissions",
            configuration=lambda: b"config",
            quiescence=cast(Any, lambda _config: SimpleNamespace()),
        )

        async def snapshot_run(*args: object, invocation: ProviderInvocation) -> CaptureSnapshot:
            return snapshot

        class _Supervisor:
            async def execute(
                self,
                conn: object,
                supplied_job: Job,
                supplied_snapshot: CaptureSnapshot,
                _request: CaptureRequest,
                *,
                publisher: Any,
                publication_recoverer: Any,
            ) -> UUID:
                del publication_recoverer
                authority_lost.set()
                return await publisher(
                    conn,
                    supplied_job,
                    SimpleNamespace(id=supplied_job.id),
                    supplied_snapshot,
                    b"x" * 24,
                )

        class _Publication:
            async def publish(self, *args: object) -> UUID:
                events.append("published")
                return uuid4()

            async def recover(self, *args: object) -> object:
                return args[-1]

        monkeypatch.setattr(capture_traffic, "_snapshot", snapshot_run)
        with capture_authority_scope(authority_lost), pytest.raises(CaptureAuthorityLost):
            await capture_traffic.capture_traffic_handler(
                cast(Any, SimpleNamespace()),
                job,
                resolver=cast(Any, SimpleNamespace()),
                publication=cast(Any, _Publication()),
                supervisor=cast(Any, _Supervisor()),
            )
        return events

    assert asyncio.run(_run_handler()) == []
