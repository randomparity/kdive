"""A leaked domain is removed on an exact match only; others block the host (#3941, ADR 0111)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.infra.reaping import HostDomains, HostIdProblem, OwnedDomain
from kdive.providers.shared.runtime_paths import domain_name_for, libvirt_system_handle
from kdive.reconciler.cleanup.provider_resources import provider_domain_reaping as sweep
from tests.db_waits import wait_until_any_backend_waiting
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import hold_system, release_hold

pytestmark = pytest.mark.anyio

_URI = "qemu:///system"
_HOST_ID = uuid4()
_OWNER = {"principal": "alice", "agent_session": None, "project": "proj"}
_RESOLVER = cast(
    ProviderResolver,
    SimpleNamespace(
        resolve=lambda _: SimpleNamespace(
            system_handle=libvirt_system_handle, change_recovery=object()
        )
    ),
)
type _Then = Callable[[], Awaitable[Any]]


@dataclass
class Fleet:
    """The hosts as the provider sees them, and the database that the sweep compares them with."""

    conn: psycopg.AsyncConnection
    pool: AsyncConnectionPool
    domains: dict[str, UUID | None] = field(default_factory=dict)
    answers: bool = True
    host_id: UUID | HostIdProblem = _HOST_ID
    after_listing: _Then | None = None
    warned: set[str] = field(default_factory=set)

    async def list_owned(
        self, registered: Collection[tuple[ResourceKind, str]] = ()
    ) -> list[HostDomains]:
        del registered
        domains = tuple(OwnedDomain(name, tag) for name, tag in self.domains.items())
        if self.after_listing is not None:
            await self.after_listing()
        kind = ResourceKind.LOCAL_LIBVIRT
        host = HostDomains(kind, domains, host_uri=_URI, host_id=self.host_id)
        return [host] if self.answers else []

    async def system(
        self, state: SystemState = SystemState.TORN_DOWN, *, job: str | None = "succeeded"
    ) -> UUID:
        """Add a System with its own host row and, unless ``job`` is ``None``, its last teardown."""
        lease = (
            AllocationState.RELEASED if state is SystemState.TORN_DOWN else AllocationState.ACTIVE
        )
        system = await seed_system(self.conn, system_state=state, alloc_state=lease)
        await self.conn.execute(
            "UPDATE resources SET accepted_host_id = %s, host_block = 'duplicate' "
            "WHERE host_uri = %s",
            (_HOST_ID, _URI),
        )
        if job is not None:
            await self.conn.execute(
                "INSERT INTO jobs (kind, state, max_attempts, authorizing, dedup_key, payload) "
                "VALUES ('teardown', %s, 3, %s, %s, '{}')",
                (job, Jsonb(_OWNER), f"{system}:teardown"),
            )
        return system

    async def leak(self, state: SystemState = SystemState.TORN_DOWN, **kwargs: Any) -> UUID:
        """Add a System whose tagged domain is still there."""
        system = await self.system(state, **kwargs)
        self.domains[domain_name_for(system)] = system
        return system

    async def sweep(self) -> int:
        async with self.pool.connection() as conn:
            return await sweep.repair_leaked_domains(
                conn, self, _RESOLVER, unregistered=self.warned
            )

    async def records(self) -> dict[str, str]:
        """The records of the one host, which every row for it must carry."""
        cursor = await self.conn.execute(
            "SELECT leaked_domains FROM resources WHERE host_uri = %s", (_URI,)
        )
        rows = [row[0] for row in await cursor.fetchall()]
        assert all(row == rows[0] for row in rows)
        return rows[0]

    async def jobs(self) -> list[str]:
        cursor = await self.conn.execute("SELECT state FROM jobs WHERE dedup_key LIKE '%:teardown'")
        return [row[0] for row in await cursor.fetchall()]

    async def end_job(self, state: str) -> None:
        await self.conn.execute("UPDATE jobs SET state = %s WHERE state = 'queued'", (state,))


@pytest.fixture
async def fleet(migrated_url: str) -> AsyncGenerator[Fleet]:
    async with (
        await connect(migrated_url) as conn,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool,
    ):
        yield Fleet(conn, pool)


@pytest.mark.parametrize("job", [None, "succeeded"])
@pytest.mark.parametrize("state", [SystemState.TORN_DOWN, SystemState.FAILED])
async def test_an_exact_match_is_queued_once_and_forgotten_when_gone(
    fleet: Fleet, state: SystemState, job: str | None
) -> None:
    system = await fleet.leak(state, job=job)
    name = domain_name_for(system)
    assert await fleet.sweep() == 1
    assert await fleet.jobs() == ["queued"]
    assert await fleet.records() == {name: "removing"}
    cursor = await fleet.conn.execute(
        "SELECT s.state, l.principal, l.transition, j.payload->>'system_id' FROM systems s "
        "JOIN audit_log l ON l.object_id = s.id JOIN jobs j ON j.kind = 'teardown' WHERE s.id = %s",
        (system,),
    )
    expected = (state.value, "system:reconciler", "teardown:queued", str(system))
    assert await cursor.fetchall() == [expected]

    fleet.warned = set()  # another reconciler process
    assert await fleet.sweep() == 0
    assert await fleet.records() == {name: "removing"}

    await fleet.end_job("succeeded")
    fleet.domains.clear()
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({}, ["succeeded"])


@pytest.mark.parametrize("ended", ["succeeded", "failed", "canceled"])
async def test_a_domain_that_survives_its_teardown_is_left_to_an_operator(
    fleet: Fleet, ended: str
) -> None:
    name = domain_name_for(await fleet.leak())
    assert await fleet.sweep() == 1
    await fleet.end_job(ended)
    assert [await fleet.sweep() for _ in range(2)] == [0, 0]
    assert await fleet.records() == {name: "uninspected"}
    assert await fleet.jobs() == [ended]


async def test_a_domain_that_returns_after_its_removal_is_left_to_an_operator(fleet: Fleet) -> None:
    system = await fleet.leak()
    name = domain_name_for(system)
    assert await fleet.sweep() == 1
    await fleet.end_job("succeeded")
    fleet.domains.clear()
    await fleet.sweep()
    assert await fleet.records() == {}
    fleet.domains[name] = system
    assert [await fleet.sweep() for _ in range(2)] == [0, 0]
    assert (await fleet.records(), await fleet.jobs()) == ({name: "uninspected"}, ["succeeded"])


async def test_a_provider_that_refuses_teardown_gets_no_job(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = SimpleNamespace(system_handle=libvirt_system_handle, change_recovery=None)
    monkeypatch.setattr(_RESOLVER, "resolve", lambda _: runtime)
    name = domain_name_for(await fleet.leak())
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({name: "uninspected"}, ["succeeded"])


async def test_a_failed_removal_of_a_failed_system_is_left_to_an_operator(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    """The failed teardown makes the System count as remaining, but its removal has ended."""
    caplog.set_level(logging.WARNING, logger=sweep.__name__)
    system = await fleet.leak(SystemState.FAILED)
    assert await fleet.sweep() == 1
    change, _worker = await hold_system(fleet.conn, system)
    assert await fleet.sweep() == 0
    assert await fleet.records() == {domain_name_for(system): "removing"}
    await release_hold(fleet.conn, change, result="partial")
    await fleet.end_job("failed")
    assert [await fleet.sweep() for _ in range(2)] == [0, 0]
    assert await fleet.records() == {domain_name_for(system): "uninspected"}
    assert await fleet.jobs() == ["failed"]
    (message,) = caplog.messages
    assert "teardown of its System is failed" in message


async def _name_only(fleet: Fleet) -> None:
    fleet.domains[domain_name_for(await fleet.system())] = None


async def _tag_of_another_gone_system(fleet: Fleet) -> None:
    fleet.domains[domain_name_for(await fleet.system())] = await fleet.system()


async def _tag_of_a_live_system(fleet: Fleet) -> None:
    ready = await fleet.system(SystemState.READY, job=None)
    fleet.domains[domain_name_for(await fleet.system())] = ready


async def _no_system(fleet: Fleet) -> None:
    await fleet.system()
    system = uuid4()
    fleet.domains[domain_name_for(system)] = system


async def _nothing_usable(fleet: Fleet) -> None:
    await fleet.system()
    fleet.domains["renamed-guest"] = None


async def _other_host(fleet: Fleet) -> None:
    system = await fleet.leak()
    await fleet.conn.execute(
        "UPDATE resources SET host_uri = 'qemu+tls://other/system', "
        "accepted_host_id = gen_random_uuid()"
    )
    await fleet.system()
    assert domain_name_for(system) in fleet.domains


async def _after_an_automatic_teardown(fleet: Fleet) -> None:
    """Also the System's first teardown can have the mark of an automatic one."""
    await fleet.leak()
    await fleet.conn.execute("UPDATE jobs SET payload = '{\"automatic_teardown_replay_v1\": true}'")


