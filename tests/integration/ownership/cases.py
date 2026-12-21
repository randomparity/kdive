"""Drive the handoffs with a live queue and committed observations."""

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.db.remote_module_attempt_obligations import (
    ModuleAttempt,
    RemoteModuleAttemptObligationRepository,
)
from kdive.db.repositories import ARTIFACTS, BUDGETS, QUOTAS
from kdive.domain.accounting.records import Budget, Quota
from kdive.domain.capacity.state import RunState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, CaptureVmcorePayload, SystemPayload, TeardownPayload
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import AllocationRequestPayload, ResourceById
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.mcp.tools.lifecycle.allocations.request import request_allocation
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.reconciler.cleanup.artifacts.vmcore_retention import sweep_vmcore_retention
from kdive.reconciler.repairs.systems import repair_orphaned_systems
from kdive.security.authz.rbac import Role
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool, request_context
from tests.integration.ownership.evidence import (
    Outcome,
    ProtectedRun,
    captures,
    protected,
    require_held,
    require_stop,
    settlement,
)
from tests.integration.ownership.resources import Bucket, seed_preactivation, seed_system
from tests.integration.ownership.workers import (
    SPAWN,
    Actor,
    Attempt,
    Shared,
    finish,
    interrupt,
    lease,
    running,
)
from tests.mcp._seed import seed_run_on_system
from tests.reconciler.conftest import seed_run

AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
OPERATIONS = {
    "provision": "create",
    "before-create": "create",
    "after-create": "create",
    "before-ack": "create",
    "capture": "capture",
    "after-write": "capture",
    "teardown": "destroy",
    "before-destroy": "destroy",
    "after-destroy": "destroy",
}


async def competing(pool: AsyncConnectionPool, resource: UUID) -> ToolResponse:
    now = datetime.now(UTC)
    project = "competitor"
    async with pool.connection() as conn:
        await BUDGETS.upsert(
            conn, Budget(project=project, limit_kcu=Decimal(1000000), updated_at=now)
        )
        await QUOTAS.upsert(
            conn,
            Quota(
                project=project,
                max_concurrent_allocations=5,
                max_concurrent_systems=5,
                updated_at=now,
            ),
        )
    response = await request_allocation(
        pool,
        request_context(principal="other", projects=(project,)),
        project=project,
        request=AllocationRequestPayload(
            vcpus=1,
            memory_gb=0,
            disk_gb=10,
            resource=ResourceById(mode="id", resource_id=str(resource)),
        ),
    )
    async with pool.connection() as conn:
        allocations = await (
            await conn.execute(
                "SELECT id,resource_id,state FROM allocations WHERE project=%s",
                (project,),
            )
        ).fetchall()
    if response.status == "granted":
        assert response.data["project"] == project
        assert response.data["resource_id"] == str(resource)
        assert allocations == [(UUID(response.object_id), resource, "granted")], (
            "competitor grant mismatch"
        )
    else:
        assert response.object_id == str(resource), "competitor denied on wrong Resource"
        assert not allocations, "competitor gained capacity despite denial"
    return response


async def capacity(
    pool: AsyncConnectionPool, system: UUID, *, release: bool = False
) -> ToolResponse:
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT a.id,a.resource_id FROM allocations a JOIN systems s ON "
                "a.id=s.allocation_id WHERE s.id=%s",
                (system,),
            )
        ).fetchone()
    assert row
    if release:
        result = await release_allocation(pool, request_context(), str(row[0]))
        assert result.status == "released", result.data
    return await competing(pool, row[1])


