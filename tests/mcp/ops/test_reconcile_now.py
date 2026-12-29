"""``ops.reconcile_now`` handler tests (#137, ADR-0062 §reconcile, ADR-0785).

The handler is called directly with an injected pool and request context. It runs no repair
itself: it asks for a pass and waits. These tests answer it with a real :class:`Reconciler`.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from typing import LiteralString, cast

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.db import reconcile_requests
from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.ops.reconcile import reconcile as ops_reconcile
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.infra.reaping import HostDomains, NullReaper
from kdive.reconciler.loop import (
    ALL_REPAIR_KINDS,
    ReconcileConfig,
    Reconciler,
    ReconcileReport,
    UnreadableReport,
)
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import PlatformRole
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import connect, seed_system


def _ctx(*, platform_roles: frozenset[PlatformRole] = frozenset()) -> RequestContext:
    return RequestContext(
        principal="op-1",
        agent_session="sess-1",
        projects=(),
        roles={},
        platform_roles=platform_roles,
    )


_OPERATOR = frozenset({PlatformRole.PLATFORM_OPERATOR})


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=5, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _requests(url: str, where: LiteralString = "true") -> int:
    async with await connect(url) as check:
        cur = await check.execute("SELECT count(*) FROM reconcile_requests WHERE " + where)
        row = await cur.fetchone()
    assert row is not None
    return int(row[0])


async def _until_requests(url: str, count: int) -> None:
    async with asyncio.timeout(10):
        while await _requests(url, "finished_at IS NULL") < count:
            await asyncio.sleep(0.01)


def _call(
    pool: AsyncConnectionPool, ctx: RequestContext | None = None, *, time_limit_s: float = 30
) -> asyncio.Task[ToolResponse]:
    return asyncio.create_task(
        ops_reconcile.reconcile_now(
            pool, ctx or _ctx(platform_roles=_OPERATOR), time_limit_s=time_limit_s, poll_s=0.01
        )
    )


def _reconciler(
    pool: AsyncConnectionPool,
    *,
    reaper: NullReaper | None = None,
    config: ReconcileConfig | None = None,
) -> Reconciler:
    return Reconciler(pool, reaper or NullReaper(), config=config or make_reconcile_config())


async def _answered(
    url: str,
    pool: AsyncConnectionPool,
    ctx: RequestContext | None = None,
    *,
    reaper: NullReaper | None = None,
    config: ReconcileConfig | None = None,
) -> ToolResponse:
    """One call, answered by one pass that starts after its request."""
    call = _call(pool, ctx)
    await _until_requests(url, 1)
    await _reconciler(pool, reaper=reaper, config=config).run_once()
    return await call


class _GatedReaper(NullReaper):
    """Stops a pass in the leaked-domain lane until the test lets it go."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.passes = 0

    async def list_owned(
        self, registered: Collection[tuple[ResourceKind, str]] = ()
    ) -> list[HostDomains]:
        del registered
        self.passes += 1
        self.entered.set()
        await self.release.wait()
        return []


def _gated_config() -> ReconcileConfig:
    return make_reconcile_config(provider_resolver=ProviderResolver({}))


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
            resp = await _answered(migrated_url, pool)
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
            resp = await _answered(
                migrated_url,
                pool,
                _ctx(
                    platform_roles=frozenset(
                        {PlatformRole.PLATFORM_OPERATOR, PlatformRole.PLATFORM_AUDITOR}
                    )
                ),
            )
        assert resp.status == "ok"
        rows = await _platform_audit_rows(migrated_url)
        assert rows == [("op-1", "platform_auditor,platform_operator", "all-projects")]

    asyncio.run(_run())


def test_reconcile_now_clean_state_returns_zero_summary(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _answered(migrated_url, pool)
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
            repeated = await _answered(migrated_url, pool)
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
            resp = await ops_reconcile.reconcile_now(pool, _ctx())
            assert resp.status == "error"
            assert resp.error_category == "authorization_denied"
            assert resp.suggested_next_actions == ["session.whoami"]
            assert "ops.reconcile_now" not in resp.suggested_next_actions  # ADR-0471, #1596
        # The denied call made no request and wrote no audit row.
        assert await _requests(migrated_url) == 0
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
            )
            assert resp.status == "error"
            assert resp.error_category == "authorization_denied"
        assert await _teardown_job_count(migrated_url) == 0
        rows = await _platform_audit_rows(migrated_url)
        assert rows == [("op-1", "platform_auditor", "all-projects")]
        assert await _requests(migrated_url) == 0

    asyncio.run(_run())


