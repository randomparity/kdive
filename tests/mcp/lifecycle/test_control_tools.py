"""control.* tool + handler tests — handlers called directly with injected pool + control."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastmcp import FastMCP
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.db.repositories import (
    ALLOCATIONS,
    DEBUG_SESSIONS,
    INVESTIGATIONS,
    RUNS,
    SYSTEMS,
)
from kdive.domain.capacity.state import (
    AllocationState,
    DebugSessionState,
    InvestigationState,
    RunState,
    SystemState,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation, DebugSession, Investigation, Run, System
from kdive.domain.operations.jobs import Job, JobKind, PowerAction
from kdive.jobs import queue
from kdive.jobs.handlers.control import control as control_plane
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import WATCH_MAX_DEADLINE_S, PowerPayload, SystemPayload
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools.lifecycle.control import registrar as control_tools
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.resource_registration import register_discovered_resource
from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery
from kdive.providers.ports.handles import SystemHandle
from kdive.security.authz.rbac import AuthorizationError, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.mcp.lifecycle.runs_support import set_system_arch
from tests.mcp.systems_support import provider_resolver
from tests.providers.local_libvirt.fakes import FakeLibvirtConn
from tests.support.effects import hold_system, release_hold
from tests.support.worker_fence import claim_job, enqueue_and_claim, run_claimed

_DT = datetime(2026, 1, 1, tzinfo=UTC)

_PROFILE: dict[str, Any] = {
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


def _profile(*, destructive_ops: list[str] | None = None) -> dict[str, Any]:
    data = copy.deepcopy(_PROFILE)
    if destructive_ops is not None:
        data["provider"]["local-libvirt"]["destructive_ops"] = destructive_ops
    return data


def _ctx(
    role: Role | None = Role.OPERATOR, *, projects: tuple[str, ...] = ("proj",)
) -> RequestContext:
    roles = {"proj": role} if role is not None else {}
    return RequestContext(principal="user-1", agent_session="s", projects=projects, roles=roles)


def _admin_ctx() -> RequestContext:
    return RequestContext(
        principal="user-1", agent_session="s", projects=("proj",), roles={"proj": Role.ADMIN}
    )


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _granted_allocation(pool: AsyncConnectionPool) -> str:
    disc = LocalLibvirtDiscovery(
        host_uri="qemu:///system", connect=lambda: FakeLibvirtConn(), concurrent_allocation_cap=2
    )
    async with pool.connection() as conn:
        res = await register_discovered_resource(
            conn, disc.list_resources()[0], pool="local-libvirt", cost_class="local"
        )
        alloc = await ALLOCATIONS.insert(
            conn,
            Allocation(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                resource_id=res.id,
                state=AllocationState.GRANTED,
            ),
        )
    return str(alloc.id)


async def _seed_system(
    pool: AsyncConnectionPool,
    alloc_id: str,
    state: SystemState,
    *,
    destructive_ops: list[str] | None = None,
    domain_name: str | None = None,
) -> str:
    async with pool.connection() as conn:
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                allocation_id=UUID(alloc_id),
                state=state,
                provisioning_profile=_profile(destructive_ops=destructive_ops),
                domain_name=domain_name,
            ),
        )
    return str(system.id)


async def _seed_live_session(pool: AsyncConnectionPool, sys_id: str) -> str:
    async with pool.connection() as conn:
        inv = await INVESTIGATIONS.insert(
            conn,
            Investigation(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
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
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                investigation_id=inv.id,
                system_id=UUID(sys_id),
                target_kind=ResourceKind.LOCAL_LIBVIRT,
                state=RunState.RUNNING,
                build_profile={},
            ),
        )
        session = await DEBUG_SESSIONS.insert(
            conn,
            DebugSession(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                run_id=run.id,
                state=DebugSessionState.LIVE,
                transport="gdbstub",
            ),
        )
    return str(session.id)


class _FakeControl:
    """Records power/force_crash calls; never raises."""

    def __init__(self) -> None:
        self.powered: list[tuple[str, str]] = []
        self.crashed: list[str] = []

    def power(self, domain_name: str, action: PowerAction) -> None:
        self.powered.append((domain_name, action.value))

    def force_crash(self, domain_name: str) -> None:
        self.crashed.append(domain_name)


async def _power(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    system_id: str,
    action: str,
    idempotency_key: str | None = None,
) -> Any:
    return await control_tools.power_system(
        pool,
        ctx,
        system_id=system_id,
        action=action,
        resolver=provider_resolver(),
        idempotency_key=idempotency_key,
    )


# --- control.power tool --------------------------------------------------------------------


def test_power_off_enqueues_job(migrated_url: str) -> None:
    # power off/cycle/reset are contributor leaseholder lifecycle — no opt-in (ADR-0320).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="off")
            assert resp.status == "queued"
            assert resp.data["system_id"] == sys_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'power' AND dedup_key LIKE %s",
                    (f"{sys_id}:power:off:%",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


def test_power_keyed_retry_replays_one_job(migrated_url: str) -> None:
    """A repeated key folds into the dedup key: identical envelope, exactly one power job."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            first = await _power(pool, _ctx(), system_id=sys_id, action="on", idempotency_key="k1")
            second = await _power(pool, _ctx(), system_id=sys_id, action="on", idempotency_key="k1")
            assert first.model_dump() == second.model_dump()
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'power' AND dedup_key = %s",
                    (f"{sys_id}:power:on:k1",),
                )
                row = await cur.fetchone()
                await cur.execute(
                    "SELECT transition FROM audit_log WHERE object_id = %s", (sys_id,)
                )
                audited = await cur.fetchall()
        assert row is not None and row["n"] == 1
        assert audited == [{"transition": "power:on"}], "a replay is not another request"

    asyncio.run(_run())


