"""Adversarial: a change to a host and a placement on it never decide on each other's old state.

Every writer of a ``resources`` row, whatever lock of its own it takes, waits for a placement that
is deciding on that host, and the placement waits for the writer (ADR 0676, #3941).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import RESOURCES
from kdive.domain.capacity.state import ResourceStatus
from kdive.domain.catalog.discovery import ResourceRecord
from kdive.domain.catalog.resource_capabilities import CONCURRENT_ALLOCATION_CAP_KEY
from kdive.domain.catalog.resources import Resource
from kdive.inventory.reconcile.locks import resource_identity_lock
from kdive.inventory.reconcile.prune import prune_or_cordon_resource
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools.ops.resources.host_ops import set_resource_scheduling
from kdive.mcp.tools.ops.tuning import set_host_capacity
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.resource_registration import register_or_refresh_discovered_resource
from kdive.providers.infra.reaping import HostDomains, HostIdProblem, OwnedDomain
from kdive.reconciler.cleanup.provider_resources.provider_domain_reaping import (
    repair_leaked_domains,
)
from kdive.security import audit
from kdive.security.authz.rbac import PlatformRole
from kdive.services.allocation.admission.core import AdmissionOutcome, AllocationRequest, admit
from kdive.services.allocation.promotion import promote_pending
from tests.adversarial.conftest import (
    SMALL_SELECTOR,
    open_conn,
    seed_budget,
    seed_quota,
    seed_resource,
)
from tests.db_waits import wait_until_backend_waiting
from tests.reconciler.conftest import FakeReaper

pytestmark = pytest.mark.anyio

type Writer = Callable[[Race], Coroutine[Any, Any, None]]

OPERATOR = RequestContext(
    principal="op",
    agent_session="s",
    projects=(),
    platform_roles=frozenset({PlatformRole.PLATFORM_OPERATOR}),
)


@dataclass
class Pause:
    """Stop one side after its writes and before its commit."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    go: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self) -> None:
        self.reached.set()
        await self.go.wait()


@dataclass
class Race:
    """A free host, and the connections of the two sides that race for it."""

    host: Resource
    observer: psycopg.AsyncConnection
    placer: psycopg.AsyncConnection
    writer: AsyncConnectionPool
    queued: UUID | None = None

    async def writer_pid(self) -> int:
        async with self.writer.connection() as conn:
            return conn.info.backend_pid

    async def place(self) -> AdmissionOutcome | None:
        """Grant directly on the host as it was read earlier, or promote the queued request."""
        if self.queued is None:
            return await admit(
                self.placer,
                AllocationRequest(
                    ctx=RequestContext(principal="alice", agent_session="s", projects=("proj",)),
                    resource=self.host,
                    project="proj",
                    selector=SMALL_SELECTOR,
                    window=1,
                ),
            )
        await promote_pending(self.placer)
        return None

    async def granted(self) -> bool:
        cursor = await self.observer.execute(
            "SELECT count(*) FROM allocations WHERE state = 'granted'"
        )
        return await cursor.fetchone() == (1,)

    async def request(self) -> tuple[Any, ...] | None:
        cursor = await self.observer.execute(
            "SELECT state, resource_id FROM allocations WHERE id = %s", (self.queued,)
        )
        return await cursor.fetchone()


async def _lower_cap(race: Race) -> None:
    response = await set_host_capacity(
        race.writer, OPERATOR, resource_id=str(race.host.id), concurrent_allocation_cap=0
    )
    assert response.status == "ok", response


async def _cordon(race: Race) -> None:
    response = await set_resource_scheduling(
        race.writer, OPERATOR, resource_id=str(race.host.id), state="cordoned"
    )
    assert response.status != "error", response


async def _delete(race: Race) -> None:
    async with race.writer.connection() as conn, conn.transaction():
        await prune_or_cordon_resource(conn, race.host.id, "host", kind=race.host.kind)
        await audit.record_platform(conn, principal="op", agent_session=None, event=_PRUNED)


async def _leaked_domain(race: Race) -> None:
    host = HostDomains(
        race.host.kind,
        (OwnedDomain("renamed-guest", None),),
        resource_name="host",
        host_id=race.host.accepted_host_id or HostIdProblem.UNREADABLE,
    )
    async with race.writer.connection() as conn, conn.transaction():
        await repair_leaked_domains(conn, FakeReaper(host), ProviderResolver({}))
        await audit.record_platform(conn, principal="op", agent_session=None, event=_PRUNED)


