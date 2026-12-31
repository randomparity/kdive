"""Shared debug-session test builders and database seeders."""

from __future__ import annotations

import asyncio
import copy
import os
import tempfile
import weakref
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.db.repositories import ALLOCATIONS, DEBUG_SESSIONS, INVESTIGATIONS, RUNS, SYSTEMS
from kdive.domain.capacity.state import (
    AllocationState,
    DebugSessionState,
    InvestigationState,
    RunState,
    SystemState,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.lifecycle.records import Allocation, DebugSession, Investigation, Run, System
from kdive.domain.platform.arch_traits import arch_traits
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools.debug.operations.runtime import DebugEngineRuntime, DebugRuntimeResolver
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.resource_registration import register_discovered_resource
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery
from kdive.providers.local_libvirt.profile_policy import LocalLibvirtProfilePolicy
from kdive.providers.ports.debug import AttachSeam, DebuggerStalled, GdbMiEngine
from kdive.providers.ports.lifecycle import TransportHandleData, TransportHandleKind
from kdive.security.authz.rbac import Role
from kdive.services.debug.changes import DebugChanges, GuestExecution, Leave
from tests.providers.local_libvirt.fakes import FakeLibvirtConn
from tests.support.effects import add_service_run, save_install

FIXED_TIME = datetime(2026, 1, 1, tzinfo=UTC)

PROFILE_POLICY = LocalLibvirtProfilePolicy()

PROFILE: dict[str, Any] = {
    "schema_version": 1,
    "arch": "x86_64",
    "vcpu": 4,
    "memory_mb": 4096,
    "disk_gb": 20,
    "boot_method": "direct-kernel",
    "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
    "provider": {
        "local-libvirt": {
            "domain_xml_params": {"machine": "q35"},
            "rootfs": {
                "kind": "local",
                "path": "/var/lib/kdive/rootfs/fedora-40.qcow2",
            },
            "crashkernel": "256M",
        }
    },
}


# Native gdbstub debug proofs against a real domain are proven on x86_64 and ppc64le (#2740; the
# ppc64le single-step advance modes are refused with single_step_unsupported, ADR-0712).
_GDBSTUB_PROVEN_ARCHES = frozenset({"x86_64", "ppc64le"})


def require_live_gdbstub_arch() -> str:
    """Resolve the host arch, skipping with a named reason where gdbstub debug is unproven.

    KVM refuses to define a guest whose ``<os type arch=...>`` differs from the host, so the live
    debug tests take their guest arch from ``os.uname()`` rather than ``PROFILE``'s fixed
    ``x86_64`` (#2695). This keeps the native live suite from failing -- rather than skipping --
    on a host arch it cannot yet validate.
    """
    arch = os.uname().machine
    if arch not in _GDBSTUB_PROVEN_ARCHES:
        pytest.skip(
            f"native gdbstub debug live tests are unproven on {arch!r} guests "
            "(proven on x86_64 and ppc64le; other architectures unproven)"
        )
    return arch


def live_profile(arch: str) -> dict[str, Any]:
    """Build the live-only provisioning profile for ``arch`` (host-resolved, not pinned).

    Unlike ``PROFILE`` -- fixed x86_64 for the unit-test consumers that never touch a real host --
    this takes its machine type from ``arch_traits`` rather than a pinned ``q35``, so a live guest
    matches what KVM will actually accept on this host.
    """
    profile = copy.deepcopy(PROFILE)
    profile["arch"] = arch
    machine = arch_traits(arch).machine
    profile["provider"]["local-libvirt"]["domain_xml_params"] = {"machine": machine}
    return profile


def request_context(
    role: Role | None = Role.OPERATOR, *, projects: tuple[str, ...] = ("proj",)
) -> RequestContext:
    """Build the shared debug-test request context."""
    roles = {"proj": role} if role is not None else {}
    return RequestContext(principal="user-1", agent_session="s", projects=projects, roles=roles)


def live_session() -> DebugSession:
    """Build a live gdbstub session that is in no database."""
    return DebugSession(
        id=UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        run_id=uuid4(),
        state=DebugSessionState.LIVE,
        transport="gdbstub",
        transport_handle="gdbstub://127.0.0.1:1",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        principal="test",
        project="test",
    )


@asynccontextmanager
async def pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    """Open and close the debug-test connection pool."""
    connection_pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await connection_pool.open()
    try:
        yield connection_pool
    finally:
        await connection_pool.close()


async def granted_allocation(pool: AsyncConnectionPool) -> str:
    """Seed the shared local-libvirt Resource and granted Allocation graph."""
    discovery = LocalLibvirtDiscovery(
        host_uri="qemu:///system",
        connect=lambda: FakeLibvirtConn(),
        concurrent_allocation_cap=2,
    )
    async with pool.connection() as conn:
        resource = await register_discovered_resource(
            conn,
            discovery.list_resources()[0],
            pool="local-libvirt",
            cost_class="local",
        )
        allocation = await ALLOCATIONS.insert(
            conn,
            Allocation(
                id=uuid4(),
                created_at=FIXED_TIME,
                updated_at=FIXED_TIME,
                principal="user-1",
                project="proj",
                resource_id=resource.id,
                state=AllocationState.GRANTED,
            ),
        )
    return str(allocation.id)


async def seed_system(
    pool: AsyncConnectionPool,
    allocation_id: str,
    state: SystemState,
    *,
    profile: dict[str, Any] | None = None,
    accel: str | None = None,
    domain_name: str = "kdive-x",
) -> str:
    """Seed a System with the shared profile (or an explicit override) and requested state.

    ``profile`` defaults to the fixed x86_64 ``PROFILE``; the live gdbstub debug tests pass a
    host-resolved profile from ``live_profile`` instead (#2695). ``accel`` is the System's
    persisted accelerator, which keys the debug capability table (ADR-0712).
    """
    async with pool.connection() as conn:
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=FIXED_TIME,
                updated_at=FIXED_TIME,
                principal="user-1",
                project="proj",
                allocation_id=UUID(allocation_id),
                state=state,
                provisioning_profile=copy.deepcopy(profile if profile is not None else PROFILE),
                domain_name=domain_name,
                accel=accel,
            ),
        )
    return str(system.id)


