"""``ops.reconcile_now`` handler tests (#137, ADR-0062 §reconcile).

The handler is called directly with an injected pool and request context (the repo's
primary test contract). These tests prove the three acceptance criteria:

* a pending repair (an orphaned System) is resolved by one call, which returns a
  per-class summary, and the periodic loop's machinery is untouched;
* the on-demand pass shares the periodic reconciler's ``reconcile_once`` and its
  per-System advisory lock, so an on-demand pass and a concurrent periodic pass
  serialize on the same lock and cannot double-act on one object;
* ``platform_operator`` gating is enforced (a non-operator is denied and writes no
  ``platform_audit_log`` row).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.ops.reconcile import reconcile as ops_reconcile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.infra.reaping import CaptureReaper, HostDomains, NullReaper
from kdive.reconciler.loop import ALL_REPAIR_KINDS, ReconcileReport, reconcile_once
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import PlatformRole
from tests.db_waits import wait_until_any_backend_waiting
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import hold_system


def _ctx(*, platform_roles: frozenset[PlatformRole] = frozenset()) -> RequestContext:
    return RequestContext(
        principal="op-1",
        agent_session="sess-1",
        projects=(),
        roles={},
        platform_roles=platform_roles,
    )


_OPERATOR = frozenset({PlatformRole.PLATFORM_OPERATOR})


def _ports() -> ops_reconcile.ReconcileRepairPorts:
    cfg = make_reconcile_config()
    return ops_reconcile.ReconcileRepairPorts(
        reaper=NullReaper(), upload_store=cfg.upload_store, image_store=cfg.image_store
    )


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=5, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _teardown_job_count(url: str) -> int:
    async with await connect(url) as check:
        cur = await check.execute("SELECT count(*) FROM jobs WHERE kind = 'teardown'")
        row = await cur.fetchone()
    assert row is not None
    return int(row[0])


async def _platform_audit_count(url: str) -> int:
    async with await connect(url) as check:
        cur = await check.execute(
            "SELECT count(*) FROM platform_audit_log WHERE tool = 'ops.reconcile_now'"
        )
        row = await cur.fetchone()
    assert row is not None
    return int(row[0])


async def _platform_audit_rows(url: str) -> list[tuple[object, ...]]:
    async with await connect(url) as check:
        cur = await check.execute(
            "SELECT principal, platform_role, scope FROM platform_audit_log "
            "WHERE tool = 'ops.reconcile_now'"
        )
        return await cur.fetchall()


def test_reconcile_now_resolves_orphaned_system_and_returns_summary(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(
                pool, _ctx(platform_roles=_OPERATOR), ports=_ports()
            )
        assert resp.status == "ok"
        assert resp.data["orphaned_systems"] == 1
        repair_counts = resp.data["repair_counts"]
        assert isinstance(repair_counts, dict)
        assert repair_counts["orphaned_systems"] == 1
        assert resp.data["failures"] == ""
        assert resp.data["repair_failures"] == []
        # The pending repair was actually performed, not just counted.
        assert await _teardown_job_count(migrated_url) == 1
        # The action was audited to platform_audit_log with the caller's held roles.
        rows = await _platform_audit_rows(migrated_url)
        assert rows == [("op-1", "platform_operator", "all-projects")]

    asyncio.run(_run())


def test_audit_records_all_held_platform_roles(migrated_url: str) -> None:
    # The audit row reflects the roles the caller actually holds, not the gate literal —
    # an operator who also holds auditor records both (sorted, comma-joined).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(
                pool,
                _ctx(
                    platform_roles=frozenset(
                        {PlatformRole.PLATFORM_OPERATOR, PlatformRole.PLATFORM_AUDITOR}
                    )
                ),
                ports=_ports(),
            )
        assert resp.status == "ok"
        rows = await _platform_audit_rows(migrated_url)
        assert rows == [("op-1", "platform_auditor,platform_operator", "all-projects")]

    asyncio.run(_run())


def test_reconcile_now_clean_state_returns_zero_summary(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(
                pool, _ctx(platform_roles=_OPERATOR), ports=_ports()
            )
        assert resp.status == "ok"
        assert resp.data["orphaned_systems"] == 0
        assert resp.data["expired_allocations"] == 0
        assert resp.data["reaped_active_allocations"] == 0
        assert resp.data["promoted_allocations"] == 0
        assert resp.data["queue_timeouts"] == 0
        assert resp.data["reconciled_inventory"] == 0
        # The budgeted reaping lanes drained: nothing was left unattempted (#1982).
        assert resp.data["captures_budget_unattempted"] == 0
        assert resp.data["dump_volumes_budget_unattempted"] == 0
        repair_counts = resp.data["repair_counts"]
        assert isinstance(repair_counts, dict)
        assert tuple(repair_counts) == ALL_REPAIR_KINDS
        assert repair_counts["module_volume_reap_jobs_enqueued"] == 1
        assert all(
            repair_counts[repair_kind] == 0
            for repair_kind in ALL_REPAIR_KINDS
            if repair_kind != "module_volume_reap_jobs_enqueued"
        )
        async with _pool(migrated_url) as pool:
            repeated = await ops_reconcile.reconcile_now(
                pool, _ctx(platform_roles=_OPERATOR), ports=_ports()
            )
        repeated_counts = repeated.data["repair_counts"]
        assert isinstance(repeated_counts, dict)
        assert repeated_counts["module_volume_reap_jobs_enqueued"] == 0
        assert resp.data["failures"] == ""
        assert resp.data["repair_failures"] == []
        # A pass with nothing to repair is still audited (it ran a control action).
        assert await _platform_audit_count(migrated_url) == 2

    asyncio.run(_run())


def test_project_only_non_operator_is_denied_and_writes_no_audit_row(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(pool, _ctx(), ports=_ports())
            assert resp.status == "error"
            assert resp.error_category == "authorization_denied"
            assert resp.suggested_next_actions == ["session.whoami"]
            assert "ops.reconcile_now" not in resp.suggested_next_actions  # ADR-0471, #1596
        # The denied calls performed no repair and wrote no audit row.
        assert await _teardown_job_count(migrated_url) == 0
        assert await _platform_audit_count(migrated_url) == 0

    asyncio.run(_run())


def test_auditor_non_operator_denial_is_audited(migrated_url: str) -> None:
    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(
                pool,
                _ctx(platform_roles=frozenset({PlatformRole.PLATFORM_AUDITOR})),
                ports=_ports(),
            )
            assert resp.status == "error"
            assert resp.error_category == "authorization_denied"
        assert await _teardown_job_count(migrated_url) == 0
        rows = await _platform_audit_rows(migrated_url)
        assert rows == [("op-1", "platform_auditor", "all-projects")]

    asyncio.run(_run())


def test_admin_does_not_satisfy_operator(migrated_url: str) -> None:
    # ADR-0043 §2: platform_admin implies only platform_auditor, never platform_operator;
    # operator gating is its own axis, so an admin-only token is denied this operator tool.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(
                pool,
                _ctx(platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN})),
                ports=_ports(),
            )
        assert resp.status == "error"
        assert resp.error_category == "authorization_denied"

    asyncio.run(_run())


def test_on_demand_pass_serializes_with_periodic_on_the_same_system_lock(
    migrated_url: str,
) -> None:
    """An on-demand pass blocks on the per-System advisory lock a periodic pass holds.

    Holding the per-System lock (the lock ``_repair_orphaned_systems`` takes) externally
    must stall the orphaned-System repair inside ``reconcile_now`` — proving the on-demand
    pass runs the same advisory-locked code path, not a second lock-free one. Released, the
    repair then proceeds and enqueues exactly one teardown.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            system_id = await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with _pool(migrated_url) as pool, pool.connection() as holder:
            async with (
                holder.transaction(),
                advisory_xact_lock(holder, LockScope.SYSTEM, system_id),
            ):
                task = asyncio.create_task(
                    ops_reconcile.reconcile_now(
                        pool, _ctx(platform_roles=_OPERATOR), ports=_ports()
                    )
                )
                await wait_until_any_backend_waiting(holder, locktype="advisory")
                assert not task.done(), "reconcile_now did not block on the held System lock"
                assert await _teardown_job_count(migrated_url) == 0
            # holder transaction committed -> lock released; the repair now proceeds.
            resp = await task
        assert resp.status == "ok"
        assert resp.data["orphaned_systems"] == 1
        assert await _teardown_job_count(migrated_url) == 1

    asyncio.run(_run())


