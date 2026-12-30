"""introspect.from_vmcore tool tests — the handler is called directly with a fake port."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastmcp import Client, FastMCP
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.components.validation import ComponentSourceCapabilities
from kdive.db.repositories import DEBUG_SESSIONS
from kdive.domain.capacity.state import DebugSessionState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import DebugSession
from kdive.mcp.auth import RequestContext
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.introspection import common as introspect_common
from kdive.mcp.tools.debug.introspection import gate as introspect_gate
from kdive.mcp.tools.debug.introspection import live as introspect_live
from kdive.mcp.tools.debug.introspection import offline as introspect_offline
from kdive.mcp.tools.debug.introspection import registrar as introspect_registrar
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime, ProviderSupport
from kdive.providers.local_libvirt.debug import live_introspect as local_drgn
from kdive.providers.ports.retrieve import (
    IntrospectOutput,
    LiveIntrospector,
    LiveScriptOutput,
)
from kdive.security.authz.rbac import AuthorizationError, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import ensure_system_bootstrap_key
from tests.capture_store import journal_existing_test_pair
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.json_data import data_mapping, json_mapping, json_sequence
from tests.mcp.systems_support import provider_resolver
from tests.support.effects import hold_system


def _ctx(
    role: Role | None = Role.VIEWER, *, projects: tuple[str, ...] = ("proj",)
) -> RequestContext:
    roles = {"proj": role} if role is not None else {}
    return RequestContext(principal="u", agent_session="s", projects=projects, roles=roles)


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _audit_rows(pool: AsyncConnectionPool, object_id: str) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT principal, tool, object_kind, object_id::text, project, transition "
            "FROM audit_log WHERE object_id = %s ORDER BY ts DESC",
            (object_id,),
        )
        return await cur.fetchall()


def _output(*, comm: str = "init", truncated: bool = False) -> IntrospectOutput:
    return IntrospectOutput(
        tasks={"tasks": [{"pid": 1, "comm": comm}], "truncated": False},
        modules={"modules": [], "decode_errors": 0, "all_failed": False},
        sysinfo={"release": "6.8.0"},
        truncated=truncated,
    )


class _FakeIntrospector:
    """Records the from_vmcore kwargs; returns a canned output or raises a planted error."""

    def __init__(
        self, *, output: IntrospectOutput | None = None, raises: CategorizedError | None = None
    ) -> None:
        self._output = output if output is not None else _output()
        self._raises = raises
        self.kwargs: dict[str, object] = {}

    def from_vmcore(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
    ) -> IntrospectOutput:
        self.kwargs = {
            "vmcore_ref": vmcore_ref,
            "debuginfo_ref": debuginfo_ref,
            "debuginfo_version_id": debuginfo_version_id,
            "expected_build_id": expected_build_id,
        }
        if self._raises is not None:
            raise self._raises
        return self._output


async def _seed_vmcore_row(pool: AsyncConnectionPool, run_id: str) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('runs', %s, %s, 'e', 'sensitive', 'vmcore')",
            (run_id, f"local/runs/{run_id}/vmcore-host_dump"),
        )
        await journal_existing_test_pair(
            conn, run_id, f"local/runs/{run_id}/vmcore-host_dump", method=CaptureMethod.HOST_DUMP
        )


async def _built_run_with_core(pool: AsyncConnectionPool) -> str:
    sys_id = await seed_crashed_system(pool)
    run_id = await seed_run_on_system(
        pool, sys_id, debuginfo_ref="k/runs/r/vmlinux", build_id="deadbeef"
    )
    await _seed_vmcore_row(pool, run_id)
    return run_id


def test_from_vmcore_happy_path_returns_redacted_report(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            port = _FakeIntrospector()
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=port
            )
        assert resp.status != "error"
        report = data_mapping(resp, "report")
        sysinfo = json_mapping(report["sysinfo"])
        assert sysinfo["release"] == "6.8.0"
        assert resp.data["truncated"] is False
        assert port.kwargs["expected_build_id"] == "deadbeef"
        assert port.kwargs["debuginfo_ref"] == "k/runs/r/vmlinux"
        assert str(port.kwargs["vmcore_ref"]).endswith("/vmcore-host_dump")

    asyncio.run(_run())


def test_from_vmcore_surfaces_truncated_true(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            port = _FakeIntrospector(output=_output(truncated=True))
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=port
            )
        assert resp.status != "error"
        assert resp.data["truncated"] is True

    asyncio.run(_run())


def test_from_vmcore_passes_through_port_redacted_report(migrated_url: str) -> None:
    # The port is the single redaction boundary (ADR-0033 §6); the handler serializes the
    # already-redacted report verbatim. A real port returns `[REDACTED]` in place of secrets;
    # here the fake supplies that redacted shape and the handler must surface it unchanged.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            port = _FakeIntrospector(output=_output(comm="[REDACTED]"))
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=port
            )
        assert resp.status != "error"
        report = data_mapping(resp, "report")
        tasks = json_mapping(report["tasks"])
        first_task = json_mapping(json_sequence(tasks["tasks"])[0])
        assert first_task["comm"] == "[REDACTED]"

    asyncio.run(_run())


def test_from_vmcore_never_booted_reports_no_vmcore(migrated_url: str) -> None:
    # A never-booted run lacks debuginfo, build, AND a captured core. The introspect tool is
    # vmcore-centric, so the operative gap (no_vmcore) surfaces first, not the earliest-unmet
    # build precondition (#553, ADR-0165).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=_FakeIntrospector()
            )
        assert resp.status == "error" and resp.error_category == "not_found"
        assert resp.data["reason"] == "no_vmcore"
        assert resp.suggested_next_actions == ["vmcore.fetch", "runs.get"]

    asyncio.run(_run())


def test_from_vmcore_core_present_null_debuginfo_is_no_debuginfo(migrated_url: str) -> None:
    # A run with a captured core but a null debuginfo_ref still reports the precise no_debuginfo
    # reason: the reorder only moves no_vmcore ahead, it does not collapse the distinct reasons.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id="deadbeef")
            await _seed_vmcore_row(pool, run_id)
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=_FakeIntrospector()
            )
        assert resp.status == "error" and resp.error_category == "not_found"
        assert resp.data["reason"] == "no_debuginfo"
        assert resp.suggested_next_actions == ["runs.get", "runs.complete_build"]

    asyncio.run(_run())


def test_from_vmcore_no_build_step_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(
                pool, sys_id, debuginfo_ref="k/runs/r/vmlinux", build_id=None
            )
            await _seed_vmcore_row(pool, run_id)
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=_FakeIntrospector()
            )
        assert resp.status == "error" and resp.error_category == "not_found"
        assert resp.data["reason"] == "no_build"
        assert resp.suggested_next_actions == ["runs.complete_build", "runs.get"]

    asyncio.run(_run())


def test_from_vmcore_no_captured_core_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(
                pool, sys_id, debuginfo_ref="k/runs/r/vmlinux", build_id="deadbeef"
            )
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=_FakeIntrospector()
            )
        assert resp.status == "error" and resp.error_category == "not_found"
        assert resp.data["reason"] == "no_vmcore"
        assert resp.suggested_next_actions == ["vmcore.fetch", "runs.get"]

    asyncio.run(_run())


def test_from_vmcore_malformed_run_id_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id="nope", introspector=_FakeIntrospector()
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_from_vmcore_cross_project_is_not_found(migrated_url: str) -> None:
    # No-leak: a run in an ungranted project is indistinguishable from absent (not_found).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(projects=("other",)), run_id=run_id, introspector=_FakeIntrospector()
            )
        assert resp.status == "error" and resp.error_category == "not_found"
        # No-leak: the cross-project miss carries no precondition reason or next actions, so the
        # envelope is byte-identical to a genuinely-absent run (#487).
        assert "reason" not in resp.data
        assert resp.suggested_next_actions == []

    asyncio.run(_run())


def test_from_vmcore_without_viewer_raises(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            with pytest.raises(AuthorizationError):
                await introspect_offline.introspect_from_vmcore(
                    pool, _ctx(None), run_id=run_id, introspector=_FakeIntrospector()
                )

    asyncio.run(_run())


def test_from_vmcore_port_attach_failure_is_typed(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            err = CategorizedError("drgn", category=ErrorCategory.DEBUG_ATTACH_FAILURE)
            port = _FakeIntrospector(raises=err)
            resp = await introspect_offline.introspect_from_vmcore(
                pool, _ctx(), run_id=run_id, introspector=port
            )
        assert resp.status == "error" and resp.error_category == "debug_attach_failure"

    asyncio.run(_run())


async def _call_registered_tool(
    pool: AsyncConnectionPool,
    resolver: ProviderResolver,
    *,
    tool: str,
    arguments: dict[str, object],
    ctx: RequestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> ToolResponse:
    """Register the introspect tools and invoke one through the FastMCP transport (wrapper path)."""
    monkeypatch.setattr(introspect_registrar, "current_context", lambda: ctx)
    app: FastMCP = FastMCP(name="t")
    introspect_registrar.register(app, pool, resolver=resolver, secret_registry=SecretRegistry())
    async with Client(app) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    assert result.structured_content is not None
    return ToolResponse.model_validate(result.structured_content)


def test_from_vmcore_unsupported_plane_is_capability_unsupported(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0209: a provider whose descriptor lacks offline-vmcore introspection rejects
    # introspect.from_vmcore up front with capability_unsupported; the drgn port is never called.
    from tests.mcp.systems_support import provider_resolver

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            resolver = provider_resolver(supported_introspection=frozenset())
            resp = await _call_registered_tool(
                pool,
                resolver,
                tool="introspect.from_vmcore",
                arguments={"run_id": run_id},
                ctx=_ctx(),
                monkeypatch=monkeypatch,
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "capability_unsupported"
        assert resp.data["capability"] == "introspection:offline-vmcore"
        assert resp.data["supported"] == []

    asyncio.run(_run())


def test_from_vmcore_admitted_when_offline_vmcore_supported(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0209/0210 B2: a local provider advertising offline-vmcore introspection admits
    # introspect.from_vmcore — the gate passes and the wired port runs, returning the report.
    from tests.mcp.systems_support import provider_resolver

    port = _FakeIntrospector()

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _built_run_with_core(pool)
            resolver = provider_resolver(
                supported_introspection=frozenset({"offline-vmcore"}),
                vmcore_introspector=port,
            )
            resp = await _call_registered_tool(
                pool,
                resolver,
                tool="introspect.from_vmcore",
                arguments={"run_id": run_id},
                ctx=_ctx(),
                monkeypatch=monkeypatch,
            )
        assert resp.status == "succeeded"
        assert "report" in resp.data
        # The gate did not short-circuit: the wired port was actually invoked.
        assert port.kwargs["expected_build_id"] == "deadbeef"

    asyncio.run(_run())


def test_run_unsupported_live_plane_is_capability_unsupported(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0209: a provider whose descriptor lacks live introspection rejects introspect.run up
    # front with capability_unsupported; the live drgn port is never called.
    from tests.mcp.systems_support import provider_resolver

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            resolver = provider_resolver(supported_introspection=frozenset())
            resp = await _call_registered_tool(
                pool,
                resolver,
                tool="introspect.run",
                arguments={"session_id": session_id, "helper": "tasks"},
                ctx=_live_ctx(),
                monkeypatch=monkeypatch,
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "capability_unsupported"
        assert resp.data["capability"] == "introspection:live"
        assert resp.data["supported"] == []

    asyncio.run(_run())


def test_register_adds_the_tool() -> None:
    from fastmcp import FastMCP

    async def _check() -> None:
        app: FastMCP = FastMCP(name="t")
        pool = AsyncConnectionPool("postgresql://unused", open=False)
        runtime = cast(
            ProviderRuntime,
            SimpleNamespace(
                vmcore_introspector=_FakeIntrospector(),
                live_introspector=_FakeLiveIntrospector(),
            ),
        )
        resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
        introspect_registrar.register(
            app, pool, resolver=resolver, secret_registry=SecretRegistry()
        )
        tools = await app.list_tools()
        names = {t.name for t in tools}
        assert "introspect.from_vmcore" in names
        assert "introspect.run" in names

    asyncio.run(_check())


# --- introspect.run (live drgn over ssh, ADR-0039) -----------------------------------------


def _live_ctx(role: Role | None = Role.OPERATOR, *, projects: tuple[str, ...] = ("proj",)):
    roles = {"proj": role} if role is not None else {}
    return RequestContext(principal="u", agent_session="s", projects=projects, roles=roles)


class _FakeLiveIntrospector:
    """Records live introspection input; returns a canned output or raises a planted error.

    ``key_path`` is recorded separately from ``kwargs`` (in ``key_paths_seen``) since its value is
    a fresh mkdtemp path on every call — callers that don't care about the exact path keep
    asserting ``kwargs == {...}`` for the stable fields, and separately assert a temp key path was
    passed (non-empty, and — since the tool materializes-then-removes it — no longer on disk by
    the time the call returns).
    """

    def __init__(
        self, *, output: IntrospectOutput | None = None, raises: CategorizedError | None = None
    ) -> None:
        self._output = output if output is not None else _output()
        self._raises = raises
        self.kwargs: dict[str, object] = {}
        self.key_paths_seen: list[str] = []

    def introspect_live(
        self, *, transport_handle: str, helper: str, key_path: str
    ) -> IntrospectOutput:
        self.kwargs = {"transport_handle": transport_handle, "helper": helper}
        self.key_paths_seen.append(key_path)
        if self._raises is not None:
            raise self._raises
        return self._output

    def run_script(
        self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
    ) -> LiveScriptOutput:
        self.kwargs = {
            "transport_handle": transport_handle,
            "script": script,
            "timeout_sec": timeout_sec,
        }
        self.key_paths_seen.append(key_path)
        if self._raises is not None:
            raise self._raises
        return LiveScriptOutput(output="ok", truncated=False)


class _CountingResolver(ProviderResolver):
    def __init__(self, runtime: ProviderRuntime) -> None:
        super().__init__({ResourceKind.LOCAL_LIBVIRT: runtime})
        self.calls: list[UUID] = []
        self._runtime = runtime

    async def runtime_for_session(
        self, conn: AsyncConnection, session_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        del conn
        self.calls.append(session_id)
        return self._runtime


def _support(introspection: frozenset[str]) -> ProviderSupport:
    return ProviderSupport(
        component_sources=ComponentSourceCapabilities(
            provider="local-libvirt", accepted_component_sources={}
        ),
        introspection=cast(Any, introspection),
    )


def _live_resolver(
    port: LiveIntrospector,
    *,
    supported_introspection: frozenset[str] = frozenset({"live", "live-script"}),
) -> _CountingResolver:
    runtime = cast(
        ProviderRuntime,
        SimpleNamespace(
            vmcore_introspector=_FakeIntrospector(),
            live_introspector=port,
            support=_support(supported_introspection),
        ),
    )
    return _CountingResolver(runtime)


async def _seed_live_drgn_session(
    pool: AsyncConnectionPool,
    *,
    state: DebugSessionState = DebugSessionState.LIVE,
    transport: str = "drgn-live",
    transport_handle: str | None = None,
    project: str = "proj",
    with_bootstrap_key: bool = True,
    debuginfo_ref: str | None = "k/runs/r/vmlinux",
) -> str:
    """Seed a DebugSession on a crashed System; by default also seeds its bootstrap key row.

    ``with_bootstrap_key=False`` seeds a session on a System with no `system_bootstrap_keys` row,
    for testing the fail-closed CONFIGURATION_ERROR path (ADR-0289). ``debuginfo_ref=None`` seeds a
    Run with no uploaded host vmlinux, so the ADR-0322 debuginfo warning is not suppressed.
    """
    sys_id = await seed_crashed_system(pool, project=project)
    run_id = await seed_run_on_system(
        pool, sys_id, debuginfo_ref=debuginfo_ref, build_id="deadbeef", project=project
    )
    if with_bootstrap_key:
        async with pool.connection() as conn:
            await ensure_system_bootstrap_key(conn, UUID(sys_id), secret_registry=SecretRegistry())
    handle = transport_handle if transport_handle is not None else f"{transport}://127.0.0.1:22"
    async with pool.connection() as conn:
        session = await DEBUG_SESSIONS.insert(
            conn,
            DebugSession(
                id=uuid4(),
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                principal="u",
                project=project,
                run_id=UUID(run_id),
                state=state,
                transport=transport,
                transport_handle=handle,
            ),
        )
    return str(session.id)


def test_run_live_routes_bare_domain_handle_to_introspector(migrated_url: str) -> None:
    # ADR-0083 §4: a remote drgn-live session's handle is the bare domain name; introspect.run
    # must pass it through verbatim to the live introspector (#215).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, transport_handle="kdive-remote-1")
            port = _FakeLiveIntrospector()
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert resp.status != "error"
        assert port.kwargs == {"transport_handle": "kdive-remote-1", "helper": "tasks"}

    asyncio.run(_run())


def test_run_live_loads_and_materializes_the_per_system_bootstrap_key(migrated_url: str) -> None:
    """introspect.run loads the System's bootstrap key and passes a materialized temp path down.

    Mirrors the ssh_authorize handler test (tests/jobs/handlers/test_ssh_authorize.py): the engine
    receives a real, existing key file at call time; by the time the tool call returns, the temp
    key has been removed (the `with materialized_private_key(...)` scope wraps the engine call).
    """

    class _RecordingIntrospector(_FakeLiveIntrospector):
        def __init__(self) -> None:
            super().__init__()
            self.key_path_existed_during_call = False

        def introspect_live(
            self, *, transport_handle: str, helper: str, key_path: str
        ) -> IntrospectOutput:
            self.key_path_existed_during_call = Path(key_path).is_file()
            return super().introspect_live(
                transport_handle=transport_handle, helper=helper, key_path=key_path
            )

    async def _run() -> tuple[ToolResponse, _RecordingIntrospector]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            port = _RecordingIntrospector()
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status != "error"
    assert port.key_path_existed_during_call is True
    # The always-on resolution probe (#3121) and the helper each materialize their own key.
    assert len(port.key_paths_seen) == 2
    for key_path in port.key_paths_seen:
        assert key_path  # a real path was passed, not empty/None
        assert not Path(key_path).exists()  # removed after the call (materialized_private_key)


def test_run_live_no_bootstrap_key_is_configuration_error(migrated_url: str) -> None:
    """A System with no `system_bootstrap_keys` row fails closed (ADR-0289) before the SSH seam."""

    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, with_bootstrap_key=False)
            port = _FakeLiveIntrospector()
            return await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )

    resp = asyncio.run(_run())
    assert resp.status == "error"
    assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR


def test_run_live_happy_path_returns_redacted_report(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            port = _FakeLiveIntrospector()
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert resp.status != "error"
        report = data_mapping(resp, "report")
        assert set(report) == {"tasks"}
        tasks = json_mapping(report["tasks"])
        first_task = json_mapping(json_sequence(tasks["tasks"])[0])
        assert first_task["pid"] == 1
        assert port.kwargs == {"transport_handle": "drgn-live://127.0.0.1:22", "helper": "tasks"}

    asyncio.run(_run())


@pytest.mark.parametrize("supports_script", [True, False])
def test_fixed_helper_overflow_suggests_only_supported_script(
    migrated_url: str, supports_script: bool
) -> None:
    async def _run() -> None:
        modes = frozenset({"live", "live-script"} if supports_script else {"live"})
        err = CategorizedError(
            "capture exceeded limit",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"reason": "helper_output_too_large"},
        )
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            response = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                resolver=_live_resolver(
                    _FakeLiveIntrospector(raises=err), supported_introspection=modes
                ),
                secret_registry=SecretRegistry(),
            )
        assert response.suggested_next_actions == (["introspect.script"] if supports_script else [])

    asyncio.run(_run())


def test_run_tool_uses_already_resolved_live_session(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> tuple[ToolResponse, _CountingResolver, _FakeLiveIntrospector, int]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            port = _FakeLiveIntrospector()
            runtime = cast(
                ProviderRuntime,
                SimpleNamespace(
                    vmcore_introspector=_FakeIntrospector(),
                    live_introspector=port,
                    support=_support(frozenset({"live"})),
                ),
            )
            resolver = _CountingResolver(runtime)
            original_resolve = introspect_live.resolve_live_drgn_session
            resolve_calls = 0

            async def counted_resolve(conn, ctx, session_id: str):
                nonlocal resolve_calls
                resolve_calls += 1
                return await original_resolve(conn, ctx, session_id)

            monkeypatch.setattr(introspect_registrar, "current_context", lambda: _live_ctx())
            monkeypatch.setattr(introspect_live, "resolve_live_drgn_session", counted_resolve)
            app: FastMCP = FastMCP(name="t")
            introspect_registrar.register(
                app, pool, resolver=resolver, secret_registry=SecretRegistry()
            )
            async with Client(app) as client:
                result = await client.call_tool(
                    "introspect.run",
                    {"session_id": session_id, "helper": "tasks"},
                    raise_on_error=False,
                )
            assert result.structured_content is not None
            response = ToolResponse.model_validate(result.structured_content)
            return response, resolver, port, resolve_calls

    resp, resolver, port, resolve_calls = asyncio.run(_run())

    assert resp.status != "error"
    assert resolve_calls == 1
    assert len(resolver.calls) == 1
    assert port.kwargs == {"transport_handle": "drgn-live://127.0.0.1:22", "helper": "tasks"}


def test_run_live_masks_planted_secret_in_response(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            # The port is the single redaction boundary; it returns the already-masked shape.
            port = _FakeLiveIntrospector(output=_output(comm="[REDACTED]"))
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        report = data_mapping(resp, "report")
        tasks = json_mapping(report["tasks"])
        first_task = json_mapping(json_sequence(tasks["tasks"])[0])
        assert first_task["comm"] == "[REDACTED]"

    asyncio.run(_run())


def test_run_live_marks_transcript_sensitive(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
        # The raw drgn-over-ssh transcript is sensitive; the response advertises that so a
        # consumer never treats the report as a substitute for the redacted-only contract.
        assert resp.data["transcript_sensitivity"] == "sensitive"

    asyncio.run(_run())


def test_run_live_unknown_helper_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="exec_arbitrary",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_run_live_non_live_session_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, state=DebugSessionState.DETACHED)
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_run_live_non_drgn_live_session_is_config_error(migrated_url: str) -> None:
    # A live introspect.run requires an ssh transport, not gdbstub (ADR-0039 §4).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, transport="gdbstub")
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_run_live_cross_project_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(projects=("other",)),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_run_live_without_operator_raises(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            with pytest.raises(AuthorizationError):
                await introspect_live.introspect_run(
                    pool,
                    _live_ctx(Role.VIEWER),
                    session_id=session_id,
                    helper="tasks",
                    secret_registry=SecretRegistry(),
                    resolver=_live_resolver(_FakeLiveIntrospector()),
                )

    asyncio.run(_run())


def test_run_live_port_attach_failure_is_typed(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            err = CategorizedError("ssh dropped", category=ErrorCategory.TRANSPORT_FAILURE)
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id=session_id,
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector(raises=err)),
            )
        assert resp.status == "error" and resp.error_category == "transport_failure"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("introspect.run", {"helper": "tasks"}), ("introspect.script", {"script": "print(1)"})],
)
def test_local_drgn_error_redacts_before_tail_clipping(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, object]
) -> None:
    marker = "sample permission denied phrase"
    suffix = " diagnostic context".ljust(500, ".")
    registry = SecretRegistry()
    port = local_drgn.LocalLibvirtLiveIntrospect.from_env(secret_registry=registry)
    registry.register(marker, scope=None)
    stderr = f"prefix: {marker}{suffix}".encode()
    monkeypatch.setattr(
        local_drgn,
        "run_bounded_ssh",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 255, b"", stderr),
    )

    async def call() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, transport_handle="ssh://127.0.0.1:22")
            return await _call_registered_tool(
                pool,
                _live_resolver(port),
                tool=tool,
                arguments={"session_id": session_id, **arguments},
                ctx=_live_ctx(),
                monkeypatch=monkeypatch,
            )

    response = asyncio.run(call())
    assert response.error_category == ErrorCategory.DEBUG_ATTACH_FAILURE
    assert response.data["reason"] == "auth_rejected"
    assert response.data["exit_status"] == 255
    assert response.data["stderr_tail"] == f": [REDACTED]{suffix}"


def test_run_live_malformed_session_id_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await introspect_live.introspect_run(
                pool,
                _live_ctx(),
                session_id="nope",
                helper="tasks",
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


# --- introspect.script handler (ADR-0240, live arbitrary drgn) -------------------------------


def test_script_clamps_timeout_to_floor(migrated_url: str) -> None:
    # coreutils `timeout 0` disables the bound, so a 0/negative request clamps up to the floor.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            port = _FakeLiveIntrospector()
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="print(1)",
                timeout_sec=0.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert resp.status != "error"
        assert port.kwargs["timeout_sec"] == 1.0
        assert resp.data["output"] == "ok"
        assert resp.data["truncated"] is False

    asyncio.run(_run())


def test_script_writes_audit_row(migrated_url: str) -> None:
    # introspect.script runs arbitrary caller drgn in-guest; a successful run writes one audit row
    # attributing the caller against the DebugSession (the script rides args_digest, not plaintext).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="print(prog['jiffies'])",
                timeout_sec=5.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.status != "error"
        assert len(rows) == 1
        assert rows[0] == ("u", "introspect.script", "debug_sessions", session_id, "proj", "script")

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("reason", "transitions"),
    [("helper_output_too_large", ["script_outcome_unknown"]), ("other_failure", [])],
)
def test_dispatched_script_overflow_records_unknown_outcome(
    migrated_url: str, reason: str, transitions: list[str]
) -> None:
    async def _run() -> None:
        err = CategorizedError(
            "capture failed",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"reason": reason},
        )
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="print(1)",
                timeout_sec=5.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector(raises=err)),
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.data["reason"] == reason
        assert [row[-1] for row in rows] == transitions

    asyncio.run(_run())


@pytest.mark.parametrize("cancel_during", ["provider", "audit"])
def test_cancelled_script_finishes_dispatched_overflow_audit(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, cancel_during: str
) -> None:
    async def _run() -> None:
        entered = asyncio.Event()
        committed = asyncio.Event()
        release = threading.Event()
        release_audit = asyncio.Event()
        loop = asyncio.get_running_loop()
        # A cancelled request must leave its running provider on the same bounded executor.
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        worker_thread = await asyncio.to_thread(threading.get_ident)
        dispatched_threads: list[int] = []
        record = introspect_live._audit_introspect_script

        class DispatchedPort(_FakeLiveIntrospector):
            def run_script(
                self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
            ) -> LiveScriptOutput:
                if script != "print(1)":  # The pre-dispatch debuginfo probe uses the same port.
                    return super().run_script(
                        transport_handle=transport_handle,
                        script=script,
                        timeout_sec=timeout_sec,
                        key_path=key_path,
                    )
                dispatched_threads.append(threading.get_ident())
                if cancel_during == "provider":
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)
                assert Path(key_path).is_file()
                raise CategorizedError(
                    "finite capture reached its test limit",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    details={"reason": "helper_output_too_large"},
                )

        async def observe_commit(*args: Any) -> None:
            if cancel_during == "audit":
                entered.set()
                await asyncio.wait_for(release_audit.wait(), 5)
            await record(*args)
            committed.set()

        monkeypatch.setattr(introspect_live, "_audit_introspect_script", observe_commit)
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            request = asyncio.create_task(
                introspect_live.introspect_script(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    script="print(1)",
                    timeout_sec=5,
                    secret_registry=SecretRegistry(),
                    resolver=_live_resolver(DispatchedPort()),
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            finally:
                release.set()
                release_audit.set()
            await asyncio.wait_for(committed.wait(), 5)
            assert dispatched_threads == [worker_thread]
            assert [row[-1] for row in await _audit_rows(pool, session_id)] == [
                "script_outcome_unknown"
            ]

    asyncio.run(_run())


def test_script_failure_writes_no_audit_row(migrated_url: str) -> None:
    # A non-drgn-live session is rejected before the script runs; no audit row is written.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, transport="gdbstub")
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="print(1)",
                timeout_sec=5.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(_FakeLiveIntrospector()),
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.status == "error"
        assert rows == []

    asyncio.run(_run())


def test_script_clamps_timeout_to_ceiling(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kdive.config as config

    monkeypatch.setenv("KDIVE_LIVE_SCRIPT_MAX_TIMEOUT_SECONDS", "600")
    config.load()

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            port = _FakeLiveIntrospector()
            await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="print(1)",
                timeout_sec=99999.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert port.kwargs["timeout_sec"] == 600.0

    asyncio.run(_run())


def test_script_threads_script_into_the_introspector(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, transport_handle="kdive-remote-1")
            port = _FakeLiveIntrospector()
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="print(prog['x'])",
                timeout_sec=12.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert resp.status != "error"
        assert port.kwargs["transport_handle"] == "kdive-remote-1"
        assert port.kwargs["script"] == "print(prog['x'])"
        assert port.kwargs["timeout_sec"] == 12.0

    asyncio.run(_run())


def test_script_seam_error_surfaces_typed(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            boom = CategorizedError("drgn died", category=ErrorCategory.DEBUG_ATTACH_FAILURE)
            port = _FakeLiveIntrospector(raises=boom)
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script="boom",
                timeout_sec=5.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert resp.status == "error"
        assert resp.error_category == ErrorCategory.DEBUG_ATTACH_FAILURE

    asyncio.run(_run())


def test_require_introspection_rejects_when_live_script_unadvertised() -> None:
    # The descriptor gate (reused from introspect.run) refuses a provider lacking live-script.
    runtime = cast(
        ProviderRuntime,
        SimpleNamespace(
            support=_support(frozenset({"offline-vmcore", "live"})),  # no live-script
        ),
    )
    denied = introspect_common._require_introspection("sess-1", runtime, "live-script")
    assert denied is not None
    assert denied.error_category == ErrorCategory.CONFIGURATION_ERROR
    assert denied.data["capability"] == "introspection:live-script"


def test_script_over_size_cap_is_configuration_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            port = _FakeLiveIntrospector()
            huge = "x" * (256 * 1024 + 1)
            resp = await introspect_live.introspect_script(
                pool,
                _live_ctx(),
                session_id=session_id,
                script=huge,
                timeout_sec=5.0,
                secret_registry=SecretRegistry(),
                resolver=_live_resolver(port),
            )
        assert resp.status == "error"
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR
        assert resp.data["reason"] == "script_too_large"
        assert isinstance(resp.data["script_bytes"], int)
        assert isinstance(resp.data["max_bytes"], int)
        assert port.kwargs == {}  # rejected before any guest round trip, probe included

    asyncio.run(_run())


# --- live introspect missing_debuginfo warning (ADR-0322, #1064) ---------------------------------


def _patch_effective_config(config: Any) -> Any:
    from unittest.mock import patch

    async def _fake_load(conn: Any, run_id: Any, *, store_factory: Any = None) -> Any:
        return config

    return patch("kdive.kernel_config.gate.load_effective_config", _fake_load)


def test_run_live_warns_missing_debuginfo_but_still_succeeds(migrated_url: str) -> None:
    # ADR-0322: introspect.run over a debuginfo-less kernel (no uploaded vmlinux) still reports
    # `succeeded` (non-fatal) but carries a symbol-naming warning so the agent knows it was blind.
    from tests.kernel_config.config_fixtures import all_builtin

    cfg = all_builtin({"DEBUG_INFO", "DEBUG_KERNEL"})

    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _FakeLiveIntrospector()
            with _patch_effective_config(cfg):
                return await introspect_live.introspect_run(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    helper="tasks",
                    secret_registry=SecretRegistry(),
                    resolver=_live_resolver(port),
                )

    resp = asyncio.run(_run())
    assert resp.status == "succeeded"
    warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
    assert warning["reason"] == "missing_debuginfo"
    assert warning["missing"] == ["vmlinux"]


def test_script_live_warns_missing_debuginfo_but_still_succeeds(migrated_url: str) -> None:
    from tests.kernel_config.config_fixtures import all_builtin

    cfg = all_builtin({"DEBUG_INFO", "DEBUG_KERNEL"})

    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _FakeLiveIntrospector()
            with _patch_effective_config(cfg):
                return await introspect_live.introspect_script(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    script="pass",
                    timeout_sec=5.0,
                    secret_registry=SecretRegistry(),
                    resolver=_live_resolver(port),
                )

    resp = asyncio.run(_run())
    assert resp.status == "succeeded"
    assert cast(dict[str, Any], resp.data["missing_debuginfo"])["reason"] == "missing_debuginfo"


def test_run_live_uploaded_vmlinux_suppresses_warning(migrated_url: str) -> None:
    # An uploaded host vmlinux (default debuginfo_ref) suppresses the warning even when the config
    # lacks in-kernel debuginfo — DWARF-via-vmlinux must keep working (ADR-0322).
    from tests.kernel_config.config_fixtures import all_builtin

    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)  # default debuginfo_ref set
            port = _FakeLiveIntrospector()
            with _patch_effective_config(all_builtin(frozenset())):
                return await introspect_live.introspect_run(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    helper="tasks",
                    secret_registry=SecretRegistry(),
                    resolver=_live_resolver(port),
                )

    resp = asyncio.run(_run())
    assert resp.status == "succeeded"
    assert "missing_debuginfo" not in resp.data


# --- live introspect runtime resolution probe (ADR-0329, #1092 BBR F1) ----------------------------


def _no_effective_config() -> Any:
    """No uploaded config, so the static gate is silent and the runtime probe decides."""
    return None


def _attach_failure(message: str = "guest drgn could not resolve symbols") -> CategorizedError:
    return CategorizedError(message, category=ErrorCategory.DEBUG_ATTACH_FAILURE)


class _ProbeIntrospector(_FakeLiveIntrospector):
    """A live introspector whose runtime-probe ``run_script`` and the real seams are set
    independently, so a test can make the ADR-0329 probe fail while the helper/script succeeds.

    The probe rides ``run_script`` with the fixed ``RESOLUTION_PROBE_SCRIPT``; a caller script (the
    ``introspect.script`` real op) also rides ``run_script``. They are told apart by the script text
    so probe and real-op outcomes never entangle.
    """

    def __init__(
        self,
        *,
        probe_raises: CategorizedError | None = None,
        live_raises: CategorizedError | None = None,
        script_raises: CategorizedError | None = None,
    ) -> None:
        super().__init__()
        self._probe_raises = probe_raises
        self._live_raises = live_raises
        self._script_raises = script_raises
        self.probe_calls = 0
        self.script_calls = 0

    def introspect_live(
        self, *, transport_handle: str, helper: str, key_path: str
    ) -> IntrospectOutput:
        if self._live_raises is not None:
            raise self._live_raises
        return super().introspect_live(
            transport_handle=transport_handle, helper=helper, key_path=key_path
        )

    def run_script(
        self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
    ) -> LiveScriptOutput:
        if script == introspect_gate.RESOLUTION_PROBE_SCRIPT:
            self.probe_calls += 1
            if self._probe_raises is not None:
                raise self._probe_raises
            return LiveScriptOutput(output="ok", truncated=False)
        self.script_calls += 1
        if self._script_raises is not None:
            raise self._script_raises
        return LiveScriptOutput(output="ok", truncated=False)


def _run_introspect(pool: AsyncConnectionPool, session_id: str, port: _FakeLiveIntrospector) -> Any:
    return introspect_live.introspect_run(
        pool,
        _live_ctx(),
        session_id=session_id,
        helper="tasks",
        secret_registry=SecretRegistry(),
        resolver=_live_resolver(port),
    )


def test_run_live_probe_failure_warns_debuginfo_unloadable(migrated_url: str) -> None:
    # ADR-0329 F1: no config uploaded (static gate silent) but the guest drgn cannot resolve at
    # runtime. The probe fails, the helper still succeeds -> a debuginfo_unloadable warning.
    async def _run() -> tuple[ToolResponse, _ProbeIntrospector]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _ProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(_no_effective_config()):
                resp = await _run_introspect(pool, session_id, port)
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "succeeded"
    warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
    assert warning["reason"] == "debuginfo_unloadable"
    assert warning["missing"] == ["vmlinux"]
    assert port.probe_calls == 1


def test_run_live_probe_success_adds_no_warning(migrated_url: str) -> None:
    # The probe resolves (run_script returns) -> symbols load at runtime -> no warning.
    async def _run() -> tuple[ToolResponse, _ProbeIntrospector]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _ProbeIntrospector()
            with _patch_effective_config(_no_effective_config()):
                resp = await _run_introspect(pool, session_id, port)
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "succeeded"
    assert "missing_debuginfo" not in resp.data
    assert port.probe_calls == 1


def test_run_live_probe_warning_rides_error_response(migrated_url: str) -> None:
    # A blind session can make the helper fail too; the debuginfo_unloadable cause must ride the
    # error response so the agent sees why the lookup failed, not an opaque attach failure.
    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _ProbeIntrospector(
                probe_raises=_attach_failure(), live_raises=_attach_failure("helper blind")
            )
            with _patch_effective_config(_no_effective_config()):
                return await _run_introspect(pool, session_id, port)

    resp = asyncio.run(_run())
    assert resp.status == "error"
    assert resp.error_category == ErrorCategory.DEBUG_ATTACH_FAILURE
    assert cast(dict[str, Any], resp.data["missing_debuginfo"])["reason"] == "debuginfo_unloadable"


def test_run_live_static_warning_skips_runtime_probe(migrated_url: str) -> None:
    # When the static config check already warns (no vmlinux uploaded), the probe is not
    # run: the cheap signal wins and no extra round-trip is paid.
    from tests.kernel_config.config_fixtures import all_builtin

    async def _run() -> tuple[ToolResponse, _ProbeIntrospector]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _ProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(all_builtin({"DEBUG_INFO"})):
                resp = await _run_introspect(pool, session_id, port)
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "succeeded"
    assert cast(dict[str, Any], resp.data["missing_debuginfo"])["reason"] == "missing_debuginfo"
    assert port.probe_calls == 0


def test_run_live_uploaded_vmlinux_runs_runtime_probe(migrated_url: str) -> None:
    # #3121: an uploaded vmlinux silences the static gate only; the guest may not have staged it,
    # so the probe still runs and a failed probe yields debuginfo_unloadable.
    async def _run() -> tuple[ToolResponse, _ProbeIntrospector]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)  # default debuginfo_ref set
            port = _ProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(_no_effective_config()):
                resp = await _run_introspect(pool, session_id, port)
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "succeeded"
    warning = cast(dict[str, Any], resp.data["missing_debuginfo"])
    assert warning["reason"] == "debuginfo_unloadable"
    assert port.probe_calls == 1  # counts only RESOLUTION_PROBE_SCRIPT runs


def test_run_live_indeterminate_probe_adds_no_warning(migrated_url: str) -> None:
    # A probe that fails on a transport fault (not DEBUG_ATTACH_FAILURE) is indeterminate: fail
    # open, add no warning, and let the real op surface any genuine fault.
    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            transport_fault = CategorizedError(
                "ssh dropped", category=ErrorCategory.TRANSPORT_FAILURE
            )
            port = _ProbeIntrospector(probe_raises=transport_fault)
            with _patch_effective_config(_no_effective_config()):
                return await _run_introspect(pool, session_id, port)

    resp = asyncio.run(_run())
    assert resp.status == "succeeded"
    assert "missing_debuginfo" not in resp.data


def test_script_live_probe_failure_warns_debuginfo_unloadable(migrated_url: str) -> None:
    # The same runtime probe guards introspect.script: probe fails, the caller script still runs ok,
    # and the response carries debuginfo_unloadable.
    async def _run() -> tuple[ToolResponse, _ProbeIntrospector]:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool, debuginfo_ref=None)
            port = _ProbeIntrospector(probe_raises=_attach_failure())
            with _patch_effective_config(_no_effective_config()):
                resp = await introspect_live.introspect_script(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    script="print(prog['jiffies'])",
                    timeout_sec=5.0,
                    secret_registry=SecretRegistry(),
                    resolver=_live_resolver(port),
                )
            return resp, port

    resp, port = asyncio.run(_run())
    assert resp.status == "succeeded"
    assert cast(dict[str, Any], resp.data["missing_debuginfo"])["reason"] == "debuginfo_unloadable"
    assert port.probe_calls == 1
    assert port.script_calls == 1


@pytest.mark.parametrize("tool", ["run", "script"])
def test_a_held_system_refuses_live_introspection(migrated_url: str, tool: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            async with pool.connection() as conn:
                cursor = await conn.execute(
                    "SELECT r.system_id FROM debug_sessions d JOIN runs r ON r.id = d.run_id"
                )
                row = await cursor.fetchone()
                assert row is not None
                await hold_system(conn, row[0])
            port = _FakeLiveIntrospector()
            resolver, secrets = _live_resolver(port), SecretRegistry()
            if tool == "run":
                response = await introspect_live.introspect_run(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    helper="tasks",
                    resolver=resolver,
                    secret_registry=secrets,
                )
            else:
                response = await introspect_live.introspect_script(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    script="print(1)",
                    timeout_sec=5.0,
                    resolver=resolver,
                    secret_registry=secrets,
                )
            assert response.data["reason"] == "system_held" and "recovery" in response.data
            assert port.key_paths_seen == []

    asyncio.run(_run())


@pytest.mark.parametrize("tool", ["run", "script"])
@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_live_introspection_is_switched_off_for_ppc64le(
    migrated_url: str, arch: str, tool: str
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            session_id = await _seed_live_drgn_session(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET provisioning_profile = "
                    "jsonb_set(provisioning_profile, '{arch}', to_jsonb(%s::text))",
                    (arch,),
                )
            port = _FakeLiveIntrospector()
            resolver = provider_resolver(live_introspector=port)
            if tool == "run":
                resp = await introspect_live.introspect_run(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    helper="tasks",
                    secret_registry=SecretRegistry(),
                    resolver=resolver,
                )
            else:
                resp = await introspect_live.introspect_script(
                    pool,
                    _live_ctx(),
                    session_id=session_id,
                    script="print(1)",
                    timeout_sec=5.0,
                    secret_registry=SecretRegistry(),
                    resolver=resolver,
                )
        if arch == "x86_64":
            assert resp.status != "error"
            assert port.kwargs
        else:
            assert resp.data["reason"] == "capability_unsupported"
            assert port.kwargs == {}

    asyncio.run(_run())