@dataclass
class Case:
    pool: AsyncConnectionPool
    store: ObjectStore
    run: Attempt
    operation: str
    system: UUID
    capture_run: UUID | None = None
    protected_run: ProtectedRun | None = None
    published_while_held: str | None = None

    async def held(self) -> None:
        point = self.run.point
        shared = self.run.shared
        exists = point not in ("before-create", "after-destroy")
        domain = domain_name(self.system)
        assert dict(shared.domains) == ({domain: self.system} if exists else {})
        async with self.pool.connection() as conn:
            state = await (
                await conn.execute(
                    "SELECT s.state,a.state,s.domain_name FROM systems s JOIN allocations a "
                    "ON a.id=s.allocation_id WHERE s.id=%s",
                    (self.system,),
                )
            ).fetchone()
        expected = {"create": "provisioning", "capture": "crashed", "destroy": "tearing_down"}[
            self.operation
        ]
        if point == "before-ack":
            expected = "ready"
        assert state == (expected, "granted", None if expected == "provisioning" else domain)
        assert len(shared.history) == int(point not in ("before-create", "before-destroy"))
        if self.capture_run:
            await captures(
                self.pool, self.store, self.capture_run, tuple(shared.history), states=["capturing"]
            )
        if self.protected_run:
            await protected(self.pool, self.store, self.protected_run, pending=True)
            require_held(await capacity(self.pool, self.system))

    async def final(self, outcome: Outcome) -> None:
        winner = outcome.actors[-1]
        row = settlement(self.run.url, winner, self.system)
        domain = domain_name(self.system)
        state = {"create": "ready", "capture": "crashed", "destroy": "torn_down"}[self.operation]
        assert row[5:8] == (state, domain, "granted"), row
        expected = {} if self.operation == "destroy" else {domain: self.system}
        assert dict(self.run.shared.domains) == expected
        if self.capture_run:
            await self.published(outcome, row[4])
        else:
            assert row[4] == str(self.system)
        if self.protected_run:
            await protected(self.pool, self.store, self.protected_run, pending=False)
            assert (await capacity(self.pool, self.system, release=True)).status == "granted"
        async with self.pool.connection() as conn:
            assert await repair_orphaned_systems(conn) == 0

    async def published(self, outcome: Outcome, result: str) -> None:
        assert self.capture_run
        effects = outcome.effects
        states = ["capturing"] * (len(outcome.actors) - 1) + ["published"]
        assert [e.actor for e in effects] == list(outcome.actors)
        pair = await captures(self.pool, self.store, self.capture_run, effects, states=states)
        assert pair and result == pair
        async with self.pool.connection() as conn:
            await self.require_winner(conn)
            assert await sweep_vmcore_retention(conn, self.store, 30) == len(outcome.actors) - 1
            await self.require_winner(conn)
        states = ["retired"] * (len(outcome.actors) - 1) + ["published"]
        assert (
            await captures(self.pool, self.store, self.capture_run, effects, states=states) == pair
        )

    async def require_winner(self, conn: AsyncConnection) -> None:
        run = await (
            await conn.execute(
                "SELECT state,system_id,vmcore_retired_at FROM runs WHERE id=%s",
                (self.capture_run,),
            )
        ).fetchone()
        assert run == ("succeeded", self.system, None), "winning Run unavailable"


async def protected_artifact(
    pool: AsyncConnectionPool, system: UUID, store: ObjectStore
) -> ProtectedRun:
    async with pool.connection() as conn:
        run = await seed_run(conn, system, run_state=RunState.CREATED)
        duty = ModuleAttempt(system, run, uuid4().hex)
        assert await RemoteModuleAttemptObligationRepository().open_mutation_obligation(conn, duty)
    stored = store.create_if_absent(
        ConditionalArtifactWriteRequest(
            key=f"fault-inject/runs/{duty.run_id}/protected",
            data=b"protected",
            metadata={},
            sensitivity=Sensitivity.SENSITIVE,
            retention_class="vmcore",
        )
    )
    assert isinstance(stored, StoredArtifact)
    async with pool.connection() as conn:
        artifact = await ARTIFACTS.insert(
            conn, register_artifact_row(stored, owner_kind="runs", owner_id=duty.run_id)
        )
    return ProtectedRun(duty, stored, artifact.id)


async def setup(
    pool: AsyncConnectionPool, url: str, bucket: Bucket, shared: Shared, point: str
) -> Case:
    operation = OPERATIONS[point]
    selected = None if point in ("provision", "capture", "teardown") else point
    store = bucket.open()
    protected_run = None
    capture_run = None
    system = await seed_system(pool)
    if operation != "create":
        shared.domains[domain_name(system)] = system
    if operation == "destroy":
        protected_run = await protected_artifact(pool, system, store)
    if operation == "capture":
        capture_run = UUID(
            await seed_run_on_system(pool, str(system), debuginfo_ref=None, build_id=None)
        )
    async with pool.connection() as conn:
        if capture_run:
            await conn.execute("INSERT INTO vmcore_retention_baseline(mode) VALUES ('fresh')")
            await conn.execute(
                "UPDATE investigations SET state='open' WHERE id=(SELECT "
                "investigation_id FROM runs WHERE id=%s)",
                (capture_run,),
            )
            job = await queue.enqueue(
                conn,
                JobKind.CAPTURE_VMCORE,
                CaptureVmcorePayload(run_id=str(capture_run), method=CaptureMethod.HOST_DUMP),
                AUTH,
                f"{capture_run}:capture",
            )
        elif operation == "destroy":
            job = await queue.enqueue(
                conn,
                JobKind.TEARDOWN,
                TeardownPayload(system_id=str(system)),
                AUTH,
                f"{system}:teardown",
            )
        else:
            await conn.execute(
                "UPDATE systems SET state='provisioning',domain_name=NULL WHERE id=%s", (system,)
            )
            job = await queue.enqueue(
                conn,
                JobKind.PROVISION,
                SystemPayload(system_id=str(system)),
                AUTH,
                f"{system}:provision",
            )
    actor = Actor(job.id, f"a-{uuid4()}", 1)
    run = Attempt(url, bucket, actor, job.dispatch_lane, shared, selected)
    return Case(pool, store, run, operation, system, capture_run, protected_run)


