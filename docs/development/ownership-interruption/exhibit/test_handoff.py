"""Disposable #3924 experiment; copy beside the repository tests only for explicit replay."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.artifacts.vmcore_retention import capture_metadata, vmcore_keys
from kdive.db.locks import LockScope, _lock_key
from kdive.db.repositories import ARTIFACTS
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.handlers import systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import Authorizing, CaptureVmcorePayload, SystemPayload, TeardownPayload
from kdive.jobs.worker import Worker, WorkerConfig
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.reconciler.cleanup.artifacts.vmcore_retention import sweep_vmcore_retention
from kdive.reconciler.repairs.systems import repair_orphaned_systems
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.jobs.handlers.test_systems_bootstrap_key import _open_module_attempt
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.lifecycle.test_allocations_tools import _request
from tests.mcp.systems_support import ctx, provider_resolver
from tests.support.worker_fence import register_worker

AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
CONFIG = WorkerConfig(lease=timedelta(seconds=1), heartbeat_interval=timedelta(milliseconds=50))


class Trace:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def add(self, event: str, **facts: Any) -> None:
        with self.lock:
            self.events.append({"order": len(self.events) + 1, "event": event, **facts})

    def show(self, case: str) -> None:
        print(json.dumps({"case": case, "events": self.events}, default=str))


class Barrier:
    def __init__(self, timeout: float = 30) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.timeout = timeout
        self.released_successfully = False

    def hold(self) -> None:
        self.entered.set()
        self.released_successfully = self.release.wait(self.timeout)
        self.require_released()

    def require_released(self) -> None:
        assert self.released_successfully, "effect barrier timed out; no handoff proof"

    async def wait(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 20), "effect never reached"


class RenewalLoss:
    """Interrupt only A's next real heartbeat after the effect has been witnessed."""

    def __init__(self, patch: pytest.MonkeyPatch, trace: Trace) -> None:
        self.interrupt = asyncio.Event()
        self.stopped = asyncio.Event()
        self.live_window = False
        self.holder: str | None = None
        original = queue.heartbeat

        async def heartbeat(conn: Any, job_id: UUID, **kwargs: Any) -> bool:
            if kwargs["incarnation_credential"] == self.credential and self.interrupt.is_set():
                snapshot = await (
                    await conn.execute(
                        "SELECT state,attempt,worker_id,lease_expires_at,clock_timestamp() "
                        "FROM jobs WHERE id=%s",
                        (job_id,),
                    )
                ).fetchone()
                assert snapshot is not None
                state, attempt, holder, deadline, server_time = snapshot
                self.live_window = (
                    state == "running"
                    and attempt == kwargs["attempt"]
                    and holder == self.holder
                    and deadline > server_time
                )
                trace.add(
                    "A renewal interrupted",
                    state=state,
                    attempt=attempt,
                    holder=holder,
                    lease_deadline=deadline,
                    server_time=server_time,
                    remaining_seconds=(deadline - server_time).total_seconds(),
                    live_window=self.live_window,
                )
                self.stopped.set()
                return False
            return await original(conn, job_id, **kwargs)

        self.credential: Any = None
        patch.setattr(queue, "heartbeat", heartbeat)

    async def expire(self, pool: AsyncConnectionPool, job: UUID) -> None:
        self.interrupt.set()
        await asyncio.wait_for(self.stopped.wait(), 10)
        assert self.live_window, "missed live renewal window; no interruption proof"
        async with pool.connection() as conn:
            await conn.execute(
                "SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM "
                "(lease_expires_at-clock_timestamp())))) FROM jobs WHERE id=%s",
                (job,),
            )
            row = await (
                await conn.execute(
                    "SELECT lease_expires_at < clock_timestamp() FROM jobs WHERE id=%s", (job,)
                )
            ).fetchone()
            assert row == (True,), "database clock has not crossed the real lease deadline"