async def seed_run(
    pool: AsyncConnectionPool,
    system_id: str,
    *,
    state: RunState = RunState.SUCCEEDED,
    booted: bool = True,
    boot_result: dict[str, Any] | None = None,
) -> str:
    """Seed an Investigation and Run, including a succeeded boot by default."""
    async with pool.connection() as conn:
        investigation = await INVESTIGATIONS.insert(
            conn,
            Investigation(
                id=uuid4(),
                created_at=FIXED_TIME,
                updated_at=FIXED_TIME,
                principal="user-1",
                project="proj",
                title="t",
                state=InvestigationState.ACTIVE,
            ),
        )
        run = await RUNS.insert(
            conn,
            Run(
                id=uuid4(),
                created_at=FIXED_TIME,
                updated_at=FIXED_TIME,
                principal="user-1",
                project="proj",
                investigation_id=investigation.id,
                system_id=UUID(system_id),
                target_kind=ResourceKind.LOCAL_LIBVIRT,
                state=state,
                build_profile={},
            ),
        )
        if booted:
            await save_install(conn, run.id)
            await conn.execute(
                "INSERT INTO run_steps (run_id, step, state, result) "
                "VALUES (%s, 'boot', 'succeeded', %s)",
                (run.id, Jsonb({} if boot_result is None else boot_result)),
            )
    return str(run.id)


async def seed_session(
    pool: AsyncConnectionPool,
    run_id: str,
    state: DebugSessionState,
    *,
    transport: str = "gdbstub",
) -> str:
    """Seed a DebugSession with the requested state and transport."""
    port = 22 if transport == "drgn-live" else 1234
    handle_kind = cast(TransportHandleKind, transport)
    async with pool.connection() as conn:
        session = await DEBUG_SESSIONS.insert(
            conn,
            DebugSession(
                id=uuid4(),
                created_at=FIXED_TIME,
                updated_at=FIXED_TIME,
                principal="user-1",
                project="proj",
                run_id=UUID(run_id),
                state=state,
                transport=transport,
                transport_handle=TransportHandleData(
                    kind=handle_kind,
                    host="127.0.0.1",
                    port=port,
                ).encode(),
            ),
        )
    return str(session.id)


