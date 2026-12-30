"""The KDIVE host ID that a host reports decides if it takes new work (#3941, ADR-0903)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.inventory import (
    FaultInjectInventory,
    FaultInjectReaper,
    synthetic_host_id,
)
from kdive.providers.infra.reaping import HostDomains, HostIdProblem
from kdive.reconciler.cleanup.provider_resources import provider_domain_reaping as sweep
from tests.db_waits import wait_until_any_backend_waiting
from tests.reconciler.conftest import FakeReaper, connect

pytestmark = pytest.mark.anyio

_A, _B = "host-a", "host-b"
_RESOLVER = cast(ProviderResolver, SimpleNamespace())  # no host here has a domain


@dataclass
class Hosts:
    """Two registered synthetic hosts and one reconciler process."""

    conn: psycopg.AsyncConnection
    pool: AsyncConnectionPool
    inventory: FaultInjectInventory = field(default_factory=FaultInjectInventory)
    warned: dict[str, set[str]] = field(default_factory=dict)

    async def register(self, name: str) -> None:
        await self.conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri) "
            "VALUES ('fault-inject', %s, 'p', 'c', 'available', 'fault-inject://local')",
            (name,),
        )

    async def sweep(self, *, on_demand: bool = False) -> None:
        async with self.pool.connection() as conn:
            await sweep.repair_leaked_domains(
                conn,
                FaultInjectReaper(self.inventory),
                _RESOLVER,
                host_id_warnings=None if on_demand else self.warned,
            )

    async def ids(self) -> dict[str, UUID | None]:
        cursor = await self.conn.execute("SELECT name, host_id FROM resources ORDER BY name")
        return {row[0]: row[1] for row in await cursor.fetchall()}

    async def blocks(self) -> dict[str, str | None]:
        cursor = await self.conn.execute("SELECT name, host_block FROM resources ORDER BY name")
        return {row[0]: row[1] for row in await cursor.fetchall()}

    async def accepted(self, name: str) -> UUID | None:
        cursor = await self.conn.execute(
            "SELECT accepted_host_id FROM resources WHERE name = %s", (name,)
        )
        row = await cursor.fetchone()
        assert row is not None
        return row[0]


@pytest.fixture
async def hosts(migrated_url: str) -> AsyncGenerator[Hosts]:
    async with (
        await connect(migrated_url) as conn,
        AsyncConnectionPool(migrated_url, min_size=1, max_size=2) as pool,
    ):
        fleet = Hosts(conn, pool)
        await fleet.register(_A)
        await fleet.register(_B)
        yield fleet


async def test_each_idle_host_gets_its_own_id(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    assert await hosts.blocks() == {_A: "not_read", _B: "not_read"}
    await hosts.sweep()
    assert await hosts.ids() == {_A: synthetic_host_id(_A), _B: synthetic_host_id(_B)}
    assert await hosts.blocks() == {_A: None, _B: None}
    assert caplog.messages == []


async def test_a_second_registration_of_one_host_shows_the_same_id(hosts: Hosts) -> None:
    hosts.inventory.set_host_id(_B, synthetic_host_id(_A))
    await hosts.sweep()
    assert await hosts.ids() == {_A: synthetic_host_id(_A), _B: synthetic_host_id(_A)}


@pytest.mark.parametrize("older_is_cordoned", [False, True])
async def test_of_two_rows_for_one_machine_one_is_open_and_stays_open(
    hosts: Hosts, older_is_cordoned: bool, caplog: pytest.LogCaptureFixture
) -> None:
    hosts.inventory.set_host_id(_B, synthetic_host_id(_A))
    await hosts.sweep()
    assert await hosts.blocks() == {_A: None, _B: "duplicate"}
    assert await hosts.accepted(_B) == synthetic_host_id(_A)  # its guests count on that machine
    (message,) = caplog.messages
    assert f"fault-inject {_B}: duplicate" in message
    # The other row does not take over by itself, whatever happens to the open one.
    if older_is_cordoned:
        await hosts.conn.execute("UPDATE resources SET cordoned = true WHERE name = %s", (_A,))
    else:
        await hosts.conn.execute("DELETE FROM resources WHERE name = %s", (_A,))
    await hosts.sweep()
    assert (await hosts.blocks())[_B] == "duplicate"


async def test_a_closed_host_stays_closed_when_the_old_id_returns(hosts: Hosts) -> None:
    await hosts.sweep()
    first = synthetic_host_id(_A)
    for reading, block in (
        (HostIdProblem.UNREADABLE, None),
        (HostIdProblem.MISSING, "missing"),
        (first, "missing"),
        (uuid4(), "changed"),  # it showed another machine (#3947)
    ):
        hosts.inventory.set_host_id(_A, reading)
        await hosts.sweep()
        assert (await hosts.blocks())[_A] == block
        assert await hosts.accepted(_A) == first  # what an operator compares a new one with


async def test_a_host_that_never_reported_an_id_opens_with_its_first_one(hosts: Hosts) -> None:
    """This is the upgrade: the host is closed until the installation step ran on it."""
    for reading in (HostIdProblem.UNREADABLE, HostIdProblem.MISSING):
        hosts.inventory.set_host_id(_A, reading)
        await hosts.sweep()
    assert await hosts.blocks() == {_A: "missing", _B: None}
    hosts.inventory.set_host_id(_A, synthetic_host_id(_A))
    await hosts.sweep()
    assert await hosts.blocks() == {_A: None, _B: None}


async def test_two_passes_cannot_open_two_rows_for_one_machine(
    hosts: Hosts, caplog: pytest.LogCaptureFixture, migrated_url: str
) -> None:
    machine = uuid4()
    hosts.inventory.set_host_id(_B, machine)
    async with await connect(migrated_url) as other, asyncio.timeout(30):
        async with other.transaction():
            await other.execute(
                "UPDATE resources SET accepted_host_id = %s, host_block = NULL WHERE name = %s",
                (machine, _A),
            )
            # Only the row of B is in this pass; the row of A is held by the other one.
            listed = HostDomains(ResourceKind.FAULT_INJECT, (), resource_name=_B, host_id=machine)

            async def second_pass() -> None:
                async with hosts.pool.connection() as conn:
                    await sweep.repair_leaked_domains(
                        conn, FakeReaper(listed), _RESOLVER, host_id_warnings=hosts.warned
                    )

            passing = asyncio.create_task(second_pass())
            await wait_until_any_backend_waiting(other)
        await passing
        assert await hosts.blocks() == {_A: None, _B: "not_read"}
        await second_pass()
    assert await hosts.blocks() == {_A: None, _B: "duplicate"}
    assert sum("duplicate" in message for message in caplog.messages) == 1


async def test_two_rows_with_one_address_get_the_id_of_that_host(hosts: Hosts) -> None:
    for name in ("libvirt-1", "libvirt-2"):
        await hosts.conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri) "
            "VALUES ('local-libvirt', %s, 'p', 'c', 'available', 'qemu:///system')",
            (name,),
        )
    host_id = uuid4()
    listed = HostDomains(ResourceKind.LOCAL_LIBVIRT, (), host_uri="qemu:///system", host_id=host_id)
    async with hosts.pool.connection() as conn:
        await sweep.repair_leaked_domains(conn, FakeReaper(listed), _RESOLVER, host_id_warnings={})
    stored = {_A: None, _B: None, "libvirt-1": host_id, "libvirt-2": host_id}
    assert await hosts.ids() == stored
    blocks = await hosts.blocks()
    assert (blocks["libvirt-1"], blocks["libvirt-2"]) == (None, "duplicate")


async def test_a_missing_id_empties_the_record_and_warns_once(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    await hosts.sweep()
    hosts.inventory.set_host_id(_A, HostIdProblem.MISSING)
    for _ in range(3):
        await hosts.sweep()
    assert await hosts.ids() == {_A: None, _B: synthetic_host_id(_B)}
    (message,) = caplog.messages
    assert f"fault-inject {_A}: missing, so the resource takes no new work" in message

    hosts.warned = {}  # another reconciler process
    await hosts.sweep()
    assert len(caplog.messages) == 2


async def test_an_unreadable_id_changes_nothing(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    await hosts.sweep()
    before = await hosts.ids()
    hosts.inventory.set_host_id(_A, HostIdProblem.UNREADABLE)
    for _ in range(2):
        await hosts.sweep()
        assert await hosts.ids() == before
    hosts.inventory.set_host_id(_A, synthetic_host_id(_A))
    await hosts.sweep()
    hosts.inventory.set_host_id(_A, HostIdProblem.UNREADABLE)
    await hosts.sweep()
    (message,) = caplog.messages  # a storage daemon that comes and goes is one problem
    assert "unreadable" in message


async def test_a_changed_id_is_stored_and_warned_about_without_naming_it(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await hosts.sweep()
    first, second = synthetic_host_id(_A), uuid4()
    # Two machines take turns behind one address.
    for host_id in (second, second, first, first, second):
        hosts.inventory.set_host_id(_A, host_id)
        await hosts.sweep()
        assert (await hosts.ids())[_A] == host_id
        assert (await hosts.blocks())[_A] == "changed"
    warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    (message,) = warnings
    assert "changed, so the resource takes no new work" in message
    assert str(first) not in caplog.text and str(second) not in caplog.text


async def test_a_repaired_host_warns_again_about_a_new_problem(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    await hosts.sweep()
    for _ in range(2):
        hosts.inventory.set_host_id(_A, HostIdProblem.MISSING)
        await hosts.sweep()
        hosts.inventory.set_host_id(_A, synthetic_host_id(_A))
        await hosts.sweep()
        await hosts.conn.execute("UPDATE resources SET host_block = NULL")  # accepted again
        await hosts.sweep()
    assert len(caplog.messages) == 2


async def test_an_on_demand_pass_stores_nothing(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    hosts.inventory.set_host_id(_B, HostIdProblem.MISSING)
    await hosts.sweep(on_demand=True)
    assert await hosts.ids() == {_A: None, _B: None}
    assert await hosts.blocks() == {_A: "not_read", _B: "not_read"}
    assert caplog.messages == []


async def test_two_hosts_with_one_label_each_get_their_warning(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    kind = ResourceKind.REMOTE_LIBVIRT
    uris = [f"qemu+tls://host.example/system?keepalive_interval={n}" for n in (5, 6)]
    for uri in uris:
        await hosts.conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri) "
            "VALUES ('remote-libvirt', %s, 'p', 'c', 'available', %s)",
            (uri[-1], uri),
        )
    listed = [
        HostDomains(kind, (), host_uri=uri, label="host", host_id=HostIdProblem.MISSING)
        for uri in uris
    ]
    async with hosts.pool.connection() as conn:
        for _ in range(2):
            await sweep.repair_leaked_domains(
                conn, FakeReaper(*listed), _RESOLVER, host_id_warnings=hosts.warned
            )
    assert sum("KDIVE host ID of" in message for message in caplog.messages) == 2


async def test_all_rows_of_one_machine_are_counted_together_before_one_opens(
    hosts: Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first reading of B comes after A was opened, but its slots count for A already."""
    machine = uuid4()
    for name in (_A, _B):
        hosts.inventory.set_host_id(name, machine)
    record, seen = sweep.record_reading, []

    async def watched(*args: Any) -> Any:
        blocks = await record(*args)
        seen.append((await hosts.accepted(_A), await hosts.accepted(_B)))
        return blocks

    monkeypatch.setattr(sweep, "record_reading", watched)
    await hosts.sweep()
    assert seen == [(machine, machine)] * 2
    assert await hosts.blocks() == {_A: None, _B: "duplicate"}