def test_power_unkeyed_calls_are_distinct_jobs(migrated_url: str) -> None:
    """Without a key, each power call is a distinct job (the default, ADR-0193)."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            await _power(pool, _ctx(), system_id=sys_id, action="on")
            await _power(pool, _ctx(), system_id=sys_id, action="on")
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'power' AND dedup_key LIKE %s",
                    (f"{sys_id}:power:on:%",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 2

    asyncio.run(_run())


@pytest.mark.parametrize("operation", ["install", "boot", "power_reset"])
def test_power_is_refused_after_an_unknown_change(migrated_url: str, operation: str) -> None:
    """Only a resume is still taken, and a refused request leaves neither a job nor a record."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            async with pool.connection() as conn:
                change, _ = await hold_system(conn, UUID(sys_id), operation=operation)
                await release_hold(conn, change, result="unknown")
            for action in ("on", "off", "cycle", "reset"):
                refused = await _power(pool, _ctx(), system_id=sys_id, action=action)
                assert refused.error_category == "configuration_error"
                assert refused.data["reason"] == "change_result_unknown"
                assert refused.suggested_next_actions
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT (SELECT count(*) FROM jobs WHERE dedup_key LIKE %s), "
                    "(SELECT count(*) FROM audit_log WHERE object_id = %s)",
                    (f"{sys_id}:power:%", sys_id),
                )
                assert await cur.fetchone() == (0, 0)
                await cur.execute("UPDATE systems SET state = 'paused' WHERE id = %s", (sys_id,))
            resumed = await _power(pool, _ctx(), system_id=sys_id, action="resume")
            assert resumed.status == "queued", resumed

    asyncio.run(_run())


def test_power_on_is_contributor_and_enqueues_job(migrated_url: str) -> None:
    # power on brings a READY System up — contributor leaseholder lifecycle (ADR-0320).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="on")
        assert resp.status == "queued"

    asyncio.run(_run())


@pytest.mark.parametrize("action", ["off", "cycle", "reset"])
def test_power_destructive_action_allowed_for_contributor_no_optin(
    migrated_url: str, action: str
) -> None:
    # off/cycle/reset need no destructive_ops opt-in and no admin: contributor suffices (ADR-0320).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action=action)
            assert resp.status == "queued"

    asyncio.run(_run())


def test_power_unknown_action_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _power(pool, _ctx(), system_id=sys_id, action="nope")
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_power_non_ready_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PROVISIONING)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="off")
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "provisioning"

    asyncio.run(_run())


def test_resume_admitted_only_from_paused(migrated_url: str) -> None:
    # #1254: resume is the one action admitted from PAUSED (a start_paused restore's guest).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PAUSED)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="resume")
        assert resp.status == "queued"

    asyncio.run(_run())


def test_resume_refused_from_ready(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="resume")
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "ready"

    asyncio.run(_run())


def test_non_resume_action_refused_from_paused(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PAUSED)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="off")
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "paused"

    asyncio.run(_run())


@pytest.mark.parametrize("action", ["on", "off", "cycle", "reset"])
def test_power_on_crashed_system_is_config_error(migrated_url: str, action: str) -> None:
    # A CRASHED System holds crash evidence: power is refused, protecting it (ADR-0320).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.CRASHED)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action=action)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "crashed"

    asyncio.run(_run())


@pytest.mark.parametrize("action", ["on", "off", "cycle", "reset"])
def test_power_on_crashing_system_is_config_error(migrated_url: str, action: str) -> None:
    # A CRASHING System is mid-force_crash; power is refused, protecting crash evidence (#1078).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.CRASHING)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action=action)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "crashing"

    asyncio.run(_run())


def test_power_cross_project_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _power(pool, _ctx(projects=("other",)), system_id=sys_id, action="off")
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_power_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _power(pool, _ctx(), system_id="not-a-uuid", action="off")
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


@pytest.mark.parametrize("action", ["on", "off", "cycle", "reset"])
def test_power_denied_for_viewer(migrated_url: str, action: str) -> None:
    # contributor is the floor for every power action; a viewer is refused (ADR-0320).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            with pytest.raises(AuthorizationError):
                await _power(pool, _ctx(Role.VIEWER), system_id=sys_id, action=action)

    asyncio.run(_run())


def test_power_handler_calls_provider_and_audits(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY, domain_name="kdive-x")
            async with pool.connection() as conn:
                job = await enqueue_and_claim(
                    conn,
                    JobKind.POWER,
                    PowerPayload(system_id=sys_id, action=PowerAction.RESET),
                    {"principal": "user-1", "agent_session": "s", "project": "proj"},
                    f"{sys_id}:power:reset:{uuid4()}",
                )
            ctrl = _FakeControl()
            resolver = provider_resolver(controller=ctrl)
            runtime = replace(
                resolver.resolve(ResourceKind.LOCAL_LIBVIRT),
                system_handle=lambda _id, _name: SystemHandle("power-target"),
            )
            resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
            async with pool.connection() as conn:
                await run_claimed(control_plane.power_handler, conn, job, resolver=resolver)
            assert ctrl.powered == [("power-target", "reset")]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log "
                    "WHERE object_id = %s AND transition = 'power:reset'",
                    (sys_id,),
                )
                audit_row = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "ready"  # no state move
        assert audit_row is not None and audit_row["n"] == 1

    asyncio.run(_run())


