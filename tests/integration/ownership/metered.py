"""A metered Allocation, from its normal grant to the recorded end of its System (#3944).

The grant, the bill, the job and the cleanup are those of the product. The expected charge is
computed here, from the saved interval and the saved rate.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import JOBS
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers import systems
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import AllocationRequestPayload, ResourceById
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.mcp.tools.lifecycle.allocations.request import request_allocation
from kdive.mcp.tools.lifecycle.systems.provision import SystemProvisionHandlers
from kdive.mcp.tools.ops.security import breakglass
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.inventory import synthetic_host_id
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.security.authz.rbac import PlatformRole
from kdive.services.allocation import promotion
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool, request_context
from tests.integration.ownership.cases import competing, protected_artifact
from tests.integration.ownership.converted import Scene, recorded
from tests.integration.ownership.evidence import ProtectedRun, protected, require_held
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.workers import SPAWN
from tests.mcp import systems_support

type End = Literal["release", "expiry", "idle", "force"]
type Ask = Callable[[], Awaitable[None]]
type Dsns = Callable[[str], str]
type Entry = tuple[str, str, str, str, str | None]  # kind, tool, transition, principal, session

PLACEMENTS = pytest.mark.parametrize("queued", [False, True], ids=["direct", "promotion"])
ONCE = [("provision", "completed"), ("teardown", "completed")]

VCPUS, MEMORY_GB, WINDOW_HOURS, COEFFICIENT = 4, 4, Decimal(3), Decimal("1.5")

# Who the audit entries of a lease name. A forced release records no session in them.
USER, RECONCILER = ("user-1", "sess-1"), ("system:reconciler", None)
ADMIN = ("admin-1", None)
ADMITTED: list[Entry] = [
    ("allocations", "allocations.request", "->granted", *USER),
    ("systems", "systems.provision", "->provisioning", *USER),
    ("allocations", "systems.provision", "granted->active", *USER),
]
READY: Entry = ("systems", "systems.provision", "provisioning->ready", *USER)
TORN_DOWN: Entry = ("systems", "systems.teardown", "tearing_down->torn_down", *RECONCILER)
TEARDOWN_QUEUED: Entry = ("systems", "systems.teardown", "teardown:queued", *RECONCILER)


def released(caller: tuple[str, str | None]) -> list[Entry]:
    return [
        ("allocations", "allocations.release", "active->releasing", *caller),
        ("allocations", "allocations.release", "releasing->released", *caller),
    ]


class Gate:
    """Stop the product at one point; a point that is never reached fails the test."""

    def __init__(self) -> None:
        self._reached, self._open = asyncio.Event(), asyncio.Event()

    async def stop(self) -> None:
        self._reached.set()
        await self._open.wait()

    async def reached(self) -> None:
        async with asyncio.timeout(30):
            await self._reached.wait()

    def open(self) -> None:
        self._open.set()


@dataclass
class Metered:
    """An admitted Allocation on the only slot of its host, which another project wants."""

    world: Scene
    allocation: str
    resource: UUID
    store: ObjectStore
    queued: bool = False
    saved: ProtectedRun | None = None
    credit: list[dict[str, Any]] = field(default_factory=list)

    # What the project and the operator do.

    async def queue_competitor(self, *, by_kind: bool = False) -> None:
        response = await competing(
            self.world.pool, self.resource, on_capacity="queue", by_kind=by_kind
        )
        assert response.status == "requested", response
        self.queued = True

    async def queue_waiter(self, *, by_kind: bool = False) -> None:
        """A third project joins the queue for a slot that is not free."""
        response = await competing(
            self.world.pool,
            self.resource,
            on_capacity="queue",
            project="waiter",
            by_kind=by_kind,
        )
        assert response.status == "requested", response

    async def waiter(self) -> str:
        """Promote what can be, and return the state of the waiting request."""
        await self.promote()
        (state,) = await self.competitors("waiter")
        charges = await self.competitor_charges("waiter")
        assert charges == (["reserved"] if state == "granted" else []), charges
        return state

    async def become_ready(self) -> None:
        """Use a new System for an hour; leave a cleanup duty and an artifact that must stay."""
        assert await self.world.work() is not None
        assert await self.system_state() == "ready"
        await self.world.owner.execute(
            "UPDATE allocations SET active_started_at = active_started_at - interval '1 hour' "
            "WHERE id = %s",
            (self.allocation,),
        )
        self.saved = await protected_artifact(self.world.pool, self.world.system, self.store)

    async def ask_again(self) -> ToolResponse:
        """The owner's project, whose quota is one Allocation, asks for another."""
        return await request(self.world.pool, self.resource)

    async def release(self) -> ToolResponse:
        return await release_allocation(self.world.pool, request_context(), self.allocation)

    async def force_release(self) -> ToolResponse:
        admin = replace(
            request_context(principal=ADMIN[0]),
            platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN}),
        )
        return await breakglass.force_release(
            self.world.pool, admin, allocation_id=self.allocation, reason="stuck"
        )

    async def end_lease(self, end: End = "release", *, billed: bool = True) -> None:
        """End the lease in one of the four ways, and check the bill at once."""
        if end in ("release", "force"):
            response = await (self.release() if end == "release" else self.force_release())
            assert response.status == "released", response
        else:
            if end == "expiry":
                await self.world.owner.execute(
                    "UPDATE allocations SET lease_expiry = now() - interval '1 second' "
                    "WHERE id = %s",
                    (self.allocation,),
                )
            else:
                await self.world.owner.execute("UPDATE systems SET state = 'crashed'")
                await self.age("systems", "jobs", "allocations")
            await self.world.reconcile()
        await self.lease_ended("expired" if end == "expiry" else "released", billed=billed)

    async def age(self, *tables: str) -> None:
        """Make the last write of every row in ``tables`` a day old."""
        for name in tables:
            table, trigger = sql.Identifier(name), sql.Identifier(f"{name}_set_updated_at")
            async with self.world.owner.transaction():
                for statement in (
                    "ALTER TABLE {table} DISABLE TRIGGER {trigger}",
                    "UPDATE {table} SET updated_at = now() - interval '1 day'",
                    "ALTER TABLE {table} ENABLE TRIGGER {trigger}",
                ):
                    await self.world.owner.execute(
                        sql.SQL(statement).format(table=table, trigger=trigger)
                    )

    async def follow_teardown(self) -> None:
        """Let the workers of the scene take the teardown that somebody asked for."""
        (row,) = await self.jobs("teardown")
        assert row["state"] == "queued"
        job = await JOBS.get(self.world.owner, row["id"])
        assert job is not None
        self.world.job, self.world.operation = job, JobKind.TEARDOWN

    async def tear_down(self, ask: Ask, *, guest: bool = True) -> None:
        """Run the teardown, and ``ask`` before the destroy, before the save and inside it.

        ``guest`` says whether there is anything to destroy.
        """
        world, returned, saving = self.world, Gate(), Gate()
        real_save, real_complete = systems.save_end, systems.complete_job

        async def save(*args: Any, **kwargs: Any) -> Any:
            await returned.stop()
            return await real_save(*args, **kwargs)

        async def complete(*args: Any, **kwargs: Any) -> Any:
            done = await real_complete(*args, **kwargs)
            await saving.stop()
            return done

        with (
            patch.object(systems, "save_end", save),
            patch.object(systems, "complete_job", complete),
        ):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(delayed=True))
                try:
                    await world.called()
                    await self._cleaning(guest=guest)
                    await ask()
                    world.end_call()
                    await returned.reached()
                    await self._cleaning(guest=False)
                    await ask()
                    returned.open()
                    await saving.reached()
                    await self._cleaning(guest=False)
                    await ask()
                    saving.open()
                except BaseException:
                    self.let_go()
                    raise

    def let_go(self) -> None:
        """End a call that a failed test left, so that its thread does not wait for a minute."""
        if any(work.found is None for work in self.world.accepted.values()):
            self.world.end_call()

    # What anybody can observe.

    async def _cleaning(self, *, guest: bool) -> None:
        """The teardown is recorded as unfinished, whether or not the guest is still there."""
        assert (domain_name(self.world.system) in self.world.domains) == guest
        change = (await self.world.rows("SELECT * FROM effects ORDER BY begun_at"))[-1]
        assert (change["operation"], change["closed_at"]) == ("teardown", None)
        if self.saved is not None:
            await protected(self.world.pool, self.store, self.saved, pending=True)

    async def refused(self, *, live: bool = False) -> None:
        """The competitor gets nothing, because of a ``live`` lease or only of a cleanup."""
        if self.queued:
            await self.promote()
            assert await self.competitors() == ["requested"], "early promotion"
            return
        response = await competing(self.world.pool, self.resource)
        require_held(response)
        assert response.data["in_use_held_only"] == (0 if live else 1)

    async def granted(self) -> None:
        """The competitor holds the slot and is charged once, and nobody else gets the slot."""
        if self.queued:
            await self.world.reconcile()
        else:
            response = await competing(self.world.pool, self.resource)
            assert response.status == "granted", response
        assert await self.competitors() == ["granted"], "the free slot was not reused"
        assert await self.competitor_charges() == ["reserved"]
        await self.quota_returned()

    async def promote(self) -> None:
        """Run the promotion of a pass alone, so that it can run while a teardown is saved.

        It logs the failure of a request and goes on, which must not look like a refusal here.
        """
        dsn = self.world.dsn("kdive_reconciler")
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            with patch.object(promotion._log, "warning") as failure:
                await promotion.promote_pending(conn)
        assert failure.call_args_list == [], "the promotion failed"

    async def competitors(self, project: str = "competitor") -> list[str]:
        rows = await self.world.rows("SELECT state FROM allocations WHERE project = %s", project)
        return [row["state"] for row in rows]

    async def competitor_charges(self, project: str = "competitor") -> list[str]:
        rows = await self.world.rows("SELECT event_type FROM ledger WHERE project = %s", project)
        return [row["event_type"] for row in rows]

    async def granted_on(self) -> UUID:
        (row,) = await self.world.rows(
            "SELECT resource_id FROM allocations WHERE project = 'competitor'"
        )
        return row["resource_id"]

    async def audited(self, expected: list[Entry], *, forced: int = 1) -> None:
        """The lease, its System and its jobs have exactly ``expected`` in the audit log.

        ``forced`` counts the forced releases that were asked for; ``finished`` asks for one.
        """
        jobs = [job["id"] for kind in ("provision", "teardown") for job in await self.jobs(kind)]
        rows = await self.world.rows(
            "SELECT object_kind, tool, transition, principal, agent_session FROM audit_log "
            "WHERE object_id = ANY(%s)",
            [UUID(self.allocation), self.world.system, *jobs],
        )
        found = sorted(str(tuple(row.values())) for row in rows)
        assert found == sorted(map(str, expected)), "\n".join(["", *found])
        platform = await self.world.rows(
            "SELECT tool, principal, scope FROM platform_audit_log WHERE scope LIKE %s",
            f"%{self.allocation}",
        )
        force = ("ops.force_release", ADMIN[0], f"proj:{self.allocation}")
        assert [tuple(row.values()) for row in platform] == [force] * forced

    async def system_state(self) -> str:
        (row,) = await self.world.rows("SELECT state FROM systems")
        return row["state"]

    async def jobs(self, kind: str) -> list[dict[str, Any]]:
        return await self.world.rows("SELECT id, state FROM jobs WHERE kind = %s", kind)

    async def reserved(self) -> None:
        """Only the whole window is charged."""
        assert await self._ledger() == [("reserved", _charge(WINDOW_HOURS))]
        await self._totals()

    async def lease_ended(self, state: str = "released", *, billed: bool = True) -> None:
        """The lease is over and its bill is final: nothing at all unless a guest was ready."""
        (row,) = await self.world.rows(
            "SELECT state, active_started_at AS start, active_ended_at AS stop "
            "FROM allocations WHERE id = %s",
            self.allocation,
        )
        assert row["state"] == state
        used = row["stop"] - row["start"] if billed else timedelta()
        if billed:
            assert timedelta(hours=1) <= used < timedelta(hours=1, minutes=2)
        charge = _charge(Decimal(used // timedelta(microseconds=1)) / 3_600_000_000)
        reservation = _charge(WINDOW_HOURS)
        assert await self._ledger() == [
            ("reserved", reservation),
            ("reconciled", charge - reservation),
        ], "wrong charge"
        await self._totals()
        self.credit = await self._bill()

    async def quota_returned(self) -> None:
        """The project may have an Allocation again, but this host has no slot for it."""
        response = await self.ask_again()
        assert response.data.get("reason") == "at_capacity", response

    async def finished(
        self, *, effects: list[tuple[str, str]], system: str = "torn_down", forgotten: int = 0
    ) -> None:
        """Everything happened once, and asking again for the end of the lease changes nothing.

        The provider has ``forgotten`` the first calls.
        """
        calls = len(effects) - forgotten
        await self._happened_once(effects, system, calls)
        await self.release()
        await self.force_release()
        await self.world.reconcile()
        assert await self.world.work() is None, "a finished job ran again"
        await self._happened_once(effects, system, calls)

    async def _happened_once(self, effects: list[tuple[str, str]], system: str, calls: int) -> None:
        assert await self._bill() == self.credit, "the bill changed after the lease"
        await self._totals()
        assert await self.system_state() == system
        assert not self.world.domains
        assert await recorded(self.world) == effects
        assert len(self.world.accepted) == calls, "a call was repeated or never made"
        assert len(await self.jobs("provision")) == 1
        assert [job["state"] for job in await self.jobs("teardown")] == ["succeeded"]
        repeated = await self.world.rows(
            "SELECT object_id, transition FROM audit_log GROUP BY 1, 2 HAVING count(*) > 1"
        )
        assert repeated == [], "a transition was audited twice"
        if self.saved is not None:
            await protected(self.world.pool, self.store, self.saved, pending=False)

    async def _ledger(self) -> list[tuple[str, Decimal]]:
        rows = await self.world.rows(
            "SELECT event_type, kcu_delta FROM ledger WHERE allocation_id = %s ORDER BY ts",
            self.allocation,
        )
        return [(row["event_type"], row["kcu_delta"]) for row in rows]

    async def _bill(self) -> list[dict[str, Any]]:
        return await self.world.rows(
            "SELECT a.active_ended_at, l.* FROM ledger l JOIN allocations a "
            "ON a.id = l.allocation_id WHERE a.id = %s ORDER BY l.ts",
            self.allocation,
        )

    async def _totals(self) -> None:
        """Each budget has spent exactly what its ledger says."""
        rows = await self.world.rows(
            "SELECT b.project, b.spent_kcu, (SELECT COALESCE(sum(l.kcu_delta), 0) FROM ledger l "
            "WHERE l.project = b.project) AS charged FROM budgets b"
        )
        assert rows and all(row["spent_kcu"] == row["charged"] for row in rows), rows


def _charge(hours: Decimal) -> Decimal:
    """Price ``hours`` of this module's size by ADR 0007."""
    rate = COEFFICIENT * (VCPUS + Decimal(MEMORY_GB) / 4)
    return (rate * hours).quantize(Decimal("0.0001"), ROUND_HALF_EVEN)


async def request(
    pool: AsyncConnectionPool, resource: UUID, *, key: str | None = None
) -> ToolResponse:
    return await request_allocation(
        pool,
        request_context(),
        project="proj",
        request=AllocationRequestPayload(
            vcpus=VCPUS,
            memory_gb=MEMORY_GB,
            disk_gb=20,
            window=WINDOW_HOURS,
            resource=ResourceById(mode="id", resource_id=str(resource)),
        ),
        idempotency_key=key,
    )


async def empty_host(pool: AsyncConnectionPool, owner: psycopg.AsyncConnection) -> UUID:
    """Fund the project for one Allocation, and give it a fake host with one slot and a price."""
    seeded = await systems_support.granted_allocation(pool, cap=1)
    cursor = await owner.execute(
        "DELETE FROM allocations WHERE id = %s RETURNING resource_id", (seeded,)
    )
    row = await cursor.fetchone()
    assert row is not None
    await owner.execute(
        "UPDATE resources SET kind = 'fault-inject', name = 'ownership', accepted_host_id = %s "
        "WHERE id = %s",
        (synthetic_host_id("ownership"), row[0]),
    )
    await owner.execute("UPDATE quotas SET max_concurrent_allocations = 1")
    await owner.execute("UPDATE cost_class_coefficients SET coeff = %s", (COEFFICIENT,))
    return row[0]


async def provision(
    pool: AsyncConnectionPool,
    resolver: ProviderResolver,
    allocation: str,
    *,
    key: str | None = None,
) -> ToolResponse:
    runtime = resolver.resolve(ResourceKind.FAULT_INJECT)
    handlers = SystemProvisionHandlers(
        runtime.profile_policy, runtime.support.component_sources, lambda _root: None
    )
    return await handlers.provision_system(
        pool,
        request_context(),
        allocation_id=allocation,
        profile=systems_support.fault_inject_profile(),
        idempotency_key=key,
    )


async def _provision(world: Scene, allocation: str) -> tuple[UUID, Job]:
    response = await provision(world.pool, world.resolver(), allocation)
    assert response.status == "queued", response
    job = await JOBS.get(world.owner, UUID(response.object_id))
    assert job is not None
    return UUID(str(response.data["system_id"])), job


@asynccontextmanager
async def _admitted(url: str, dsn: Dsns, bucket: Bucket) -> AsyncGenerator[Metered]:
    manager = await asyncio.to_thread(SPAWN.Manager)
    try:
        async with (
            open_pool(url) as pool,
            await psycopg.AsyncConnection.connect(url, autocommit=True) as owner,
        ):
            resource = await empty_host(pool, owner)
            response = await request(pool, resource)
            assert response.status == "granted", response
            shared = (manager.dict(), manager.dict(), manager.dict())
            unset: Any = None  # until the System is requested
            world = Scene(JobKind.PROVISION, owner, pool, dsn, unset, unset, *shared, None)
            world.bucket = store = bucket.open()
            world.system, world.job = await _provision(world, response.object_id)
            case = Metered(world, response.object_id, resource, store)
            await case.reserved()
            try:
                yield case
            finally:
                case.let_go()
    finally:
        await asyncio.to_thread(manager.shutdown)


def run_metered(
    url: str,
    dsns: Dsns,
    bucket: Bucket,
    drive: Callable[[Metered], Awaitable[None]],
) -> None:
    """Drive one Allocation that was admitted, charged for its window, and asked for a System."""

    async def run() -> None:
        async with asyncio.timeout(120), _admitted(url, dsns, bucket) as case:
            await drive(case)

    asyncio.run(run())