async def workers(
    pool: AsyncConnectionPool, registry: HandlerRegistry
) -> tuple[Worker, Worker, Any, str]:
    identities = [f"exhibit-{uuid4()}" for _ in range(2)]
    async with pool.connection() as conn:
        credentials = [await register_worker(conn, identity) for identity in identities]
    pair = [
        Worker(
            pool,
            registry,
            worker_id=name,
            incarnation_credential=credential,
            secret_registry=SecretRegistry(),
            config=CONFIG,
        )
        for name, credential in zip(identities, credentials, strict=True)
    ]
    return pair[0], pair[1], credentials[0], identities[0]


async def rows(pool: AsyncConnectionPool, system: str, job: UUID, trace: Trace) -> None:
    async with pool.connection() as conn:
        system_row = await (
            await conn.execute(
                "SELECT s.state,a.state,s.domain_name,a.active_started_at IS NOT NULL "
                "FROM systems s JOIN allocations a ON a.id=s.allocation_id WHERE s.id=%s",
                (system,),
            )
        ).fetchone()
        job_row = await (
            await conn.execute(
                "SELECT state,attempt,worker_id,error_category FROM jobs WHERE id=%s", (job,)
            )
        ).fetchone()
        trace.add("independent rows", system=system_row, job=job_row)


class Provisioner:
    """Count effects independently of identities; unique overlays expose double limitations."""

    def __init__(self, trace: Trace, *, boundary: str = "provision") -> None:
        self.trace = trace
        self.boundary = boundary
        self.barrier = Barrier()
        self.creates: list[str] = []
        self.overlays: set[str] = set()
        self.live: set[str] = set()
        self.destroys: list[str] = []

    def provision(self, system_id: UUID, profile: Any, **kwargs: Any) -> str:
        name = f"kdive-{system_id}"
        self.creates.append(name)
        self.live.add(name)
        self.overlays.add(f"{name}.qcow2")
        self.trace.add("provider create", call=len(self.creates), live=sorted(self.live))
        if len(self.creates) == 1:
            self.barrier.hold()
        return name

    def read_resolved_cpu(self, system_id: UUID) -> None:
        return None

    def teardown(self, name: str) -> None:
        self.destroys.append(name)
        call = len(self.destroys)
        self.trace.add("provider teardown entered", call=call, live=sorted(self.live))
        if call == 1 and self.boundary == "before-destroy":
            self.barrier.hold()
        self.live.discard(name)
        self.overlays.discard(f"{name}.qcow2")
        self.trace.add("provider destroyed", call=call, live=sorted(self.live))
        if call == 1 and self.boundary == "after-destroy":
            self.barrier.hold()


def test_duplicate_counter_bites() -> None:
    trace = Trace()
    provider = Provisioner(trace)
    provider.barrier.release.set()
    system = uuid4()
    provider.provision(system, None)
    provider.provision(system, None)
    with pytest.raises(AssertionError, match="duplicate creation"):
        assert len(provider.creates) == 1, "duplicate creation"
    trace.add("known duplicate rejected", creates=len(provider.creates))
    trace.show("negative-control")


def test_expired_barrier_bites() -> None:
    barrier = Barrier(timeout=0)
    with pytest.raises(AssertionError, match="effect barrier timed out"):
        barrier.hold()
    # Worker can swallow the provider exception; the independent driver must still fail.
    with pytest.raises(AssertionError, match="effect barrier timed out"):
        barrier.require_released()
    print(
        json.dumps(
            {"case": "expired-barrier-control", "provider_rejected": True, "driver_rejected": True}
        )
    )