async def _untagged_after_an_automatic_teardown(fleet: Fleet) -> None:
    await _after_an_automatic_teardown(fleet)
    fleet.domains = dict.fromkeys(fleet.domains)


async def _failed_teardown(fleet: Fleet) -> None:
    await fleet.leak(job="failed")


async def _canceled_teardown(fleet: Fleet) -> None:
    await fleet.leak(job="canceled")


async def _unknown_teardown(fleet: Fleet) -> None:
    change, _worker = await hold_system(fleet.conn, await fleet.leak())
    await release_hold(fleet.conn, change, result="unknown")


async def _then(fleet: Fleet, operation: str, result: str) -> None:
    (system,) = fleet.domains.values()
    assert system is not None
    change, _worker = await hold_system(fleet.conn, system, operation=operation)
    await release_hold(fleet.conn, change, result=result)


async def _unknown_teardown_then_nothing(fleet: Fleet) -> None:
    await _unknown_teardown(fleet)
    await _then(fleet, "teardown", "nothing")


async def _unknown_teardown_then_a_key_change(fleet: Fleet) -> None:
    await _unknown_teardown(fleet)
    await _then(fleet, "authorize_ssh_key", "completed")


_NOT_EXACT = [
    pytest.param(_name_only, "no usable ownership tag", id="name-only"),
    pytest.param(_tag_of_another_gone_system, "another domain name", id="tag-of-another"),
    pytest.param(_tag_of_a_live_system, "another domain name", id="tag-of-a-live-system"),
    pytest.param(_no_system, "no such System", id="no-system"),
    pytest.param(_nothing_usable, "neither its tag nor its name", id="nothing-usable"),
    pytest.param(_other_host, "belongs to another host", id="other-host"),
    pytest.param(_after_an_automatic_teardown, "no automatic repeat left", id="no-repeat-left"),
    pytest.param(
        _untagged_after_an_automatic_teardown, "no usable ownership tag", id="untagged-no-repeat"
    ),
    pytest.param(_failed_teardown, "teardown of its System is failed", id="failed-teardown"),
    pytest.param(_canceled_teardown, "teardown of its System is canceled", id="canceled-teardown"),
    pytest.param(_unknown_teardown, "is unknown", id="unknown-teardown"),
    pytest.param(_unknown_teardown_then_nothing, "is unknown", id="unknown-then-nothing"),
    pytest.param(_unknown_teardown_then_a_key_change, "is unknown", id="unknown-then-a-key"),
]