async def handoff(case: Case, child: Any, *, loss: bool, probe: str | None) -> Actor:
    run = case.run
    deadline = interrupt(run)
    await case.held()
    if probe == "early":
        require_held(await capacity(case.pool, case.system, release=True))
    if loss:
        finish(child, kill=True)
    lease(run, expire=deadline)
    successor = Actor(run.actor.job, f"b-{uuid4()}", 2)
    with running(replace(run, actor=successor, point=None)) as other:
        finish(other)
    before = settlement(run.url, successor, case.system)
    if not loss:
        assert child.is_alive() and not run.shared.resume.is_set()
        if case.capture_run:
            pair = await captures(
                case.pool,
                case.store,
                case.capture_run,
                tuple(run.shared.history),
                states=["capturing", "published"],
            )
            assert pair and pair == before[4]
            case.published_while_held = pair
        if case.protected_run:
            if probe == "duty":
                await protected(case.pool, case.store, case.protected_run, pending=True)
            if probe == "late":
                require_held(await capacity(case.pool, case.system, release=True))
        run.shared.resume.set()
        finish(child)
        assert ("resumed", run.point) in list(run.shared.receipts)
        assert settlement(run.url, successor, case.system) == before
    return successor


def experiment(
    url: str, bucket: Bucket, point: str, *, loss: bool = False, probe: str | None = None
) -> Outcome:

    async def drive(shared: Shared) -> Outcome:
        async with open_pool(url) as pool:
            case = await setup(pool, url, bucket, shared, point)
            run = case.run
            actors = (run.actor,)
            with running(run) as child:
                if run.point:
                    actors += (await handoff(case, child, loss=loss, probe=probe),)
                else:
                    finish(child)
            acks = [r for r in shared.receipts if r[0] == "ack"]
            expected = [("ack", actors[-1], True)]
            if run.point and not loss and not case.capture_run:
                expected.append(("ack", run.actor, False))
            assert acks == expected, "unexpected settlement"
            outcome = Outcome(
                tuple(shared.history),
                case.operation,
                case.system,
                actors,
                case.published_while_held,
            )
            await case.final(outcome)
            return outcome

    with SPAWN.Manager() as manager:
        shared = Shared.create(manager)
        try:
            return asyncio.run(drive(shared))
        finally:
            shared.resume.set()


def check_stop(url: str) -> tuple[ToolResponse, ToolResponse, UUID]:
    async def check() -> tuple[ToolResponse, ToolResponse, UUID]:
        async with open_pool(url) as pool:
            job = await seed_preactivation(pool)
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT s.id,s.allocation_id,a.resource_id FROM jobs j JOIN systems s "
                        "ON s.id=(j.payload->>'system_id')::uuid JOIN allocations "
                        "a ON a.id=s.allocation_id "
                        "WHERE j.id=%s",
                        (job,),
                    )
                ).fetchone()
                assert row
                system, allocation, resource = row
            denied = await release_allocation(pool, request_context(Role.ADMIN), str(allocation))
            require_stop(denied, system)
            held = await competing(pool, resource)
            require_held(held)
            async with pool.connection() as conn:
                owner = await (
                    await conn.execute(
                        "SELECT s.state,a.state,o.state FROM systems s JOIN "
                        "allocations a ON a.id=s.allocation_id "
                        "JOIN authority_system_ownership o ON o.system_id=s.id WHERE s.id=%s",
                        (system,),
                    )
                ).fetchone()
                assert owner == ("provisioning", "active", "provisioning")

            return denied, held, system

    return asyncio.run(check())
