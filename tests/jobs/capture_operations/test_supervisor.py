"""Worker-authority supervision for gated capture operations (ADR-0558)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.domain.capacity.state import JobState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.capture_operations.launcher import GatedCaptureLauncher
from kdive.jobs.capture_operations.protocol import CaptureRequest, CaptureResult
from kdive.jobs.capture_operations.recovery import RecoverySummary, recover_capture_operations
from kdive.jobs.capture_operations.storage.repository import CaptureOperation, CaptureOperationState
from kdive.jobs.capture_operations.supervisor import (
    LOCK_PROBE_INTERVAL_SECONDS,
    LOCK_PROBE_TIMEOUT_SECONDS,
    CaptureOperationSupervisor,
    CaptureSnapshot,
)
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.ports.traffic import QuiescenceEvidence
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import hold_system, release_hold

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _job() -> Job:
    return Job(
        id=uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
        kind=JobKind.CAPTURE_TRAFFIC,
        payload={},
        state=JobState.RUNNING,
        attempt=1,
        max_attempts=3,
        worker_id="worker-a",
        authorizing={"principal": "p", "agent_session": None, "project": "proj"},
        dedup_key="capture",
    )


def _request(job: Job) -> CaptureRequest:
    return CaptureRequest(
        job_id=job.id,
        provider_kind="local-libvirt",
        resource_id=uuid4(),
        system_id=uuid4(),
        domain_name="guest",
        snaplen=128,
        max_bytes=1_048_576,
        max_polls=1,
    )


def _operation(
    job: Job, request: CaptureRequest, launch_token: str, state: str = "launching"
) -> CaptureOperation:
    return CaptureOperation(
        id=uuid4(),
        job_id=job.id,
        job_attempt=job.attempt,
        worker_incarnation="worker-a",
        provider_kind=request.provider_kind,
        resource_id=request.resource_id,
        system_id=request.system_id,
        domain_name=request.domain_name,
        request_digest=request.digest,
        launch_token=launch_token,
        host_instance="host-a",
        boot_id=None if state == "launching" else "boot-a",
        pid=None if state == "launching" else 123,
        start_ticks=None if state == "launching" else 456,
        state=cast(CaptureOperationState, state),
        exit_outcome=None,
        exit_code=None,
        process_absent=False,
        provider_quiescence={},
        recovered_by=None,
        publication_state="pending",
        publication_object_key=None,
        publication_etag=None,
        publication_artifact_id=None,
        cleanup_capture_version_id=None,
        publication_tombstone_version=None,
        publication_started_at=None,
        publication_closed_at=None,
        spool_disposed_at=None,
        created_at=_NOW,
        identity_recorded_at=None,
        running_at=None,
        cancel_requested_at=None,
        exited_at=None,
        updated_at=_NOW,
    )


class _Connection:
    def __init__(self, events: list[str], *, fail_probe: int | None = None) -> None:
        self.events = events
        self.fail_probe = fail_probe
        self.probes = 0

    async def execute(self, query: str, parameters: object = None) -> object:
        del parameters
        if query == "SELECT 1":
            self.probes += 1
            self.events.append("probe")
            if self.probes == self.fail_probe:
                raise RuntimeError("lock session lost")
        elif "pg_advisory_lock" in query:
            self.events.append("lock")
        elif "pg_advisory_unlock" in query:
            self.events.append("unlock")
        elif "statement_timeout" in query:
            self.events.append("timeout")
        return object()


class _StalledProbeConnection(_Connection):
    async def execute(self, query: str, parameters: object = None) -> object:
        if query == "SELECT 1":
            self.events.append("probe_stalled")
            await asyncio.Event().wait()
        return await super().execute(query, parameters)


class _Launched:
    def __init__(
        self,
        events: list[str],
        result: CaptureResult,
        *,
        wait_gate: asyncio.Event | None = None,
        cancel_gate: asyncio.Event | None = None,
        cancel_result: bool = True,
        dispose_result: bool = True,
    ) -> None:
        self.events = events
        self.result = result
        self.wait_gate = wait_gate
        self.cancel_gate = cancel_gate
        self.cancel_result = cancel_result
        self.dispose_result = dispose_result
        self.identity = SimpleNamespace(
            host_instance="host-a", boot_id="boot-a", pid=123, start_ticks=456
        )
        self.returncode = None
        self.attempt_dir = Path("/unused")

    def stage_configuration(self, configuration: bytes) -> None:
        assert configuration == b"configuration"
        self.events.append("stage")

    def release(self) -> None:
        self.events.append("release")

    async def wait_process(self) -> int:
        if self.wait_gate is not None:
            await self.wait_gate.wait()
        self.returncode = 0
        self.events.append("absent")
        return 0

    async def cancel(self) -> bool:
        self.events.append("cancel")
        if self.cancel_gate is not None:
            await self.cancel_gate.wait()
        return self.cancel_result

    def read_result(self) -> CaptureResult:
        self.events.append("result")
        return self.result

    def read_capture(self, maximum: int) -> bytes:
        assert maximum == 1_048_576
        return b"pcap"

    def dispose_spool(self) -> bool:
        self.events.append("dispose")
        return self.dispose_result


class _Launcher:
    def __init__(self, launched: _Launched) -> None:
        self.launched = launched

    async def launch(
        self,
        request: CaptureRequest,
        operation: CaptureOperation,
        *,
        on_abort: object = None,
    ) -> _Launched:
        del on_abort
        assert operation.request_digest == request.digest
        return self.launched


def _typed_connection(events: list[str], *, fail_probe: int | None = None) -> AsyncConnection:
    return cast(AsyncConnection, _Connection(events, fail_probe=fail_probe))


def _typed_launcher(launched: _Launched) -> GatedCaptureLauncher:
    return cast(GatedCaptureLauncher, _Launcher(launched))


class _Quiescence:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def prove_absent(self, resource_id: UUID, domain_name: str, qom_id: str) -> QuiescenceEvidence:
        self.events.append("quiescence")
        return QuiescenceEvidence(
            provider_kind="local-libvirt",
            resource_id=resource_id,
            domain_name=domain_name,
            qom_id=qom_id,
            result="absent",
            ordering="fresh-qmp-connection",
        )


def _snapshot(request: CaptureRequest, events: list[str]) -> CaptureSnapshot:
    return CaptureSnapshot(
        provider_kind=request.provider_kind,
        resource_id=request.resource_id,
        system_id=request.system_id,
        domain_name=request.domain_name,
        project="proj",
        write_remediation="fix permissions",
        configuration=lambda: b"configuration",
        quiescence=lambda _configuration: _Quiescence(events),
    )


def _patch_repository(
    monkeypatch: pytest.MonkeyPatch,
    operation: CaptureOperation,
    events: list[str],
) -> None:
    from kdive.jobs.capture_operations import supervisor

    async def create(*args: object, **kwargs: object) -> CaptureOperation:
        return operation

    async def identity(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("identity")
        return _operation(
            _job_for(operation), _request_for(operation), operation.launch_token, "gated"
        )

    async def running(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("running")
        return _operation(
            _job_for(operation), _request_for(operation), operation.launch_token, "running"
        )

    async def cancel(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("cancel_requested")
        return _operation(
            _job_for(operation), _request_for(operation), operation.launch_token, "cancel_requested"
        )

    async def acknowledge(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("ack")
        return operation

    async def disposed(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("spool_recorded")
        return operation

    monkeypatch.setattr(supervisor, "create_launching", create)
    monkeypatch.setattr(supervisor, "record_identity", identity)
    monkeypatch.setattr(supervisor, "mark_running", running)
    monkeypatch.setattr(supervisor, "request_cancel", cancel)
    monkeypatch.setattr(supervisor, "acknowledge_exit", acknowledge)
    monkeypatch.setattr(supervisor, "record_spool_disposed", disposed)


def _publisher(
    events: list[str],
    *,
    gate: asyncio.Event | None = None,
    artifact_id: UUID | None = None,
):
    published_id = artifact_id or uuid4()

    async def publish(*args: object, **kwargs: object) -> UUID:
        events.append("publish")
        if gate is not None:
            try:
                await gate.wait()
            except asyncio.CancelledError:
                events.append("publisher_cancelled")
                raise
        events.append("published")
        return published_id

    return publish


def _publication_recoverer(events: list[str], *, gate: asyncio.Event | None = None):
    async def recover(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("recover-publication")
        if gate is not None:
            await gate.wait()
        return cast(CaptureOperation, args[-1])

    return recover


def _job_for(operation: CaptureOperation) -> Job:
    job = _job()
    return job.model_copy(update={"id": operation.job_id, "attempt": operation.job_attempt})


def _request_for(operation: CaptureOperation) -> CaptureRequest:
    return CaptureRequest(
        job_id=operation.job_id,
        provider_kind=operation.provider_kind,
        resource_id=operation.resource_id,
        system_id=operation.system_id,
        domain_name=operation.domain_name,
        snaplen=128,
        max_bytes=1_048_576,
        max_polls=1,
    )


def test_execute_stages_then_probes_releases_and_acks_before_reading_result(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    result = asyncio.run(
        supervisor.execute(
            _typed_connection(events),
            job,
            _snapshot(request, events),
            request,
            publisher=_publisher(events),
            publication_recoverer=_publication_recoverer(events),
        )
    )

    assert isinstance(result, UUID)
    assert events.index("stage") < events.index("probe") < events.index("release")
    assert events.index("absent") < events.index("quiescence") < events.index("ack")
    assert events.index("ack") < events.index("result")
    assert events.index("result") < events.index("publish") < events.index("dispose")
    assert events.index("dispose") < events.index("spool_recorded") < events.index("unlock")
    assert LOCK_PROBE_INTERVAL_SECONDS == 0.25
    assert LOCK_PROBE_TIMEOUT_SECONDS == 1.0


def test_lock_loss_before_release_cancels_without_releasing(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError) as raised:
        asyncio.run(
            supervisor.execute(
                _typed_connection(events, fail_probe=1),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert raised.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert "release" not in events
    assert events.index("cancel_requested") < events.index("cancel")
    assert events.index("cancel") < events.index("quiescence") < events.index("ack")


def test_authority_loss_during_publication_closes_recovery_before_returning(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    publication_gate = asyncio.Event()
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError) as raised:
        asyncio.run(
            supervisor.execute(
                _typed_connection(events, fail_probe=2),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events, gate=publication_gate),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert raised.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert events.index("ack") < events.index("publish") < events.index("publisher_cancelled")
    assert events.index("publisher_cancelled") < events.index("recover-publication")
    assert events.index("recover-publication") < events.index("dispose")
    assert events.index("dispose") < events.index("spool_recorded")
    assert "cancel_requested" not in events
    assert "cancel" not in events


def test_spool_disposal_failure_leaves_published_result_unacknowledged(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
        dispose_result=False,
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError) as raised:
        asyncio.run(
            supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert raised.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert events.index("published") < events.index("dispose")
    assert "spool_recorded" not in events
    assert "cancel_requested" not in events


def test_provider_failure_after_exit_closes_publication_before_propagating(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(
            outcome="failure",
            size_bytes=0,
            truncated=False,
            error_category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            terminal=False,
            reason="provider failed",
        ),
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError, match="provider failed"):
        asyncio.run(
            supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert events.index("ack") < events.index("result")
    assert events.index("result") < events.index("recover-publication")
    assert events.index("recover-publication") < events.index("dispose")
    assert events.index("dispose") < events.index("spool_recorded")


def test_repeated_cancellation_waits_for_post_exit_publication_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    async def _run() -> list[str]:
        events: list[str] = []
        publication_gate = asyncio.Event()
        recovery_gate = asyncio.Event()
        job = _job()
        request = _request(job)
        operation = _operation(job, request, launch_token)
        launched = _Launched(
            events,
            CaptureResult(outcome="success", size_bytes=4, truncated=False),
        )
        _patch_repository(monkeypatch, operation, events)
        supervisor = CaptureOperationSupervisor(
            launcher=_typed_launcher(launched),
            credential=SecretStr("credential"),
        )
        task = asyncio.create_task(
            supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events, gate=publication_gate),
                publication_recoverer=_publication_recoverer(events, gate=recovery_gate),
            )
        )
        while "publish" not in events:
            await asyncio.sleep(0)
        task.cancel()
        while "recover-publication" not in events:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        recovery_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return events

    events = asyncio.run(_run())
    assert events.index("recover-publication") < events.index("dispose")
    assert events.index("dispose") < events.index("spool_recorded")


def test_stalled_release_probe_uses_one_second_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    async def run() -> float:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(CategorizedError):
            await supervisor.execute(
                cast(AsyncConnection, _StalledProbeConnection(events)),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        return loop.time() - started

    elapsed = asyncio.run(run())
    assert 0.9 <= elapsed < 2.0
    assert "release" not in events
    assert "cancel" in events


def test_recurring_lock_loss_after_release_cancels_and_bars_result(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    wait_gate = asyncio.Event()
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
        wait_gate=wait_gate,
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError):
        asyncio.run(
            supervisor.execute(
                _typed_connection(events, fail_probe=2),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert "release" in events
    assert "cancel" in events
    assert "result" not in events


def test_tied_process_exit_and_lock_loss_prioritizes_authority(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    from kdive.jobs.capture_operations import supervisor as supervisor_module

    async def run() -> list[str]:
        events: list[str] = []
        rendezvous = asyncio.Event()
        arrivals = 0

        async def arrive() -> None:
            nonlocal arrivals
            arrivals += 1
            if arrivals == 2:
                rendezvous.set()
            await rendezvous.wait()

        job = _job()
        request = _request(job)
        operation = _operation(job, request, launch_token)
        launched = _Launched(
            events,
            CaptureResult(outcome="success", size_bytes=4, truncated=False),
        )

        async def process_exit() -> int:
            await arrive()
            launched.returncode = 0
            events.append("absent")
            return 0

        async def authority_loss(conn: object) -> None:
            del conn
            await arrive()
            raise supervisor_module.CaptureAuthorityLost("tied lock loss")

        monkeypatch.setattr(launched, "wait_process", process_exit)
        monkeypatch.setattr(supervisor_module, "_monitor_lock_session", authority_loss)
        _patch_repository(monkeypatch, operation, events)
        supervisor = CaptureOperationSupervisor(
            launcher=_typed_launcher(launched),
            credential=SecretStr("credential"),
        )

        with pytest.raises(CategorizedError):
            await supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        return events

    events = asyncio.run(run())
    assert "cancel_requested" in events
    assert "result" not in events


def test_transition_failure_immediately_after_release_still_cancels_child(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    from kdive.jobs.capture_operations import supervisor as supervisor_module

    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
    )
    _patch_repository(monkeypatch, operation, events)

    async def fail_running(*args: object, **kwargs: object) -> CaptureOperation:
        raise RuntimeError("transition connection lost")

    monkeypatch.setattr(supervisor_module, "mark_running", fail_running)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(RuntimeError, match="transition connection lost"):
        asyncio.run(
            supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert events.index("release") < events.index("cancel_requested") < events.index("cancel")
    assert "result" not in events


def test_durable_cancel_failure_does_not_skip_child_termination(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    from kdive.jobs.capture_operations import supervisor as supervisor_module

    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
    )
    _patch_repository(monkeypatch, operation, events)

    async def fail_cancel(*args: object, **kwargs: object) -> CaptureOperation:
        events.append("cancel_request_failed")
        raise RuntimeError("cancel transition unavailable")

    monkeypatch.setattr(supervisor_module, "request_cancel", fail_cancel)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError):
        asyncio.run(
            supervisor.execute(
                _typed_connection(events, fail_probe=1),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert events.index("cancel_request_failed") < events.index("cancel")


def test_cancellation_waits_for_cleanup_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    async def _run() -> list[str]:
        events: list[str] = []
        wait_gate = asyncio.Event()
        job = _job()
        request = _request(job)
        operation = _operation(job, request, launch_token)
        launched = _Launched(
            events,
            CaptureResult(outcome="success", size_bytes=4, truncated=False),
            wait_gate=wait_gate,
        )
        _patch_repository(monkeypatch, operation, events)
        supervisor = CaptureOperationSupervisor(
            launcher=_typed_launcher(launched),
            credential=SecretStr("credential"),
        )
        task = asyncio.create_task(
            supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )
        while "release" not in events:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return events

    events = asyncio.run(_run())
    assert events.index("cancel_requested") < events.index("cancel")


def test_repeated_cancellation_waits_for_launched_process_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    async def _run() -> list[str]:
        events: list[str] = []
        wait_gate = asyncio.Event()
        cancel_gate = asyncio.Event()
        job = _job()
        request = _request(job)
        operation = _operation(job, request, launch_token)
        launched = _Launched(
            events,
            CaptureResult(outcome="success", size_bytes=4, truncated=False),
            wait_gate=wait_gate,
            cancel_gate=cancel_gate,
        )
        _patch_repository(monkeypatch, operation, events)
        supervisor = CaptureOperationSupervisor(
            launcher=_typed_launcher(launched),
            credential=SecretStr("credential"),
        )
        task = asyncio.create_task(
            supervisor.execute(
                _typed_connection(events),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )
        while "release" not in events:
            await asyncio.sleep(0)
        task.cancel()
        while "cancel" not in events:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        cancel_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return events

    events = asyncio.run(_run())
    assert events.index("cancel_requested") < events.index("cancel") < events.index("ack")
    assert events.index("quiescence") < events.index("ack")


def test_child_surviving_term_and_kill_remains_cancel_requested(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    events: list[str] = []
    job = _job()
    request = _request(job)
    operation = _operation(job, request, launch_token)
    launched = _Launched(
        events,
        CaptureResult(outcome="success", size_bytes=4, truncated=False),
        cancel_result=False,
    )
    _patch_repository(monkeypatch, operation, events)
    supervisor = CaptureOperationSupervisor(
        launcher=_typed_launcher(launched),
        credential=SecretStr("credential"),
    )

    with pytest.raises(CategorizedError):
        asyncio.run(
            supervisor.execute(
                _typed_connection(events, fail_probe=1),
                job,
                _snapshot(request, events),
                request,
                publisher=_publisher(events),
                publication_recoverer=_publication_recoverer(events),
            )
        )

    assert "cancel_requested" in events
    assert "ack" not in events
    assert "result" not in events


def test_startup_recovery_proves_process_then_provider_before_acknowledgment(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    from kdive.jobs.capture_operations import recovery as recovery_module
    from kdive.jobs.capture_operations.storage.repository import CaptureRecoveryCandidate

    operation_id = uuid4()
    resource_id = uuid4()
    system_id = uuid4()
    events: list[str] = []
    candidate = CaptureRecoveryCandidate(
        id=operation_id,
        job_id=uuid4(),
        job_attempt=1,
        worker_incarnation="old-worker",
        provider_kind="local-libvirt",
        resource_id=resource_id,
        system_id=system_id,
        domain_name="guest",
        launch_token=None,
        host_instance="host-a",
        boot_id="boot-a",
        pid=123,
        start_ticks=456,
        state="running",
    )

    async def candidates(*args: object) -> tuple[CaptureRecoveryCandidate, ...]:
        return (candidate,)

    class _Identity:
        def is_absent(self, *, current_host_instance: str) -> bool:
            assert current_host_instance == "host-a"
            events.append("absent")
            return True

    class _RecoveryQuiescence:
        def prove_absent(self, *args: object) -> QuiescenceEvidence:
            events.append("quiescence")
            return QuiescenceEvidence(
                provider_kind="local-libvirt",
                resource_id=resource_id,
                domain_name="guest",
                qom_id=f"kdive-dump-{candidate.job_id}",
                result="absent",
                ordering="fresh-qmp-connection",
            )

    async def recover(*args: object) -> CaptureOperation:
        events.append("recover")
        return _operation(
            _job_for_candidate(candidate), _request_for_candidate(candidate), launch_token
        )

    monkeypatch.setattr(recovery_module, "list_recovery_candidates", candidates)
    monkeypatch.setattr(recovery_module, "LinuxIdentity", lambda **kwargs: _Identity())
    monkeypatch.setattr(recovery_module, "is_held", AsyncMock(return_value=False))

    async def recovery_quiescence(*args: object, **kwargs: object) -> _RecoveryQuiescence:
        return _RecoveryQuiescence()

    monkeypatch.setattr(recovery_module, "_recovery_quiescence", recovery_quiescence)
    monkeypatch.setattr(recovery_module, "recover_operation", recover)

    async def recover_publication(*args: object) -> CaptureOperation:
        events.append("publication")
        return cast(CaptureOperation, args[-1])

    async def disposed(*args: object) -> CaptureOperation:
        events.append("record-spool")
        return cast(CaptureOperation, args[-1])

    monkeypatch.setattr(recovery_module, "recover_publication", recover_publication)
    monkeypatch.setattr(recovery_module, "record_spool_disposed", disposed)

    class _Pool:
        def connection(self) -> object:
            class _Context:
                async def __aenter__(self) -> object:
                    return object()

                async def __aexit__(self, *args: object) -> None:
                    return None

            return _Context()

    summary = asyncio.run(
        recover_capture_operations(
            cast(AsyncConnectionPool, _Pool()),
            cast(ProviderResolver, SimpleNamespace()),
            cast(Any, SimpleNamespace()),
            lambda operation_id: events.append("spool") or True,
            "host-a",
            SecretStr("replacement"),
        )
    )
    assert summary == RecoverySummary(scanned=1, recovered=1, pending=0)
    assert events == [
        "absent",
        "quiescence",
        "recover",
        "publication",
        "spool",
        "record-spool",
    ]


def test_startup_recovery_sends_exited_operation_directly_to_publication(
    monkeypatch: pytest.MonkeyPatch,
    launch_token: str,
) -> None:
    from kdive.jobs.capture_operations import recovery as recovery_module
    from kdive.jobs.capture_operations.storage.repository import CaptureRecoveryCandidate

    operation_id = uuid4()
    candidate = CaptureRecoveryCandidate(
        id=operation_id,
        job_id=uuid4(),
        job_attempt=1,
        worker_incarnation="old-worker",
        provider_kind="local-libvirt",
        resource_id=uuid4(),
        system_id=uuid4(),
        domain_name="guest",
        launch_token=None,
        host_instance="host-a",
        boot_id="boot-a",
        pid=123,
        start_ticks=456,
        state="exited",
    )
    operation = _operation(
        _job_for_candidate(candidate), _request_for_candidate(candidate), launch_token
    )
    events: list[str] = []

    async def candidates(*args: object) -> tuple[CaptureRecoveryCandidate, ...]:
        return (candidate,)

    async def claim(*args: object) -> CaptureOperation:
        events.append("claim-publication")
        return operation

    async def reject_provider_recovery(*args: object) -> CaptureOperation:
        raise AssertionError("provider recovery must not run for an exited operation")

    async def recover_publication(*args: object) -> CaptureOperation:
        events.append("publication")
        return cast(CaptureOperation, args[-1])

    async def disposed(*args: object) -> CaptureOperation:
        events.append("record-spool")
        return cast(CaptureOperation, args[-1])

    monkeypatch.setattr(recovery_module, "list_recovery_candidates", candidates)
    monkeypatch.setattr(recovery_module, "claim_publication_recovery", claim)
    monkeypatch.setattr(recovery_module, "recover_operation", reject_provider_recovery)
    monkeypatch.setattr(recovery_module, "recover_publication", recover_publication)
    monkeypatch.setattr(recovery_module, "record_spool_disposed", disposed)

    class _Pool:
        def connection(self) -> object:
            class _Context:
                async def __aenter__(self) -> object:
                    return object()

                async def __aexit__(self, *args: object) -> None:
                    return None

            return _Context()

    summary = asyncio.run(
        recover_capture_operations(
            cast(AsyncConnectionPool, _Pool()),
            cast(ProviderResolver, SimpleNamespace()),
            cast(Any, SimpleNamespace()),
            lambda operation_id: events.append("spool") or True,
            "host-a",
            SecretStr("replacement"),
        )
    )
    assert summary == RecoverySummary(scanned=1, recovered=1, pending=0)
    assert events == ["claim-publication", "publication", "spool", "record-spool"]


def test_startup_recovery_leaves_a_held_systems_guest_alone(
    monkeypatch: pytest.MonkeyPatch, migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    from kdive.jobs.capture_operations import recovery as recovery_module

    async def drive() -> None:
        async with (
            await connect(migrated_url) as owner,
            AsyncConnectionPool(authority_role_dsns("kdive_worker"), min_size=1) as pool,
        ):
            system = await seed_system(owner)
            candidate = SimpleNamespace(id=uuid4(), system_id=system, state="running")

            async def candidates(*args: object) -> tuple[object, ...]:
                return (candidate,)

            monkeypatch.setattr(recovery_module, "list_recovery_candidates", candidates)
            changed = AsyncMock(return_value=None)
            monkeypatch.setattr(recovery_module, "_recover_identified", changed)

            async def recover() -> RecoverySummary:
                return await recover_capture_operations(
                    pool,
                    cast(ProviderResolver, SimpleNamespace()),
                    cast(Any, SimpleNamespace()),
                    lambda operation_id: True,
                    "host-a",
                    SecretStr("replacement"),
                )

            effect, _worker = await hold_system(owner, system)
            assert await recover() == RecoverySummary(scanned=1, recovered=0, pending=0, held=1)
            changed.assert_not_awaited()
            await release_hold(owner, effect)
            assert await recover() == RecoverySummary(scanned=1, recovered=0, pending=1)
            changed.assert_awaited_once()

    asyncio.run(drive())


def _job_for_candidate(candidate: Any) -> Job:
    job = _job()
    return job.model_copy(update={"id": candidate.job_id, "attempt": candidate.job_attempt})


def _request_for_candidate(candidate: Any) -> CaptureRequest:
    return CaptureRequest(
        job_id=candidate.job_id,
        provider_kind=candidate.provider_kind,
        resource_id=candidate.resource_id,
        system_id=candidate.system_id,
        domain_name=candidate.domain_name,
        snaplen=128,
        max_bytes=1_048_576,
        max_polls=1,
    )


@pytest.mark.parametrize("outcome", ["aborted_before_spawn", "aborted_before_identity"])
@pytest.mark.parametrize(
    "failure", [None, "ack", "publication", "disposal", "authority", "session", "cancellation"]
)
def test_supervisor_closes_launch_abort_under_fence(
    monkeypatch: pytest.MonkeyPatch, launch_token: str, outcome: str, failure: str | None
) -> None:
    from kdive.jobs.capture_operations import supervisor as module
    from kdive.jobs.capture_operations.launcher import LaunchAbortEvidence

    events: list[str] = []
    job = _job()
    request = _request(job)
    expected_operation = _operation(job, request, launch_token)
    _patch_repository(monkeypatch, expected_operation, events)
    launch_error = RuntimeError("injected launch failure")
    lost = asyncio.Event()
    recovery_entered = asyncio.Event()
    recovery_gate = asyncio.Event()

    class AbortingLauncher:
        async def launch(self, *args: Any, on_abort: Any) -> None:
            on_abort(
                LaunchAbortEvidence(
                    process_created=outcome == "aborted_before_identity",
                    process_absent=True,
                    provider_quiescence={"result": "absent"},
                    exit_outcome=cast(Any, outcome),
                    exit_code=None,
                )
            )
            if failure == "authority":
                lost.set()
            raise launch_error

        def dispose_operation_spool(self, operation_id: UUID) -> bool:
            assert operation_id == expected_operation.id
            assert "unlock" not in events
            events.append("dispose-abort")
            return failure != "disposal"

    async def acknowledge(*args: Any) -> CaptureOperation:
        assert "unlock" not in events
        events.append("ack")
        if failure == "ack":
            raise PermissionError("authority refused")
        return expected_operation

    async def recover(conn: AsyncConnection, operation: CaptureOperation) -> CaptureOperation:
        assert operation is expected_operation
        assert "unlock" not in events
        events.append("recover-publication")
        if failure == "cancellation":
            recovery_entered.set()
            await recovery_gate.wait()
        if failure == "publication":
            raise RuntimeError("publication refused")
        return operation

    monkeypatch.setattr(module, "acknowledge_exit", acknowledge)
    supervisor = CaptureOperationSupervisor(
        launcher=cast(GatedCaptureLauncher, AbortingLauncher()), credential=SecretStr("credential")
    )

    async def run() -> None:
        conn = _Connection(events, fail_probe=1 if failure == "session" else None)
        with module.capture_authority_scope(lost), pytest.raises(RuntimeError) as raised:
            task = asyncio.create_task(
                supervisor.execute(
                    cast(AsyncConnection, conn),
                    job,
                    _snapshot(request, events),
                    request,
                    publisher=_publisher(events),
                    publication_recoverer=recover,
                )
            )
            if failure == "cancellation":
                try:
                    await asyncio.wait_for(recovery_entered.wait(), timeout=1)
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done() and "unlock" not in events
                finally:
                    recovery_gate.set()
            await task
        assert raised.value is launch_error

    asyncio.run(run())
    assert "identity" not in events and "running" not in events and "publish" not in events
    assert events.count("ack") == (0 if failure in {"authority", "session"} else 1)
    if failure in {None, "cancellation"}:
        closure = ["ack", "recover-publication", "dispose-abort", "spool_recorded", "unlock"]
        assert [event for event in events if event in closure] == closure
    else:
        assert "spool_recorded" not in events
        if failure in {"ack", "authority", "session"}:
            assert "recover-publication" not in events
        if failure != "disposal":
            assert "dispose-abort" not in events