async def _changed_host_id(race: Race) -> None:
    host = HostDomains(race.host.kind, (), resource_name="host", host_id=uuid4())
    async with race.writer.connection() as conn, conn.transaction():
        await repair_leaked_domains(
            conn, FakeReaper(host), ProviderResolver({}), host_id_warnings={}
        )
        await audit.record_platform(conn, principal="op", agent_session=None, event=_PRUNED)


_PRUNED = audit.PlatformAuditEvent(
    tool="prune", scope="host", args={}, platform_role="platform_operator", actor="op"
)
WRITERS = pytest.mark.parametrize(
    "write", [_lower_cap, _cordon, _delete, _leaked_domain, _changed_host_id]
)
PLACEMENTS = pytest.mark.parametrize("queued", [False, True], ids=["direct", "promotion"])


@asynccontextmanager
async def _race(url: str, *, queued: bool) -> AsyncGenerator[Race]:
    async with (
        open_conn(url) as observer,
        open_conn(url) as placer,
        AsyncConnectionPool(url, min_size=1, max_size=1) as writer,
    ):
        host = await seed_resource(observer, cap=1)
        await observer.execute(
            "UPDATE resources SET name = 'host', managed_by = 'config' WHERE id = %s", (host.id,)
        )
        await seed_budget(observer)
        await seed_quota(observer)
        yield Race(host, observer, placer, writer, await _queue(observer, host) if queued else None)


async def _queue(conn: psycopg.AsyncConnection, host: Resource) -> UUID:
    request = uuid4()
    await conn.execute(
        "INSERT INTO allocations (id, principal, project, state, requested_kind, "
        "requested_vcpus, requested_memory_gb) VALUES (%s, 'alice', 'proj', 'requested', %s, 1, 0)",
        (request, host.kind.value),
    )
    return request


