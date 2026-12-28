"""Run actual workers with fixture-owned effects and explicit interruption points."""

import asyncio
import multiprocessing as mp
import signal
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from multiprocessing.managers import SyncManager
from queue import Empty
from typing import Any
from unittest.mock import patch
from uuid import UUID

import psycopg
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import StoredArtifact
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.handlers import systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.worker import Worker, WorkerConfig
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.integration.ownership.resources import Bucket
from tests.support.worker_fence import incarnation_credential, register_worker

SPAWN = mp.get_context("spawn")
CONFIG = WorkerConfig(lease=timedelta(seconds=2), heartbeat_interval=timedelta(milliseconds=100))


@dataclass(frozen=True)
class Actor:
    job: UUID
    worker: str
    attempt: int


@dataclass(frozen=True)
class Effect:
    operation: str
    actor: Actor
    owner: tuple[str, int, bool]
    system: UUID | None
    duty: bool
    target: str
    pair: tuple[StoredArtifact, ...] = ()


@dataclass
class Shared:
    """Proxies live in the manager, outside both worker processes."""

    domains: Any
    history: Any
    receipts: Any
    reached: Any
    stopped: Any  # one item: the lease deadline that the last renewal set
    resume: Any

    @classmethod
    def create(cls, manager: SyncManager) -> Shared:
        return cls(
            manager.dict(),
            manager.list(),
            manager.list(),
            manager.Event(),
            manager.Queue(),
            manager.Event(),
        )


@dataclass
class Attempt:
    url: str = field(repr=False)
    bucket: Bucket
    actor: Actor
    lane: str
    shared: Shared
    point: str | None

    def hold(self, point: str) -> None:
        if self.point != point:
            return
        self.shared.receipts.append(("held", point))
        self.shared.reached.set()
        assert self.shared.resume.wait(90), f"unreleased {point} barrier"
        self.shared.receipts.append(("resumed", point))

    def observe(
        self,
        operation: str,
        system: UUID | None,
        target: str,
        pair: tuple[StoredArtifact, ...] = (),
    ) -> None:
        with psycopg.connect(self.url) as conn:
            row = conn.execute(
                "SELECT worker_id,attempt,state='running' AND lease_expires_at>clock_timestamp(),"
                "EXISTS(SELECT 1 FROM remote_module_attempt_obligations WHERE system_id=%s "
                "AND mutation_discharged_at IS NULL) FROM jobs WHERE id=%s",
                (system, self.actor.job),
            ).fetchone()
        assert row
        worker, attempt, live, duty = row
        self.shared.history.append(
            Effect(operation, self.actor, (worker, attempt, live), system, duty, target, pair)
        )


class Inventory(FaultInjectInventory):
    def __init__(self, run: Attempt) -> None:
        super().__init__()
        self._domains = run.shared.domains
        self.run = run

    def record(self, system_id: UUID, domain_name: str) -> None:
        self.run.observe("create", system_id, domain_name)
        super().record(system_id, domain_name)

    def forget(self, domain_name: str) -> None:
        self.run.observe("destroy", self.system_id_of(domain_name), domain_name)
        super().forget(domain_name)


async def dispatch(run: Attempt) -> None:
    store = run.bucket.open()
    resolver = ProviderResolver(
        {
            ResourceKind.FAULT_INJECT: build_runtime(
                store=store, inventory=Inventory(run), invocation=ProviderInvocation.synchronous()
            )
        }
    )
    registry, secrets = HandlerRegistry(), SecretRegistry()
    credential = incarnation_credential(run.actor.worker)
    registry.register(
        JobKind.PROVISION,
        lambda conn, job: systems.provision_handler(
            conn, job, resolver=resolver, secret_registry=secrets, credential=credential
        ),
    )
    registry.register(
        JobKind.TEARDOWN,
        lambda conn, job: systems.teardown_handler(
            conn,
            job,
            resolver=resolver,
            artifact_store=store,
            secret_registry=secrets,
            credential=credential,
        ),
    )
    vmcore.register_handlers(registry, resolver=resolver, artifact_store=store)
    async with AsyncConnectionPool(run.url, min_size=2, max_size=6, open=False) as pool:
        async with pool.connection() as conn:
            await register_worker(conn, run.actor.worker)
        worker = Worker(
            pool,
            registry,
            worker_id=run.actor.worker,
            incarnation_credential=credential,
            secret_registry=secrets,
            config=CONFIG,
        )
        claimed = await worker.run_once(run.lane)
        assert claimed and (claimed.id, claimed.worker_id, claimed.attempt) == (
            run.actor.job,
            run.actor.worker,
            run.actor.attempt,
        )