@pytest.mark.parametrize(("given", "reason"), _NOT_EXACT)
async def test_anything_else_is_reported_once_and_left_alone(
    fleet: Fleet,
    given: Callable[[Fleet], Awaitable[None]],
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=sweep.__name__)
    await given(fleet)
    (name,) = fleet.domains
    before = await fleet.jobs()
    assert [await fleet.sweep() for _ in range(2)] == [0, 0]
    assert await fleet.jobs() == before
    assert await fleet.records() == {name: "uninspected"}
    (message,) = caplog.messages
    assert name in message and reason in message

    fleet.domains.clear()  # a domain that is gone does not end the block
    await fleet.sweep()
    assert await fleet.records() == {name: "uninspected"}


async def test_the_domain_of_an_authority_owned_system_is_left_alone(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def owned(_conn: object, _system: UUID) -> object:
        return object()

    monkeypatch.setattr(sweep, "authority_system_binding", owned)
    name = domain_name_for(await fleet.leak())
    assert await fleet.sweep() == 0
    assert await fleet.records() == {name: "uninspected"}


@pytest.mark.parametrize("state", [s for s in SystemState if s is not SystemState.TORN_DOWN])
async def test_the_domain_of_a_system_that_may_exist_is_not_leaked(
    fleet: Fleet, state: SystemState
) -> None:
    system = await fleet.leak(state, job=None)
    if state is SystemState.FAILED:
        change, _worker = await hold_system(fleet.conn, system, operation="provision")
        await release_hold(fleet.conn, change, result="partial")
    fleet.domains = {domain_name_for(system): None}  # also without its tag
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({}, [])


async def test_the_domain_of_a_held_system_is_not_touched(fleet: Fleet) -> None:
    await hold_system(fleet.conn, await fleet.leak())
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({}, ["succeeded"])


async def test_a_queued_teardown_is_waited_for(fleet: Fleet) -> None:
    await fleet.leak(job="queued")
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({}, ["queued"])


@pytest.mark.parametrize("changed", ["systems", "jobs", "effects"])
async def test_a_system_that_changed_since_the_listing_waits_for_the_next(
    fleet: Fleet, changed: str
) -> None:
    """The listing shows a guest whose teardown is saved before the sweep looks at its System."""
    system = await fleet.leak()

    async def change() -> None:
        if changed == "effects":
            effect, _worker = await hold_system(fleet.conn, system)
            await release_hold(fleet.conn, effect, result="completed")
        elif changed == "jobs":
            await fleet.conn.execute("UPDATE jobs SET result_ref = 'saved'")
        else:
            await fleet.conn.execute(
                "UPDATE systems SET domain_name = %s", (domain_name_for(system),)
            )

    fleet.after_listing = change
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({}, ["succeeded"])


async def test_a_change_that_begins_before_the_lock_stops_the_removal(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first look takes no lock, so everything is checked again under it."""
    system = await fleet.leak()
    look = sweep._problem
    looks = 0

    async def then_begin(*args: Any) -> str | None:
        nonlocal looks
        looks += 1
        found = await look(*args)
        if looks == 1:
            await hold_system(fleet.conn, system)
        return found

    monkeypatch.setattr(sweep, "_problem", then_begin)
    assert await fleet.sweep() == 0
    assert (looks, await fleet.records(), await fleet.jobs()) == (2, {}, ["succeeded"])


@pytest.mark.parametrize(
    "reading", [uuid4(), *HostIdProblem], ids=["other", "missing", "unreadable"]
)
async def test_an_on_demand_pass_uses_only_a_listing_with_the_accepted_id(
    fleet: Fleet, reading: UUID | HostIdProblem
) -> None:
    """The server may run on another machine, whose domains say nothing about this host."""
    name = domain_name_for(await fleet.leak())
    renamed = {"renamed-guest": None}
    fleet.host_id = reading
    fleet.domains |= renamed
    assert await fleet.sweep() == 0
    assert (await fleet.records(), await fleet.jobs()) == ({}, ["succeeded"])

    fleet.host_id = _HOST_ID
    assert await fleet.sweep() == 1
    records = {name: "removing", "renamed-guest": "uninspected"}
    assert await fleet.records() == records

    fleet.host_id = reading  # the other machine does not have them, which does not end the block
    fleet.domains.clear()
    await fleet.sweep()
    assert await fleet.records() == records


@pytest.mark.parametrize(
    ("reading", "used"),
    [(uuid4(), 0), (HostIdProblem.MISSING, 0), (HostIdProblem.UNREADABLE, 1), (_HOST_ID, 1)],
    ids=["other", "missing", "unreadable", "accepted"],
)
async def test_a_periodic_pass_leaves_the_domains_of_another_machine_alone(
    fleet: Fleet, reading: UUID | HostIdProblem, used: int
) -> None:
    """The address leads to another machine since the row was accepted."""
    await fleet.leak()
    fleet.host_id = reading
    async with fleet.pool.connection() as conn:
        queued = await sweep.repair_leaked_domains(conn, fleet, _RESOLVER, host_id_warnings={})
    assert (queued, len(await fleet.records())) == (used, used)


@pytest.mark.parametrize(
    ("reading", "cleared"),
    [(uuid4(), False), (HostIdProblem.MISSING, False), (_HOST_ID, True)],
    ids=["other", "missing", "accepted"],
)
async def test_a_periodic_pass_ends_no_block_because_another_machine_has_no_domains(
    fleet: Fleet, reading: UUID | HostIdProblem, cleared: bool
) -> None:
    await fleet.system()
    records = {"a": "removing", "b": "inspected"}
    await fleet.conn.execute("UPDATE resources SET leaked_domains = %s", (Jsonb(records),))
    fleet.host_id = reading
    async with fleet.pool.connection() as conn:
        await sweep.repair_leaked_domains(conn, fleet, _RESOLVER, host_id_warnings={})
    assert await fleet.records() == ({} if cleared else records)


@pytest.mark.parametrize(
    ("block", "reading"),
    [("not_read", HostIdProblem.MISSING), ("missing", HostIdProblem.UNREADABLE)],
)
async def test_a_periodic_pass_checks_a_host_that_never_had_an_id(
    fleet: Fleet, block: str, reading: HostIdProblem
) -> None:
    await fleet.leak()
    await fleet.conn.execute(
        "UPDATE resources SET accepted_host_id = NULL, host_block = %s", (block,)
    )
    fleet.host_id = reading
    async with fleet.pool.connection() as conn:
        assert await sweep.repair_leaked_domains(conn, fleet, _RESOLVER, host_id_warnings={}) == 1


async def test_the_guest_of_another_row_for_the_machine_is_not_leaked(fleet: Fleet) -> None:
    """Two addresses of one machine list the same domains; its System belongs to one of them."""
    ready = await fleet.leak(SystemState.READY, job=None)
    gone = await fleet.leak()
    await fleet.conn.execute(
        "UPDATE resources SET host_uri = 'qemu+tls://alias/system' WHERE id IN (SELECT "
        "a.resource_id FROM allocations a JOIN systems s ON s.allocation_id = a.id "
        "WHERE s.id = ANY(%s))",
        ([ready, gone],),
    )
    await fleet.system()  # the row whose address is listed
    assert await fleet.sweep() == 1
    assert await fleet.records() == {domain_name_for(gone): "removing"}


async def test_a_host_that_does_not_answer_proves_nothing(fleet: Fleet) -> None:
    await fleet.leak()
    await fleet.sweep()
    (removing,) = await fleet.records()
    fleet.domains["renamed-guest"] = None
    await fleet.sweep()
    await fleet.conn.execute(
        'UPDATE resources SET leaked_domains = leaked_domains || \'{"seen": "inspected"}\''
    )
    records = await fleet.records()
    assert records == {removing: "removing", "renamed-guest": "uninspected", "seen": "inspected"}
    fleet.domains, fleet.answers = {}, False
    assert await fleet.sweep() == 0
    assert await fleet.records() == records
    fleet.answers = True
    await fleet.sweep()
    assert await fleet.records() == {"renamed-guest": "uninspected"}


async def test_two_passes_at_once_do_not_lose_a_block(fleet: Fleet) -> None:
    """``ops.reconcile_now`` runs beside the reconciler; one of them can have an older listing."""
    await fleet.leak()
    await fleet.sweep()
    (name,) = await fleet.records()
    fleet.domains = {}
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks, fleet.conn.transaction():
        await fleet.conn.execute(
            "UPDATE resources SET leaked_domains = jsonb_build_object(%s::text, 'uninspected')",
            (name,),
        )
        tasks.create_task(fleet.sweep())
        await wait_until_any_backend_waiting(fleet.conn)
    assert await fleet.records() == {name: "uninspected"}


async def test_an_inspected_domain_stays_quiet_until_it_is_gone(fleet: Fleet) -> None:
    await _nothing_usable(fleet)
    await fleet.sweep()
    await fleet.conn.execute(
        'UPDATE resources SET leaked_domains = \'{"renamed-guest": "inspected"}\''
    )
    await fleet.sweep()
    assert await fleet.records() == {"renamed-guest": "inspected"}
    listed, fleet.domains = fleet.domains, {}
    await fleet.sweep()
    fleet.domains = listed
    await fleet.sweep()
    assert await fleet.records() == {"renamed-guest": "uninspected"}


async def test_a_failing_domain_does_not_hide_the_next(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    await fleet.leak()
    name = domain_name_for(await fleet.leak())
    look = sweep._problem

    async def fail_first(*args: Any) -> str | None:
        if args[4].name != name:
            raise RuntimeError("broken")
        return await look(*args)

    monkeypatch.setattr(sweep, "_problem", fail_first)
    assert await fleet.sweep() == 1
    assert await fleet.records() == {name: "removing"}


async def test_the_job_and_the_record_are_saved_together(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    await fleet.leak()

    async def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the audit row cannot be written")

    with monkeypatch.context() as patch:
        patch.setattr(sweep.audit, "record_system", fail)
        assert await fleet.sweep() == 0
        assert (await fleet.records(), await fleet.jobs()) == ({}, ["succeeded"])
    assert await fleet.sweep() == 1


async def test_a_host_without_a_row_is_reported_once(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    fleet.domains[domain_name_for(uuid4())] = None
    for _ in range(2):
        assert await fleet.sweep() == 0
    (message,) = caplog.messages
    assert "is not a registered host" in message


async def test_the_log_names_a_host_by_its_label(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def list_owned(_registered: object) -> list[HostDomains]:
        domains = (OwnedDomain("renamed-guest", None),)
        kind = ResourceKind.LOCAL_LIBVIRT
        return [HostDomains(kind, domains, host_uri=_URI, label="host-a", host_id=_HOST_ID)]

    monkeypatch.setattr(fleet, "list_owned", list_owned)
    caplog.set_level(logging.INFO, logger=sweep.__name__)
    await fleet.sweep()
    await fleet.system()
    await fleet.sweep()
    unregistered, uninspected = caplog.messages
    assert "host-a" in unregistered and "host-a" in uninspected
    assert _URI not in caplog.text


@pytest.mark.parametrize("block", ["missing", "changed"])
async def test_an_unreadable_id_does_not_bring_a_lost_host_back_into_the_sweep(
    fleet: Fleet, block: str
) -> None:
    await fleet.leak()
    records = {"a": "removing"}
    await fleet.conn.execute(
        "UPDATE resources SET leaked_domains = %s, host_block = %s", (Jsonb(records), block)
    )
    fleet.host_id = HostIdProblem.UNREADABLE
    async with fleet.pool.connection() as conn:
        assert await sweep.repair_leaked_domains(conn, fleet, _RESOLVER, host_id_warnings={}) == 0
    assert await fleet.records() == records