def test_missed_live_window_bites(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        loss = RenewalLoss(monkeypatch, Trace())
        loss.stopped.set()
        unopened = AsyncConnectionPool("postgresql://localhost/unused", open=False)
        with pytest.raises(AssertionError, match="missed live renewal window"):
            await loss.expire(unopened, uuid4())
        print(json.dumps({"case": "missed-live-window-control", "driver_rejected": True}))

    asyncio.run(run())


@pytest.mark.parametrize("interrupt", [False, True])
def test_provision(migrated_url: str, monkeypatch: pytest.MonkeyPatch, interrupt: bool) -> None:
    async def run() -> None:
        trace = Trace()
        provider = Provisioner(trace)
        resolver = provider_resolver(provisioner=provider)
        registry = HandlerRegistry()
        registry.register(
            JobKind.PROVISION,
            # Replayed at its own revision (see README.md), where the handler took no credential.
            lambda conn, job: systems.provision_handler(  # ty: ignore[missing-argument]
                conn, job, resolver=resolver
            ),
        )
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=12) as pool:
            system = await seed_crashed_system(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state='provisioning',domain_name=NULL WHERE id=%s",
                    (system,),
                )
                job = await queue.enqueue(
                    conn,
                    JobKind.PROVISION,
                    SystemPayload(system_id=system),
                    AUTH,
                    f"{system}:provision",
                )
            loss = RenewalLoss(monkeypatch, trace)
            a, b, loss.credential, loss.holder = await workers(pool, registry)
            task = asyncio.create_task(a.run_once(job.dispatch_lane))
            try:
                await provider.barrier.wait()
                await rows(pool, system, job.id, trace)
                if interrupt:
                    await loss.expire(pool, job.id)
                    replacement = await b.run_once(job.dispatch_lane)
                    assert replacement is not None and replacement.attempt == 2
                    trace.add("B returned", attempt=replacement.attempt)
                provider.barrier.release.set()
                await asyncio.wait_for(task, 15)
                provider.barrier.require_released()
                await rows(pool, system, job.id, trace)
                assert len(provider.creates) == (2 if interrupt else 1)
                assert len(provider.live) == 1 and len(provider.overlays) == 1
                trace.add(
                    "provider survivor identities",
                    domains=sorted(provider.live),
                    overlays=sorted(provider.overlays),
                    creates=len(provider.creates),
                )
            finally:
                provider.barrier.release.set()
                await asyncio.gather(task, return_exceptions=True)
        trace.show("provision-handoff" if interrupt else "provision-control")

    asyncio.run(run())