def test_power_handler_refuses_non_ready_system(migrated_url: str) -> None:
    # A power job admitted READY but executed after ready->crashing/crashed must fail terminally
    # and never drive the physical domain — protecting crash evidence at execution (ADR-0320).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.CRASHED, domain_name="kdive-x")
            async with pool.connection() as conn:
                job = await enqueue_and_claim(
                    conn,
                    JobKind.POWER,
                    PowerPayload(system_id=sys_id, action=PowerAction.RESET),
                    {"principal": "user-1", "agent_session": "s", "project": "proj"},
                    f"{sys_id}:power:reset:{uuid4()}",
                )
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as exc:
                    await run_claimed(
                        control_plane.power_handler,
                        conn,
                        job,
                        resolver=provider_resolver(controller=ctrl),
                    )
            assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
            assert exc.value.terminal is True  # dead-letters, does not retry (ADR-0320)
            assert ctrl.powered == []  # physical power op never invoked

    asyncio.run(_run())


def test_power_handler_missing_system_is_infra_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            async with pool.connection() as conn:
                job = await enqueue_and_claim(
                    conn,
                    JobKind.POWER,
                    PowerPayload(system_id=str(uuid4()), action=PowerAction.OFF),
                    {"principal": "user-1", "agent_session": "s", "project": "proj"},
                    f"{uuid4()}:power:off:{uuid4()}",
                )
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as exc:
                    await run_claimed(
                        control_plane.power_handler,
                        conn,
                        job,
                        resolver=provider_resolver(controller=ctrl),
                    )
        assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE

    asyncio.run(_run())


# --- control.force_crash tool (gate + admission) -------------------------------------------


async def _crash(pool: AsyncConnectionPool, ctx: RequestContext, sys_id: str) -> Any:
    return await control_tools.force_crash_system(
        pool, ctx, system_id=sys_id, resolver=provider_resolver()
    )


def _operator_ctx() -> RequestContext:
    return RequestContext(
        principal="user-1", agent_session="s", projects=("proj",), roles={"proj": Role.OPERATOR}
    )


@pytest.mark.parametrize(
    ("is_admin", "opt_in", "expected_missing"),
    [
        (False, True, "admin_role"),
        (True, False, "profile_opt_in"),
    ],
)
def test_force_crash_denied_returns_authorization_denied(
    migrated_url: str, is_admin: bool, opt_in: bool, expected_missing: str
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            ops = ["force_crash"] if opt_in else []
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY, destructive_ops=ops)
            ctx = _admin_ctx() if is_admin else _operator_ctx()
            resp = await _crash(pool, ctx, sys_id)
            assert resp.status == "error" and resp.error_category == "authorization_denied"
            assert resp.data["missing_checks"] == [expected_missing]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log "
                    "WHERE object_id = %s AND transition = 'force_crash:denied'",
                    (sys_id,),
                )
                audit_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'force_crash'")
                jobs_row = await cur.fetchone()
        assert audit_row is not None and audit_row["n"] == 1
        assert jobs_row is not None and jobs_row["n"] == 0  # no job enqueued on denial

    asyncio.run(_run())


def test_force_crash_allowed_enqueues_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(
                pool, alloc_id, SystemState.READY, destructive_ops=["force_crash"]
            )
            resp = await _crash(pool, _admin_ctx(), sys_id)
            assert resp.status == "queued"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'force_crash'")
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