@asynccontextmanager
async def _paused(*recorders: str) -> AsyncGenerator[Pause]:
    """Stop the first caller of one of the audit ``recorders``, its last write before the commit."""
    pause = Pause()

    def stopping(record: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def stopped(*args: Any, **kwargs: Any) -> None:
            await record(*args, **kwargs)
            await pause()

        return stopped

    patches = [patch.object(audit, name, stopping(getattr(audit, name))) for name in recorders]
    for each in patches:
        each.start()
    try:
        yield pause
    finally:
        pause.go.set()
        for each in patches:
            each.stop()


@WRITERS
@PLACEMENTS
async def test_a_placement_decides_on_the_host_after_the_change_before_it(
    migrated_url: str, write: Writer, queued: bool
) -> None:
    async with (
        _race(migrated_url, queued=queued) as race,
        _paused("record_platform") as change,
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        tasks.create_task(write(race))
        await change.reached.wait()
        placing = tasks.create_task(race.place())
        await wait_until_backend_waiting(race.observer, race.placer.info.backend_pid)
        change.go.set()
        await placing
        assert not await race.granted(), "placed on what the host was before the change"


@WRITERS
@PLACEMENTS
async def test_a_change_waits_for_the_placement_before_it(
    migrated_url: str, write: Writer, queued: bool
) -> None:
    async with (
        _race(migrated_url, queued=queued) as race,
        _paused("record", "record_system") as placement,
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        pid = await race.writer_pid()
        tasks.create_task(race.place())
        await placement.reached.wait()
        writing = tasks.create_task(write(race))
        await wait_until_backend_waiting(race.observer, pid)
        placement.go.set()
        await writing
        assert await race.granted()
        assert await RESOURCES.get(race.observer, race.host.id), "removed a host in use"


async def _take_offline(race: Race) -> None:
    async with race.writer.connection() as conn, conn.transaction():
        await RESOURCES.update_state(conn, race.host.id, ResourceStatus.OFFLINE)
        await audit.record_platform(conn, principal="op", agent_session=None, event=_PRUNED)


async def _add_spare(race: Race) -> Resource:
    spare = await seed_resource(race.observer, cap=1)
    await race.observer.execute(
        "UPDATE resources SET created_at = created_at + interval '1 day' WHERE id = %s",
        (spare.id,),
    )
    return spare


@pytest.mark.parametrize("change_host", [_cordon, _take_offline, _delete, _leaked_domain])
@pytest.mark.parametrize("same_pass", [True, False], ids=["same-pass", "next-pass"])
async def test_a_queued_request_goes_to_another_host_when_its_host_closes(
    migrated_url: str, change_host: Writer, same_pass: bool
) -> None:
    """A direct request is refused then, but a queued one waits and may use any matching host."""
    async with (
        _race(migrated_url, queued=True) as race,
        _paused("record_platform") as change,
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        spare = await _add_spare(race) if same_pass else None
        tasks.create_task(change_host(race))
        await change.reached.wait()
        promoting = tasks.create_task(race.place())
        await wait_until_backend_waiting(race.observer, race.placer.info.backend_pid)
        change.go.set()
        await promoting
        if spare is None:
            assert await race.request() == ("requested", None)
            spare = await _add_spare(race)
            await race.place()
        assert await race.request() == ("granted", spare.id)


async def test_a_promotion_holds_one_host_at_a_time(migrated_url: str) -> None:
    """An inventory pass that changes hosts in another order must not deadlock with it."""
    async with (
        _race(migrated_url, queued=True) as race,
        open_conn(migrated_url) as inventory,
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        second = await _add_spare(race)
        await race.observer.execute(
            "UPDATE resources SET capabilities = capabilities || "
            "'{\"concurrent_allocation_cap\": 0}' WHERE id = %s",
            (race.host.id,),
        )
        async with inventory.transaction():
            await inventory.execute("UPDATE resources SET pool = 'q' WHERE id = %s", (second.id,))
            promoting = tasks.create_task(race.place())
            await wait_until_backend_waiting(race.observer, race.placer.info.backend_pid)
            await inventory.execute("SET LOCAL lock_timeout = '1s'")
            await inventory.execute(
                "UPDATE resources SET pool = 'q' WHERE id = %s", (race.host.id,)
            )
        await promoting
        assert await race.granted()


class _SlowDiscovery:
    """A hypervisor that answers only when it is told to."""

    def __init__(self, host: Resource) -> None:
        self.host = host
        self.asked = threading.Event()
        self.answer = threading.Event()

    def list_resources(self) -> list[ResourceRecord]:
        self.asked.set()
        self.answer.wait(timeout=30)
        return [
            ResourceRecord(
                resource_id=self.host.host_uri,
                kind=self.host.kind,
                capabilities={
                    **self.host.capabilities,
                    CONCURRENT_ALLOCATION_CAP_KEY: 7,
                    "pseries_fadump": True,
                },
                status=self.host.status,
            )
        ]


async def test_a_slow_discovery_read_holds_up_nobody(migrated_url: str) -> None:
    """The read has no time limit, so nobody else may wait for it, and its answer is old by then."""
    async with (
        _race(migrated_url, queued=False) as race,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as reconciler,
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        discovery = _SlowDiscovery(race.host)
        refreshing = tasks.create_task(
            register_or_refresh_discovered_resource(
                reconciler,
                discovery,
                kind=race.host.kind,
                resource_id=race.host.host_uri,
                pool_name=race.host.pool,
                cost_class=race.host.cost_class,
            )
        )
        try:
            assert await asyncio.to_thread(discovery.asked.wait, 10)
            async with asyncio.timeout(5):
                await race.place()
                assert await race.granted()
                denied = await race.place()
                assert denied is not None and denied.reason == "at_capacity"
                await _lower_cap(race)
            assert not refreshing.done()
        finally:
            discovery.answer.set()
        await refreshing
        host = await RESOURCES.get(race.observer, race.host.id)
        assert host is not None
        assert host.capabilities[CONCURRENT_ALLOCATION_CAP_KEY] == 0, "lost the operator's change"
        assert host.capabilities["pseries_fadump"] is True


async def test_a_capacity_change_takes_the_identity_lock_before_the_row(migrated_url: str) -> None:
    """Pruning a host takes them in this order, so the reverse could deadlock with it."""
    async with (
        _race(migrated_url, queued=False) as race,
        asyncio.timeout(30),
        asyncio.TaskGroup() as tasks,
    ):
        pid = await race.writer_pid()
        async with (
            race.placer.transaction(),
            resource_identity_lock(race.placer, race.host.kind, "host"),
        ):
            changing = tasks.create_task(_lower_cap(race))
            await wait_until_backend_waiting(race.observer, pid, locktype="advisory")
            await race.placer.execute(
                "SELECT 1 FROM resources WHERE id = %s FOR UPDATE NOWAIT", (race.host.id,)
            )
        await changing