def test_concurrent_on_demand_and_periodic_pass_enqueue_one_teardown(migrated_url: str) -> None:
    """A concurrent on-demand + periodic pass on one orphaned System enqueue one teardown.

    Both passes call the same ``reconcile_once``. The single-teardown outcome here is
    carried by the ``{system_id}:teardown`` dedup key; the advisory-lock *serialization*
    that prevents double-acting is proven separately by
    ``test_on_demand_pass_serializes_with_periodic_on_the_same_system_lock`` (a held lock
    actually stalls the on-demand repair). Together they show concurrent passes neither
    double-enqueue nor run the repair lock-free.
    """

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with _pool(migrated_url) as pool:
            on_demand = ops_reconcile.reconcile_now(
                pool, _ctx(platform_roles=_OPERATOR), ports=_ports()
            )
            periodic = reconcile_once(pool, NullReaper(), config=make_reconcile_config())
            results = await asyncio.gather(on_demand, periodic)
        assert results[0].status == "ok"
        assert await _teardown_job_count(migrated_url) == 1

    asyncio.run(_run())


def test_registered_wrapper_discloses_local_version_deletion_and_remote_skip() -> None:
    app = FastMCP("reconcile-now-contract")
    pool = AsyncConnectionPool("postgresql://unused", open=False)
    ops_reconcile.register(app, pool, ports=_ports())
    tools = asyncio.run(app.list_tools())
    tool = next(tool for tool in tools if tool.name == "ops.reconcile_now")
    description = " ".join((tool.description or "").lower().split())

    assert "permanently delete" in description
    assert "rowless local system object version" in description
    assert "200" in description and "per call" in description
    assert "20" in description and "per exact key" in description
    assert "system lock" in description
    assert "gone system" in description
    assert "artifact row" in description and "exact key" in description
    assert "releases the database transaction" in description
    assert "local_system_object_versions_deleted" in description
    assert "remote" in description and "skipped" in description
    assert "hosting gate" in description
    assert "ops.reconcile_now" in description
    assert "never deletes objects" not in description