@pytest.mark.parametrize(
    ("then", "block"), [("same", None), ("other", "changed"), (HostIdProblem.MISSING, "missing")]
)
async def test_a_pass_that_stopped_after_the_first_step_is_continued(
    hosts: Hosts, then: str | HostIdProblem, block: str | None
) -> None:
    machine = uuid4()
    await hosts.conn.execute(
        "UPDATE resources SET accepted_host_id = %s WHERE name = %s", (machine, _A)
    )
    reading = then if isinstance(then, HostIdProblem) else machine if then == "same" else uuid4()
    hosts.inventory.set_host_id(_A, reading)
    await hosts.sweep()
    assert (await hosts.blocks())[_A] == block
    assert await hosts.accepted(_A) == machine


async def test_a_row_that_no_listed_host_belongs_to_is_named_once(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    async def add(kind: str, name: str, *, minutes: int = 0) -> UUID:
        cursor = await hosts.conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri, created_at) "
            "VALUES (%s, %s, 'p', 'c', 'available', 'test://x', now() + make_interval(mins => %s)) "
            "RETURNING id",
            (kind, name, minutes),
        )
        row = await cursor.fetchone()
        assert row is not None
        return row[0]

    lost = await add("local-libvirt", "lost")
    await add("byo-host", "exempt")
    await add("local-libvirt", "registered-during-the-listing", minutes=60)
    await hosts.sweep(on_demand=True)
    assert caplog.messages == []
    for _ in range(3):
        await hosts.sweep()
    (message,) = caplog.messages
    assert f"local-libvirt resource {lost}" in message and "host-id.md" in message