class Retriever:
    def __init__(self, store: Any, trace: Trace, url: str, *, pause: bool, prepaused: bool) -> None:
        self.store, self.trace, self.url = store, trace, url
        self.pause, self.paused = pause, prepaused
        self.barrier = Barrier()
        self.calls: list[UUID] = []
        self.outputs: list[CaptureOutput] = []
        self.first_backend: int | None = None

    def write(self, run: UUID, method: CaptureMethod, execution: UUID) -> CaptureOutput:
        values = []
        for key, sensitivity in zip(
            vmcore_keys("local", run, method, execution),
            (Sensitivity.SENSITIVE, Sensitivity.REDACTED),
            strict=True,
        ):
            value = self.store.create_if_absent(
                ConditionalArtifactWriteRequest(
                    key=key,
                    data=b"disposable-modeled-vmcore",
                    metadata=capture_metadata(execution),
                    sensitivity=sensitivity,
                    retention_class="vmcore",
                )
            )
            assert isinstance(value, StoredArtifact)
            values.append(value)
        output = CaptureOutput(values[0], values[1], "modeled", 26, None)
        self.outputs.append(output)
        self.trace.add(
            "both versions written", execution=execution, versions=[v.version_id for v in values]
        )
        return output

    def capture(
        self, system: UUID, run: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        self.calls.append(execution_id)
        first = len(self.calls) == 1
        if not self.pause:
            output = self.write(run, method, execution_id)
            if first:
                self.barrier.hold()
            return output
        # The model supplies the candidate's lock lifetime; current handler does not.
        with psycopg.connect(self.url) as lock:
            lock.execute("SELECT pg_advisory_xact_lock(%s)", (_lock_key(LockScope.SYSTEM, system),))
            was_paused = self.paused
            self.paused = True
            self.trace.add("modeled pause observed", first=first, was_paused=was_paused)
            if first:
                self.first_backend = lock.info.backend_pid
            output = self.write(run, method, execution_id)
            if first:
                self.barrier.hold()
                if not was_paused:
                    self.trace.add("A restoration failed; guest remains paused")
                    raise RuntimeError("modeled restoration failure")
            self.trace.add("modeled capture return", first=first, remains_paused=self.paused)
            return output


async def wait_for_blocker(pool: AsyncConnectionPool, backend: int, trace: Trace) -> None:
    async with asyncio.timeout(15):
        while True:
            async with pool.connection() as conn:
                result = await (
                    await conn.execute(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE %s = ANY(pg_blocking_pids(pid))",
                        (backend,),
                    )
                ).fetchone()
                if result is not None and result[0] > 0:
                    trace.add("B database lock wait witnessed", blocker=backend)
                    return
                # Yield until an observed predicate, not a guessed effect delay.
                await conn.execute("SELECT pg_sleep(0.01)")


async def capture_rows(pool: AsyncConnectionPool, run: str, store: Any, trace: Trace) -> list[Any]:
    async with pool.connection() as conn:
        executions = await (
            await conn.execute(
                "SELECT job_attempt,state,raw_key,redacted_key,raw_version_id,redacted_version_id "
                "FROM vmcore_capture_executions WHERE run_id=%s ORDER BY job_attempt",
                (run,),
            )
        ).fetchall()
        artifacts = await (
            await conn.execute(
                "SELECT sensitivity,object_key FROM artifacts WHERE owner_id=%s "
                "ORDER BY sensitivity",
                (run,),
            )
        ).fetchall()
    observations = []
    for attempt, state, raw, redacted, *_ in executions:
        heads = [store.head(key) for key in (raw, redacted)]
        history = [store.capture_exact_versions(key, 20) for key in (raw, redacted)]
        assert all(batch.history_complete for batch in history)
        observations.append(
            {
                "attempt": attempt,
                "state": state,
                "heads": [(h.size_bytes, h.metadata) if h else None for h in heads],
                "versions": [[v.version_id for v in batch.targets] for batch in history],
            }
        )
    trace.add("independent capture evidence", executions=observations, artifact_rows=artifacts)
    return executions


@pytest.mark.parametrize("pause,prepaused", [(False, False), (True, False), (True, True)])
def test_capture(
    migrated_url: str,
    minio_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    pause: bool,
    prepaused: bool,
) -> None:
    monkeypatch.setenv("KDIVE_VMCORE_RETENTION_DAYS", "30")

    async def run() -> None:
        trace = Trace()
        retriever = Retriever(minio_store, trace, migrated_url, pause=pause, prepaused=prepaused)
        resolver = provider_resolver(retriever=retriever)
        registry = HandlerRegistry()
        # Replayed at its own revision (see README.md), where the handler took no credential.
        vmcore.register_handlers(  # ty: ignore[missing-argument]
            registry, resolver=resolver, artifact_store=minio_store
        )
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=12) as pool:
            system = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, system, debuginfo_ref=None, build_id=None)
            async with pool.connection() as conn:
                await conn.execute("INSERT INTO vmcore_retention_baseline(mode) VALUES ('fresh')")
                await conn.execute(
                    "UPDATE investigations SET state='open' WHERE id="
                    "(SELECT investigation_id FROM runs WHERE id=%s)",
                    (run_id,),
                )
                job = await queue.enqueue(
                    conn,
                    JobKind.CAPTURE_VMCORE,
                    CaptureVmcorePayload(run_id=run_id, method=CaptureMethod.HOST_DUMP),
                    AUTH,
                    f"{run_id}:capture",
                )
            loss = RenewalLoss(monkeypatch, trace)
            a, b, loss.credential, loss.holder = await workers(pool, registry)
            first = asyncio.create_task(a.run_once(job.dispatch_lane))
            second = None
            try:
                await retriever.barrier.wait()
                await capture_rows(pool, run_id, minio_store, trace)
                await loss.expire(pool, job.id)
                second = asyncio.create_task(b.run_once(job.dispatch_lane))
                if pause:
                    assert retriever.first_backend is not None
                    await wait_for_blocker(pool, retriever.first_backend, trace)
                    retriever.barrier.release.set()
                await asyncio.wait_for(second, 15)
                trace.add("B returned")
                retriever.barrier.release.set()
                await asyncio.wait_for(first, 15)
                retriever.barrier.require_released()
                before = await capture_rows(pool, run_id, minio_store, trace)
                assert [(r[0], r[1]) for r in before] == [(1, "capturing"), (2, "published")]
                assert len(retriever.calls) == 2
                async with pool.connection() as conn:
                    reclaimed = await sweep_vmcore_retention(conn, minio_store, 30)
                trace.add("reconciler retention sweep", retired=reclaimed)
                after = await capture_rows(pool, run_id, minio_store, trace)
                assert [(r[0], r[1]) for r in after] == [(1, "retired"), (2, "published")]
                for attempt, _, raw, redacted, *_ in after:
                    for key in (raw, redacted):
                        head = minio_store.head(key)
                        assert head is not None
                        if attempt == 1:
                            assert (
                                head.size_bytes == 0 and head.metadata["vmcore-kind"] == "tombstone"
                            )
                            assert len(minio_store.capture_exact_versions(key, 20).targets) == 1
                        else:
                            assert head.size_bytes > 0
                            fetched = minio_store.get_artifact(
                                key, head.etag, version_id=head.version_id
                            )
                            assert fetched.data == b"disposable-modeled-vmcore"
                await rows(pool, system, job.id, trace)
            finally:
                retriever.barrier.release.set()
                await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        trace.show(f"capture-pause={pause}-prepaused={prepaused}")

    asyncio.run(run())


