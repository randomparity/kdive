"""Tests for the worker claim/dispatch loop (ADR-0018)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import libvirt
import psycopg
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import SecretStr

from kdive.db.repositories import JOBS, RUNS
from kdive.domain.capacity.state import JobState, RunState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import DEFAULT_JOB_DISPATCH_LANE, Job, JobKind
from kdive.health.heartbeat import Heartbeat, tick_until_stop
from kdive.jobs import queue
from kdive.jobs import worker as worker_module
from kdive.jobs.external_boot_models import (
    ExternalBootAuthorityFailureV1,
    ExternalBootAuthoritySuccessV1,
)
from kdive.jobs.models import Finalized, HandlerRegistry
from kdive.jobs.payloads import (
    Authorizing,
    BootPayload,
    InstallPayload,
    RunPayload,
    SystemPayload,
    load_payload,
)
from kdive.jobs.worker import (
    Worker,
    WorkerConfig,
    _authority_system_marker,
    _classified_external_boot_failure,
)
from kdive.jobs.worker_telemetry import WorkerTelemetry
from kdive.providers.local_libvirt.lifecycle.install import _open
from kdive.providers.system_authority.protocol import (
    AuthoritySystemMarkerV1,
    AuthoritySystemOperation,
)
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import ClaimLost
from kdive.worker_lifecycle.authority_store import CURRENT_WORKER_FENCE_PROTOCOL
from tests.mcp.complete_build_support import seed_external_run
from tests.providers.remote_libvirt.conftest import libvirt_error
from tests.support.otel import tracer_provider

_AUTHORIZING = Authorizing(principal="p", agent_session=None, project="a")
_INCARNATION_CREDENTIAL = SecretStr("worker-test-incarnation-credential")
_DIGEST = "sha256:" + "a" * 64


def test_worker_decodes_persisted_authority_system_marker() -> None:
    system_id = uuid4()
    marker = AuthoritySystemMarkerV1(
        system_id=system_id,
        allocation_id=uuid4(),
        resource_id=uuid4(),
        provider_kind="local-libvirt",
        resource_name="host-a",
        authority_instance="authority-a",
        profile_identity=_DIGEST,
        root_identity="sha256:" + "b" * 64,
        operation=AuthoritySystemOperation.PROVISION,
        operation_identity="provision-a",
    )
    now = datetime.now(UTC)
    job = Job(
        id=uuid4(),
        created_at=now,
        updated_at=now,
        kind=JobKind.PROVISION,
        payload={
            "system_id": str(system_id),
            "authority_system_v1": marker.model_dump(mode="json", by_alias=True),
        },
        state=JobState.RUNNING,
        attempt=1,
        max_attempts=3,
        worker_id="worker-a",
        authorizing={"principal": "p", "agent_session": None, "project": "proj"},
        dedup_key=f"{system_id}:provision",
    )

    assert _authority_system_marker(job) == marker


@pytest.mark.parametrize(
    ("status", "action", "category", "terminal"),
    [
        (
            queue.ExternalBootCommitStatus.OBSERVED_IDENTITY_STALE,
            "systems.get",
            "stale_handle",
            True,
        ),
        (
            queue.ExternalBootCommitStatus.RESERVATION_NOT_READY,
            "jobs.wait",
            "infrastructure_failure",
            False,
        ),
        (queue.ExternalBootCommitStatus.AUTHORITY_SUPERSEDED, "jobs.get", "stale_handle", True),
    ],
)
def test_worker_consumes_atomic_external_boot_commit_classification(
    status: queue.ExternalBootCommitStatus, action: str, category: str, terminal: bool
) -> None:
    result = ExternalBootAuthoritySuccessV1.model_validate(
        {
            "schema": "external-boot-authority-result-v1",
            "authority_id": uuid4(),
            "generation": 1,
            "activation_id": uuid4(),
            "run_id": uuid4(),
            "system_id": uuid4(),
            "plan_identity": _DIGEST,
            "purpose": "activate",
            "provider_kind": "local-libvirt",
            "authority_instance": "authority-1",
            "admitted_operation": "activate",
            "operation_identity": "activate-1",
            "operation_digest": _DIGEST,
            "journal_sequence": 1,
            "journal_digest": _DIGEST,
            "result": {
                "schema": "external-boot-authority-result-v1",
                "operation": "deadline",
                "deadline": "2026-09-04T00:00:00Z",
            },
        }
    )
    failure = _classified_external_boot_failure(result, status)
    assert isinstance(failure, ExternalBootAuthorityFailureV1)
    payload = cast(Any, failure.result)
    assert payload.failure_context.reason == status.value
    assert payload.failure_context.next_action == action
    assert payload.error_category.value == category
    assert payload.terminal is terminal


class _UnsafeSqlstateError(psycopg.Error):
    sqlstate = "08/06"


class _CountingHeartbeat:
    def __init__(self) -> None:
        self.ticks = 0

    def tick(self) -> None:
        self.ticks += 1


def _build_payload() -> InstallPayload:
    return InstallPayload(run_id=str(uuid4()))


async def _final_state(url: str, job_id: UUID) -> Job:
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        job = await JOBS.get(conn, job_id)
    assert job is not None
    return job


async def _run_failure_row(
    pool: AsyncConnectionPool, run_id: str
) -> tuple[str, str | None, str | None]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT state, failure_category, failing_job_id FROM runs WHERE id = %s",
            (run_id,),
        )
        row = await cur.fetchone()
    assert row is not None
    failing_job_id = row[2]
    return (
        str(row[0]),
        None if row[1] is None else str(row[1]),
        None if failing_job_id is None else str(failing_job_id),
    )


def _unopened_pool(max_size: int = 8) -> AsyncConnectionPool:
    """A type-correct pool that never connects — the construct guard runs before use."""
    return AsyncConnectionPool(
        "postgresql://localhost/unused", min_size=1, max_size=max_size, open=False
    )


def _worker(pool: AsyncConnectionPool, registry: HandlerRegistry, **kwargs: Any) -> Worker:
    kwargs.setdefault("secret_registry", SecretRegistry())
    kwargs.setdefault("incarnation_credential", _INCARNATION_CREDENTIAL)
    return Worker(pool, registry, **kwargs)


async def _registered_worker(
    pool: AsyncConnectionPool, registry: HandlerRegistry, **kwargs: Any
) -> Worker:
    worker_id = cast(str, kwargs["worker_id"])
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
            "fence_protocol, credential_hash) VALUES "
            "(%s, 'local', '{}'::jsonb, %s, sha256(convert_to(%s, 'UTF8'))) "
            "ON CONFLICT (incarnation) DO NOTHING",
            (
                worker_id,
                CURRENT_WORKER_FENCE_PROTOCOL,
                _INCARNATION_CREDENTIAL.get_secret_value(),
            ),
        )
    return _worker(pool, registry, **kwargs)


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        pytest.param(PoolTimeout("pool /private/path"), "pool-timeout", id="pool-timeout"),
        pytest.param(TimeoutError("timer /private/path"), "timeout", id="timeout"),
        pytest.param(
            psycopg.errors.AdminShutdown("server /private/path"),
            "postgres-57P01",
            id="postgres-sqlstate",
        ),
        pytest.param(
            psycopg.Error("database /private/path"),
            "postgres-unknown",
            id="postgres-without-sqlstate",
        ),
        pytest.param(
            _UnsafeSqlstateError("database /private/path"),
            "postgres-unknown",
            id="postgres-with-unsafe-sqlstate",
        ),
        pytest.param(RuntimeError("bug /private/path"), "unexpected", id="unexpected"),
    ],
)
def test_claim_loop_failure_reason_is_fixed_and_non_secret(exc: Exception, reason: str) -> None:
    assert worker_module._claim_loop_failure_reason(exc) == reason


def test_init_rejects_pool_too_small_for_dispatch_plus_heartbeat() -> None:
    with pytest.raises(ValueError, match="max_size"):
        _worker(_unopened_pool(max_size=1), HandlerRegistry(), worker_id="w1")


def test_init_rejects_interval_above_third_of_lease() -> None:
    with pytest.raises(ValueError, match="heartbeat_interval"):
        _worker(
            _unopened_pool(),
            HandlerRegistry(),
            worker_id="w1",
            config=WorkerConfig(
                lease=timedelta(seconds=3),
                heartbeat_interval=timedelta(seconds=2),
            ),
        )


def test_init_accepts_interval_at_third_of_lease() -> None:
    _worker(
        _unopened_pool(),
        HandlerRegistry(),
        worker_id="w1",
        config=WorkerConfig(
            lease=timedelta(seconds=3),
            heartbeat_interval=timedelta(seconds=1),
        ),
    )


def test_run_once_happy_path(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls: list[Job] = []
            autocommit_states: list[bool] = []

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                calls.append(job)
                autocommit_states.append(conn.autocommit)
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-happy"
                )

            processed = await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert processed is not None and processed.id == job.id
            assert len(calls) == 1
            assert autocommit_states == [True]
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.SUCCEEDED
            assert final.result_ref == "s3://out"

            assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None  # queue now empty

    asyncio.run(_run())


def test_claim_journal_is_absent_when_real_dequeue_transaction_rolls_back(
    migrated_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            worker, _reader = await _telemetry_worker(pool, HandlerRegistry())
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.PROVISION,
                    SystemPayload(system_id=str(uuid4())),
                    _AUTHORIZING,
                    "dk-provision-rollback",
                )

            async def fail_queue_depth(_conn: psycopg.AsyncConnection, **_kwargs: object) -> int:
                raise RuntimeError("telemetry depth query failed")

            monkeypatch.setattr(queue, "count_claimable", fail_queue_depth)
            with (
                caplog.at_level(logging.INFO, logger="kdive.jobs.worker"),
                pytest.raises(RuntimeError, match="telemetry depth query failed"),
            ):
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)

            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.QUEUED
            assert not [
                record for record in caplog.records if "claimed provision" in record.getMessage()
            ]

    asyncio.run(_run())


def test_run_once_unknown_kind_dead_letters(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            worker = await _registered_worker(
                pool, HandlerRegistry(), worker_id="w1"
            )  # no handlers
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-unk"
                )
            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.error_category is ErrorCategory.NOT_IMPLEMENTED
            assert final.attempt == 1  # claimed once, dead-lettered at once (terminal)

    asyncio.run(_run())


def test_run_once_dedup_runs_handler_once(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                first = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-dedup"
                )
                second = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-dedup"
                )
            assert second.id == first.id

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert (
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None
            )  # only one job ever existed
            assert calls == 1

    asyncio.run(_run())


def test_run_once_dead_letters_after_max_attempts(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def always_raises(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                # A RETRYABLE category, so only attempt exhaustion can dead-letter this job —
                # which is the thing under test. A non-retryable one would dead-letter on the
                # first attempt (ADR-0483) and never reach max_attempts.
                raise CategorizedError("boom", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, always_raises)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-poison",
                    max_attempts=3,
                )

            for _ in range(3):
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert calls == 3
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.error_category is ErrorCategory.INFRASTRUCTURE_FAILURE
            assert (
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None
            )  # dead-lettered: not re-dequeued

    asyncio.run(_run())


def test_run_once_terminal_error_dead_letters_at_once(migrated_url: str) -> None:
    # `terminal=True` ESCALATES a normally-retryable category (INFRASTRUCTURE_FAILURE) to an
    # immediate dead-letter on the first attempt despite max_attempts > 1. Escalation is all the
    # flag does since ADR-0483: a non-retryable category dead-letters without it (see
    # test_run_once_non_retryable_category_dead_letters_at_once).
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def terminal_raises(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                raise CategorizedError(
                    "unrecoverable", category=ErrorCategory.INFRASTRUCTURE_FAILURE, terminal=True
                )

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, terminal_raises)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-terminal",
                    max_attempts=3,
                )

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert calls == 1
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.attempt == 1  # terminal: not requeued despite max_attempts=3
            assert final.error_category is ErrorCategory.INFRASTRUCTURE_FAILURE
            assert (
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None
            )  # dead-lettered: not re-dequeued

    asyncio.run(_run())


def test_run_once_non_retryable_category_dead_letters_at_once(migrated_url: str) -> None:
    # The #1631 regression: a permanent failure (a guest-agent RPC the guest denies, classified
    # CONFIGURATION_ERROR) burned all 3 attempts because the worker consulted only `terminal`.
    # The category alone must now end the job on attempt 1, with NO `terminal=True` at the raise
    # site — that opt-in is exactly what every such site kept forgetting (ADR-0483).
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def denied(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                raise CategorizedError(
                    "qemu-guest-agent refused the 'guest-exec' RPC",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                )

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, denied)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-denied",
                    max_attempts=3,
                )

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert calls == 1  # the handler ran ONCE, not DEFAULT_MAX_ATTEMPTS times
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.attempt == 1
            assert final.error_category is ErrorCategory.CONFIGURATION_ERROR
            assert (
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None
            )  # dead-lettered: not re-dequeued
            assert calls == 1

    asyncio.run(_run())


def test_run_once_libvirt_connect_failure_during_install_still_requeues(migrated_url: str) -> None:
    # The regression ADR-0483 had to avoid, driven through the REAL provider seam rather than a
    # hand-picked category: a libvirtd restart mid-install must still self-heal on attempt 2.
    # `_open` used to raise INSTALL_FAILURE, which is non-retryable — making the category
    # load-bearing would have turned every libvirtd blip into a permanently stranded Run.
    def connect_refused() -> object:
        raise libvirt_error(libvirt.VIR_ERR_SYSTEM_ERROR)

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def install_via_provider(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                _open(connect_refused, "for install")  # ty: ignore[invalid-argument-type]
                raise AssertionError("unreachable: _open must raise")

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, install_via_provider)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-libvirt-blip",
                    max_attempts=3,
                )

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert calls == 1
            requeued = await _final_state(migrated_url, job.id)
            assert requeued.state is JobState.QUEUED  # NOT dead-lettered on a transient
            assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is not None
            assert calls == 2  # re-dispatched, so a recovered libvirtd would succeed here

    asyncio.run(_run())


def test_run_once_retryable_category_still_requeues(migrated_url: str) -> None:
    # The other side of the ADR-0483 fence: a retryable category is unaffected — it still requeues
    # and is re-dispatched, so the fix cannot have collapsed every failure into a dead-letter.
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0
            run_id = str(await seed_external_run(pool))
            async with pool.connection() as conn:
                await RUNS.update_state(conn, UUID(run_id), RunState.SUCCEEDED)

            async def transient(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                raise CategorizedError("channel dropped", category=ErrorCategory.TRANSPORT_FAILURE)

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, transient)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    InstallPayload(run_id=run_id),
                    _AUTHORIZING,
                    "dk-transient",
                    max_attempts=3,
                )

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert calls == 1
            requeued = await _final_state(migrated_url, job.id)
            assert requeued.state is JobState.QUEUED  # retryable: another attempt remains
            assert await _run_failure_row(pool, run_id) == (RunState.SUCCEEDED.value, None, None)
            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert calls == 2

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("kind", "run_state", "expected_run_state"),
    [
        (JobKind.BOOT, RunState.CREATED, RunState.FAILED),
        (JobKind.BOOT, RunState.RUNNING, RunState.FAILED),
        (JobKind.INSTALL, RunState.FAILED, RunState.FAILED),
        (JobKind.INSTALL, RunState.CANCELED, RunState.CANCELED),
        (JobKind.INSTALL, RunState.RUNNING, RunState.FAILED),
        (JobKind.INSTALL, RunState.SUCCEEDED, RunState.FAILED),
        (JobKind.BOOT, RunState.SUCCEEDED, RunState.SUCCEEDED),
    ],
)
def test_terminal_run_job_failure_applies_operation_specific_transition(
    migrated_url: str, kind: JobKind, run_state: RunState, expected_run_state: RunState
) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            run_id = str(await seed_external_run(pool))
            async with pool.connection() as conn:
                if run_state is RunState.FAILED:
                    await RUNS.record_terminal_failure(
                        conn,
                        UUID(run_id),
                        ErrorCategory.BUILD_FAILURE,
                        uuid4(),
                        eligible_states=frozenset({RunState.CREATED}),
                    )
                elif run_state is not RunState.CREATED:
                    await RUNS.update_state(conn, UUID(run_id), run_state)
            before = await _run_failure_row(pool, run_id)
            assert before[0] == run_state.value

            async def raises_uncategorized(conn: psycopg.AsyncConnection, job: Job) -> str:
                raise RuntimeError("uncategorized provider failure")

            reg = HandlerRegistry()
            reg.register(kind, raises_uncategorized)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            payload: RunPayload = (
                BootPayload(run_id=run_id)
                if kind is JobKind.BOOT
                else InstallPayload(run_id=run_id)
            )
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    kind,
                    payload,
                    _AUTHORIZING,
                    f"{run_id}:{kind.value}:uncategorized",
                    max_attempts=1,
                )

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)

            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.error_category is ErrorCategory.INFRASTRUCTURE_FAILURE
            expected_failure = (
                (ErrorCategory.INFRASTRUCTURE_FAILURE.value, str(job.id))
                if expected_run_state is not run_state
                else before[1:]
            )
            assert await _run_failure_row(pool, run_id) == (
                expected_run_state.value,
                *expected_failure,
            )

    asyncio.run(_run())


def test_failed_job_persists_redacted_failure_context(
    migrated_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            run_id = uuid4()
            secret_registry = SecretRegistry()
            secret_registry.register("supersecret", scope=None)

            async def always_raises(conn: psycopg.AsyncConnection, job: Job) -> str:
                raise CategorizedError(
                    "saw supersecret build failed",
                    category=ErrorCategory.BUILD_FAILURE,
                    details={"run_id": run_id, "payload": {"not": "safe"}},
                )

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, always_raises)
            worker = await _registered_worker(
                pool,
                reg,
                worker_id="w1",
                secret_registry=secret_registry,
            )
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-context"
                )

            for _ in range(queue.DEFAULT_MAX_ATTEMPTS):
                await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.failure_context == {
                "failure_message": "saw [REDACTED] build failed",
                "failure_detail_run_id": str(run_id),
            }
            records = [record for record in caplog.records if "failed:" in record.getMessage()]
            assert records and records[0].exc_info is not None

    caplog.set_level(logging.WARNING, logger="kdive.jobs.worker")
    asyncio.run(_run())


@pytest.mark.parametrize("ending", ["saved", "not-saved", "not-started"])
def test_worker_leaves_a_job_that_its_handler_ended_or_could_not_start(
    migrated_url: str, ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> Job:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> Finalized:
                if ending == "not-started":
                    raise ClaimLost(job.id)
                if ending == "not-saved":
                    return Finalized(None)
                failed = await queue.fail(
                    conn,
                    job,
                    ErrorCategory.PROVISIONING_FAILURE,
                    incarnation_credential=_INCARNATION_CREDENTIAL,
                    terminal=True,
                )
                return Finalized(failed, RuntimeError("saved by the handler"))

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-finalized"
                )
            written: list[str] = []
            for name in ("complete", "fail"):
                real = getattr(queue, name)

                async def spy(*args: Any, _name: str = name, _real: Any = real, **kw: Any) -> Any:
                    written.append(_name)
                    return await _real(*args, **kw)

                monkeypatch.setattr(queue, name, spy)
            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            assert written == (["fail"] if ending == "saved" else [])
            return await _final_state(migrated_url, job.id)

    final = asyncio.run(_run())
    assert final.state is (JobState.FAILED if ending == "saved" else JobState.RUNNING)


def test_failed_job_maps_insufficient_privilege_to_configuration_error(
    migrated_url: str,
) -> None:
    """A raw ``InsufficientPrivilege`` (#2329) is an operator-fixable grant problem, not an
    infrastructure fault: it must dead-letter as ``CONFIGURATION_ERROR`` with an actionable
    ``failure_context`` rather than retry forever as ``INFRASTRUCTURE_FAILURE``.
    """

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:

            async def raises_insufficient_privilege(conn: psycopg.AsyncConnection, job: Job) -> str:
                # A genuine grant-based denial, not a hand-constructed exception: `kdive_worker`
                # has no direct UPDATE grant on `jobs` (mutation goes through
                # `fail_worker_job`/`complete_worker_job`), the same fence proven in
                # tests/jobs/test_queue.py's old-style-update coverage.
                async with await psycopg.AsyncConnection.connect(migrated_url) as priv_conn:
                    await priv_conn.execute("SET SESSION AUTHORIZATION kdive_worker")
                    await priv_conn.execute(
                        "UPDATE jobs SET state = 'running' WHERE id = %s", (job.id,)
                    )
                raise AssertionError("unreachable: direct UPDATE should have been refused")

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, raises_insufficient_privilege)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-insufficient-privilege",
                )

            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.FAILED
            assert final.error_category is ErrorCategory.CONFIGURATION_ERROR
            assert final.failure_context == {
                "failure_message": "permission denied for table jobs",
                "failure_detail_fix": (
                    "grant the missing privilege named above to the role this worker "
                    "incarnation runs as, then retry"
                ),
            }

    asyncio.run(_run())


def test_invalid_persisted_payload_fails_as_configuration_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                load_payload(job, InstallPayload)
                raise AssertionError("malformed payload should not validate")

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn, conn.transaction():
                cur = await conn.execute(
                    "INSERT INTO jobs "
                    "(kind, payload, state, max_attempts, authorizing, dedup_key) "
                    "VALUES (%s, %s, 'queued', 1, %s, %s) "
                    "RETURNING id",
                    (
                        JobKind.INSTALL,
                        Jsonb({"run_id": "not-a-uuid"}),
                        Jsonb(_AUTHORIZING.model_dump(mode="json")),
                        "dk-invalid-payload",
                    ),
                )
                row = await cur.fetchone()

            assert row is not None
            job_id = row[0]
            await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)

            final = await _final_state(migrated_url, job_id)
            assert final.state is JobState.FAILED
            assert final.error_category is ErrorCategory.CONFIGURATION_ERROR
            message = final.failure_context["failure_message"]
            assert isinstance(message, str)
            assert message.startswith("invalid install payload:")

    asyncio.run(_run())


def test_run_once_reclaims_lapsed_lease(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-lapse"
                )
                # Simulate a dead worker holding a now-lapsed lease.
                await conn.execute(
                    "INSERT INTO worker_incarnations (incarnation, authority_kind, "
                    "authority_binding, fence_protocol, credential_hash) VALUES "
                    "('dead', 'local', '{}'::jsonb, %s, "
                    "sha256(convert_to('dead-worker-credential', 'UTF8')))",
                    (CURRENT_WORKER_FENCE_PROTOCOL,),
                )
                await conn.execute(
                    "UPDATE jobs SET state = 'running', worker_id = 'dead', "
                    "lease_expires_at = now() - interval '1 min' WHERE id = %s",
                    (job.id,),
                )
            processed = await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)  # reclaims and runs it
            assert processed is not None and processed.id == job.id
            assert calls == 1
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.SUCCEEDED
            assert final.attempt == 1  # 0 -> 1 on reclaim (the dead worker never charged it)

    asyncio.run(_run())


def test_heartbeat_renews_live_lease(migrated_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=3, max_size=10) as pool:
            started = asyncio.Event()
            first_heartbeat = asyncio.Event()
            second_heartbeat = asyncio.Event()
            heartbeat_count = 0

            original_heartbeat = queue.heartbeat

            async def observed_heartbeat(
                conn: psycopg.AsyncConnection,
                job_id: UUID,
                *,
                claim_number: int,
                incarnation_credential: SecretStr,
                lease: timedelta = queue.DEFAULT_LEASE,
            ) -> bool:
                nonlocal heartbeat_count
                ok = await original_heartbeat(
                    conn,
                    job_id,
                    claim_number=claim_number,
                    incarnation_credential=incarnation_credential,
                    lease=lease,
                )
                heartbeat_count += 1
                if heartbeat_count == 1:
                    first_heartbeat.set()
                elif heartbeat_count == 2:
                    second_heartbeat.set()
                return ok

            monkeypatch.setattr(queue, "heartbeat", observed_heartbeat)

            async def slow(conn: psycopg.AsyncConnection, job: Job) -> str:
                started.set()
                await asyncio.wait_for(second_heartbeat.wait(), timeout=5)
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, slow)
            worker = await _registered_worker(
                pool,
                reg,
                worker_id="w1",
                config=WorkerConfig(
                    lease=timedelta(seconds=1),
                    heartbeat_interval=timedelta(milliseconds=250),
                ),
            )
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-hb-live"
                )

            task = asyncio.create_task(worker.run_once(DEFAULT_JOB_DISPATCH_LANE))
            await asyncio.wait_for(started.wait(), timeout=5)

            await asyncio.wait_for(first_heartbeat.wait(), timeout=5)
            async with pool.connection() as c:
                cur = await c.execute("SELECT lease_expires_at FROM jobs WHERE id = %s", (job.id,))
                r1 = await cur.fetchone()
            await asyncio.wait_for(second_heartbeat.wait(), timeout=5)
            async with pool.connection() as c:
                cur = await c.execute(
                    "SELECT lease_expires_at, worker_id FROM jobs WHERE id = %s", (job.id,)
                )
                r2 = await cur.fetchone()

            assert r1 is not None and r2 is not None
            assert r2[0] > r1[0]  # the heartbeat advanced the lease mid-run
            assert r2[1] == "w1"  # never reclaimed
            await task
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.SUCCEEDED

    asyncio.run(_run())


def test_heartbeat_error_does_not_crash_dispatch(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=3, max_size=10) as pool:
            heartbeat_attempted = asyncio.Event()

            async def boom(*args: object, **kwargs: object) -> bool:
                heartbeat_attempted.set()
                raise RuntimeError("heartbeat db error")

            monkeypatch.setattr(queue, "heartbeat", boom)

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                await asyncio.wait_for(heartbeat_attempted.wait(), timeout=5)
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(
                pool,
                reg,
                worker_id="w1",
                config=WorkerConfig(
                    lease=timedelta(seconds=1),
                    heartbeat_interval=timedelta(milliseconds=100),
                ),
            )
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-hberr"
                )

            processed = await worker.run_once(
                DEFAULT_JOB_DISPATCH_LANE
            )  # a failing heartbeat must not raise here
            assert processed is not None
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.SUCCEEDED  # finalized despite the bad heartbeat
            records = [
                record for record in caplog.records if "heartbeat for job" in record.getMessage()
            ]
            assert records and records[0].exc_info is not None

    caplog.set_level(logging.WARNING, logger="kdive.jobs.worker")
    asyncio.run(_run())


@pytest.mark.parametrize("heartbeat_error", [False, True])
def test_capture_dispatch_cancels_handler_when_heartbeat_authority_ends(
    monkeypatch: pytest.MonkeyPatch, heartbeat_error: bool
) -> None:
    async def _run() -> None:
        worker = _worker(_unopened_pool(), HandlerRegistry(), worker_id="w1")
        job = Job(
            id=uuid4(),
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            kind=JobKind.CAPTURE_TRAFFIC,
            payload={},
            state=JobState.RUNNING,
            attempt=1,
            max_attempts=3,
            worker_id="w1",
            authorizing=_AUTHORIZING.model_dump(),
            dedup_key="capture-authority",
        )
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def run_handler(*args: object) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        async def heartbeat(*args: object) -> None:
            await started.wait()
            if heartbeat_error:
                raise RuntimeError("heartbeat error")

        async def handler(*args: object) -> None:
            return None

        monkeypatch.setattr(worker, "_invoke_handler", run_handler)
        monkeypatch.setattr(worker, "_heartbeat_loop", heartbeat)
        await asyncio.wait_for(worker._dispatch(job, handler), timeout=1)
        assert cleaned.is_set()

    asyncio.run(_run())


def test_worker_stop_cancels_capture_handler_but_keeps_other_jobs_draining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        worker = _worker(_unopened_pool(), HandlerRegistry(), worker_id="w1")
        stop = asyncio.Event()
        worker._stop_event = stop
        cleaned = asyncio.Event()
        started = asyncio.Event()
        capture = Job(
            id=uuid4(),
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            kind=JobKind.CAPTURE_TRAFFIC,
            payload={},
            state=JobState.RUNNING,
            attempt=1,
            max_attempts=3,
            worker_id="w1",
            authorizing=_AUTHORIZING.model_dump(),
            dedup_key="capture-stop",
        )

        async def run_handler(*args: object) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        async def heartbeat(*args: object) -> None:
            await asyncio.Event().wait()

        async def handler(*args: object) -> None:
            return None

        monkeypatch.setattr(worker, "_invoke_handler", run_handler)
        monkeypatch.setattr(worker, "_heartbeat_loop", heartbeat)
        task = asyncio.create_task(worker._dispatch(capture, handler))
        await started.wait()
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        assert cleaned.is_set()

    asyncio.run(_run())


@pytest.mark.parametrize("authority", ["heartbeat", "stop"])
def test_capture_tied_completion_prioritizes_authority_before_job_finalization(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    async def _run() -> list[str]:
        worker = _worker(_unopened_pool(), HandlerRegistry(), worker_id="w1")
        stop = asyncio.Event()
        worker._stop_event = stop
        rendezvous = asyncio.Event()
        arrivals = 0
        events: list[str] = []
        capture = Job(
            id=uuid4(),
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            kind=JobKind.CAPTURE_TRAFFIC,
            payload={},
            state=JobState.RUNNING,
            attempt=1,
            max_attempts=3,
            worker_id="w1",
            authorizing=_AUTHORIZING.model_dump(),
            dedup_key="capture-tied-authority",
        )

        async def arrive() -> None:
            nonlocal arrivals
            arrivals += 1
            if arrivals == 2:
                rendezvous.set()
            await rendezvous.wait()

        async def invoke(*args: object) -> None:
            await arrive()
            events.append("handler-complete")

        async def heartbeat(*args: object) -> None:
            if authority == "heartbeat":
                await arrive()
            else:
                await asyncio.Event().wait()

        async def finish(*args: object) -> None:
            events.append("queue-complete")

        async def handler(*args: object) -> None:
            return None

        monkeypatch.setattr(worker, "_invoke_handler", invoke)
        monkeypatch.setattr(worker, "_finalize_handler", finish)
        monkeypatch.setattr(worker, "_heartbeat_loop", heartbeat)
        task = asyncio.create_task(worker._dispatch(capture, handler))
        if authority == "stop":
            await asyncio.sleep(0)
            await arrive()
            stop.set()
        await asyncio.wait_for(task, timeout=1)
        return events

    assert asyncio.run(_run()) == ["handler-complete"]


def test_run_once_claims_nothing_while_paused(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls = 0

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal calls
                calls += 1
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-paused"
                )
                await queue.set_queue_paused(conn, True)

            assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None  # paused: no claim
            assert calls == 0
            still_queued = await _final_state(migrated_url, job.id)
            assert still_queued.state is JobState.QUEUED
            assert still_queued.attempt == 0  # never charged a claim while paused

    asyncio.run(_run())


def test_resume_restores_claiming(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(pool, reg, worker_id="w1")
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-resume"
                )
                await queue.set_queue_paused(conn, True)
            assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None  # paused

            async with pool.connection() as conn:
                await queue.set_queue_paused(conn, False)
            processed = await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)  # resume restores claiming
            assert processed is not None and processed.id == job.id
            final = await _final_state(migrated_url, job.id)
            assert final.state is JobState.SUCCEEDED

    asyncio.run(_run())


def test_paused_worker_completes_job_already_in_flight(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=3, max_size=10) as pool:
            started = asyncio.Event()
            may_finish = asyncio.Event()

            async def slow(conn: psycopg.AsyncConnection, job: Job) -> str:
                started.set()
                await asyncio.wait_for(may_finish.wait(), timeout=5)
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, slow)
            worker = await _registered_worker(
                pool,
                reg,
                worker_id="w1",
                config=WorkerConfig(
                    lease=timedelta(seconds=2),
                    heartbeat_interval=timedelta(milliseconds=200),
                ),
            )
            async with pool.connection() as conn:
                in_flight = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-inflight"
                )
                later = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-later"
                )

            task = asyncio.create_task(
                worker.run_once(DEFAULT_JOB_DISPATCH_LANE)
            )  # claims in_flight, blocks in handler
            await asyncio.wait_for(started.wait(), timeout=5)

            # Pause mid-flight, then let the in-flight handler finish.
            async with pool.connection() as conn:
                await queue.set_queue_paused(conn, True)
            may_finish.set()
            processed = await task
            assert processed is not None and processed.id == in_flight.id
            completed = await _final_state(migrated_url, in_flight.id)
            assert completed.state is JobState.SUCCEEDED  # in-flight job completed despite pause

            # The second, still-queued job is not claimed while paused.
            assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None
            assert (await _final_state(migrated_url, later.id)).state is JobState.QUEUED

    asyncio.run(_run())


def test_run_survives_run_once_error(
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            worker = await _registered_worker(
                pool,
                HandlerRegistry(),
                worker_id="w1",
                config=WorkerConfig(
                    accepted_lanes=(DEFAULT_JOB_DISPATCH_LANE,),
                    poll_interval=timedelta(milliseconds=10),
                ),
            )
            stop = asyncio.Event()
            calls = 0

            async def fake_run_once(DEFAULT_JOB_DISPATCH_LANE) -> Job | None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("transient dequeue error")
                stop.set()
                return None

            monkeypatch.setattr(worker, "run_once", fake_run_once)
            with caplog.at_level(logging.WARNING, logger=worker_module.__name__):
                await asyncio.wait_for(worker.run(stop), timeout=2)
            assert calls >= 2  # the loop survived the first iteration's error and ran again
            fixed = [
                record.getMessage()
                for record in caplog.records
                if "claim loop failure" in record.getMessage()
            ]
            assert fixed == ["worker w1 claim loop failure lane=default reason=unexpected"]
            raw = next(
                record
                for record in caplog.records
                if record.getMessage().startswith("run_once failed on lane default")
            )
            assert raw.exc_info is not None

    asyncio.run(_run())


def test_run_stops_while_idle_sleep_is_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        worker = _worker(
            _unopened_pool(),
            HandlerRegistry(),
            worker_id="w1",
            config=WorkerConfig(poll_interval=timedelta(seconds=30)),
        )
        stop = asyncio.Event()
        idle_reached = asyncio.Event()

        async def fake_run_once(DEFAULT_JOB_DISPATCH_LANE) -> Job | None:
            idle_reached.set()
            return None

        monkeypatch.setattr(worker, "run_once", fake_run_once)
        task = asyncio.create_task(worker.run(stop))
        await asyncio.wait_for(idle_reached.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(_run())


def test_run_stops_while_error_sleep_is_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        worker = _worker(
            _unopened_pool(),
            HandlerRegistry(),
            worker_id="w1",
            config=WorkerConfig(poll_interval=timedelta(seconds=30)),
        )
        stop = asyncio.Event()
        error_reached = asyncio.Event()

        async def fake_run_once(DEFAULT_JOB_DISPATCH_LANE) -> Job | None:
            error_reached.set()
            raise RuntimeError("transient dequeue error")

        monkeypatch.setattr(worker, "run_once", fake_run_once)
        task = asyncio.create_task(worker.run(stop))
        await asyncio.wait_for(error_reached.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(_run())


def test_run_once_pauses_dequeue_when_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """A not-ready worker claims no new job and never touches the pool (ADR-0090 §5)."""

    async def _run() -> None:
        async def not_ready() -> bool:
            return False

        worker = _worker(
            _unopened_pool(),  # an unopened pool would raise if dequeue tried to connect
            HandlerRegistry(),
            worker_id="w1",
            config=WorkerConfig(readiness=not_ready),
        )
        assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None

    asyncio.run(_run())


def test_run_once_dequeues_when_ready_again(migrated_url: str) -> None:
    """Recovery: once readiness flips back to ready, the worker resumes claiming."""

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            ready = {"value": False}

            async def readiness() -> bool:
                return ready["value"]

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(
                pool,
                reg,
                worker_id="w1",
                config=WorkerConfig(readiness=readiness),
            )
            async with pool.connection() as conn:
                job = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-notready"
                )
            assert await worker.run_once(DEFAULT_JOB_DISPATCH_LANE) is None  # not ready: no claim
            assert (await _final_state(migrated_url, job.id)).attempt == 0
            ready["value"] = True
            processed = await worker.run_once(DEFAULT_JOB_DISPATCH_LANE)  # recovered: claims
            assert processed is not None and processed.id == job.id

    asyncio.run(_run())


def test_run_once_claims_only_configured_dispatch_lane(migrated_url: str) -> None:
    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            calls: list[str] = []

            async def handler(conn: psycopg.AsyncConnection, job: Job) -> str:
                calls.append(job.dedup_key)
                return "s3://out"

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, handler)
            worker = await _registered_worker(
                pool,
                reg,
                worker_id="w1",
                config=WorkerConfig(accepted_lanes=("provider-b",)),
            )
            async with pool.connection() as conn:
                # `enqueue` derives the lane from the kind (ADR-0550); an arbitrary lane goes
                # on the column directly. The boundary under test is the worker's claim.
                first = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-provider-a"
                )
                second = await queue.enqueue(
                    conn, JobKind.INSTALL, _build_payload(), _AUTHORIZING, "dk-provider-b"
                )
                await conn.execute(
                    "UPDATE jobs SET dispatch_lane = 'provider-a' WHERE id = %s", (first.id,)
                )
                await conn.execute(
                    "UPDATE jobs SET dispatch_lane = 'provider-b' WHERE id = %s", (second.id,)
                )

            # The worker accepts only "provider-b", so that is the lane its loop claims.
            processed = await worker.run_once("provider-b")
            assert processed is not None and processed.id == second.id
            assert calls == ["dk-provider-b"]
            assert (await _final_state(migrated_url, first.id)).state is JobState.QUEUED
            assert (await _final_state(migrated_url, second.id)).state is JobState.SUCCEEDED

    asyncio.run(_run())


def test_background_ticker_keeps_livez_live_across_a_long_blocking_job() -> None:
    """A ticker that advances fake time past stale_after keeps /livez fresh (ADR-0090 §5).

    The heartbeat is bumped by a background ticker, not by the claim loop, so a single
    long-running job can outlast the stale bound without making the worker read not-live.
    """

    async def _run() -> None:
        from kdive.health.heartbeat import Heartbeat

        now = 0.0
        hb = Heartbeat(stale_after=1.0, now=lambda: now)
        stop = asyncio.Event()
        sleeps = 0

        async def fake_sleep_until_stop(_stop: asyncio.Event, interval: float) -> None:
            nonlocal now, sleeps
            sleeps += 1
            now += interval
            if sleeps == 4:
                _stop.set()
            await asyncio.sleep(0)

        await tick_until_stop(
            hb,
            stop,
            0.4,
            sleep_until_stop=fake_sleep_until_stop,
        )

        assert sleeps == 4
        assert now > 1.0
        assert hb.is_live() is True

    asyncio.run(_run())


def test_run_schedules_ticker_concurrent_with_the_claim_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run() drives the heartbeat ticker concurrent with a long job, keeping /livez live.

    Unlike the isolated ticker tests, this drives the real worker.run(stop): a
    run_once that blocks past the stale bound must NOT flip /livez stale (ADR-0090 §5). A
    regression where run() fails to schedule the ticker, or awaits it before the claim loop,
    would deadlock (the fake clock never advances) — so this test fences run()'s concurrency
    wiring, which the isolated ticker tests do not exercise.
    """

    async def _run() -> None:
        stop = asyncio.Event()
        job_can_finish = asyncio.Event()
        now = 0.0
        waits: list[float] = []
        live_during_job: list[bool] = []

        hb = Heartbeat(stale_after=1.5, now=lambda: now)

        async def heartbeat_sleep_until_stop(stop_evt: asyncio.Event, timeout: float) -> None:
            nonlocal now
            waits.append(timeout)
            now += timeout
            if len(waits) == 3:
                # The ticker has ticked across a span longer than stale_after; the worker must
                # still read live, and only now may the long job complete.
                live_during_job.append(hb.is_live())
                job_can_finish.set()
                await stop_evt.wait()
                return
            await asyncio.sleep(0)

        worker = _worker(
            _unopened_pool(),
            HandlerRegistry(),
            worker_id="w1",
            config=WorkerConfig(
                heartbeat=hb,
                heartbeat_tick=timedelta(seconds=1),
                heartbeat_sleep_until_stop=heartbeat_sleep_until_stop,
                poll_interval=timedelta(seconds=30),
            ),
        )

        async def long_run_once(DEFAULT_JOB_DISPATCH_LANE) -> Job | None:
            await job_can_finish.wait()  # a job outlasting stale_after; ticker keeps us live
            stop.set()
            return None

        monkeypatch.setattr(worker, "run_once", long_run_once)
        await asyncio.wait_for(worker.run(stop), timeout=1)
        assert waits == [1.0, 1.0, 1.0]  # the ticker really ran, on the injected clock
        assert live_during_job == [True]  # still live across a job that outlasted stale_after

    asyncio.run(_run())


def test_background_ticker_does_not_tick_after_stop() -> None:
    async def _run() -> None:
        heartbeat = _CountingHeartbeat()
        stop = asyncio.Event()
        task = asyncio.create_task(
            tick_until_stop(
                cast(Heartbeat, heartbeat),
                stop,
                60.0,
                worker_module._sleep_until_stop,
            )
        )
        await asyncio.sleep(0)
        assert heartbeat.ticks == 1

        stop.set()
        await asyncio.wait_for(task, timeout=1.0)
        assert heartbeat.ticks == 1

    asyncio.run(_run())


def test_no_heartbeat_means_no_ticker_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no heartbeat wired the run loop still works (no ticker task is started)."""

    async def _run() -> None:
        worker = _worker(_unopened_pool(), HandlerRegistry(), worker_id="w1")
        stop = asyncio.Event()
        ran = asyncio.Event()

        async def fake_run_once(DEFAULT_JOB_DISPATCH_LANE) -> Job | None:
            ran.set()
            stop.set()
            return None

        monkeypatch.setattr(worker, "run_once", fake_run_once)
        await asyncio.wait_for(worker.run(stop), timeout=1)
        assert ran.is_set()

    asyncio.run(_run())


# --- Group I: time-to-claim + retries (ADR-0191 I) ---


async def _telemetry_worker(
    pool: AsyncConnectionPool,
    registry: HandlerRegistry,
) -> tuple[Worker, InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    tracer = tracer_provider().get_tracer("test")
    telemetry = WorkerTelemetry(tracer=tracer, meter=meter)
    w = await _registered_worker(
        pool, registry, worker_id="w1", config=WorkerConfig(telemetry=telemetry)
    )
    return w, reader


def _retry_points(reader: InMemoryMetricReader) -> list[Any]:
    data = reader.get_metrics_data()
    assert data is not None
    out: list[Any] = []
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == "kdive.job.retries":
                    out.extend(metric.data.data_points)
    return out


def test_non_terminal_handler_error_records_retry(migrated_url: str) -> None:
    """A non-terminal CategorizedError requeues the job and increments the retry counter."""

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:
            attempts = 0

            async def flaky(conn: psycopg.AsyncConnection, job: Job) -> str:
                nonlocal attempts
                attempts += 1
                # Non-terminal: the job is requeued (state → QUEUED).
                raise CategorizedError("transient", category=ErrorCategory.TRANSPORT_FAILURE)

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, flaky)
            worker, reader = await _telemetry_worker(pool, reg)
            async with pool.connection() as conn:
                await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-retry-yes",
                    max_attempts=3,
                )

            await worker.run_once(
                DEFAULT_JOB_DISPATCH_LANE
            )  # first attempt: non-terminal → requeued
            assert attempts == 1

            points = _retry_points(reader)
            assert points, "retry counter not incremented for a non-terminal failure"
            assert points[0].value == 1
            assert points[0].attributes["job_kind"] == "install"

    asyncio.run(_run())


def test_terminal_handler_error_does_not_record_retry(migrated_url: str) -> None:
    """A terminal CategorizedError dead-letters the job; the retry counter stays at zero."""

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=10) as pool:

            async def fatal(conn: psycopg.AsyncConnection, job: Job) -> str:
                raise CategorizedError(
                    "unrecoverable",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    terminal=True,
                )

            reg = HandlerRegistry()
            reg.register(JobKind.INSTALL, fatal)
            worker, reader = await _telemetry_worker(pool, reg)
            async with pool.connection() as conn:
                await queue.enqueue(
                    conn,
                    JobKind.INSTALL,
                    _build_payload(),
                    _AUTHORIZING,
                    "dk-retry-no",
                    max_attempts=3,
                )

            await worker.run_once(
                DEFAULT_JOB_DISPATCH_LANE
            )  # terminal: dead-lettered, no retry counted
            assert _retry_points(reader) == []

    asyncio.run(_run())
