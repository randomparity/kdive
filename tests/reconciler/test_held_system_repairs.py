"""No repair changes a System that an unfinished change holds (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.remote_module_attempt_obligations import (
    ModuleAttempt,
    RemoteModuleAttemptObligationRepository,
)
from kdive.domain.capacity.state import SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.infra.reaping import DumpVolume, HostDomains, OrphanedCapture, OwnedDomain
from kdive.reconciler.cleanup.provider_resources.capture_reaping import reap_orphaned_captures
from kdive.reconciler.cleanup.provider_resources.dump_volume_reaping import (
    reap_orphaned_dump_volumes,
)
from kdive.reconciler.cleanup.provider_resources.provider_domain_reaping import (
    repair_leaked_domains,
)
from kdive.reconciler.repairs import debug_sessions, systems
from kdive.reconciler.repairs.effects import settle_systems_of_ended_jobs
from kdive.reconciler.repairs.guest_crashes import find_guest_crashes
from tests.reconciler import capture_reaping_support as captures
from tests.reconciler.conftest import (
    FakeReaper,
    FakeResetter,
    connect,
    run_repair,
    seed_debug_session,
    seed_run,
    seed_system,
)
from tests.reconciler.recovery_support import seed_reprovision_job
from tests.support.effects import hold_system, release_hold, save_crash_request
from tests.support.object_store import INERT_OBJECT_STORE
from tests.support.open_hosts import accepted_id

type _Conn = psycopg.AsyncConnection
type _Repair = Callable[[_Conn], Awaitable[int]]
type _Seed = Callable[[_Conn], Awaitable[tuple[UUID, _Repair]]]
_ZERO = timedelta(0)


class _Volumes:
    def __init__(self, system: UUID) -> None:
        self._volume = DumpVolume(f"kdive-dump-{system}", system, 0.0)

    async def list_dump_volumes(self) -> list[DumpVolume]:
        return [self._volume]

    async def delete_dump_volume(self, name: str, *, expected_mtime_epoch_s: float) -> bool:
        return (name, expected_mtime_epoch_s) == (self._volume.name, self._volume.mtime_epoch_s)


class _Captures:
    async def reclaim_capture(self, capture: OrphanedCapture) -> bool:
        return True


def _stalled(state: SystemState, repair: _Repair) -> _Seed:
    async def seed(conn: _Conn) -> tuple[UUID, _Repair]:
        return await seed_system(conn, system_state=state), repair

    return seed


async def _reprovision(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn, system_state=SystemState.REPROVISIONING)
    await seed_reprovision_job(conn, system, state="failed")

    async def repair(conn: _Conn) -> int:
        return await settle_systems_of_ended_jobs(conn, INERT_OBJECT_STORE)

    return system, repair


async def _snapshot(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn)
    await conn.execute(
        "INSERT INTO snapshots (principal, project, system_id, name, include_memory, state) "
        "VALUES ('alice', 'proj', %s, 's', false, 'creating')",
        (system,),
    )
    return system, systems.repair_stalled_creating_snapshots


async def _device(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn)
    await conn.execute(
        "INSERT INTO system_devices (system_id, kind, state, settle_deadline) "
        "VALUES (%s, 'nic', 'plugging', now())",
        (system,),
    )
    return system, systems.repair_stalled_device_ops


async def _obligation(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn, system_state=SystemState.TORN_DOWN)
    attempt = ModuleAttempt(
        system_id=system, run_id=await seed_run(conn, system), operation_nonce="a" * 32
    )
    assert await RemoteModuleAttemptObligationRepository().open_mutation_obligation(conn, attempt)
    return system, systems.repair_leaked_mutation_obligations


async def _session(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn)
    await seed_debug_session(conn, await seed_run(conn, system), heartbeat_ago=timedelta(hours=1))
    return system, lambda c: debug_sessions.repair_dead_sessions(
        c, timedelta(minutes=5), FakeResetter()
    )


async def _domain(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn, system_state=SystemState.TORN_DOWN)
    leaked = OwnedDomain(domain_name(system), system)
    host = HostDomains(
        ResourceKind.LOCAL_LIBVIRT,
        (leaked,),
        host_uri="qemu:///system",
        host_id=await accepted_id(conn, system),
    )
    runtime = build_runtime(invocation=ProviderInvocation.synchronous())
    resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
    return system, lambda c: repair_leaked_domains(c, FakeReaper(host), resolver)


async def _dump_volume(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn)

    async def repair(c: _Conn) -> int:
        return (await reap_orphaned_dump_volumes(c, _Volumes(system), _ZERO)).reaped

    return system, repair


async def _capture(conn: _Conn) -> tuple[UUID, _Repair]:
    system, run = await captures.seed_chain(conn)
    await captures.seed_capture_job(conn, run)

    async def repair(c: _Conn) -> int:
        outcome = await reap_orphaned_captures(
            c,
            {captures.REMOTE: _Captures()},
            settle=captures.SETTLE,
            batch=5,
            retry_base=_ZERO,
            retry_cap=_ZERO,
        )
        return outcome.reaped

    return system, repair


async def _crashing(conn: _Conn) -> tuple[UUID, _Repair]:
    system = await seed_system(conn, system_state=SystemState.CRASHING)
    inventory = FaultInjectInventory()
    inventory.change_guest(f"kdive-{system}", FakeGuest.crashed)
    await save_crash_request(conn, system, "0:0")
    runtime = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
    resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
    return system, lambda c: find_guest_crashes(c, resolver)


_LANES: dict[str, _Seed] = {
    "tearing_down": _stalled(SystemState.TEARING_DOWN, systems.repair_stalled_tearing_down_systems),
    "crashing": _crashing,
    "restoring": _stalled(SystemState.RESTORING, systems.repair_stalled_restoring_systems),
    "reprovisioning": _reprovision,
    "snapshot": _snapshot,
    "device": _device,
    "mutation_obligation": _obligation,
    "debug_session": _session,
    "domain": _domain,
    "dump_volume": _dump_volume,
    "capture": _capture,
}


@pytest.mark.parametrize("operation", ["teardown", "debug_detach"])
@pytest.mark.parametrize("lane", _LANES)
def test_a_repair_waits_until_the_hold_is_released(
    migrated_url: str, authority_role_dsns: Callable[[str], str], lane: str, operation: str
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as owner,
            AsyncConnectionPool(authority_role_dsns("kdive_reconciler"), min_size=1) as pool,
        ):
            system, repair = await _LANES[lane](owner)
            effect, _worker = await hold_system(owner, system, operation=operation)
            assert await run_repair(pool, repair) == 0
            await release_hold(owner, effect)
            assert await run_repair(pool, repair) == 1

    asyncio.run(drive())
