"""debug.* tool tests — handlers called directly with an injected pool + fake Connector.

A `ready` System + a `succeeded` Run with a succeeded `boot` step is the attachable state;
the Connect provider is faked, so no socket/libvirt host is needed. The single-attach rule
is enforced per System (joined through `runs`), and `force_crash`-detach stays the control
plane's (#23) — these tests cover only the agent-initiated start/end paths.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import replace
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.db.repositories import RUNS, SYSTEMS
from kdive.domain.capacity.state import (
    DebugSessionState,
    RunState,
    SystemState,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.mcp.auth import RequestContext
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.introspection import gate as introspect_gate
from kdive.mcp.tools.debug.operations.runtime import DebugRuntimeResolver
from kdive.mcp.tools.debug.sessions import lifecycle as debug_lifecycle
from kdive.mcp.tools.debug.sessions import lifecycle as debug_tools
from kdive.mcp.tools.debug.sessions.lifecycle import _EXPECTED_CRASH_GDBSTUB_DETAIL
from kdive.mcp.tools.lifecycle.vmcore.view import CONSOLE_CRASH_GUIDANCE
from kdive.profiles.provider_policy import ProfilePolicy
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import DebugCapabilities
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.providers.ports.handles import (
    SystemHandle,
    TransportHandle,
)
from kdive.providers.ports.lifecycle import (
    TransportHandleData,
    TransportHandleKind,
)
from kdive.providers.ports.retrieve import LiveScriptOutput
from kdive.providers.remote_libvirt.profile_policy import RemoteLibvirtProfilePolicy
from kdive.security.audit import args_digest
from kdive.security.authz.rbac import AuthorizationError, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import (
    ensure_system_bootstrap_key,
    load_system_bootstrap_private_key,
)
from kdive.services.debug import lifecycle as debug_service_lifecycle
from kdive.services.debug.changes import DebugChanges
from tests.mcp.debug.session_support import (
    FIXED_TIME,
    PROFILE,
    PROFILE_POLICY,
    fixed_runtimes,
    granted_allocation,
    request_context,
    seed_run,
    seed_session,
    seed_system,
)
from tests.mcp.debug.session_support import (
    pool as open_pool,
)
from tests.mcp.lifecycle.runs_support import set_system_arch
from tests.mcp.systems_support import provider_resolver

_FAULT_POLICY = FaultInjectProfilePolicy()
_REMOTE_POLICY = RemoteLibvirtProfilePolicy()


class _FakeConnector:
    """Records open/close calls; returns a canned handle or raises a canned error."""

    def __init__(self, *, raises: CategorizedError | None = None) -> None:
        self._raises = raises
        self.opened: list[tuple[str, str]] = []
        self.forwards: list[int | None] = []
        self.closed: list[str] = []

    def open_transport(
        self, system: SystemHandle, kind: str, *, ssh_forward_port: int | None = None
    ) -> TransportHandle:
        self.opened.append((str(system), kind))
        self.forwards.append(ssh_forward_port)
        if self._raises is not None:
            raise self._raises
        port = 22 if kind == "drgn-live" else 1234
        handle_kind = cast(TransportHandleKind, kind)
        return TransportHandle(
            TransportHandleData(kind=handle_kind, host="127.0.0.1", port=port).encode()
        )

    def close_transport(self, handle: TransportHandle) -> None:
        self.closed.append(str(handle))

    def recorded_ssh_endpoint(
        self, system: SystemHandle, *, ssh_forward_port: int | None = None
    ) -> tuple[str, int] | None:
        return None


class _RaisingCloseConnector(_FakeConnector):
    """A connector whose close_transport raises — the detach must still complete."""

    def close_transport(self, handle: TransportHandle) -> None:
        super().close_transport(handle)
        raise CategorizedError("close blew up", category=ErrorCategory.TRANSPORT_FAILURE)


class _UnexpectedRaisingCloseConnector(_FakeConnector):
    """A connector whose close_transport raises an unexpected provider exception."""

    def close_transport(self, handle: TransportHandle) -> None:
        super().close_transport(handle)
        raise RuntimeError("close blew up unexpectedly")


def _handlers(
    connector: _FakeConnector,
    *,
    runtime: Any | None = None,
    secret_registry: SecretRegistry | None = None,
    profile_policy: ProfilePolicy = PROFILE_POLICY,
    live_introspector: Any | None = None,
) -> debug_tools.DebugSessionHandlers:
    registry = secret_registry if secret_registry is not None else SecretRegistry()
    return debug_tools.DebugSessionHandlers.from_resolver(
        provider_resolver(
            connector=connector,
            profile_policy=profile_policy,
            live_introspector=live_introspector,
        ),
        runtime_resolver=fixed_runtimes(runtime),
        secret_registry=registry,
    )


async def _start_session(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    run_id: str,
    transport: str = "gdbstub",
    connector: _FakeConnector,
    secret_registry: SecretRegistry | None = None,
    profile_policy: ProfilePolicy = PROFILE_POLICY,
    live_introspector: Any | None = None,
):
    return await _handlers(
        connector,
        secret_registry=secret_registry,
        profile_policy=profile_policy,
        live_introspector=live_introspector,
    ).start_session(pool, ctx, run_id=run_id, transport=transport)


async def _end_session(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    session_id: str,
    *,
    connector: _FakeConnector,
    runtime: Any | None = None,
    secret_registry: SecretRegistry | None = None,
):
    return await _handlers(connector, runtime=runtime, secret_registry=secret_registry).end_session(
        pool, ctx, session_id
    )


async def _session_count(pool: AsyncConnectionPool) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT count(*) AS n FROM debug_sessions")
        row = await cur.fetchone()
    return 0 if row is None else int(row["n"])


async def _mark_authority_owned(
    pool: AsyncConnectionPool,
    system_id: str,
    *,
    ssh_forward_port: int | None = None,
    provider_kind: str = "local-libvirt",
) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO authority_system_ownership "
            "(system_id,allocation_id,resource_id,provider_kind,resource_name,"
            "authority_instance,profile_identity,root_identity,state,ssh_forward_port) "
            "SELECT system.id,system.allocation_id,allocation.resource_id,%s,"
            "'host-a','authority-a','sha256:' || repeat('a',64),"
            "'sha256:' || repeat('b',64),'ready',%s "
            "FROM systems AS system JOIN allocations AS allocation "
            "ON allocation.id=system.allocation_id WHERE system.id=%s",
            (provider_kind, ssh_forward_port, system_id),
        )


# --- debug.start_session -------------------------------------------------------------------


def test_start_session_attaches_and_row_is_live(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub", connector=conn_fake
            )
            assert resp.status == "live"
            assert resp.data["project"] == "proj"
            assert conn_fake.opened == [("kdive-x", "gdbstub")]
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, transport_handle, worker_heartbeat_at, "
                    "agent_session, principal, project "
                    "FROM debug_sessions WHERE id = %s",
                    (resp.object_id,),
                )
                row = await cur.fetchone()
                await cur.execute(
                    "SELECT tool, object_kind, transition, args_digest, project "
                    "FROM audit_log WHERE object_id = %s",
                    (resp.object_id,),
                )
                audit_rows = await cur.fetchall()
        assert row is not None
        assert row["state"] == "live"
        assert row["transport_handle"] is not None
        assert row["worker_heartbeat_at"] is not None
        # The persisted session carries the caller's identity and the run's project.
        assert row["agent_session"] == "s"
        assert row["principal"] == "user-1"
        assert row["project"] == "proj"
        # Both transitions are audited under the run's project with the run_id arg digest.
        expected_digest = args_digest({"run_id": run_id})
        assert {r["transition"] for r in audit_rows} == {"->attach", "attach->live"}
        for audit_row in audit_rows:
            assert audit_row["tool"] == "debug.start_session"
            assert audit_row["object_kind"] == "debug_sessions"
            assert audit_row["project"] == "proj"
            assert audit_row["args_digest"] == expected_digest

    asyncio.run(_run())


def test_start_session_fences_before_opening_provider_transport(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            await _mark_authority_owned(pool, sys_id)
            connector = _FakeConnector()

            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
                connector=connector,
            )

            assert resp.error_category == ErrorCategory.CONFLICT.value
            assert resp.data["reason"] == "authority_system_preactivation_mutation_fenced"
            assert connector.opened == []
            assert await _session_count(pool) == 0

    asyncio.run(_run())


def test_start_session_unsupported_transport_is_capability_unsupported(migrated_url: str) -> None:
    # ADR-0209: a provider whose descriptor does not advertise the requested transport rejects the
    # session up front with capability_unsupported — no debug_sessions row, no transport opened.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            conn_fake = _FakeConnector()
            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                provider_resolver(
                    connector=conn_fake,
                    profile_policy=PROFILE_POLICY,
                    supported_debug_transports=frozenset(),
                ),
                runtime_resolver=fixed_runtimes(),
                secret_registry=SecretRegistry(),
            )
            before = await _session_count(pool)
            resp = await handlers.start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub"
            )
            after = await _session_count(pool)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "capability_unsupported"
        assert resp.data["capability"] == "debug_transport:gdbstub"
        assert resp.data["supported"] == []
        assert after == before  # no new row
        assert conn_fake.opened == []  # transport never opened

    asyncio.run(_run())


def test_start_session_admits_gdbstub_but_rejects_drgn_live_on_gdbstub_only_provider(
    migrated_url: str,
) -> None:
    # Admission mechanism (ADR-0209): a provider advertising {"gdbstub"} only opens a gdbstub
    # session but fail-fasts drgn-live with capability_unsupported before any resolver/transport
    # runs. (Local now advertises both transports — #697/ADR-0218 — so the descriptor here is a
    # deliberately narrowed fake driving the admission gate, not local's live descriptor.)
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            conn_fake = _FakeConnector()
            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                provider_resolver(
                    connector=conn_fake,
                    profile_policy=PROFILE_POLICY,
                    supported_debug_transports=frozenset({"gdbstub"}),
                ),
                runtime_resolver=fixed_runtimes(),
                secret_registry=SecretRegistry(),
            )
            admitted = await handlers.start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub"
            )
            rejected = await handlers.start_session(
                pool, request_context(), run_id=run_id, transport="drgn-live"
            )
        assert admitted.status == "live"  # gdbstub admitted, transport opened
        assert ("kdive-x", "gdbstub") in conn_fake.opened
        assert rejected.status == "error"
        assert rejected.data["reason"] == "capability_unsupported"
        assert rejected.data["capability"] == "debug_transport:drgn-live"
        assert rejected.data["supported"] == ["gdbstub"]

    asyncio.run(_run())


def test_second_start_session_is_transport_conflict(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_a = await seed_run(pool, sys_id)
            run_b = await seed_run(pool, sys_id)
            await seed_session(pool, run_a, DebugSessionState.LIVE)
            before = await _session_count(pool)
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_b, transport="gdbstub", connector=conn_fake
            )
            after = await _session_count(pool)
        assert resp.status == "error"
        assert resp.error_category == "transport_conflict"
        assert after == before  # no new row
        # The pre-lock read catches the conflict before any transport is opened (fast-fail),
        # so the connector is never invoked at all.
        assert conn_fake.opened == []
        assert conn_fake.closed == []

    asyncio.run(_run())


def test_locked_recheck_closes_transport_when_system_crashed(migrated_url: str) -> None:
    """The lost-race branch: System flipped non-ready between the pre-read and the lock."""

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            async with pool.connection() as conn:
                run = await RUNS.get(conn, UUID(run_id))
                system = await SYSTEMS.get(conn, UUID(sys_id))
                assert run is not None and system is not None
                # Drive the real row to `crashed` so the locked re-read observes the race,
                # while the `system` object handed to the locked insert is still stale-ready.
                # Direct UPDATE bypassing can_transition: the test only needs the end state, and
                # ready->crashed is no longer a legal edge (force_crash goes via crashing; #1078).
                await conn.execute(
                    "UPDATE systems SET state = %s WHERE id = %s",
                    (SystemState.CRASHED.value, system.id),
                )
                conn_fake = _RaisingCloseConnector()
                handle = conn_fake.open_transport(SystemHandle("kdive-x"), "gdbstub")
                request = debug_service_lifecycle.AttachRequest(
                    run=run,
                    system=system,
                    session_id=uuid4(),
                    transport="gdbstub",
                    connector=conn_fake,
                    checked_boot=await debug_service_lifecycle.succeeded_boot(conn, run.id),
                )
                resp = await debug_lifecycle._insert_session_locked(
                    conn, request_context(), request, handle
                )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.object_id == run_id  # the rejection is attributed to the run
        assert resp.data["current_status"] == "crashed"
        assert count == 0
        assert conn_fake.closed == [str(handle)]  # the orphaned transport handle was closed

    asyncio.run(_run())


def test_locked_recheck_closes_transport_when_conflict_appears(migrated_url: str) -> None:
    """The lost-race branch: another attach committed between the pre-read and the lock."""

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_a = await seed_run(pool, sys_id)
            run_b = await seed_run(pool, sys_id)
            await seed_session(pool, run_a, DebugSessionState.LIVE)  # the race winner
            async with pool.connection() as conn:
                run = await RUNS.get(conn, UUID(run_b))
                system = await SYSTEMS.get(conn, UUID(sys_id))
                assert run is not None and system is not None
                conn_fake = _RaisingCloseConnector()
                handle = conn_fake.open_transport(SystemHandle("kdive-x"), "gdbstub")
                request = debug_service_lifecycle.AttachRequest(
                    run=run,
                    system=system,
                    session_id=uuid4(),
                    transport="gdbstub",
                    connector=conn_fake,
                    checked_boot=await debug_service_lifecycle.succeeded_boot(conn, run.id),
                )
                resp = await debug_lifecycle._insert_session_locked(
                    conn, request_context(), request, handle
                )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "transport_conflict"
        assert resp.object_id == run_b  # the rejection is attributed to the losing run
        assert count == 1  # only the race winner's row
        assert conn_fake.closed == [str(handle)]  # the orphaned transport handle was closed

    asyncio.run(_run())


def test_locked_recheck_torn_down_system_reports_torn_down(migrated_url: str) -> None:
    """The lost-race branch: the System row is gone by the time the lock is held."""

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            async with pool.connection() as conn:
                run = await RUNS.get(conn, UUID(run_id))
                assert run is not None
                # Hand the locked insert a System whose row does not exist: the authoritative
                # re-read returns None, so admission reports the "torn_down" sentinel.
                phantom = System(
                    id=uuid4(),
                    created_at=FIXED_TIME,
                    updated_at=FIXED_TIME,
                    principal="user-1",
                    project="proj",
                    allocation_id=UUID(alloc_id),
                    state=SystemState.READY,
                    provisioning_profile=copy.deepcopy(PROFILE),
                    domain_name="kdive-x",
                )
                conn_fake = _FakeConnector()
                handle = conn_fake.open_transport(SystemHandle("kdive-x"), "gdbstub")
                request = debug_service_lifecycle.AttachRequest(
                    run=run,
                    system=phantom,
                    session_id=uuid4(),
                    transport="gdbstub",
                    connector=conn_fake,
                    checked_boot=await debug_service_lifecycle.succeeded_boot(conn, run.id),
                )
                resp = await debug_lifecycle._insert_session_locked(
                    conn, request_context(), request, handle
                )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.object_id == run_id
        assert resp.data["current_status"] == "torn_down"
        assert count == 0
        assert conn_fake.closed == [str(handle)]

    asyncio.run(_run())


def test_start_session_run_not_succeeded_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id, state=RunState.CREATED, booted=False)
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub", connector=conn_fake
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "created"
        # The precondition is named in detail + a next action (#487).
        assert resp.detail is not None and "not booted" in resp.detail
        assert resp.suggested_next_actions == ["runs.get"]
        assert count == 0
        assert conn_fake.opened == []  # connector not invoked

    asyncio.run(_run())


def test_start_session_unbooted_run_is_boot_first(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id, booted=False)
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
                connector=_FakeConnector(),
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["reason"] == "boot_first"
        assert resp.detail is not None and "boot it" in resp.detail
        assert resp.suggested_next_actions == ["runs.boot", "runs.get"]
        assert count == 0

    asyncio.run(_run())


def test_start_session_non_ready_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            run_id = await seed_run(pool, sys_id)
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
                connector=_FakeConnector(),
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "provisioning"
        assert count == 0

    asyncio.run(_run())


def test_start_session_admitted_on_paused_system(migrated_url: str) -> None:
    # #1254: a start_paused restore leaves the guest PAUSED; a gdbstub attach is the only way to
    # inspect/breakpoint it before resuming, so debug.start_session must admit PAUSED.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PAUSED)
            run_id = await seed_run(pool, sys_id)
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub", connector=conn_fake
            )
        assert resp.status == "live"
        assert conn_fake.opened == [("kdive-x", "gdbstub")]

    asyncio.run(_run())


def test_start_session_rejects_expected_crash_run(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(
                pool,
                sys_id,
                boot_result={
                    "boot_outcome": "expected_crash_observed",
                    "available_capture": ["console"],
                },
            )
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
                connector=conn_fake,
            )
            count = await _session_count(pool)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "expected_crash_not_live_debuggable"
        # The boot recorded no reachable stub, so the refusal is about the stub rather than about
        # kdump: a gdbstub attach needs no capture kernel and produces no vmcore (ADR-0628).
        assert resp.detail == _EXPECTED_CRASH_GDBSTUB_DETAIL
        assert "vmcore.fetch" not in resp.suggested_next_actions
        assert resp.suggested_next_actions == ["runs.get", "artifacts.list"]
        assert resp.suggested_next_actions[0] == "runs.get"
        assert count == 0
        assert conn_fake.opened == []

    asyncio.run(_run())


def test_start_session_admits_gdbstub_for_expected_crash_with_live_stub(
    migrated_url: str,
) -> None:
    # ADR-0628: the boot probed the provisioned stub and it answered, so the declared
    # expected-crash run is live-debuggable over gdbstub — the declaration no longer costs the
    # caller the capability they provisioned for.
    async def _run() -> tuple[Any, list[Any], int]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(
                pool,
                sys_id,
                boot_result={
                    "boot_outcome": "expected_crash_observed",
                    "available_capture": ["gdbstub", "console"],
                },
            )
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
                connector=conn_fake,
            )
            count = await _session_count(pool)
        return resp, conn_fake.opened, count

    resp, opened, count = asyncio.run(_run())
    assert resp.status == "live"
    assert opened == [("kdive-x", "gdbstub")]
    assert count == 1


def test_start_session_rejects_drgn_live_on_expected_crash(migrated_url: str) -> None:
    # A recorded live stub admits gdbstub only. drgn-live reaches the guest over SSH (ADR-0218)
    # and a halted guest has no running sshd, so it keeps the vmcore-worded guidance unchanged.
    async def _run() -> tuple[Any, int]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(
                pool,
                sys_id,
                boot_result={
                    "boot_outcome": "expected_crash_observed",
                    "available_capture": ["gdbstub", "console"],
                },
            )
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=_FakeConnector(),
            )
            count = await _session_count(pool)
        return resp, count

    resp, count = asyncio.run(_run())
    assert resp.status == "error"
    assert resp.data["reason"] == "expected_crash_not_live_debuggable"
    assert resp.detail == CONSOLE_CRASH_GUIDANCE
    assert count == 0


def test_start_session_refuses_gdbstub_on_a_pre_adr0628_boot_record(migrated_url: str) -> None:
    # A boot step recorded before ADR-0628 carries no available_capture key at all. No probe ever
    # ran for it, so the reader must treat the absent key as "no stub" rather than admitting it.
    async def _run() -> tuple[Any, int]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(
                pool, sys_id, boot_result={"boot_outcome": "expected_crash_observed"}
            )
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
                connector=_FakeConnector(),
            )
            count = await _session_count(pool)
        return resp, count

    resp, count = asyncio.run(_run())
    assert resp.status == "error"
    assert resp.detail == _EXPECTED_CRASH_GDBSTUB_DETAIL
    assert count == 0


def test_start_session_admits_gdbstub_for_crashed_halted_live(migrated_url: str) -> None:
    # A halted early-boot panic with a live stub (ADR-0233, #747) is live-debuggable over gdbstub.
    async def _run() -> tuple[Any, list[Any], str]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(
                pool, sys_id, boot_result={"boot_outcome": "crashed_halted_live"}
            )
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub", connector=conn_fake
            )
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None
        return resp, conn_fake.opened, row["state"]

    resp, opened, system_state = asyncio.run(_run())
    assert resp.status == "live"
    assert opened == [("kdive-x", "gdbstub")]
    # The boot handler never transitions the System on a crash, so it stays READY (the gate's
    # READY re-check passes). A future libvirt-domain -> System sync would need this revisited.
    assert system_state == "ready"


def test_start_session_rejects_drgn_live_for_crashed_halted_live(migrated_url: str) -> None:
    # A halted/panicked guest has no running sshd, so drgn-live cannot attach (ADR-0233).
    async def _run() -> tuple[Any, int, list[Any]]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(
                pool, sys_id, boot_result={"boot_outcome": "crashed_halted_live"}
            )
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="drgn-live", connector=conn_fake
            )
            count = await _session_count(pool)
        return resp, count, conn_fake.opened

    resp, count, opened = asyncio.run(_run())
    assert resp.status == "error"
    assert resp.error_category == "configuration_error"
    assert resp.data["reason"] == "crashed_not_ssh_debuggable"
    assert resp.detail is not None and "gdbstub" in resp.detail
    assert resp.suggested_next_actions == ["debug.start_session"]
    assert count == 0
    assert opened == []


def test_start_session_bad_transport_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            conn_fake = _FakeConnector()
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="serial", connector=conn_fake
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        # ADR-0174: an unknown transport names its reason + enumerates the accepted set.
        assert resp.data["reason"] == "invalid_transport"
        assert "gdbstub" in cast(list[str], resp.data["accepted_values"])
        assert resp.detail is not None
        assert count == 0
        assert conn_fake.opened == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        (ErrorCategory.DEBUG_ATTACH_FAILURE, "debug_attach_failure"),
        (ErrorCategory.TRANSPORT_FAILURE, "transport_failure"),
        (ErrorCategory.MISSING_DEPENDENCY, "debug_attach_failure"),
    ],
)
def test_start_session_connector_failure_maps_category(
    migrated_url: str, category: ErrorCategory, expected: str
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            conn_fake = _FakeConnector(
                raises=CategorizedError(
                    "x",
                    category=category,
                    details={"provider": "local-libvirt", "retryable": False},
                )
            )
            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub", connector=conn_fake
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == expected
        assert resp.data == {"provider": "local-libvirt", "retryable": False}
        assert count == 0

    asyncio.run(_run())


def test_start_session_cross_project_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            resp = await _start_session(
                pool,
                request_context(projects=("other",)),
                run_id=run_id,
                transport="gdbstub",
                connector=_FakeConnector(),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"
        # ADR-0174 / AC#5: the cross-project run-resolution branch stays bare so it carries no
        # existence signal (identical envelope whether the run is absent or in another project).
        assert "reason" not in resp.data

    asyncio.run(_run())


def test_start_session_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            resp = await _start_session(
                pool,
                request_context(),
                run_id="not-a-uuid",
                transport="gdbstub",
                connector=_FakeConnector(),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"
        # ADR-0174: actionable reason + non-null detail for the malformed-id parse failure.
        assert resp.data["reason"] == "invalid_uuid"
        assert resp.detail is not None and "not-a-uuid" in resp.detail

    asyncio.run(_run())


def test_start_session_without_operator_raises(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            with pytest.raises(AuthorizationError):
                await _start_session(
                    pool,
                    request_context(Role.VIEWER),
                    run_id=run_id,
                    transport="gdbstub",
                    connector=_FakeConnector(),
                )

    asyncio.run(_run())


# --- debug.start_session(transport="drgn-live") (ADR-0039) ---------------------------------------


class _OrderRecordingConnector(_FakeConnector):
    """A connector that appends to a shared log when open_transport is invoked."""

    def __init__(self, log: list[str], *, raises: CategorizedError | None = None) -> None:
        super().__init__(raises=raises)
        self._log = log

    def open_transport(
        self, system: SystemHandle, kind: str, *, ssh_forward_port: int | None = None
    ) -> TransportHandle:
        self._log.append(f"open:{kind}")
        return super().open_transport(system, kind)


class _FailingConnectorResolver(ProviderResolver):
    """A ProviderResolver test double that fails before returning a connector."""

    def __init__(self) -> None:
        pass

    async def runtime_for_run(
        self, conn: Any, run_id: UUID, *, invocation: ProviderInvocation
    ) -> Any:
        del conn
        raise CategorizedError(
            "no test runtime",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"run_id": str(run_id)},
        )


class _ConnectionRecordingContext:
    def __init__(self, context: Any, log: list[str]) -> None:
        self._context = context
        self._log = log

    async def __aenter__(self) -> Any:
        self._log.append("connection:enter")
        return await self._context.__aenter__()

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> Any:
        self._log.append("connection:exit")
        return await self._context.__aexit__(exc_type, exc, traceback)


class _ConnectionRecordingPool:
    def __init__(self, pool: AsyncConnectionPool, log: list[str]) -> None:
        self._pool = pool
        self._log = log

    def connection(self) -> _ConnectionRecordingContext:
        return _ConnectionRecordingContext(self._pool.connection(), self._log)


def _fault_inject_profile() -> dict[str, Any]:
    profile = copy.deepcopy(PROFILE)
    profile["provider"] = {"fault-inject": {}}
    return profile


async def _seed_drgn_system(pool: AsyncConnectionPool, alloc_id: str) -> str:
    """Seed a ready local System with a per-System bootstrap key (drgn-live now gates on it)."""
    sys_id = await _seed_profiled_system(pool, alloc_id, copy.deepcopy(PROFILE))
    async with pool.connection() as conn:
        await ensure_system_bootstrap_key(conn, UUID(sys_id), secret_registry=SecretRegistry())
    return sys_id


async def _bootstrap_private_key(pool: AsyncConnectionPool, sys_id: str) -> str:
    # Reuse the production reader (throwaway registry so the process singleton is untouched).
    async with pool.connection() as conn:
        return await load_system_bootstrap_private_key(
            conn, UUID(sys_id), secret_registry=SecretRegistry()
        )


async def _seed_profiled_system(
    pool: AsyncConnectionPool, alloc_id: str, profile: dict[str, Any]
) -> str:
    async with pool.connection() as conn:
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=FIXED_TIME,
                updated_at=FIXED_TIME,
                principal="user-1",
                project="proj",
                allocation_id=UUID(alloc_id),
                state=SystemState.READY,
                provisioning_profile=profile,
                domain_name="kdive-x",
            ),
        )
    return str(system.id)


def test_start_session_drgn_live_attaches_and_row_records_transport(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            connector = _OrderRecordingConnector([])
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
            )
            assert resp.status == "live"
            assert connector.opened == [("kdive-x", "drgn-live")]
            assert connector.forwards == [None]  # a fixed-worker System resolves its own endpoint
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT transport, transport_handle FROM debug_sessions WHERE id = %s",
                    (resp.object_id,),
                )
                row = await cur.fetchone()
        assert row is not None
        assert row["transport"] == "drgn-live"
        # Core stores whatever the connector returned (opaque); this fake echoes the kind. The
        # real local connector's ssh:// realization scheme is asserted in the provider test, and
        # the remote bare-domain handle in test_start_session_drgn_live_remote_skips_credential.
        assert row["transport_handle"].startswith("drgn-live://")

    asyncio.run(_run())


# --- debug.start_session(drgn-live) missing_debuginfo warning (ADR-0322, #1064) ------------------


def _patch_effective_config(config: Any) -> Any:
    from unittest.mock import patch

    async def _fake_load(conn: Any, run_id: Any, *, store_factory: Any = None) -> Any:
        return config

    return patch("kdive.kernel_config.gate.load_effective_config", _fake_load)


def test_start_session_drgn_live_warns_when_config_lacks_debuginfo(migrated_url: str) -> None:
    # ADR-0322: a drgn-live attach over a kernel whose uploaded config provably lacks DWARF/BTF and
    # with no uploaded vmlinux stays `live` (non-fatal) but carries a symbol-naming warning.
    from tests.kernel_config.config_fixtures import all_builtin

    cfg = all_builtin({"DEBUG_INFO", "DEBUG_KERNEL"})

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)  # no debuginfo_ref
            with _patch_effective_config(cfg):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                )
        assert resp.status == "live"  # non-fatal
        warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
        assert warning["reason"] == "missing_debuginfo"
        assert warning["missing"] == ["vmlinux"]
        assert resp.refs["external_build_contract"] == "resource://kdive/contracts/external-build"
        assert resp.suggested_next_actions == [
            "introspect.run",
            "introspect.script",
            "debug.end_session",
        ]

    asyncio.run(_run())


def test_start_session_drgn_live_btf_config_without_vmlinux_still_warns(migrated_url: str) -> None:
    from tests.kernel_config.config_fixtures import all_builtin

    # #3121: BTF in the config plays no part; with no vmlinux uploaded the gate warns.
    cfg = all_builtin({"DEBUG_INFO", "DEBUG_INFO_BTF", "DEBUG_KERNEL"})

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            with _patch_effective_config(cfg):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                )
        assert resp.status == "live"
        warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
        assert warning["missing"] == ["vmlinux"]
        assert resp.suggested_next_actions == [
            "introspect.run",
            "introspect.script",
            "debug.end_session",
        ]

    asyncio.run(_run())


def test_start_session_drgn_live_uploaded_vmlinux_suppresses_warning(migrated_url: str) -> None:
    # An uploaded host vmlinux (debuginfo_ref set) suppresses the warning even when the config
    # lacks in-kernel debuginfo — the DWARF-via-vmlinux path must keep working (ADR-0322).
    from tests.kernel_config.config_fixtures import all_builtin

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE runs SET debuginfo_ref = %s WHERE id = %s",
                    ("k/runs/r/vmlinux", UUID(run_id)),
                )
            with _patch_effective_config(all_builtin(frozenset())):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                )
        assert resp.status == "live"
        assert "missing_debuginfo" not in resp.data

    asyncio.run(_run())


def test_start_session_gdbstub_never_warns_missing_debuginfo(migrated_url: str) -> None:
    # gdbstub symbolizes from the host-side uploaded vmlinux, not in-guest debuginfo: the drgn-live
    # warning never fires for it, regardless of the uploaded config (ADR-0322).
    from tests.kernel_config.config_fixtures import all_builtin

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            with _patch_effective_config(all_builtin(frozenset())):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="gdbstub",
                    connector=_OrderRecordingConnector([]),
                )
        assert resp.status == "live"
        assert "missing_debuginfo" not in resp.data

    asyncio.run(_run())


# --- debug.start_session(drgn-live) runtime debuginfo probe (ADR-0335, #1128) --------------------


def _no_effective_config() -> Any:
    """No uploaded config, so the static gate is silent and the runtime probe decides."""
    return None


def _attach_failure(message: str = "guest drgn could not resolve symbols") -> CategorizedError:
    return CategorizedError(message, category=ErrorCategory.DEBUG_ATTACH_FAILURE)


class _AttachProbeIntrospector:
    """A live introspector whose ADR-0335 attach-seam runtime probe is independently controllable.

    The probe rides ``run_script`` with the fixed ``RESOLUTION_PROBE_SCRIPT``; ``probe_calls``
    counts how often it ran so a gating test can assert the probe was skipped.
    """

    def __init__(self, *, probe_raises: CategorizedError | None = None) -> None:
        self._probe_raises = probe_raises
        self.probe_calls = 0

    def run_script(
        self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
    ) -> LiveScriptOutput:
        del transport_handle, timeout_sec, key_path
        if script == introspect_gate.RESOLUTION_PROBE_SCRIPT:
            self.probe_calls += 1
            if self._probe_raises is not None:
                raise self._probe_raises
        return LiveScriptOutput(output="ok", truncated=False)


def test_start_session_drgn_live_blind_guest_warns_debuginfo_unloadable(migrated_url: str) -> None:
    # ADR-0335 F1 at attach: no config uploaded (static gate silent) but the guest drgn cannot
    # resolve at runtime. The attach stays `live` (non-fatal) but carries a debuginfo_unloadable
    # warning BEFORE any introspect call, with the feature-config next action.
    async def _run() -> tuple[ToolResponse, _AttachProbeIntrospector]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)  # no debuginfo_ref
            port = _AttachProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(_no_effective_config()):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                    live_introspector=port,
                )
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "live"  # non-fatal
    warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
    assert warning["reason"] == "debuginfo_unloadable"
    assert warning["missing"] == ["vmlinux"]
    assert port.probe_calls == 1
    assert resp.refs["external_build_contract"] == "resource://kdive/contracts/external-build"
    assert resp.suggested_next_actions == [
        "introspect.run",
        "introspect.script",
        "debug.end_session",
    ]


def test_start_session_drgn_live_probe_success_adds_no_warning(migrated_url: str) -> None:
    # The probe resolves (run_script returns) -> attach carries no warning.
    async def _run() -> tuple[ToolResponse, _AttachProbeIntrospector]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            port = _AttachProbeIntrospector()
            with _patch_effective_config(_no_effective_config()):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                    live_introspector=port,
                )
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "live"
    assert "missing_debuginfo" not in resp.data
    assert port.probe_calls == 1


def test_start_session_drgn_live_indeterminate_probe_adds_no_warning(migrated_url: str) -> None:
    # A probe that fails on a transport fault (not DEBUG_ATTACH_FAILURE) is indeterminate: fail
    # open, add no warning, and never block the attach (mirrors probe_symbol_resolution semantics).
    async def _run() -> ToolResponse:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            transport_fault = CategorizedError(
                "ssh dropped", category=ErrorCategory.TRANSPORT_FAILURE
            )
            port = _AttachProbeIntrospector(probe_raises=transport_fault)
            with _patch_effective_config(_no_effective_config()):
                return await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                    live_introspector=port,
                )

    resp = asyncio.run(_run())
    assert resp.status == "live"
    assert "missing_debuginfo" not in resp.data


def test_start_session_drgn_live_static_warning_skips_runtime_probe(migrated_url: str) -> None:
    # When the static config check already warns (no vmlinux uploaded), the runtime probe
    # is not run: the cheap signal wins and no attach-time round-trip is paid.
    from tests.kernel_config.config_fixtures import all_builtin

    async def _run() -> tuple[ToolResponse, _AttachProbeIntrospector]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            port = _AttachProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(all_builtin({"DEBUG_INFO"})):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                    live_introspector=port,
                )
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "live"
    assert cast(dict[str, Any], resp.data["missing_debuginfo"])["reason"] == "missing_debuginfo"
    assert port.probe_calls == 0


def test_start_session_drgn_live_uploaded_vmlinux_runs_runtime_probe(migrated_url: str) -> None:
    # #3121: an uploaded vmlinux silences the static gate only; the probe still runs and a
    # failed probe yields debuginfo_unloadable.
    async def _run() -> tuple[ToolResponse, _AttachProbeIntrospector]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE runs SET debuginfo_ref = %s WHERE id = %s",
                    ("k/runs/r/vmlinux", UUID(run_id)),
                )
            port = _AttachProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(_no_effective_config()):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="drgn-live",
                    connector=_OrderRecordingConnector([]),
                    live_introspector=port,
                )
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "live"
    warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
    assert warning["reason"] == "debuginfo_unloadable"
    assert port.probe_calls == 1  # counts only RESOLUTION_PROBE_SCRIPT runs


def test_start_session_gdbstub_never_runs_runtime_probe(migrated_url: str) -> None:
    # gdbstub symbolizes host-side, so the drgn-live runtime probe never fires for it even when the
    # static gate would be silent.
    async def _run() -> tuple[ToolResponse, _AttachProbeIntrospector]:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            port = _AttachProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(_no_effective_config()):
                resp = await _start_session(
                    pool,
                    request_context(),
                    run_id=run_id,
                    transport="gdbstub",
                    connector=_OrderRecordingConnector([]),
                    live_introspector=port,
                )
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "live"
    assert "missing_debuginfo" not in resp.data
    assert port.probe_calls == 0


def test_start_session_drgn_live_seeds_bootstrap_key_before_opening_transport(
    migrated_url: str,
) -> None:
    # ADR-0315: drgn-live seeds the redaction registry from the per-System bootstrap key in the
    # attach-request prep (before _open_transport), so the key is masked before any transport IO.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            private_key = await _bootstrap_private_key(pool, sys_id)
            registry = SecretRegistry()
            connector = _OrderRecordingConnector([])
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
                secret_registry=registry,
            )
            assert resp.status == "live"
            assert connector.opened == [("kdive-x", "drgn-live")]
            # The bootstrap key is registered for redaction after a successful start.
            assert private_key in registry.snapshot()

    asyncio.run(_run())


def test_start_session_resolves_connector_before_seeding_bootstrap_key(migrated_url: str) -> None:
    # A connector-resolution failure short-circuits before the bootstrap-key seed, so the key is
    # never loaded into the registry.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            private_key = await _bootstrap_private_key(pool, sys_id)
            registry = SecretRegistry()
            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                _FailingConnectorResolver(),
                runtime_resolver=fixed_runtimes(),
                secret_registry=registry,
            )

            resp = await handlers.start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
            )
            count = await _session_count(pool)

        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert count == 0
        assert private_key not in registry.snapshot()

    asyncio.run(_run())


def test_start_session_cleans_up_open_transport_on_insert_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            log: list[str] = []
            connector = _OrderRecordingConnector(log)

            async def _raise_after_open(
                _conn: Any,
                _ctx: RequestContext,
                _request: debug_service_lifecycle.AttachRequest,
                _handle: TransportHandle,
            ) -> ToolResponse:
                raise RuntimeError("insert failed")

            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                provider_resolver(connector=connector, profile_policy=PROFILE_POLICY),
                runtime_resolver=fixed_runtimes(),
                insert_session_locked=_raise_after_open,
                secret_registry=SecretRegistry(),
            )

            with pytest.raises(RuntimeError, match="insert failed"):
                await handlers.start_session(
                    pool, request_context(), run_id=run_id, transport="drgn-live"
                )

        assert log == ["open:drgn-live"]
        assert connector.closed == ["drgn-live://127.0.0.1:22"]

    asyncio.run(_run())


def test_start_session_opens_transport_between_db_connections(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            log: list[str] = []
            recording_pool: Any = _ConnectionRecordingPool(pool, log)
            connector = _OrderRecordingConnector(log)

            resp = await _handlers(connector).start_session(
                recording_pool,
                request_context(),
                run_id=run_id,
                transport="gdbstub",
            )

        assert resp.status == "live"
        assert log == [
            "connection:enter",
            "connection:exit",
            "open:gdbstub",
            "connection:enter",
            "connection:exit",
        ]

    asyncio.run(_run())


def test_start_session_drgn_live_no_bootstrap_key_is_config_error(migrated_url: str) -> None:
    # ADR-0315/ADR-0289: drgn-live fails closed if the System has no per-System bootstrap key row,
    # before any transport is opened.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)  # no bootstrap key
            run_id = await seed_run(pool, sys_id)
            connector = _FakeConnector()
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data is not None and resp.data["reason"] == "no_bootstrap_key"
        assert count == 0
        assert connector.opened == []  # no transport opened without a bootstrap key

    asyncio.run(_run())


def test_start_session_drgn_live_fault_inject_skips_bootstrap_key(migrated_url: str) -> None:
    # A fault-inject profile realizes drgn-live off the SSH forward, so
    # drgn_live_seeds_bootstrap_key is False: the session opens with no bootstrap-key seed.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_profiled_system(pool, alloc_id, _fault_inject_profile())
            run_id = await seed_run(pool, sys_id)  # note: no bootstrap key seeded
            connector = _FakeConnector()
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
                profile_policy=_FAULT_POLICY,
            )
        assert resp.status == "live"
        assert connector.opened == [("kdive-x", "drgn-live")]


def test_start_session_drgn_live_invalid_profile_is_config_error(migrated_url: str) -> None:
    # A stored profile that no longer parses (mangled provider key) surfaces as configuration_error
    # from the bootstrap-key prep, before any transport is opened.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            profile = copy.deepcopy(PROFILE)
            profile["provider"] = {"local_libvirt": profile["provider"]["local-libvirt"]}
            sys_id = await _seed_profiled_system(pool, alloc_id, profile)
            run_id = await seed_run(pool, sys_id)
            connector = _FakeConnector()
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
            )
            count = await _session_count(pool)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert count == 0
        assert connector.opened == []


def test_drgn_live_bootstrap_key_stays_masked_after_session_ends(migrated_url: str) -> None:
    # ADR-0315: the bootstrap key seeds redaction process-globally (scope=None), so it stays masked
    # for the process lifetime — unlike the retired session-scoped credential, it is NOT released at
    # end_session (the key is long-lived and reused across sessions).
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            private_key = await _bootstrap_private_key(pool, sys_id)
            registry = SecretRegistry()

            start = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=_FakeConnector(),
                secret_registry=registry,
            )
            assert start.status == "live"
            assert private_key in registry.snapshot()
            await _end_session(
                pool,
                request_context(),
                start.object_id,
                connector=_FakeConnector(),
                secret_registry=registry,
            )
            # Process-global seed: still masked after the session ends.
            assert private_key in registry.snapshot()

    asyncio.run(_run())


def test_second_ssh_attach_is_transport_conflict(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_a = await seed_run(pool, sys_id)
            run_b = await seed_run(pool, sys_id)
            await seed_session(pool, run_a, DebugSessionState.LIVE, transport="drgn-live")
            connector = _FakeConnector()
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_b,
                transport="drgn-live",
                connector=connector,
            )
        assert resp.status == "error" and resp.error_category == "transport_conflict"
        assert connector.opened == []

    asyncio.run(_run())


def test_gdbstub_and_ssh_sessions_coexist_on_one_system(migrated_url: str) -> None:
    # Per-transport scoping (ADR-0039 §4): an existing gdbstub session must not block ssh.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_a = await seed_run(pool, sys_id)
            run_b = await seed_run(pool, sys_id)
            await seed_session(pool, run_a, DebugSessionState.LIVE, transport="gdbstub")
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_b,
                transport="drgn-live",
                connector=_FakeConnector(),
            )
        assert resp.status == "live"  # the gdbstub session does not conflict with ssh

    asyncio.run(_run())


def _remote_profile() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "arch": "x86_64",
        "vcpu": 4,
        "memory_mb": 4096,
        "disk_gb": 20,
        "boot_method": "disk-image",
        "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
        "provider": {"remote-libvirt": {"base_image_volume": "base-fedora40"}},
    }


class _DomainHandleConnector(_FakeConnector):
    """Mimics the remote connector: drgn-live returns the bare SystemHandle (domain name)."""

    def open_transport(
        self, system: SystemHandle, kind: str, *, ssh_forward_port: int | None = None
    ) -> TransportHandle:
        self.opened.append((str(system), kind))
        if kind == "drgn-live":
            self.forwards.append(ssh_forward_port)
            return TransportHandle(str(system))
        return super().open_transport(system, kind)


def test_start_session_drgn_live_remote_skips_credential_and_stores_domain_handle(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_profiled_system(pool, alloc_id, _remote_profile())
            run_id = await seed_run(pool, sys_id)
            connector = _DomainHandleConnector()
            # Remote drgn-live opens over the guest agent: no bootstrap-key seed at start_session.
            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
                profile_policy=_REMOTE_POLICY,
            )
            assert resp.status == "live"
            assert connector.opened == [("kdive-x", "drgn-live")]
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT transport, transport_handle FROM debug_sessions WHERE id = %s",
                    (resp.object_id,),
                )
                row = await cur.fetchone()
        assert row is not None
        assert row["transport"] == "drgn-live"
        assert row["transport_handle"] == "kdive-x"  # bare domain, ADR-0083 §4

    asyncio.run(_run())


# --- debug.end_session ---------------------------------------------------------------------


def test_end_session_detaches_live(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.LIVE)
            conn_fake = _FakeConnector()
            resp = await _end_session(pool, request_context(), session_id, connector=conn_fake)
            assert resp.status == "detached"
            assert resp.object_id == session_id  # the detached session is echoed back
            assert resp.data["project"] == "proj"
            assert conn_fake.closed  # transport closed on detach
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM debug_sessions WHERE id = %s", (session_id,))
                row = await cur.fetchone()
                await cur.execute(
                    "SELECT tool, object_kind, transition, args_digest, project "
                    "FROM audit_log WHERE object_id = %s",
                    (session_id,),
                )
                audit_rows = await cur.fetchall()
        assert row is not None and row["state"] == "detached"
        assert len(audit_rows) == 1
        audit_row = audit_rows[0]
        assert audit_row["tool"] == "debug.end_session"
        assert audit_row["object_kind"] == "debug_sessions"
        assert audit_row["transition"] == "live->detached"
        assert audit_row["project"] == "proj"
        assert audit_row["args_digest"] == args_digest({"session_id": session_id})

    asyncio.run(_run())


def test_end_session_already_detached_is_idempotent(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.DETACHED)
            resp = await _end_session(
                pool, request_context(), session_id, connector=_FakeConnector()
            )
            assert resp.status == "detached"
            assert resp.object_id == session_id  # idempotent replay echoes the session
            assert resp.data["project"] == "proj"
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log WHERE object_id = %s", (session_id,)
                )
                audit = await cur.fetchone()
        assert audit is not None and audit["n"] == 0  # no second transition audited

    asyncio.run(_run())


def test_end_session_detaches_attach(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.ATTACH)
            resp = await _end_session(
                pool, request_context(), session_id, connector=_FakeConnector()
            )
            assert resp.status == "detached"
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log "
                    "WHERE object_id = %s AND transition = 'attach->detached'",
                    (session_id,),
                )
                audit = await cur.fetchone()
        assert audit is not None and audit["n"] == 1

    asyncio.run(_run())


def test_end_session_close_failure_still_detaches(
    migrated_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.LIVE)
            expected_handle = TransportHandleData(
                kind="gdbstub", host="127.0.0.1", port=1234
            ).encode()
            with caplog.at_level(logging.WARNING, logger="kdive.services.debug.lifecycle"):
                resp = await _end_session(
                    pool, request_context(), session_id, connector=_RaisingCloseConnector()
                )
            assert resp.status == "detached"
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM debug_sessions WHERE id = %s", (session_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "detached"
        [record] = [
            record
            for record in caplog.records
            if record.message == "debug transport close failed; continuing detach"
        ]
        # The best-effort close logs the failing handle with the exception traceback attached.
        assert record.__dict__["handle"] == expected_handle
        assert record.exc_info is not None

    asyncio.run(_run())


def test_end_session_unexpected_close_failure_still_detaches(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.LIVE)
            resp = await _end_session(
                pool, request_context(), session_id, connector=_UnexpectedRaisingCloseConnector()
            )
            assert resp.status == "detached"
            async with pool.connection() as c, c.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM debug_sessions WHERE id = %s", (session_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "detached"

    asyncio.run(_run())


def test_end_session_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            resp = await _end_session(
                pool, request_context(), "not-a-uuid", connector=_FakeConnector()
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"
        # ADR-0174: actionable reason + non-null detail for the malformed-id parse failure.
        assert resp.data["reason"] == "invalid_uuid"
        assert resp.detail is not None and "not-a-uuid" in resp.detail

    asyncio.run(_run())


def test_end_session_cross_project_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.LIVE)
            resp = await _end_session(
                pool, request_context(projects=("other",)), session_id, connector=_FakeConnector()
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_end_session_without_operator_raises(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            session_id = await seed_session(pool, run_id, DebugSessionState.LIVE)
            with pytest.raises(AuthorizationError):
                await _end_session(
                    pool, request_context(Role.VIEWER), session_id, connector=_FakeConnector()
                )

    asyncio.run(_run())


# --- debug.start_session(drgn-live) on an authority-owned System (#3536, ADR-0811) -------------


async def _admit_authority_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the pre-activation fence; an activated System reaches the attach resolver."""

    async def _admit(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(debug_tools, "check_external_boot_admission", _admit)
    monkeypatch.setattr(debug_service_lifecycle, "check_external_boot_admission", _admit)


def test_start_session_drgn_live_attaches_through_the_authority_reported_forward(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        await _admit_authority_owned(monkeypatch)
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            await _mark_authority_owned(pool, sys_id, ssh_forward_port=41234)
            connector = _FakeConnector()

            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport="drgn-live", connector=connector
            )

            assert resp.status == "live"
            assert connector.forwards == [41234]

    asyncio.run(_run())


@pytest.mark.parametrize("transport", ["drgn-live"])
def test_start_session_authority_system_without_a_reported_forward_fails_closed(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    async def _run() -> None:
        await _admit_authority_owned(monkeypatch)
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_drgn_system(pool, alloc_id)
            run_id = await seed_run(pool, sys_id)
            await _mark_authority_owned(pool, sys_id)
            connector = _FakeConnector()

            resp = await _start_session(
                pool, request_context(), run_id=run_id, transport=transport, connector=connector
            )

            assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            assert resp.data["reason"] == "authority_ssh_forward_unreported"
            assert "provision a new System" in (resp.detail or "")
            assert connector.opened == []
            assert await _session_count(pool) == 0

    asyncio.run(_run())


@pytest.mark.parametrize("stored_port", [None, 41234], ids=["unreported", "reported"])
def test_start_session_drgn_live_on_a_remote_authority_system_keeps_the_guest_agent_path(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, stored_port: int | None
) -> None:
    # ADR-0815 decision 4: remote drgn-live rides the guest agent, so the SSH refusal never applies.
    async def _run() -> None:
        await _admit_authority_owned(monkeypatch)
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_profiled_system(pool, alloc_id, _remote_profile())
            run_id = await seed_run(pool, sys_id)
            await _mark_authority_owned(
                pool, sys_id, ssh_forward_port=stored_port, provider_kind="remote-libvirt"
            )
            connector = _DomainHandleConnector()

            resp = await _start_session(
                pool,
                request_context(),
                run_id=run_id,
                transport="drgn-live",
                connector=connector,
                profile_policy=_REMOTE_POLICY,
            )

            assert resp.status == "live"
            assert connector.opened == [("kdive-x", "drgn-live")]
            assert connector.forwards == [None]

    asyncio.run(_run())


def test_start_session_gdbstub_on_an_authority_system_does_not_forward_a_port(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        await _admit_authority_owned(monkeypatch)
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            await _mark_authority_owned(pool, sys_id, ssh_forward_port=41234)
            connector = _FakeConnector()

            await _start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub", connector=connector
            )

            assert connector.forwards == [None]

    asyncio.run(_run())


@pytest.mark.parametrize("refusing", [False, True])
def test_start_session_uses_bound_target_policy(migrated_url: str, refusing: bool) -> None:
    async def run() -> None:
        async with open_pool(migrated_url) as pool:
            allocation_id = await granted_allocation(pool)
            system_id = await seed_system(pool, allocation_id, SystemState.READY)
            run_id = await seed_run(pool, system_id)
            connector = _FakeConnector()
            resolver = provider_resolver(connector=connector)
            calls: list[tuple[UUID, str | None]] = []

            def target(system: UUID, name: str | None) -> SystemHandle:
                calls.append((system, name))
                if refusing:
                    raise CategorizedError(
                        "unavailable target", category=ErrorCategory.NOT_IMPLEMENTED
                    )
                return SystemHandle("debug-provider-target")

            runtime = replace(resolver.resolve(ResourceKind.LOCAL_LIBVIRT), system_handle=target)
            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime}),
                runtime_resolver=fixed_runtimes(),
                secret_registry=SecretRegistry(),
            )
            response = await handlers.start_session(
                pool, request_context(), run_id=run_id, transport="gdbstub"
            )
            assert calls == [(UUID(system_id), "kdive-x")]
            if refusing:
                assert response.status == "error"
                assert response.error_category == ErrorCategory.NOT_IMPLEMENTED
                assert connector.opened == []
                assert await _session_count(pool) == 0
            else:
                assert response.status == "live"
                assert connector.opened == [("debug-provider-target", "gdbstub")]

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["gdbstub", "drgn-live"])
def test_a_provider_that_cannot_record_debugger_calls_starts_no_gdb_session(
    migrated_url: str, transport: str
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            connector = _FakeConnector()
            kind = ResourceKind.LOCAL_LIBVIRT
            runtime = provider_resolver(connector=connector, profile_policy=PROFILE_POLICY).resolve(
                kind
            )
            gdb = DebugCapabilities(attach_seam=Mock(), engine=Mock())
            resolver = ProviderResolver({kind: replace(runtime, debug=gdb)})
            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                resolver,
                runtime_resolver=DebugRuntimeResolver(
                    resolver, changes=DebugChanges(pool, SecretStr("credential"))
                ),
                secret_registry=SecretRegistry(),
            )
            resp = await handlers.start_session(
                pool, request_context(), run_id=run_id, transport=transport
            )
            if transport == "drgn-live":
                assert resp.data.get("code") != "provider_change_not_recoverable"
                return
            assert resp.error_category == "configuration_error"
            assert resp.data["code"] == "provider_change_not_recoverable"
            assert connector.opened == [] and await _session_count(pool) == 0

            session_id = await seed_session(pool, run_id, DebugSessionState.LIVE)
            ended = await handlers.end_session(pool, request_context(), session_id)
            assert ended.status == "detached"

    asyncio.run(_run())


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_drgn_live_session_is_switched_off_for_ppc64le(migrated_url: str, arch: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            run_id = await seed_run(pool, sys_id)
            await set_system_arch(pool, str(sys_id), arch)
            async with pool.connection() as conn:
                await ensure_system_bootstrap_key(
                    conn, UUID(str(sys_id)), secret_registry=SecretRegistry()
                )
            connector = _FakeConnector()
            handlers = debug_tools.DebugSessionHandlers.from_resolver(
                provider_resolver(connector=connector, profile_policy=PROFILE_POLICY),
                runtime_resolver=fixed_runtimes(),
                secret_registry=SecretRegistry(),
            )
            resp = await handlers.start_session(
                pool, request_context(), run_id=run_id, transport="drgn-live"
            )
        if arch == "x86_64":
            assert resp.status == "live", resp.data
        else:
            assert resp.data["reason"] == "capability_unsupported"
            assert resp.data["capability"] == "debug_transport:drgn-live"
            assert connector.opened == []

    asyncio.run(_run())