def test_force_crash_after_an_ended_job_is_a_job_of_its_own_requester(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(
                pool, alloc_id, SystemState.READY, destructive_ops=["force_crash"]
            )
            other = replace(_admin_ctx(), principal="other-admin")
            first = await _crash(pool, _admin_ctx(), sys_id)
            repeated = await _crash(pool, other, sys_id)
            assert repeated.object_id == first.object_id, "it has not ended"
            async with pool.connection() as conn:
                await conn.execute("UPDATE jobs SET state = 'canceled'")
            second = await _crash(pool, other, sys_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT id::text, authorizing->>'principal' FROM jobs")
                requesters = dict(await cur.fetchall())
        assert requesters == {first.object_id: "user-1", second.object_id: "other-admin"}

    asyncio.run(_run())


def test_force_crash_non_ready_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(
                pool, alloc_id, SystemState.CRASHED, destructive_ops=["force_crash"]
            )
            resp = await _crash(pool, _admin_ctx(), sys_id)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "crashed"

    asyncio.run(_run())


def test_force_crash_is_refused_where_nobody_could_see_the_crash(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(
                pool, alloc_id, SystemState.READY, destructive_ops=["force_crash"]
            )
            resolver = provider_resolver(guest_crash=None)
            resp = await control_tools.force_crash_system(
                pool, _admin_ctx(), system_id=sys_id, resolver=resolver
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "crash_not_observable"
            assert await _job_count(pool) == 0

            job = await _enqueue_crash(pool, sys_id)  # admitted by an older server
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as refused:
                    await run_claimed(
                        control_plane.force_crash_handler, conn, job, resolver=resolver
                    )
            assert refused.value.details["reason"] == "crash_not_observable"

    asyncio.run(_run())


def test_force_crash_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _crash(pool, _admin_ctx(), "not-a-uuid")
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


# --- control.force_crash handler -----------------------------------------------------------


async def _enqueue_crash(pool: AsyncConnectionPool, sys_id: str) -> Job:
    async with pool.connection() as conn:
        job = await queue.enqueue(
            conn,
            JobKind.FORCE_CRASH,
            SystemPayload(system_id=sys_id),
            {"principal": "user-1", "agent_session": "s", "project": "proj"},
            f"{sys_id}:force_crash",
        )
        return await claim_job(conn, job)


def test_force_crash_handler_crashes_and_detaches(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY, domain_name="kdive-x")
            session_id = await _seed_live_session(pool, sys_id)
            job = await _enqueue_crash(pool, sys_id)
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                await run_claimed(
                    control_plane.force_crash_handler,
                    conn,
                    job,
                    resolver=provider_resolver(controller=ctrl),
                )
            assert ctrl.crashed == ["kdive-x"]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
                await cur.execute("SELECT state FROM debug_sessions WHERE id = %s", (session_id,))
                sess_row = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log "
                    "WHERE object_kind = 'debug_sessions' AND transition = 'live->detached'"
                )
                detach_audit = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "crashed"
        assert sess_row is not None and sess_row["state"] == "detached"
        assert detach_audit is not None and detach_audit["n"] == 1

    asyncio.run(_run())


def test_force_crash_handler_no_session_is_noop_detach(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY, domain_name="kdive-x")
            job = await _enqueue_crash(pool, sys_id)
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                await run_claimed(
                    control_plane.force_crash_handler,
                    conn,
                    job,
                    resolver=provider_resolver(controller=ctrl),
                )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "crashed"

    asyncio.run(_run())


def test_force_crash_handler_already_crashed_is_idempotent(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.CRASHED, domain_name="kdive-x")
            job = await _enqueue_crash(pool, sys_id)
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                await run_claimed(
                    control_plane.force_crash_handler,
                    conn,
                    job,
                    resolver=provider_resolver(controller=ctrl),
                )  # no raise
            assert ctrl.crashed == []  # already CRASHED: force_crash is a no-op, NMI not re-fired
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log WHERE transition = 'crashing->crashed'"
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 0  # no transition audited on idempotent re-run

    asyncio.run(_run())


def test_force_crash_handler_terminal_system_does_not_crash(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(
                pool, alloc_id, SystemState.TORN_DOWN, domain_name="kdive-x"
            )
            job = await _enqueue_crash(pool, sys_id)
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as refused:
                    await run_claimed(
                        control_plane.force_crash_handler,
                        conn,
                        job,
                        resolver=provider_resolver(controller=ctrl),
                    )
            assert refused.value.details["reason"] == "system_not_ready"
            assert ctrl.crashed == []  # teardown won the race; no NMI

    asyncio.run(_run())


def test_force_crash_job_is_canonical_for_non_canonical_uuid(migrated_url: str) -> None:
    # The reconciler and systems.reprovision look for a live crash job by its canonical System ID,
    # so admission must not save the ID as the agent wrote it (#1078).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(
                pool, alloc_id, SystemState.READY, destructive_ops=["force_crash"]
            )
            resp = await _crash(pool, _admin_ctx(), sys_id.upper())  # non-canonical input
            assert resp.status != "error", resp
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT payload->>'system_id' AS system_id FROM jobs WHERE kind = 'force_crash'"
                )
                row = await cur.fetchone()
        assert row is not None and row["system_id"] == sys_id  # canonical lowercase

    asyncio.run(_run())


def test_force_crash_handler_missing_system_is_infra_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            job = await _enqueue_crash(pool, str(uuid4()))
            ctrl = _FakeControl()
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as exc:
                    await run_claimed(
                        control_plane.force_crash_handler,
                        conn,
                        job,
                        resolver=provider_resolver(controller=ctrl),
                    )
        assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE

    asyncio.run(_run())


# --- registration --------------------------------------------------------------------------


def test_register_handlers_binds_power_and_force_crash() -> None:
    registry = HandlerRegistry()
    control_plane.register_handlers(
        registry,
        resolver=provider_resolver(controller=_FakeControl()),
        secret_registry=SecretRegistry(),
        incarnation_credential=SecretStr("unused"),
    )
    assert registry.get(JobKind.POWER) is not None
    assert registry.get(JobKind.FORCE_CRASH) is not None


async def _diagnostic_sysrq(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    system_id: str,
    command: str,
    resolver: ProviderResolver | None = None,
) -> Any:
    return await control_tools.diagnostic_sysrq_system(
        pool,
        ctx,
        system_id=system_id,
        command=command,
        resolver=resolver if resolver is not None else provider_resolver(),
        idempotency_key=None,
    )


def test_diagnostic_sysrq_enqueues_job_for_contributor(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _diagnostic_sysrq(
                pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, command="show_blocked_tasks"
            )
            assert resp.status == "queued"
            assert resp.data["system_id"] == sys_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT payload FROM jobs WHERE kind = 'diagnostic_sysrq' "
                    "AND dedup_key LIKE %s",
                    (f"{sys_id}:diagnostic_sysrq:show_blocked_tasks:%",),
                )
                row = await cur.fetchone()
        assert row is not None
        assert row["payload"]["command"] == "show_blocked_tasks"

    asyncio.run(_run())


def test_diagnostic_sysrq_request_is_audited_once_and_refused_after_an_unknown_change(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            first = await _keyed_sysrq(pool, sys_id, "k1")
            again = await _keyed_sysrq(pool, sys_id, "k1")
            assert first.object_id == again.object_id
            async with pool.connection() as conn:
                change, _ = await hold_system(conn, UUID(sys_id), operation="diagnostic_sysrq")
                await release_hold(conn, change, result="unknown")
            refused = await _keyed_sysrq(pool, sys_id, "k2")
            assert refused.error_category == "configuration_error"
            assert refused.data["reason"] == "change_result_unknown"
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT tool, transition FROM audit_log WHERE object_id = %s", (sys_id,)
                )
                audited = await cur.fetchall()
                await cur.execute(
                    "SELECT count(*) FROM jobs WHERE dedup_key LIKE %s",
                    (f"{sys_id}:diagnostic_sysrq:%",),
                )
                assert await cur.fetchone() == (1,)
        assert audited == [("control.diagnostic_sysrq", "sysrq:show_blocked_tasks")]

    asyncio.run(_run())


def test_diagnostic_sysrq_unknown_command_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _diagnostic_sysrq(
                pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, command="show_everything"
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "unknown_command"

    asyncio.run(_run())


def test_diagnostic_sysrq_destructive_command_redirects_to_force_crash(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _diagnostic_sysrq(
                pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, command="crash"
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "destructive_command"
            assert "control.force_crash" in str(resp.data["remediation"])

    asyncio.run(_run())


def test_diagnostic_sysrq_not_ready_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PROVISIONING)
            resp = await _diagnostic_sysrq(
                pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, command="show_memory"
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["current_status"] == "provisioning"

    asyncio.run(_run())


def test_diagnostic_sysrq_viewer_is_denied(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            with pytest.raises(AuthorizationError):
                await _diagnostic_sysrq(
                    pool, _ctx(Role.VIEWER), system_id=sys_id, command="show_memory"
                )

    asyncio.run(_run())


def test_diagnostic_sysrq_unsupported_provider_is_capability_error(migrated_url: str) -> None:
    # A provider that does not advertise supports_diagnostic_sysrq is refused with a
    # capability_unsupported configuration_error (ADR-0427), not an identity check.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _diagnostic_sysrq(
                pool,
                _ctx(Role.CONTRIBUTOR),
                system_id=sys_id,
                command="show_memory",
                resolver=provider_resolver(supports_diagnostic_sysrq=False),
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "capability_unsupported"
            assert resp.data["capability"] == "diagnostic_sysrq"

    asyncio.run(_run())


# --- control.watch_for_crash (#984, ADR-0367) -----------------------------------------


async def _watch_for_crash(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    system_id: str,
    deadline_s: float = 60.0,
    resolver: ProviderResolver | None = None,
) -> Any:
    return await control_tools.watch_for_crash_system(
        pool,
        ctx,
        system_id=system_id,
        deadline_s=deadline_s,
        resolver=resolver if resolver is not None else provider_resolver(),
        idempotency_key=None,
    )


def test_watch_for_crash_enqueues_job_for_contributor(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _watch_for_crash(
                pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, deadline_s=45.0
            )
            assert resp.status == "queued"
            assert resp.data["system_id"] == sys_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT payload FROM jobs WHERE kind = 'watch_for_crash' AND dedup_key = %s",
                    (f"{sys_id}:watch_for_crash",),
                )
                row = await cur.fetchone()
        assert row is not None
        assert row["payload"]["deadline_s"] == 45.0

    asyncio.run(_run())


def test_watch_for_crash_is_capped_to_one_in_flight_per_system(migrated_url: str) -> None:
    # Stable per-System dedup key: a second watch while one is in flight returns the same job,
    # so a contributor cannot flood the shared worker lane with unbounded pure-wait jobs.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            first = await _watch_for_crash(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id)
            second = await _watch_for_crash(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id)
            assert first.object_id == second.object_id  # same job — in-flight cap
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'watch_for_crash' "
                    "AND dedup_key = %s",
                    (f"{sys_id}:watch_for_crash",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


def test_watch_for_crash_re_issue_after_cancel_recycles(migrated_url: str) -> None:
    # A canceled watch must not wedge the stable dedup key: terminal-or-canceled policy lets a
    # re-issue reclaim the slot with a fresh queued watch, so cancel does not brick the tool.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            first = await _watch_for_crash(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'canceled' WHERE id = %s", (first.object_id,)
                )
            second = await _watch_for_crash(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id)
            assert second.status == "queued"  # fresh watch, not the dead canceled job
            assert second.object_id == first.object_id  # recycled in place (same row)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state FROM jobs WHERE dedup_key = %s", (f"{sys_id}:watch_for_crash",)
                )
                rows = await cur.fetchall()
        assert [r["state"] for r in rows] == ["queued"]  # one row, reclaimed

    asyncio.run(_run())


def test_watch_for_crash_clamps_deadline_above_max(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            await _watch_for_crash(
                pool,
                _ctx(Role.CONTRIBUTOR),
                system_id=sys_id,
                deadline_s=WATCH_MAX_DEADLINE_S + 999,
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT payload FROM jobs WHERE kind = 'watch_for_crash' AND dedup_key = %s",
                    (f"{sys_id}:watch_for_crash",),
                )
                row = await cur.fetchone()
        assert row is not None
        assert row["payload"]["deadline_s"] == WATCH_MAX_DEADLINE_S

    asyncio.run(_run())


@pytest.mark.parametrize("bad", [0.0, -1.0, float("inf"), float("nan")])
def test_watch_for_crash_bad_deadline_is_config_error(migrated_url: str, bad: float) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _watch_for_crash(
                pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, deadline_s=bad
            )
            assert resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_watch_for_crash_not_ready_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PROVISIONING)
            resp = await _watch_for_crash(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id)
            assert resp.error_category == "configuration_error"
            assert resp.data["current_status"] == "provisioning"

    asyncio.run(_run())


def test_watch_for_crash_viewer_is_denied(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            with pytest.raises(AuthorizationError):
                await _watch_for_crash(pool, _ctx(Role.VIEWER), system_id=sys_id)

    asyncio.run(_run())


def test_watch_for_crash_unknown_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _watch_for_crash(pool, _ctx(Role.CONTRIBUTOR), system_id=str(uuid4()))
            assert resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_watch_for_crash_unsupported_provider_is_capability_error(migrated_url: str) -> None:
    # A provider that does not advertise supports_crash_watch is refused with a
    # capability_unsupported configuration_error (ADR-0427), not an identity check.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            resp = await _watch_for_crash(
                pool,
                _ctx(Role.CONTRIBUTOR),
                system_id=sys_id,
                resolver=provider_resolver(supports_crash_watch=False),
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "capability_unsupported"
            assert resp.data["capability"] == "crash_watch"

    asyncio.run(_run())


# --- control.capture_traffic tool ----------------------------------------------------------


async def _seed_bound_run(pool: AsyncConnectionPool, sys_id: str) -> str:
    async with pool.connection() as conn:
        inv = await INVESTIGATIONS.insert(
            conn,
            Investigation(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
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
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                investigation_id=inv.id,
                system_id=UUID(sys_id),
                target_kind=ResourceKind.LOCAL_LIBVIRT,
                state=RunState.RUNNING,
                build_profile={},
            ),
        )
    return str(run.id)


async def _capture_traffic(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    run_id: str,
    resolver: ProviderResolver | None = None,
    duration_s: int = 30,
    max_bytes: int = 67108864,
    snaplen: int = 128,
    capture_filter: str | None = None,
    idempotency_key: str | None = None,
) -> Any:
    return await control_tools.capture_traffic_system(
        pool,
        ctx,
        resolver=resolver if resolver is not None else provider_resolver(),
        run_id=run_id,
        duration_s=duration_s,
        max_bytes=max_bytes,
        snaplen=snaplen,
        capture_filter=capture_filter,
        idempotency_key=idempotency_key,
    )


@pytest.mark.usefixtures("switched_off_features_on")
def test_capture_traffic_enqueues_job_for_contributor(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            resp = await _capture_traffic(
                pool, _ctx(Role.CONTRIBUTOR), run_id=run_id, capture_filter="tcp port 80"
            )
            assert resp.status == "queued"
            assert resp.data["run_id"] == run_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT payload FROM jobs WHERE kind = 'capture_traffic' AND dedup_key LIKE %s",
                    (f"{run_id}:capture_traffic:%",),
                )
                row = await cur.fetchone()
        assert row is not None
        assert row["payload"]["capture_filter"] == "tcp port 80"
        assert row["payload"]["snaplen"] == 128

    asyncio.run(_run())


@pytest.mark.usefixtures("switched_off_features_on")
def test_capture_traffic_unkeyed_calls_are_distinct_jobs(migrated_url: str) -> None:
    # A Run owns many pcaps; a repeated unkeyed capture must be a fresh job, not a replay.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            first = await _capture_traffic(pool, _ctx(Role.CONTRIBUTOR), run_id=run_id)
            second = await _capture_traffic(pool, _ctx(Role.CONTRIBUTOR), run_id=run_id)
            assert first.object_id != second.object_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'capture_traffic'")
                count_row = await cur.fetchone()
                assert count_row is not None
                assert count_row["n"] == 2

    asyncio.run(_run())


@pytest.mark.usefixtures("switched_off_features_on")
def test_capture_traffic_keyed_retry_replays_one_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            first = await _capture_traffic(
                pool, _ctx(Role.CONTRIBUTOR), run_id=run_id, idempotency_key="k1"
            )
            second = await _capture_traffic(
                pool, _ctx(Role.CONTRIBUTOR), run_id=run_id, idempotency_key="k1"
            )
            assert first.object_id == second.object_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'capture_traffic'")
                count_row = await cur.fetchone()
                assert count_row is not None
                assert count_row["n"] == 1

    asyncio.run(_run())


def test_capture_traffic_unbound_run_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            # A Run with no bound System: seed one against a system, then null its binding.
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE runs SET system_id = NULL WHERE id = %s", (UUID(run_id),)
                )
            resp = await _capture_traffic(pool, _ctx(Role.CONTRIBUTOR), run_id=run_id)
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "run_unbound"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'capture_traffic'")
                count_row = await cur.fetchone()
                assert count_row is not None
                assert count_row["n"] == 0

    asyncio.run(_run())


def test_capture_traffic_non_ready_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PROVISIONING)
            run_id = await _seed_bound_run(pool, sys_id)
            resp = await _capture_traffic(pool, _ctx(Role.CONTRIBUTOR), run_id=run_id)
            assert resp.error_category == "configuration_error"
            assert resp.data["current_status"] == "provisioning"

    asyncio.run(_run())


def test_capture_traffic_unsupported_provider_is_capability_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            resp = await _capture_traffic(
                pool,
                _ctx(Role.CONTRIBUTOR),
                run_id=run_id,
                resolver=provider_resolver(supports_traffic_capture=False),
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "capability_unsupported"
            assert resp.data["capability"] == "traffic_capture"

    asyncio.run(_run())


@pytest.mark.usefixtures("switched_off_features_on")
def test_capture_traffic_too_long_filter_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            resp = await _capture_traffic(
                pool, _ctx(Role.CONTRIBUTOR), run_id=run_id, capture_filter="a" * 2000
            )
            assert resp.error_category == "configuration_error"
            assert resp.data["reason"] == "invalid_filter"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'capture_traffic'")
                count_row = await cur.fetchone()
                assert count_row is not None
                assert count_row["n"] == 0

    asyncio.run(_run())


def test_capture_traffic_viewer_is_denied(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            with pytest.raises(AuthorizationError):
                await _capture_traffic(pool, _ctx(Role.VIEWER), run_id=run_id)

    asyncio.run(_run())


# --- idempotency key scope: one key, one target object (#3713, ADR-0193 amendment) ----------------


# `changed=True` varies one argument other than the target and the key (#3735, ADR-0193).
async def _keyed_power(
    pool: AsyncConnectionPool, target: str, key: str, *, changed: bool = False
) -> Any:
    action = "off" if changed else "on"
    return await _power(pool, _ctx(), system_id=target, action=action, idempotency_key=key)


async def _keyed_force_crash(
    pool: AsyncConnectionPool, target: str, key: str, *, changed: bool = False
) -> Any:
    run_id = await _seed_bound_run(pool, target) if changed else None
    return await control_tools.force_crash_system(
        pool,
        _admin_ctx(),
        system_id=target,
        run_id=run_id,
        resolver=provider_resolver(),
        idempotency_key=key,
    )


async def _keyed_sysrq(
    pool: AsyncConnectionPool, target: str, key: str, *, changed: bool = False
) -> Any:
    return await control_tools.diagnostic_sysrq_system(
        pool,
        _ctx(),
        system_id=target,
        command="show_memory" if changed else "show_blocked_tasks",
        resolver=provider_resolver(),
        idempotency_key=key,
    )


async def _keyed_watch(
    pool: AsyncConnectionPool, target: str, key: str, *, changed: bool = False
) -> Any:
    return await control_tools.watch_for_crash_system(
        pool,
        _ctx(),
        system_id=target,
        deadline_s=60.0 if changed else 45.0,
        resolver=provider_resolver(),
        idempotency_key=key,
    )


async def _keyed_capture(
    pool: AsyncConnectionPool, target: str, key: str, *, changed: bool = False
) -> Any:
    return await _capture_traffic(
        pool, _ctx(), run_id=target, duration_s=31 if changed else 30, idempotency_key=key
    )


async def _two_systems(pool: AsyncConnectionPool) -> tuple[str, str]:
    alloc_id = await _granted_allocation(pool)
    ops = ["force_crash"]
    return (
        await _seed_system(pool, alloc_id, SystemState.READY, destructive_ops=ops),
        await _seed_system(pool, alloc_id, SystemState.READY, destructive_ops=ops),
    )


async def _two_runs_on_one_system(pool: AsyncConnectionPool) -> tuple[str, str]:
    alloc_id = await _granted_allocation(pool)
    sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
    return await _seed_bound_run(pool, sys_id), await _seed_bound_run(pool, sys_id)


@pytest.mark.usefixtures("switched_off_features_on")
@pytest.mark.parametrize(
    ("tool", "seed"),
    [
        (_keyed_power, _two_systems),
        (_keyed_force_crash, _two_systems),
        (_keyed_sysrq, _two_systems),
        (_keyed_watch, _two_systems),
        (_keyed_capture, _two_runs_on_one_system),
    ],
    ids=["power", "force_crash", "diagnostic_sysrq", "watch_for_crash", "capture_traffic"],
)
def test_keyed_control_tool_is_scoped_to_its_target_object(
    migrated_url: str, tool: Any, seed: Any
) -> None:
    """The same key replays on its own target and fails closed on another, enqueuing nothing."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            first_target, second_target = await seed(pool)
            first = await tool(pool, first_target, "shared-key")
            assert first.error_category is None, first.model_dump()
            replay = await tool(pool, first_target, "shared-key")
            assert replay.model_dump() == first.model_dump()
            jobs_before = await _job_count(pool)

            other = await tool(pool, second_target, "shared-key")

            assert other.error_category == "conflict", other.model_dump()
            assert other.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == jobs_before

    asyncio.run(_run())


async def _job_count(pool: AsyncConnectionPool) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT count(*) AS n FROM jobs")
        row = await cur.fetchone()
    assert row is not None
    return int(row["n"])


@pytest.mark.usefixtures("switched_off_features_on")
@pytest.mark.parametrize(
    ("tool", "seed"),
    [
        (_keyed_power, _two_systems),
        (_keyed_force_crash, _two_systems),
        (_keyed_sysrq, _two_systems),
        (_keyed_watch, _two_systems),
        (_keyed_capture, _two_runs_on_one_system),
    ],
    ids=["power", "force_crash", "diagnostic_sysrq", "watch_for_crash", "capture_traffic"],
)
def test_keyed_control_tool_reused_with_changed_arguments_conflicts(
    migrated_url: str, tool: Any, seed: Any
) -> None:
    """The same key on the same target replays identical arguments, and a changed one conflicts."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            target, _ = await seed(pool)
            first = await tool(pool, target, "shared-key")
            assert first.error_category is None, first.model_dump()
            assert (await tool(pool, target, "shared-key")).model_dump() == first.model_dump()
            jobs_before = await _job_count(pool)

            changed = await tool(pool, target, "shared-key", changed=True)

            assert changed.error_category == "conflict", changed.model_dump()
            assert changed.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == jobs_before

    asyncio.run(_run())


def test_watch_key_digests_the_clamped_deadline(migrated_url: str) -> None:
    """Two deadlines past the cap are one request, because the cap is what runs (#3735)."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _ = await _two_systems(pool)

            async def watch(deadline_s: float) -> Any:
                return await control_tools.watch_for_crash_system(
                    pool,
                    _ctx(),
                    system_id=sys_id,
                    deadline_s=deadline_s,
                    resolver=provider_resolver(),
                    idempotency_key="k",
                )

            first = await watch(WATCH_MAX_DEADLINE_S + 100)
            assert first.error_category is None, first.model_dump()
            replay = await watch(WATCH_MAX_DEADLINE_S + 200)

            assert replay.model_dump() == first.model_dump()

    asyncio.run(_run())


@pytest.mark.usefixtures("switched_off_features_on")
def test_an_omitted_argument_and_its_explicit_default_are_the_same_request(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry that spells out the tool defaults the first call omitted replays (#3735)."""
    app = FastMCP("control-key-defaults")

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            control_tools.register(app, pool, resolver=provider_resolver())
            monkeypatch.setattr(control_tools, "current_context", lambda: _ctx())

            omitted = await app.call_tool(
                "control.capture_traffic", {"run_id": run_id, "idempotency_key": "k"}
            )
            explicit = await app.call_tool(
                "control.capture_traffic",
                {
                    "run_id": run_id,
                    "duration_s": control_tools.CAPTURE_DEFAULT_DURATION_S,
                    "max_bytes": control_tools.CAPTURE_DEFAULT_BYTES,
                    "snaplen": control_tools.CAPTURE_DEFAULT_SNAPLEN,
                    "capture_filter": None,
                    "idempotency_key": "k",
                },
            )

            assert explicit.structured_content == omitted.structured_content
            assert omitted.structured_content is not None
            assert omitted.structured_content["error_category"] is None
            assert await _job_count(pool) == 1

    asyncio.run(_run())


def test_a_key_stored_without_an_argument_digest_conflicts_and_enqueues_nothing(
    migrated_url: str,
) -> None:
    """A row written before the digest existed is not replayed: the retry fails closed."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
                    "VALUES ('pre-digest', 'user-1', 'proj', %s, '{\"envelope\": {}}')",
                    (f"control.power:{sys_id}",),
                )

            resp = await _keyed_power(pool, sys_id, "pre-digest")

            assert resp.error_category == "conflict", resp.model_dump()
            assert resp.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == 0

    asyncio.run(_run())


def test_a_key_stored_under_the_bare_tool_name_conflicts_and_enqueues_nothing(
    migrated_url: str,
) -> None:
    """A row written before the scoped kind existed is not replayed: the retry fails closed."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
                    "VALUES ('legacy-key', 'user-1', 'proj', 'control.power', '{\"envelope\": {}}')"
                )

            resp = await _keyed_power(pool, sys_id, "legacy-key")

            assert resp.error_category == "conflict", resp.model_dump()
            assert resp.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == 0

    asyncio.run(_run())


def test_force_crash_refusing_target_leaves_ready_without_nmi(migrated_url: str) -> None:
    def refuse(_id: UUID, _name: str | None) -> SystemHandle:
        raise CategorizedError("target unavailable", category=ErrorCategory.NOT_IMPLEMENTED)

    async def run() -> None:
        async with _pool(migrated_url) as pool:
            allocation_id = await _granted_allocation(pool)
            system_id = await _seed_system(pool, allocation_id, SystemState.READY)
            job = await _enqueue_crash(pool, system_id)
            control = _FakeControl()
            resolver = provider_resolver(controller=control)
            runtime = replace(resolver.resolve(ResourceKind.LOCAL_LIBVIRT), system_handle=refuse)
            resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as caught:
                    await run_claimed(
                        control_plane.force_crash_handler, conn, job, resolver=resolver
                    )
                assert caught.value.category is ErrorCategory.NOT_IMPLEMENTED
                system = await SYSTEMS.get(conn, UUID(system_id))
                assert system is not None and system.state is SystemState.READY
            assert control.crashed == []

    asyncio.run(run())


def test_capture_traffic_is_switched_off_on_every_architecture(
    migrated_url: str, request: pytest.FixtureRequest
) -> None:
    async def _refused_then_admitted() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_bound_run(pool, sys_id)
            for arch in ("x86_64", "ppc64le"):
                await set_system_arch(pool, sys_id, arch)
                refused = await _capture_traffic(pool, _ctx(Role.CONTRIBUTOR), run_id=run_id)
                assert refused.data["reason"] == "capability_unsupported"
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT count(*) FROM jobs")
                assert await cur.fetchone() == (0,)
            request.getfixturevalue("switched_off_features_on")
            admitted = await _capture_traffic(pool, _ctx(Role.CONTRIBUTOR), run_id=run_id)
            assert admitted.status == "queued"

    asyncio.run(_refused_then_admitted())


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_resume_is_switched_off_for_a_ppc64le_system(migrated_url: str, arch: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            alloc_id = await _granted_allocation(pool)
            sys_id = await _seed_system(pool, alloc_id, SystemState.PAUSED)
            await set_system_arch(pool, sys_id, arch)
            resp = await _power(pool, _ctx(Role.CONTRIBUTOR), system_id=sys_id, action="resume")
            if arch == "x86_64":
                assert resp.status == "queued"
            else:
                assert resp.data["reason"] == "capability_unsupported"
                assert resp.data["capability"] == "snapshots"

    asyncio.run(_run())