@pytest.mark.parametrize(
    ("reading", "block"),
    [
        (synthetic_host_id(_A), "duplicate"),
        (HostIdProblem.UNREADABLE, "duplicate"),
        (HostIdProblem.MISSING, "missing"),
        (uuid4(), "changed"),
    ],
    ids=["same", "unreadable", "missing", "other"],
)
async def test_a_duplicate_that_leads_to_another_machine_is_no_longer_one(
    hosts: Hosts, reading: UUID | HostIdProblem, block: str
) -> None:
    """Only then no guest is created there, and its records can be inspected."""
    hosts.inventory.set_host_id(_B, synthetic_host_id(_A))
    await hosts.sweep()
    hosts.inventory.set_host_id(_B, reading)
    await hosts.sweep()
    assert await hosts.blocks() == {_A: None, _B: block}
    assert await hosts.accepted(_B) == synthetic_host_id(_A)


async def test_two_hosts_that_exchange_their_addresses_are_both_closed(hosts: Hosts) -> None:
    await hosts.sweep()
    hosts.inventory.set_host_id(_A, synthetic_host_id(_B))
    hosts.inventory.set_host_id(_B, synthetic_host_id(_A))
    await hosts.sweep()
    assert await hosts.blocks() == {_A: "changed", _B: "changed"}
