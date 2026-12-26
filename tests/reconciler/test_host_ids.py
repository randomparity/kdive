"""The reconciler stores the KDIVE host ID that each host reports (#3941, ADR-0903)."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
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
    await hosts.sweep()
    assert await hosts.ids() == {_A: synthetic_host_id(_A), _B: synthetic_host_id(_B)}
    assert caplog.messages == []


async def test_a_second_registration_of_one_host_shows_the_same_id(hosts: Hosts) -> None:
    hosts.inventory.set_host_id(_B, synthetic_host_id(_A))
    await hosts.sweep()
    assert await hosts.ids() == {_A: synthetic_host_id(_A), _B: synthetic_host_id(_A)}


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


@pytest.mark.parametrize("problem", [HostIdProblem.MISSING, HostIdProblem.COPIED])
async def test_a_missing_or_copied_id_empties_the_record_and_warns_once(
    hosts: Hosts, problem: HostIdProblem, caplog: pytest.LogCaptureFixture
) -> None:
    await hosts.sweep()
    hosts.inventory.set_host_id(_A, problem)
    for _ in range(3):
        await hosts.sweep()
    assert await hosts.ids() == {_A: None, _B: synthetic_host_id(_B)}
    (message,) = caplog.messages
    assert f"fault-inject {_A} is {problem.value}" in message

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
    warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    (message,) = warnings
    assert "not the one that it reported before" in message
    assert str(first) not in caplog.text and str(second) not in caplog.text


async def test_a_repaired_host_warns_again_about_a_new_problem(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(2):
        hosts.inventory.set_host_id(_A, HostIdProblem.MISSING)
        await hosts.sweep()
        hosts.inventory.set_host_id(_A, synthetic_host_id(_A))
        await hosts.sweep()
        await hosts.sweep()
    assert len(caplog.messages) == 2


async def test_an_on_demand_pass_stores_nothing(
    hosts: Hosts, caplog: pytest.LogCaptureFixture
) -> None:
    hosts.inventory.set_host_id(_B, HostIdProblem.MISSING)
    await hosts.sweep(on_demand=True)
    assert await hosts.ids() == {_A: None, _B: None}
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
    assert len(caplog.messages) == 2