async def seed_live_session(
    pool: AsyncConnectionPool,
    *,
    state: DebugSessionState,
    profile: dict[str, Any] | None = None,
    accel: str | None = None,
) -> str:
    """Seed the full attachable graph and return its DebugSession identifier."""
    allocation_id = await granted_allocation(pool)
    system_id = await seed_system(
        pool, allocation_id, SystemState.READY, profile=profile, accel=accel
    )
    run_id = await seed_run(pool, system_id)
    return await seed_session(pool, run_id, state)


async def _call_unrecorded[T](
    session: DebugSession,
    operation: object,
    call: Callable[[], T],
    request: object,
    failed: object,
) -> T:
    del session, operation, request, failed
    return await asyncio.to_thread(call)


async def _leave_unrecorded(
    _session_id: UUID, let_go: Callable[[Leave], None], _ctx: object
) -> GuestExecution:
    try:
        await asyncio.to_thread(let_go, Leave.RESUME)
    except DebuggerStalled:
        return "unknown"
    return "running"


def unrecorded_runtime(
    *, engine: GdbMiEngine, attach: AttachSeam, transcript_dir: Path
) -> DebugEngineRuntime:
    """Build a runtime that makes each change of the guest without saving it.

    It is for tests of the runtime itself. ``recorded_server`` saves the changes as the server does.
    """
    return DebugEngineRuntime(
        engine=engine,
        attach=attach,
        transcript_dir=transcript_dir,
        record=_call_unrecorded,
        leave=_leave_unrecorded,
    )


def idle_changes() -> DebugChanges:
    """Build a recorder for a test that changes no guest. It has no database."""
    return DebugChanges(cast(AsyncConnectionPool, Mock()), SecretStr("credential"))


class _FixedRuntimes:
    def __init__(self, runtime: DebugEngineRuntime) -> None:
        self._runtime = runtime

    async def runtime_for_session(self, _pool: object, _session_id: object) -> DebugEngineRuntime:
        return self._runtime

    def runtime_for_binding(self, _binding: object, *, object_id: str) -> DebugEngineRuntime:
        del object_id
        return self._runtime

    async def own_run(self, conn: AsyncConnection, _runtime: object) -> UUID:
        return (await add_service_run(conn, "server"))[0]


def fixed_runtimes(runtime: DebugEngineRuntime | None = None) -> DebugRuntimeResolver:
    """Build a resolver that gives ``runtime``, or one without gdb, to every session."""
    if runtime is None:
        runtime = unrecorded_runtime(engine=Mock(), attach=Mock(), transcript_dir=Path())
    return cast(DebugRuntimeResolver, _FixedRuntimes(runtime))


async def recorded_server(
    pool: AsyncConnectionPool, **debug: Any
) -> tuple[ProviderResolver, DebugRuntimeResolver]:
    """Move the seeded session to the fake provider and to a recorded server, which saves changes.

    ``debug`` replaces parts of the fake debugger, such as its ``engine``. Transcripts go to a
    temporary directory, which is removed with ``pool``.
    """
    async with pool.connection() as conn:
        run, credential = await add_service_run(conn, "server")
        await conn.execute("UPDATE debug_sessions SET service_run = %s", (run,))
        # The seeded allocation is not in use yet, which a debug session never sees.
        await conn.execute("UPDATE allocations SET state = 'active'")
        await conn.execute("UPDATE resources SET kind = 'fault-inject'")
        cursor = await conn.execute("SELECT id, domain_name FROM systems")
        row = await cursor.fetchone()
    assert row is not None
    inventory = FaultInjectInventory()
    inventory.record(row[0], row[1])
    provider = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
    assert provider.debug is not None
    provider = replace(provider, debug=replace(provider.debug, **debug))
    resolver = ProviderResolver({ResourceKind.FAULT_INJECT: provider})
    transcripts = tempfile.TemporaryDirectory()
    weakref.finalize(pool, transcripts.cleanup)
    changes = DebugChanges(pool, credential)
    return resolver, DebugRuntimeResolver(
        resolver, changes=changes, transcript_dir=Path(transcripts.name)
    )