async def observe_protected(
    pool: AsyncConnectionPool,
    obligation: Any,
    stored: StoredArtifact,
    store: Any,
    trace: Trace,
    *,
    expected_open: bool,
) -> None:
    async with pool.connection() as conn:
        protected = await (
            await conn.execute(
                "SELECT mutation_discharged_at IS NULL "
                "FROM remote_module_attempt_obligations "
                "WHERE system_id=%s AND run_id=%s AND operation_nonce=%s",
                (obligation.system_id, obligation.run_id, obligation.operation_nonce),
            )
        ).fetchone()
        assert protected == (expected_open,)
        protected_artifact = await (
            await conn.execute(
                "SELECT count(*) FROM artifacts WHERE owner_id=%s", (obligation.run_id,)
            )
        ).fetchone()
        assert protected_artifact == (1,)
        head = store.head(stored.key)
        assert head is not None and head.version_id == stored.version_id
        trace.add(
            "obligation and unrelated run artifact",
            protected=protected,
            artifacts=protected_artifact,
            version=head.version_id,
        )


@pytest.mark.parametrize("boundary", ["before-destroy", "after-destroy"])
def test_teardown(
    migrated_url: str, minio_store: Any, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    async def run() -> None:
        trace = Trace()
        provider = Provisioner(trace, boundary=boundary)
        resolver = provider_resolver(provisioner=provider)
        registry = HandlerRegistry()
        registry.register(
            JobKind.TEARDOWN,
            lambda conn, job: systems.teardown_handler(  # ty: ignore[missing-argument]
                conn, job, resolver=resolver, artifact_store=minio_store
            ),
        )
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=12) as pool:
            system = await seed_crashed_system(pool)
            provider.live.add("kdive-x")
            obligation = await _open_module_attempt(pool, UUID(system))
            key = f"local/runs/{obligation.run_id}/protected-exhibit"
            stored = minio_store.create_if_absent(
                ConditionalArtifactWriteRequest(
                    key=key,
                    data=b"protected",
                    metadata={},
                    sensitivity=Sensitivity.SENSITIVE,
                    retention_class="vmcore",
                )
            )
            assert isinstance(stored, StoredArtifact)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE resources SET capabilities=jsonb_set(capabilities, "
                    "'{concurrent_allocation_cap}', '1')"
                )
                allocation = await (
                    await conn.execute("SELECT allocation_id FROM systems WHERE id=%s", (system,))
                ).fetchone()
                assert allocation is not None
                job = await queue.enqueue(
                    conn,
                    JobKind.TEARDOWN,
                    TeardownPayload(system_id=system),
                    AUTH,
                    f"{system}:teardown",
                )
                await ARTIFACTS.insert(
                    conn,
                    register_artifact_row(stored, owner_kind="runs", owner_id=obligation.run_id),
                )
            # Seed funding/quota using the existing ordinary admission fixture, without
            # inserting another occupying allocation or changing this resource's cap.
            from tests.mcp.lifecycle.test_allocations_tools import _register

            await _register(pool, cap=1)
            loss = RenewalLoss(monkeypatch, trace)
            a, b, loss.credential, loss.holder = await workers(pool, registry)
            first = asyncio.create_task(a.run_once(job.dispatch_lane))
            try:
                await provider.barrier.wait()
                await rows(pool, system, job.id, trace)
                await observe_protected(
                    pool, obligation, stored, minio_store, trace, expected_open=True
                )
                released = await release_allocation(pool, ctx(), str(allocation[0]))
                competing = await _request(pool, ctx())
                assert released.status == "released" and competing.status == "granted"
                trace.add(
                    "release and competing admission",
                    release=released.status,
                    competitor=competing.status,
                    category=competing.error_category,
                )
                await loss.expire(pool, job.id)
                replacement = await b.run_once(job.dispatch_lane)
                trace.add("B returned", attempt=replacement.attempt if replacement else None)
                await observe_protected(
                    pool, obligation, stored, minio_store, trace, expected_open=False
                )
                provider.barrier.release.set()
                await asyncio.wait_for(first, 15)
                provider.barrier.require_released()
                await observe_protected(
                    pool, obligation, stored, minio_store, trace, expected_open=False
                )
                async with pool.connection() as conn:
                    repaired = await repair_orphaned_systems(conn)
                trace.add("reconciler orphan repair", count=repaired)
                await rows(pool, system, job.id, trace)
                assert len(provider.destroys) == 2 and not provider.live
            finally:
                provider.barrier.release.set()
                await asyncio.gather(first, return_exceptions=True)
        trace.show(f"teardown-{boundary}")

    asyncio.run(run())