def test_admin_does_not_satisfy_operator(migrated_url: str) -> None:
    # ADR-0043 §2: platform_admin implies only platform_auditor, never platform_operator;
    # operator gating is its own axis, so an admin-only token is denied this operator tool.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await ops_reconcile.reconcile_now(
                pool,
                _ctx(platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN})),
            )
        assert resp.status == "error"
        assert resp.error_category == "authorization_denied"

    asyncio.run(_run())


def test_without_a_reconciler_the_call_reports_no_answer(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            response = await _call(pool, time_limit_s=0.05)
        assert response.status == "error"
        assert response.error_category == "infrastructure_failure"
        assert response.data == {"reason": "reconcile_pass_not_answered", "time_limit_s": 120}
        assert "may still run" in (response.detail or "")
        # The request stays for the next pass, and the audit entry already names the caller.
        assert await _requests(migrated_url, "finished_at IS NULL") == 1
        assert await _platform_audit_rows(migrated_url) == [
            ("op-1", "platform_operator", "all-projects")
        ]

    asyncio.run(_run())


def test_a_time_limit_that_ends_during_the_pass_reports_no_answer(migrated_url: str) -> None:
    async def _run() -> None:
        reaper = _GatedReaper()
        async with _pool(migrated_url) as pool:
            call = _call(pool, time_limit_s=0.5)
            await _until_requests(migrated_url, 1)
            running = asyncio.create_task(
                _reconciler(pool, reaper=reaper, config=_gated_config()).run_once()
            )
            await reaper.entered.wait()
            response = await call
            assert response.data["reason"] == "reconcile_pass_not_answered"
            reaper.release.set()
            await running
        # The pass did run, after the caller had gone.
        assert await _requests(migrated_url, "finished_at IS NOT NULL") == 1

    asyncio.run(_run())


@pytest.mark.parametrize("restarted", [True, False])
def test_a_reconciler_that_stops_during_the_pass(migrated_url: str, restarted: bool) -> None:
    async def _run() -> None:
        reaper = _GatedReaper()
        async with _pool(migrated_url) as pool:
            call = _call(pool, time_limit_s=10 if restarted else 0.5)
            await _until_requests(migrated_url, 1)
            running = asyncio.create_task(
                _reconciler(pool, reaper=reaper, config=_gated_config()).run_once()
            )
            await reaper.entered.wait()
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running
            if restarted:
                await _reconciler(pool).run_once()
            response = await call
        if restarted:
            assert response.status == "ok"
        else:
            assert response.data["reason"] == "reconcile_pass_not_answered"

    asyncio.run(_run())


def test_two_requests_at_once_share_one_pass(migrated_url: str) -> None:
    async def _run() -> None:
        reaper = _GatedReaper()
        reaper.release.set()
        async with _pool(migrated_url) as pool:
            calls = [_call(pool), _call(pool)]
            await _until_requests(migrated_url, 2)
            await _reconciler(pool, reaper=reaper, config=_gated_config()).run_once()
            first, second = await asyncio.gather(*calls)
        assert first.status == second.status == "ok"
        assert first.data == second.data
        assert reaper.passes == 1

    asyncio.run(_run())


def test_a_request_made_during_a_pass_gets_the_next_one(migrated_url: str) -> None:
    async def _run() -> None:
        reaper = _GatedReaper()
        async with _pool(migrated_url) as pool:
            reconciler = _reconciler(pool, reaper=reaper, config=_gated_config())
            running = asyncio.create_task(reconciler.run_once())
            await reaper.entered.wait()
            call = _call(pool)
            await _until_requests(migrated_url, 1)
            reaper.release.set()
            await running
            assert await _requests(migrated_url, "finished_at IS NULL") == 1
            await reconciler.run_once()
            assert (await call).status == "ok"

    asyncio.run(_run())


def test_a_waiting_call_holds_no_connection_and_a_cancelled_one_stops_looking(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    looks = 0
    original = reconcile_requests.finished_report

    async def _counting(*args: object) -> object:
        nonlocal looks
        looks += 1
        return await original(*args)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(reconcile_requests, "finished_report", _counting)

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as pool:
            # A long pause between looks: the one connection of the pool must be free in it.
            sleeping = asyncio.create_task(
                ops_reconcile.reconcile_now(pool, _ctx(platform_roles=_OPERATOR), poll_s=60)
            )
            async with asyncio.timeout(10):
                while not looks:
                    await asyncio.sleep(0.01)
            async with pool.connection(timeout=5):
                pass
            sleeping.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sleeping
            polling = _call(pool)
            await _until_requests(migrated_url, 2)
            polling.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling
            seen = looks
            await asyncio.sleep(0.1)
            assert looks == seen > 1

    asyncio.run(_run())


@pytest.mark.parametrize(
    "report",
    [
        {},
        {"repair_counts": "no"},
        "text",
    ],
)
def test_an_unreadable_report_is_never_success(migrated_url: str, report: object) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            call = _call(pool)
            await _until_requests(migrated_url, 1)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE reconcile_requests SET finished_at = now(), report = %s",
                    (Jsonb(report),),
                )
            response = await call
        assert response.status == "error"
        assert response.error_category == "infrastructure_failure"
        assert response.data == {"reason": "reconcile_report_unreadable"}

    asyncio.run(_run())


def _payload(**changes: object) -> dict[str, object]:
    return ReconcileReport.from_counts({}, []).to_payload() | changes


@pytest.mark.parametrize(
    "payload",
    [
        _payload(extra="/var/lib/kdive"),
        _payload(repair_counts={}),
        _payload(repair_counts=dict.fromkeys(ALL_REPAIR_KINDS, -1)),
        _payload(repair_counts=dict.fromkeys(ALL_REPAIR_KINDS, "1")),
        _payload(repair_counts=dict.fromkeys(ALL_REPAIR_KINDS, True)),
        _payload(failures={}),
        _payload(failures=[["abandoned_jobs"]]),
        _payload(failures=[["no_such_repair", "repair_failed"]]),
        _payload(failures=[["abandoned_jobs", "connection to host-1 failed"]]),
        _payload(failures=[[["abandoned_jobs"], "repair_failed"]]),
        _payload(captures_budget_unattempted=None),
    ],
)
def test_a_report_of_another_shape_is_refused(payload: dict[str, object]) -> None:
    with pytest.raises(UnreadableReport):
        ReconcileReport.from_payload(payload)


def test_a_report_survives_storage() -> None:
    report = ReconcileReport.from_payload(
        _payload(
            failures=[["abandoned_jobs", "database_permission_denied"]],
            dump_volumes_budget_unattempted=3,
        )
    )
    assert report.failures == ("abandoned_jobs",)
    assert report.dump_volumes_budget_unattempted == 3
    assert ReconcileReport.from_payload(report.to_payload()) == report


def test_registered_wrapper_states_the_wait_and_the_deletions() -> None:
    app = FastMCP("reconcile-now-contract")
    pool = AsyncConnectionPool("postgresql://unused", open=False)
    ops_reconcile.register(app, pool)
    tools = asyncio.run(app.list_tools())
    tool = next(tool for tool in tools if tool.name == "ops.reconcile_now")
    description = " ".join((tool.description or "").lower().split())

    for text in (
        "permanently delete",
        "rowless local system object version",
        "200",
        "per pass",
        "20 per exact key",
        "system lock",
        "gone system",
        "artifact row",
        "releases the database transaction",
        "local_system_object_versions_deleted",
        "ask the reconciler",
        "at most 120 seconds",
        "reconcile_pass_not_answered",
        "may still run",
        "records the request, not a completed pass",
        "systems.toml",
    ):
        assert text in description, text
    assert "hosting gate" not in description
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


def test_register_forwards_the_caller_to_the_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        app = _FakeFastMCP()
        pool = cast(AsyncConnectionPool, object())
        ctx = _ctx(platform_roles=_OPERATOR)
        captured: list[object] = []

        async def _fake_reconcile_now(
            handler_pool: AsyncConnectionPool, handler_ctx: RequestContext
        ) -> ToolResponse:
            captured.extend([handler_pool, handler_ctx])
            return ToolResponse.success("reconcile", "ok")

        monkeypatch.setattr(ops_reconcile, "current_context", lambda: ctx)
        monkeypatch.setattr(ops_reconcile, "reconcile_now", _fake_reconcile_now)

        ops_reconcile.register(cast(FastMCP, app), pool)

        assert (await app.tools["ops.reconcile_now"]()).status == "ok"
        assert captured == [pool, ctx]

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
            response = await _answered(
                migrated_url, pool, reaper=FailingReaper(), config=_gated_config()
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


def test_a_database_fault_while_waiting_is_no_answer_yet(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _finished_report(conn: object, request_id: object) -> None:
        raise psycopg.OperationalError("the server closed the connection")

    monkeypatch.setattr(reconcile_requests, "finished_report", _finished_report)

    async def _run() -> ToolResponse:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as pool:
            return await _call(pool, time_limit_s=0.1)

    response = asyncio.run(_run())

    assert response.data["reason"] == "reconcile_pass_not_answered"


def test_a_look_that_never_returns_ends_at_the_time_limit(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _finished_report(conn: object, request_id: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(reconcile_requests, "finished_report", _finished_report)

    async def _run() -> ToolResponse:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=1) as pool:
            async with asyncio.timeout(10):
                return await _call(pool, time_limit_s=0.1)

    response = asyncio.run(_run())

    assert response.data["reason"] == "reconcile_pass_not_answered"