def run_worker(run: Attempt) -> None:
    """Only this child has its heartbeat, capture and acknowledgement instrumented."""
    capture = FaultInjectRetrieve.capture
    heartbeat = queue.heartbeat
    complete = queue.complete

    def observe_capture(
        provider: FaultInjectRetrieve,
        system: UUID,
        run_id: UUID,
        method: CaptureMethod,
        *,
        execution_id: UUID,
    ) -> CaptureOutput:
        output = capture(provider, system, run_id, method, execution_id=execution_id)
        run.observe("capture", system, str(execution_id), (output.raw, output.redacted))
        run.hold("after-write")
        return output

    async def renew(conn: Any, job: UUID, **kwargs: Any) -> bool:
        if run.point and run.shared.reached.is_set():
            # Renew once more: the claim is live at this deadline however slow the host is.
            async with conn.transaction():
                assert await heartbeat(conn, job, **kwargs), "claim lost before renewals stopped"
                cursor = await conn.execute("SELECT lease_expires_at FROM jobs WHERE id=%s", (job,))
                row = await cursor.fetchone()
            assert row
            run.shared.receipts.append(("stopped", job, kwargs["claim_number"]))
            run.shared.stopped.put(row[0])
            return False
        return await heartbeat(conn, job, **kwargs)

    async def acknowledge(conn: Any, job: UUID, result: str | None, **kwargs: Any) -> Any:
        settled = await complete(conn, job, result, **kwargs)
        run.shared.receipts.append(("ack", run.actor, settled is not None))
        return settled

    with (
        patch.object(FaultInjectRetrieve, "capture", observe_capture),
        patch.object(queue, "heartbeat", renew),
        patch.object(queue, "complete", acknowledge),
    ):
        asyncio.run(dispatch(run))


@contextmanager
def running(run: Attempt) -> Generator[Any]:
    child = SPAWN.Process(target=run_worker, args=(run,))
    child.start()
    try:
        yield child
    finally:
        if child.is_alive():
            child.kill()
        child.join(10)
        assert not child.is_alive(), "failed to reap worker"
        child.close()


def finish(child: Any, *, kill: bool = False) -> None:
    if kill:
        child.kill()
    child.join(35)
    assert child.exitcode == (-signal.SIGKILL if kill else 0), "worker missing or failed"


def lease(run: Attempt, *, expire: datetime) -> None:
    """Wait out the published deadline of exactly the running attempt."""
    with psycopg.connect(run.url) as conn:
        conn.execute(
            "SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM (%s-clock_timestamp()))))",
            (expire,),
        )
        row = conn.execute(
            "SELECT state,worker_id,attempt,lease_expires_at,clock_timestamp() "
            "FROM jobs WHERE id=%s",
            (run.actor.job,),
        ).fetchone()
    assert row and row[:3] == ("running", run.actor.worker, run.actor.attempt)
    deadline, now = row[3:]
    assert expire == deadline and deadline <= now, "same claim did not expire"


def stopped_lease(run: Attempt, *, timeout: float) -> datetime:
    """Take the deadline that the worker published when its renewals stopped."""
    try:
        return run.shared.stopped.get(timeout=timeout)
    except Empty:
        raise AssertionError("renewal did not stop") from None


def interrupt(run: Attempt) -> datetime:
    assert run.shared.reached.wait(35), f"missed {run.point} barrier"
    deadline = stopped_lease(run, timeout=10)
    assert list(run.shared.receipts) == [("held", run.point), ("stopped", run.actor.job, 1)]
    return deadline