class _FakeFastMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Callable[[], Awaitable[ToolResponse]]] = {}

    def tool(
        self,
        *,
        name: str,
        annotations: object,
        meta: object,
    ) -> Callable[[Callable[[], Awaitable[ToolResponse]]], Callable[[], Awaitable[ToolResponse]]]:
        del annotations, meta

        def _decorate(
            function: Callable[[], Awaitable[ToolResponse]],
        ) -> Callable[[], Awaitable[ToolResponse]]:
            self.tools[name] = function
            return function

        return _decorate


def test_register_forwards_repair_ports_to_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        app = _FakeFastMCP()
        pool = cast(AsyncConnectionPool, object())
        ctx = _ctx(platform_roles=_OPERATOR)
        ports = _ports()
        captured: dict[str, Any] = {}

        async def _fake_reconcile_now(
            handler_pool: AsyncConnectionPool,
            handler_ctx: RequestContext,
            *,
            ports: ops_reconcile.ReconcileRepairPorts,
        ) -> ToolResponse:
            captured["pool"] = handler_pool
            captured["ctx"] = handler_ctx
            captured["ports"] = ports
            return ToolResponse.success("reconcile", "ok")

        monkeypatch.setattr(ops_reconcile, "current_context", lambda: ctx)
        monkeypatch.setattr(ops_reconcile, "reconcile_now", _fake_reconcile_now)

        ops_reconcile.register(cast(FastMCP, app), pool, ports=ports)

        resp = await app.tools["ops.reconcile_now"]()
        assert resp.status == "ok"
        assert captured == {"pool": pool, "ctx": ctx, "ports": ports}

    asyncio.run(_run())


_TEN_PERMISSION_FAILURES = {
    "abandoned_jobs",
    "gone_console_cursors_deleted",
    "terminal_authority_system_attempts",
    "reaped_dump_volumes",
    "reaped_captures",
    "stale_write_leases",
    "investigation_artifacts_gc_count",
    "expired_build_artifacts_gc_count",
    "system_artifact_rows_gc_count",
    "local_system_object_versions_deleted",
}


def test_actual_server_role_reports_ten_permission_failures(
    authority_role_dsns: Callable[[str], str],
    migrated_url: str,
) -> None:
    async def _run() -> None:
        # A registered external boundary activates the capture selection query. Empty state
        # must never call the boundary itself; its permission failure is in Postgres.
        ports = replace(_ports(), capture_reapers={"remote-libvirt": cast(CaptureReaper, object())})
        async with _pool(authority_role_dsns("kdive_server")) as pool:
            response = await ops_reconcile.reconcile_now(
                pool,
                _ctx(platform_roles=_OPERATOR),
                ports=ports,
            )
        assert response.status == "error"
        assert response.error_category == "infrastructure_failure"
        assert response.suggested_next_actions == []
        assert set(str(response.data["failures"]).split(",")) == _TEN_PERMISSION_FAILURES
        details = response.data["repair_failures"]
        assert isinstance(details, list)
        assert {entry["repair_kind"] for entry in details if isinstance(entry, dict)} == (
            _TEN_PERMISSION_FAILURES
        )
        assert all(
            isinstance(entry, dict)
            and entry
            == {
                "repair_kind": entry["repair_kind"],
                "reason_code": "database_permission_denied",
                "recovery": "periodic_reconciler",
            }
            for entry in details
        )
        assert await _platform_audit_count(migrated_url) == 1
        async with _pool(authority_role_dsns("kdive_reconciler")) as pool:
            report = await reconcile_once(
                pool,
                NullReaper(),
                config=make_reconcile_config(capture_reapers=ports.capture_reapers),
            )
        assert report.failures == ()
        assert report.repair_failures == ()

    asyncio.run(_run())


