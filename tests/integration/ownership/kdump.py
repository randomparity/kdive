"""Admitted synthetic kdump, distinct from a refused request or a real guest dump."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from datetime import timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.worker import Worker, WorkerConfig
from kdive.mcp.tools.lifecycle.vmcore.handlers import VmcoreHandlers
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject._common import fake_core
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.faulting.engine import FaultPlane
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.integration.conftest import request_context
from tests.integration.ownership.evidence import require_object
from tests.integration.ownership.faults import _expected_decision
from tests.integration.ownership.resources import Bucket, seed_system
from tests.integration.ownership.retries import Probe
from tests.mcp._seed import seed_run_on_system
from tests.support.effects import save_seen_crash
from tests.support.worker_fence import register_worker


async def target(pool: AsyncConnectionPool, *, fault: bool) -> tuple[UUID, UUID]:
    system = await seed_system(pool)
    run = UUID(await seed_run_on_system(pool, str(system), debuginfo_ref=None, build_id=None))
    caps = {
        "seed": 73,
        "fault_rate": {"retrieve": float(fault)},
        "max_latency_s": {"retrieve": 3.0},
    }
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE resources SET capabilities=capabilities || %s WHERE name='ownership'",
            (Jsonb(caps),),
        )
        await conn.execute(
            "UPDATE investigations SET state='open' WHERE id=(SELECT investigation_id "
            "FROM runs WHERE id=%s)",
            (run,),
        )
        await conn.execute("UPDATE runs SET target_kind='fault-inject' WHERE id=%s", (run,))
        await save_seen_crash(conn, system)
    return system, run


async def execute(
    pool: AsyncConnectionPool,
    resolver: ProviderResolver,
    probe: Probe,
    system: UUID,
    run: UUID,
    job: UUID,
    *,
    fault: bool,
) -> None:
    worker_id = f"kdump-{uuid4()}"
    async with pool.connection() as conn:
        credential = await register_worker(conn, worker_id)
        initial = await (
            await conn.execute(
                "SELECT max_attempts,attempt,state,dispatch_lane FROM jobs WHERE id=%s", (job,)
            )
        ).fetchone()
    assert initial and initial[1:3] == (0, "queued")
    budget = initial[0]
    assert budget == queue.DEFAULT_MAX_ATTEMPTS and budget > 1, (
        "ordinary capture retry budget changed"
    )
    registry, secrets = HandlerRegistry(), SecretRegistry()
    live: list[tuple[object, ...]] = []

    async def capture(conn, claimed):
        row = await (
            await conn.execute(
                "SELECT id,worker_id,attempt,lease_expires_at>clock_timestamp() "
                "FROM jobs WHERE id=%s",
                (job,),
            )
        ).fetchone()
        assert row
        live.append(row)
        return await vmcore.capture_handler(
            conn,
            claimed,
            resolver=resolver,
            artifact_store=probe.store,
            secret_registry=secrets,
            incarnation_credential=credential,
        )

    registry.register(JobKind.CAPTURE_VMCORE, capture)
    worker = Worker(
        pool,
        registry,
        worker_id=worker_id,
        incarnation_credential=credential,
        secret_registry=secrets,
        config=WorkerConfig(
            lease=timedelta(seconds=10), heartbeat_interval=timedelta(milliseconds=100)
        ),
    )
    for attempt in range(1, (budget if fault else 1) + 1):
        async with asyncio.timeout(15):
            claimed = await worker.run_once(initial[3])
        assert claimed and (claimed.id, claimed.attempt) == (job, attempt)
        assert live[-1] == (job, worker_id, attempt, True)
        await verify_attempt(pool, probe, system, job, attempt, budget, fault=fault)
    assert len(probe.draws) == len(live) == (budget if fault else 1)
    async with pool.connection() as conn:
        jobs = await (
            await conn.execute(
                "SELECT id FROM jobs WHERE kind='capture_vmcore' AND payload->>'run_id'=%s",
                (str(run),),
            )
        ).fetchall()
        executions = await (
            await conn.execute(
                "SELECT job_id,job_attempt,method,state,raw_version_id,"
                "redacted_version_id FROM vmcore_capture_executions "
                "WHERE run_id=%s ORDER BY job_attempt",
                (run,),
            )
        ).fetchall()
    assert jobs == [(job,)], "execution attempts must not be counted as new admissions"
    if fault:
        assert executions == [
            (job, ordinal, "kdump", "capturing", None, None) for ordinal in range(1, budget + 1)
        ]
    else:
        await published_pair(pool, probe, run, job)


async def verify_attempt(
    pool: AsyncConnectionPool,
    probe: Probe,
    system: UUID,
    job: UUID,
    attempt: int,
    budget: int,
    *,
    fault: bool,
) -> None:
    expected = _expected_decision(
        system, FaultPlane.RETRIEVE, attempt=attempt, fault=fault, latency_s=3.0
    )
    assert probe.draws[-1] == (system, FaultPlane.RETRIEVE, attempt, 73, expected)
    expected_invocation = ProviderInvocation(
        identity=job, attempt=attempt, claim_number=attempt, origin="queued"
    )
    assert all(actual == expected_invocation for _, actual in probe.bindings[-5:])
    assert probe.slept[-1] == (expected_invocation, expected.latency_s)
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT attempt,state,error_category,result_ref FROM jobs WHERE id=%s", (job,)
            )
        ).fetchone()
    if fault:
        assert expected.category is not None
        assert row == (
            attempt,
            "failed" if attempt == budget else "queued",
            expected.category.value if attempt == budget else None,
            None,
        ), row
        assert probe.errors == [ErrorCategory.INFRASTRUCTURE_FAILURE] * attempt
        assert probe.delegates.calls == [] and probe.store.list_prefix("") == []
    else:
        assert row and row[:3] == (1, "succeeded", None)


async def published_pair(pool: AsyncConnectionPool, probe: Probe, run: UUID, job: UUID) -> None:
    assert len(probe.delegates.calls) == len(probe.delegates.results) == 1
    operation, arguments = probe.delegates.calls[0]
    assert operation == "capture" and arguments[1:3] == (run, CaptureMethod.KDUMP)
    output = probe.delegates.results[0]
    system = arguments[0]
    assert isinstance(output, CaptureOutput) and isinstance(system, UUID)
    async with pool.connection() as conn:
        execution = await (
            await conn.execute(
                "SELECT id,job_id,job_attempt,method,state,raw_key,"
                "redacted_key,raw_version_id,redacted_version_id FROM vmcore_capture_executions "
                "WHERE run_id=%s",
                (run,),
            )
        ).fetchone()
        catalog = await (
            await conn.execute(
                "SELECT id,object_key,etag,sensitivity FROM artifacts "
                "WHERE owner_kind='runs' AND owner_id=%s",
                (run,),
            )
        ).fetchall()
        result = await (
            await conn.execute("SELECT result_ref FROM jobs WHERE id=%s", (job,))
        ).fetchone()
    assert execution and execution[1:5] == (job, 1, "kdump", "published")
    keys = vmcore_keys("fault-inject", run, CaptureMethod.KDUMP, execution[0])
    assert execution[5:7] == keys and execution[7:] == (
        output.raw.version_id,
        output.redacted.version_id,
    )
    assert arguments[3] == execution[0]
    assert set(probe.store.list_prefix("")) == set(keys)
    for stored, sensitivity in zip(
        (output.raw, output.redacted), (Sensitivity.SENSITIVE, Sensitivity.REDACTED), strict=True
    ):
        assert stored.sensitivity == sensitivity
        require_object(probe.store, stored, fake_core(system, 0))
        head = probe.store.head(stored.key)
        assert head and head.metadata["vmcore-execution"] == str(execution[0])
        assert head.metadata["vmcore-kind"] == "capture"
    assert {(row[1], row[2], row[3]) for row in catalog} == {
        (output.raw.key, output.raw.etag, Sensitivity.SENSITIVE),
        (output.redacted.key, output.redacted.etag, Sensitivity.REDACTED),
    }
    assert result == (str(next(row[0] for row in catalog if row[1] == output.redacted.key)),)


def admitted(url: str, bucket: Bucket, *, fault: bool) -> None:
    store = bucket.open()
    resolver = ProviderResolver(
        {
            ResourceKind.FAULT_INJECT: build_runtime(
                store=store, invocation=ProviderInvocation.synchronous()
            )
        }
    )
    probe = Probe("capture", store, controlled=False)

    async def drive() -> None:
        async with AsyncConnectionPool(url, min_size=2, max_size=6, open=False) as pool:
            system, run = await target(pool, fault=fault)
            response = await VmcoreHandlers(resolver, SecretRegistry()).fetch_vmcore(
                pool, request_context(), run_id=str(run), method=CaptureMethod.KDUMP
            )
            assert response.status == "queued", (response.error_category, response.data)
            assert not probe.draws and not probe.delegates.calls and not probe.errors
            assert store.list_prefix("") == []
            await execute(pool, resolver, probe, system, run, UUID(response.object_id), fault=fault)

    with ExitStack() as stack:
        probe.watch(stack)
        asyncio.run(drive())


def refused(url: str, bucket: Bucket, reason: str) -> None:
    store = bucket.open()
    resolver = ProviderResolver(
        {
            ResourceKind.FAULT_INJECT: build_runtime(
                store=store, invocation=ProviderInvocation.synchronous()
            )
        }
    )
    probe = Probe("capture", store, controlled=False)

    async def drive() -> None:
        async with AsyncConnectionPool(url, min_size=2, max_size=6, open=False) as pool:
            system, run = await target(pool, fault=True)
            ctx = request_context(projects=("other",)) if reason == "project" else request_context()
            if reason == "state":
                async with pool.connection() as conn:
                    await conn.execute("UPDATE systems SET state='ready' WHERE id=%s", (system,))
            response = await VmcoreHandlers(resolver, SecretRegistry()).fetch_vmcore(
                pool, ctx, run_id=str(run), method=CaptureMethod.KDUMP
            )
            category = (
                ErrorCategory.NOT_FOUND
                if reason == "project"
                else ErrorCategory.CONFIGURATION_ERROR
            )
            assert response.status == "error" and response.error_category == category, (
                response.status,
                response.error_category,
                response.data,
            )
            async with pool.connection() as conn:
                jobs = await (
                    await conn.execute(
                        "SELECT id FROM jobs WHERE payload->>'run_id'=%s", (str(run),)
                    )
                ).fetchall()
                executions = await (
                    await conn.execute(
                        "SELECT id FROM vmcore_capture_executions WHERE run_id=%s", (run,)
                    )
                ).fetchall()
            assert not jobs and not executions
            assert not probe.draws and not probe.delegates.calls and not probe.errors
            assert store.list_prefix("") == []

    with ExitStack() as stack:
        probe.watch(stack)
        asyncio.run(drive())