def test_authority_held_comparison(migrated_url: str) -> None:
    from tests.mcp.lifecycle.test_allocations_tools import _request_by_id
    from tests.services.systems.test_teardown_recycle_policy import _provision_preactivation_system

    async def run() -> None:
        trace = Trace()
        async with AsyncConnectionPool(migrated_url, min_size=2, max_size=12) as pool:
            job_id = await _provision_preactivation_system(pool)
            async with pool.connection() as conn:
                payload = await (
                    await conn.execute(
                        "SELECT payload->>'system_id' FROM jobs WHERE id=%s", (job_id,)
                    )
                ).fetchone()
                assert payload is not None and payload[0] is not None
                system = payload[0]
                target = await (
                    await conn.execute(
                        "SELECT s.allocation_id,a.resource_id FROM systems s "
                        "JOIN allocations a ON a.id=s.allocation_id WHERE s.id=%s",
                        (system,),
                    )
                ).fetchone()
                assert target is not None
                await conn.execute(
                    "UPDATE resources SET capabilities=jsonb_set(capabilities, "
                    "'{concurrent_allocation_cap}', '1') WHERE id=%s",
                    (target[1],),
                )
            released = await release_allocation(pool, ctx(), str(target[0]))
            competing = await _request_by_id(pool, ctx(), str(target[1]))
            trace.add(
                "authority-held release and same-slot admission",
                release=released.status,
                detail=released.data,
                competitor=competing.status,
                category=competing.error_category,
                reason=competing.data.get("reason"),
                cap=competing.data.get("cap"),
                in_use=competing.data.get("in_use"),
            )
            assert released.data.get("reason") == "authority_system_preactivation_mutation_fenced"
            assert competing.data.get("reason") == "at_capacity"
            assert competing.data.get("cap") == "1" and competing.data.get("in_use") == "1"
            async with pool.connection() as conn:
                owner = await (
                    await conn.execute(
                        "SELECT s.state,a.state,o.state FROM systems s "
                        "JOIN allocations a ON a.id=s.allocation_id "
                        "JOIN authority_system_ownership o ON o.system_id=s.id WHERE s.id=%s",
                        (system,),
                    )
                ).fetchone()
                trace.add("independent authority rows", owner=owner)
        trace.show("authority-held-control")

    asyncio.run(run())