def test_an_on_demand_pass_releases_a_held_system_as_the_server_role(
    authority_role_dsns: Callable[[str], str], migrated_url: str
) -> None:
    class Absent:
        def is_defined(self, domain_name: str) -> bool:
            return False

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await hold_system(seed, await seed_system(seed), local_endpoint="fault-inject")
            await seed.execute("UPDATE effects SET returned_at = clock_timestamp()")
            await seed.execute(
                "UPDATE worker_incarnations SET authority_binding = "
                "jsonb_set(authority_binding, '{boot_id}', to_jsonb(%s::text))",
                (Path("/proc/sys/kernel/random/boot_id").read_text().strip(),),
            )
        runtime = replace(
            build_runtime(invocation=ProviderInvocation.synchronous()),
            domain_presence=Absent(),
            binding=None,
        )
        ports = replace(
            _ports(), provider_resolver=ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
        )
        async with _pool(authority_role_dsns("kdive_server")) as pool:
            response = await ops_reconcile.reconcile_now(
                pool, _ctx(platform_roles=_OPERATOR), ports=ports
            )
        counts = cast(dict[str, int], response.data["repair_counts"])
        assert counts["recovered_effects"] == 1

    asyncio.run(_run())


def test_unknown_external_failure_is_safe_and_preserves_sibling_counts(migrated_url: str) -> None:
    sensitive = "synthetic-secret-login SQL SELECT /private/synthetic-path"

    class FailingReaper(NullReaper):
        async def list_owned(
            self, registered: Collection[tuple[ResourceKind, str]] = ()
        ) -> list[HostDomains]:
            del registered
            raise RuntimeError(sensitive)

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            await seed_system(
                seed, system_state=SystemState.READY, alloc_state=AllocationState.RELEASED
            )
        async with _pool(migrated_url) as pool:
            response = await ops_reconcile.reconcile_now(
                pool,
                _ctx(platform_roles=_OPERATOR),
                ports=replace(
                    _ports(), reaper=FailingReaper(), provider_resolver=ProviderResolver({})
                ),
            )
        assert response.status == "error"
        assert response.error_category == "infrastructure_failure"
        counts = response.data["repair_counts"]
        assert isinstance(counts, dict)
        assert counts["orphaned_systems"] == 1
        assert response.data["failures"] == "leaked_domains"
        assert response.data["repair_failures"] == [
            {
                "repair_kind": "leaked_domains",
                "reason_code": "repair_failed",
                "recovery": "operator_inspection",
            }
        ]
        assert sensitive not in response.model_dump_json()
        assert response.suggested_next_actions == []

    asyncio.run(_run())


def test_legacy_failure_report_keeps_a_safe_explanation() -> None:
    response = ops_reconcile._reconcile_response(
        ReconcileReport.from_counts({}, ["abandoned_jobs"])
    )
    assert response.status == "error"
    assert response.data["repair_failures"] == [
        {
            "repair_kind": "abandoned_jobs",
            "reason_code": "repair_failed",
            "recovery": "operator_inspection",
        }
    ]


def test_an_on_demand_pass_stores_no_host_id(migrated_url: str) -> None:
    """The server may run on another machine, where the local URI means another host (ADR-0903)."""

    class LocalReaper(NullReaper):
        async def list_owned(
            self, registered: Collection[tuple[ResourceKind, str]] = ()
        ) -> list[HostDomains]:
            del registered
            kind = ResourceKind.LOCAL_LIBVIRT
            return [HostDomains(kind, (), host_uri="qemu:///system", host_id=UUID(int=7))]

    async def _run() -> None:
        ports = replace(_ports(), reaper=LocalReaper(), provider_resolver=ProviderResolver({}))
        async with await connect(migrated_url) as conn, _pool(migrated_url) as pool:
            await seed_system(conn)
            ctx = _ctx(platform_roles=_OPERATOR)
            response = await ops_reconcile.reconcile_now(pool, ctx, ports=ports)
            assert response.data["failures"] == ""
            cursor = await conn.execute("SELECT host_id, host_block FROM resources")
            assert await cursor.fetchall() == [(None, None)]
            config = replace(
                make_reconcile_config(),
                provider_resolver=ports.provider_resolver,
                records_host_ids=True,
            )
            await reconcile_once(pool, ports.reaper, config=config)
            cursor = await conn.execute("SELECT host_id FROM resources")
            assert await cursor.fetchall() == [(UUID(int=7),)]

    asyncio.run(_run())
