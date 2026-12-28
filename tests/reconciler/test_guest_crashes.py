"""The reconciler looks for a crash after its job has ended, and counts nothing else (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import DebugSessionState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.ports.guest_crash import CrashAnswer
from kdive.reconciler.repairs.guest_crashes import find_guest_crashes
from tests.reconciler.conftest import connect, run_repair, seed_debug_session, seed_run, seed_system
from tests.support.effects import save_crash_request

type _Conn = psycopg.AsyncConnection
type _Dsns = Callable[[str], str]


class _Inventory(FaultInjectInventory):
    broken: str | None = None

    def crashed_since(self, domain_name: str, mark: str) -> CrashAnswer:
        if domain_name == self.broken:
            raise CategorizedError("no answer", category=ErrorCategory.CONTROL_FAILURE)
        return super().crashed_since(domain_name, mark)


async def _crashing(conn: _Conn, inventory: FaultInjectInventory) -> UUID:
    """Seed a System whose guest crashed after the request, but whose job did not see it."""
    system = await seed_system(conn, system_state=SystemState.CRASHING)
    await save_crash_request(conn, system, "0:0")
    inventory.change_guest(f"kdive-{system}", FakeGuest.crashed)
    return system


async def _states(conn: _Conn) -> dict[UUID, str]:
    cursor = await conn.execute("SELECT id, state FROM systems")
    return dict(await cursor.fetchall())


def _drive(
    url: str,
    dsns: _Dsns,
    drive: Callable[[_Conn, _Inventory, Callable[[], Awaitable[int]]], Awaitable[None]],
    *,
    role: str = "kdive_reconciler",
) -> None:
    async def run() -> None:
        inventory = _Inventory()
        runtime = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
        resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
        async with (
            await connect(url) as owner,
            AsyncConnectionPool(dsns(role), min_size=1) as pool,
        ):

            async def look() -> int:
                return await run_repair(pool, lambda conn: find_guest_crashes(conn, resolver))

            await drive(owner, inventory, look)

    asyncio.run(run())


@pytest.mark.parametrize("role", ["kdive_reconciler", "kdive_server"])
def test_a_crash_seen_later_is_saved_with_its_audit_and_ends_the_sessions(
    migrated_url: str, authority_role_dsns: _Dsns, role: str
) -> None:
    async def drive(owner: _Conn, inventory: _Inventory, look: Any) -> None:
        system = await _crashing(owner, inventory)
        run = await seed_run(owner, system)
        await seed_debug_session(owner, run, state=DebugSessionState.LIVE)
        assert await look() == 1
        assert await look() == 0
        assert await _states(owner) == {system: "crashed"}
        cursor = await owner.execute(
            "SELECT (SELECT seen_at IS NOT NULL FROM guest_crashes), "
            "(SELECT state FROM debug_sessions), "
            "(SELECT array_agg(transition ORDER BY transition) FROM audit_log "
            " WHERE principal = 'system:reconciler')"
        )
        assert await cursor.fetchone() == (
            True,
            "detached",
            ["crashing->crashed", "live->detached"],
        )

    _drive(migrated_url, authority_role_dsns, drive, role=role)


@pytest.mark.parametrize("state", ["queued", "running"])
def test_the_job_looks_first(migrated_url: str, authority_role_dsns: _Dsns, state: str) -> None:
    async def drive(owner: _Conn, inventory: _Inventory, look: Any) -> None:
        system = await _crashing(owner, inventory)
        await owner.execute(
            "INSERT INTO jobs (kind, payload, state, max_attempts, worker_id, lease_expires_at, "
            "authorizing, dedup_key) "
            "VALUES ('force_crash', %s, %s, 3, 'w', now() - interval '1 minute', '{}', 'crash')",
            (Jsonb({"system_id": str(system)}), state),
        )
        assert await look() == 0
        await owner.execute("UPDATE jobs SET state = 'canceled' WHERE dedup_key = 'crash'")
        assert await look() == 1

    _drive(migrated_url, authority_role_dsns, drive)


def test_only_a_seen_crash_counts(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(owner: _Conn, inventory: _Inventory, look: Any) -> None:
        healthy = await seed_system(owner, system_state=SystemState.CRASHING)
        await save_crash_request(owner, healthy, "0:0")
        unrecorded = await seed_system(owner, system_state=SystemState.CRASHING)
        inventory.change_guest(f"kdive-{unrecorded}", FakeGuest.crashed)
        broken = await _crashing(owner, inventory)
        inventory.broken = f"kdive-{broken}"
        crashed = await _crashing(owner, inventory)
        assert await look() == 1
        assert await _states(owner) == {
            healthy: "crashing",
            unrecorded: "crashing",
            broken: "crashing",
            crashed: "crashed",
        }

    _drive(migrated_url, authority_role_dsns, drive)
