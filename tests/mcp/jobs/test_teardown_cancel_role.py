"""Who may cancel a teardown depends on whether the Allocation has ended (#4017, ADR 0676)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, TeardownPayload
from kdive.mcp.tools import jobs as jobs_tools
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL
from kdive.security import audit
from kdive.security.authz.rbac import Role, RoleDenied, role_satisfies
from kdive.services.systems.authority_owned import CANCELED_DURING_LEASE
from tests.db_waits import wait_until_backend_waiting
from tests.integration.conftest import request_context
from tests.reconciler.conftest import connect, seed_system

pytestmark = pytest.mark.anyio

LIVE = (AllocationState.GRANTED, AllocationState.ACTIVE, AllocationState.RELEASING)
ENDED = (AllocationState.RELEASED, AllocationState.EXPIRED, AllocationState.FAILED)


@dataclass
class Host:
    """The database, and one connection for each side of a race."""

    conn: psycopg.AsyncConnection
    canceler: AsyncConnectionPool
    releaser: AsyncConnectionPool

    async def teardown(self, system: UUID, *, principal: str = "user-1") -> Job:
        return await queue.enqueue(
            self.conn,
            JobKind.TEARDOWN,
            TeardownPayload(system_id=str(system)),
            Authorizing(principal=principal, project="proj"),
            f"{system}:teardown",
        )

    async def cancel(self, job: Job, role: Role) -> str:
        response = await jobs_tools.cancel_job(self.canceler, request_context(role), str(job.id))
        return response.status

    async def release(self, system: UUID) -> str:
        cursor = await self.conn.execute(
            "SELECT allocation_id FROM systems WHERE id = %s", (system,)
        )
        row = await cursor.fetchone()
        assert row is not None
        response = await release_allocation(
            self.releaser, request_context(Role.OPERATOR), str(row[0])
        )
        return response.status

    async def saved(self, job: Job) -> tuple[str, bool]:
        """Return the job's state and whether it is known as canceled during the lease."""
        row = await JOBS.get(self.conn, job.id)
        assert row is not None
        return row.state.value, CANCELED_DURING_LEASE in row.failure_context


@pytest.fixture
async def host(migrated_url: str) -> AsyncGenerator[Host]:
    async with (
        await connect(migrated_url) as conn,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as canceler,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as releaser,
    ):
        yield Host(conn, canceler, releaser)


@pytest.mark.parametrize("principal", ["user-1", SYSTEM_RECONCILER_PRINCIPAL])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.CONTRIBUTOR, Role.OPERATOR, Role.ADMIN])
@pytest.mark.parametrize("lease", [*LIVE, *ENDED])
async def test_the_role_depends_on_the_lease(
    host: Host, lease: AllocationState, role: Role, principal: str
) -> None:
    system = await seed_system(host.conn, alloc_state=lease)
    job = await host.teardown(system, principal=principal)
    needed = Role.OPERATOR if lease in LIVE else Role.ADMIN
    if role_satisfies(role, needed):
        assert await host.cancel(job, role) == "canceled"
        assert await host.saved(job) == ("canceled", lease in LIVE)
        return
    with pytest.raises(RoleDenied) as denied:
        await host.cancel(job, role)
    assert denied.value.required is needed
    assert await host.saved(job) == ("queued", False)


async def test_a_teardown_of_an_unknown_system_needs_admin(host: Host) -> None:
    job = await host.teardown(uuid4())
    with pytest.raises(RoleDenied):
        await host.cancel(job, Role.OPERATOR)
    assert await host.cancel(job, Role.ADMIN) == "canceled"


async def test_the_lease_is_that_of_the_system_of_the_job(host: Host) -> None:
    """An Allocation can have had several Systems, and a project several Allocations."""
    first = await seed_system(host.conn, system_state=SystemState.TORN_DOWN)
    second = uuid4()
    await host.conn.execute(
        "INSERT INTO systems (id, principal, project, allocation_id, state, provisioning_profile) "
        "SELECT %s, principal, project, allocation_id, 'ready', provisioning_profile "
        "FROM systems WHERE id = %s",
        (second, first),
    )
    other = await host.teardown(await seed_system(host.conn))
    job = await host.teardown(second)
    assert await host.release(second) == "released"
    with pytest.raises(RoleDenied):
        await host.cancel(job, Role.OPERATOR)
    assert await host.cancel(other, Role.OPERATOR) == "canceled"


@asynccontextmanager
async def _stopped_before_commit(transition: str) -> AsyncGenerator[tuple[asyncio.Event, ...]]:
    """Stop the side that audits ``transition``, after it changed the Allocation or the job."""
    reached, go, record = asyncio.Event(), asyncio.Event(), audit.record

    async def stopping(conn: Any, ctx: Any, event: audit.AuditEvent) -> None:
        await record(conn, ctx, event)
        if event.transition == transition:
            reached.set()
            await go.wait()

    with patch.object(audit, "record", stopping):
        try:
            yield reached, go
        finally:
            go.set()


async def test_a_cancel_that_waited_for_the_release_needs_admin(host: Host) -> None:
    system = await seed_system(host.conn)
    job = await host.teardown(system)
    async with host.canceler.connection() as conn:
        pid = conn.info.backend_pid
    async with (
        _stopped_before_commit("releasing->released") as (reached, go),
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        releasing = tasks.create_task(host.release(system))
        await reached.wait()
        canceling = asyncio.create_task(host.cancel(job, Role.OPERATOR))
        try:
            await wait_until_backend_waiting(host.conn, pid, locktype="advisory")
        finally:
            go.set()
        with pytest.raises(RoleDenied) as denied:
            await canceling
        assert denied.value.required is Role.ADMIN
    assert releasing.result() == "released"
    assert await host.saved(job) == ("queued", False)


async def test_a_release_waits_for_the_cancel_before_it(host: Host) -> None:
    system = await seed_system(host.conn)
    job = await host.teardown(system)
    async with host.releaser.connection() as conn:
        pid = conn.info.backend_pid
    async with (
        _stopped_before_commit("teardown:queued->canceled") as (reached, go),
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        canceling = tasks.create_task(host.cancel(job, Role.OPERATOR))
        await reached.wait()
        releasing = tasks.create_task(host.release(system))
        await wait_until_backend_waiting(host.conn, pid, locktype="advisory")
        go.set()
    assert (canceling.result(), releasing.result()) == ("canceled", "released")
    assert await host.saved(job) == ("canceled", True)
