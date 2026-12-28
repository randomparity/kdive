"""artifacts.fetch_raw tool tests — handler called directly with an injected pool (#781).

Covers the owner-fetchable raw vmcore + vmlinux egress: presigned-URL happy paths, the
per-asset cross-project / role gate, the ``*_unavailable`` edges, HEAD-before-presign, and
the audited egress (ADR-0243).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastmcp.server.auth.providers.jwt import JWTVerifier
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.catalog.read_model import fetch_context_for_run, system_project
from kdive.artifacts.storage import HeadResult
from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.assembly.app import build_app
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools.catalog.artifacts import raw_fetch as raw_fetch_module
from kdive.mcp.tools.catalog.artifacts.raw_fetch import RawAsset, fetch_raw
from kdive.security.authz.rbac import Role, RoleDenied
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.capture_store import journal_existing_test_pair
from tests.clock import STORE_MTIME
from tests.integration._seed import seed_unbound_running_run
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.conftest import AUDIENCE, ISSUER, make_keypair

_VMLINUX_REF = "proj/runs/r/vmlinux"


class _FakeStore:
    """A fake object store exposing only what fetch_raw needs: head + presign_get."""

    url = "https://signed.example/download?token=stub"

    def __init__(self, *, missing_head: bool = False, size: int = 4096) -> None:
        self.url = (
            "https://signed.example/download?X-Amz-Date="
            + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            + "&X-Amz-Expires=3600"
        )
        self.missing_head = missing_head
        self.size = size
        self.presigned_keys: list[str] = []
        self.presigned_versions: list[str] = []

    def head(self, key: str, *, version_id: str | None = None) -> HeadResult | None:
        if self.missing_head:
            return None
        return HeadResult(
            size_bytes=self.size,
            checksum_sha256=None,
            etag="e",
            sensitivity=None,
            last_modified=STORE_MTIME,
            version_id=version_id or "test-version",
        )

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
        self.presigned_versions.append(version_id)
        self.presigned_keys.append(key)
        return self.url


class _VersionedStore(_FakeStore):
    def __init__(self) -> None:
        super().__init__()
        self.versioned: list[tuple[str, str]] = []

    def head(self, key: str, *, version_id: str | None = None) -> HeadResult | None:
        assert version_id is not None
        self.versioned.append((key, version_id))
        return super().head(key, version_id=version_id)

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
        self.versioned.append((key, version_id))
        return super().presign_get(key, expires_in=expires_in, version_id=version_id)


def _ctx(
    role: Role | None = Role.CONTRIBUTOR, *, projects: tuple[str, ...] = ("proj",)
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


async def _seed_run_with_vmlinux(pool: AsyncConnectionPool) -> str:
    """Seed a crashed System + a succeeded Run on it carrying a vmlinux ref; return run id."""
    sys_id = await seed_crashed_system(pool)
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('investigations', %s, %s, 'e', 'sensitive', 'build') "
            "ON CONFLICT DO NOTHING",
            (uuid4(), _VMLINUX_REF),
        )
    return await seed_run_on_system(pool, sys_id, debuginfo_ref=_VMLINUX_REF, build_id="deadbeef")


async def _seed_raw_vmcore_row(pool: AsyncConnectionPool, run_id: str) -> str:
    """Insert a raw Run-owned vmcore artifact row (ADR-0244); return the object key."""
    key = f"proj/runs/{run_id}/vmcore-host_dump"
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('runs', %s, %s, 'e', 'sensitive', 'vmcore')",
            (run_id, key),
        )
        await journal_existing_test_pair(conn, run_id, key, method=CaptureMethod.HOST_DUMP)
    return key


async def _seed_pcap_row(
    pool: AsyncConnectionPool, run_id: str, name: str, *, created_at: str
) -> tuple[str, UUID]:
    """Insert a Run-owned pcap artifact row (ADR-0385); return (object_key, artifact_id)."""
    key = f"proj/runs/{run_id}/{name}"
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                "retention_class, created_at) "
                "VALUES ('runs', %s, %s, 'e', 'sensitive', 'pcap', %s) RETURNING id",
                (run_id, key, created_at),
            )
        ).fetchone()
    assert row is not None
    return key, row[0]


# --- DB readers (Task 1) ------------------------------------------------------------------


def test_fetch_context_for_run_returns_row_fields(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            async with pool.connection() as conn:
                ctx = await fetch_context_for_run(conn, UUID(run_id))
                assert ctx is not None
                assert ctx.project == "proj"
                assert ctx.debuginfo_ref == _VMLINUX_REF
                assert ctx.system_id is not None
                assert await system_project(conn, ctx.system_id) == "proj"
                assert await fetch_context_for_run(conn, uuid4()) is None
                assert await system_project(conn, uuid4()) is None

    asyncio.run(_run())


# --- fetch_raw happy paths (Task 2) -------------------------------------------------------


def test_fetch_raw_vmlinux_presigns_url(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            store = _FakeStore()
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMLINUX, store_factory=lambda: store
            )
        assert resp.status == "available"
        assert resp.refs["download_uri"] == store.url
        assert resp.data["asset"] == "vmlinux"
        assert resp.data["size_bytes"] == 4096
        assert "content" not in resp.data
        assert store.presigned_keys == [_VMLINUX_REF]

    asyncio.run(_run())


def test_fetch_raw_reusable_vmlinux_presigns_exact_version(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE runs SET build_ref = %s WHERE id = %s",
                    (f"{'a' * 64}.{uuid4()}", run_id),
                )
                await conn.execute(
                    "UPDATE run_steps SET result = result || "
                    '\'{"artifact_versions": {"vmlinux": "version-7"}}\'::jsonb '
                    "WHERE run_id = %s AND step = 'build'",
                    (run_id,),
                )
            store = _VersionedStore()
            response = await fetch_raw(
                pool,
                _ctx(),
                run_id=run_id,
                asset=RawAsset.VMLINUX,
                store_factory=lambda: store,
            )
        assert response.status == "available"
        assert store.versioned == [(_VMLINUX_REF, "version-7")] * 2

    asyncio.run(_run())


def test_fetch_raw_reusable_vmlinux_without_version_fails_closed(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE runs SET build_ref = %s WHERE id = %s",
                    (f"{'b' * 64}.{uuid4()}", run_id),
                )
            store = _FakeStore()
            response = await fetch_raw(
                pool,
                _ctx(),
                run_id=run_id,
                asset=RawAsset.VMLINUX,
                store_factory=lambda: store,
            )
        assert response.error_category == "infrastructure_failure"
        assert store.presigned_keys == []

    asyncio.run(_run())


def test_fetch_raw_vmcore_presigns_url(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            key = await _seed_raw_vmcore_row(pool, run_id)
            store = _FakeStore()
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMCORE, store_factory=lambda: store
            )
        assert resp.status == "available"
        assert resp.data["asset"] == "vmcore"
        assert resp.refs["download_uri"] == store.url
        assert store.presigned_keys == [key]

    asyncio.run(_run())


def test_fetch_raw_vmcore_cross_project_is_not_found(migrated_url: str) -> None:
    # The Run-owned vmcore is gated on the Run's project (ADR-0244); a caller in another project
    # gets the existence-masking not_found, never the core. Guards the egress gate move from the
    # System's project to the Run's (run.project == system.project is enforced at admission/bind).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            await _seed_raw_vmcore_row(pool, run_id)
            store = _FakeStore()
            resp = await fetch_raw(
                pool,
                _ctx(projects=("other",)),
                run_id=run_id,
                asset=RawAsset.VMCORE,
                store_factory=lambda: store,
            )
        assert resp.status == "error"
        assert "download_uri" not in resp.refs
        assert store.presigned_keys == []

    asyncio.run(_run())


# --- authorization + edges (Task 3) -------------------------------------------------------


def test_fetch_raw_cross_project_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            store = _FakeStore()
            resp = await fetch_raw(
                pool,
                _ctx(projects=("other",)),
                run_id=run_id,
                asset=RawAsset.VMLINUX,
                store_factory=lambda: store,
            )
        assert resp.status == "error"
        assert "download_uri" not in resp.refs
        assert store.presigned_keys == []

    asyncio.run(_run())


def test_fetch_raw_viewer_role_is_denied(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            with pytest.raises(RoleDenied):
                await fetch_raw(
                    pool,
                    _ctx(Role.VIEWER),
                    run_id=run_id,
                    asset=RawAsset.VMLINUX,
                    store_factory=_FakeStore,
                )

    asyncio.run(_run())


def test_fetch_raw_vmlinux_unavailable_when_no_ref(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await seed_unbound_running_run(pool)
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMLINUX, store_factory=_FakeStore
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "vmlinux_unavailable"

    asyncio.run(_run())


def test_fetch_raw_vmcore_unavailable_when_no_core(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMCORE, store_factory=_FakeStore
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "vmcore_unavailable"

    asyncio.run(_run())


def test_fetch_raw_vmcore_unavailable_when_run_unbound(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await seed_unbound_running_run(pool)
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMCORE, store_factory=_FakeStore
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "vmcore_unavailable"

    asyncio.run(_run())


def test_fetch_raw_unavailable_when_object_missing(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            store = _FakeStore(missing_head=True)
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMLINUX, store_factory=lambda: store
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "vmlinux_unavailable"
        assert store.presigned_keys == []

    asyncio.run(_run())


def test_fetch_raw_malformed_run_id_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await fetch_raw(
                pool, _ctx(), run_id="not-a-uuid", asset=RawAsset.VMLINUX, store_factory=_FakeStore
            )
        assert resp.status == "error"

    asyncio.run(_run())


def test_fetch_raw_writes_audit_row(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            store = _FakeStore()
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMLINUX, store_factory=lambda: store
            )
            assert resp.status == "available"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log WHERE tool = 'artifacts.fetch_raw' "
                    "AND project = 'proj'"
                )
                row = await cur.fetchone()
            assert row is not None and row["n"] == 1

    asyncio.run(_run())


# --- pcap egress (ADR-0385) ---------------------------------------------------------------


def test_fetch_raw_pcap_by_id_presigns_url(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            key, aid = await _seed_pcap_row(
                pool, run_id, "pcap-job1", created_at="2026-01-01T00:00:00+00:00"
            )
            store = _FakeStore()
            resp = await fetch_raw(
                pool,
                _ctx(),
                run_id=run_id,
                asset=RawAsset.PCAP,
                artifact_id=str(aid),
                store_factory=lambda: store,
            )
        assert resp.status == "available"
        assert resp.data["asset"] == "pcap"
        assert resp.refs["download_uri"] == store.url
        assert store.presigned_keys == [key]

    asyncio.run(_run())


def test_fetch_raw_pcap_without_id_returns_newest(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            await _seed_pcap_row(pool, run_id, "pcap-old", created_at="2026-01-01T00:00:00+00:00")
            new_key, _ = await _seed_pcap_row(
                pool, run_id, "pcap-new", created_at="2026-06-01T00:00:00+00:00"
            )
            store = _FakeStore()
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.PCAP, store_factory=lambda: store
            )
        assert resp.status == "available"
        assert store.presigned_keys == [new_key]

    asyncio.run(_run())


def test_fetch_raw_pcap_cross_run_id_is_unavailable(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            other_run = await _seed_run_with_vmlinux(pool)
            _, other_aid = await _seed_pcap_row(
                pool, other_run, "pcap-x", created_at="2026-01-01T00:00:00+00:00"
            )
            store = _FakeStore()
            resp = await fetch_raw(
                pool,
                _ctx(),
                run_id=run_id,
                asset=RawAsset.PCAP,
                artifact_id=str(other_aid),
                store_factory=lambda: store,
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "pcap_unavailable"
        assert store.presigned_keys == []

    asyncio.run(_run())


def test_fetch_raw_pcap_invalid_artifact_id_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            resp = await fetch_raw(
                pool,
                _ctx(),
                run_id=run_id,
                asset=RawAsset.PCAP,
                artifact_id="not-a-uuid",
                store_factory=_FakeStore,
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "invalid_artifact_id"

    asyncio.run(_run())


def test_fetch_raw_pcap_unavailable_when_no_pcap(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.PCAP, store_factory=_FakeStore
            )
        assert resp.status == "error"
        assert resp.data["reason"] == "pcap_unavailable"

    asyncio.run(_run())


# --- tool registration (Task 4) -----------------------------------------------------------


def test_fetch_raw_tool_registered() -> None:
    pool = AsyncConnectionPool("postgresql://unused", open=False)
    kp = make_keypair()
    verifier = JWTVerifier(public_key=kp.public_key, issuer=ISSUER, audience=AUDIENCE)
    app = build_app(pool, verifier=verifier, secret_registry=SecretRegistry())
    tool = asyncio.run(app.get_tool("artifacts.fetch_raw"))
    assert tool is not None
    props = tool.parameters["properties"]
    assert set(props) == {"run_id", "asset", "artifact_id"}
    assert props["asset"]["$ref"] == "#/$defs/RawAsset"
    assert set(tool.parameters["$defs"]["RawAsset"]["enum"]) == {"vmcore", "vmlinux", "pcap"}


@pytest.mark.parametrize("io_error", [False, True])
def test_vmcore_url_is_not_returned_after_protection_session_loss(
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    io_error: bool,
) -> None:
    original = raw_fetch_module.protect_vmcore_url

    async def lose_session(
        conn: AsyncConnection,
        run_id: UUID,
        url: str,
    ) -> tuple[datetime, datetime]:
        await conn.close()
        return await original(conn, run_id, url)

    monkeypatch.setattr(raw_fetch_module, "protect_vmcore_url", lose_session)
    original_io = raw_fetch_module.await_vmcore_io

    async def fail_io[T](conn: AsyncConnection, operation: Callable[[], T]) -> T:
        await conn.close()

        def missing() -> T:
            raise CategorizedError("source retired", category=ErrorCategory.STALE_HANDLE)

        return await original_io(conn, missing)

    if io_error:
        monkeypatch.setattr(raw_fetch_module, "await_vmcore_io", fail_io)

    async def check() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            await _seed_raw_vmcore_row(pool, run_id)
            store = _FakeStore()
            date = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            store.url = f"https://signed.example/object?X-Amz-Date={date}&X-Amz-Expires=900"
            response = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMCORE, store_factory=lambda: store
            )
            assert response.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE
            assert "download_uri" not in response.refs
            assert bool(store.presigned_keys) is (not io_error)
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT vmcore_download_protected_until FROM runs WHERE id=%s",
                        (run_id,),
                    )
                ).fetchone()
                assert row == (None,)

    asyncio.run(check())


@pytest.mark.parametrize("name", ["artifacts.fetch_raw", "artifacts.get", "introspect.from_vmcore"])
def test_reader_retention_contract_is_advertised(name: str) -> None:
    pool = AsyncConnectionPool("postgresql://unused", open=False)
    kp = make_keypair()
    verifier = JWTVerifier(public_key=kp.public_key, issuer=ISSUER, audience=AUDIENCE)
    app = build_app(pool, verifier=verifier, secret_registry=SecretRegistry())
    tool = asyncio.run(app.get_tool(name))
    assert tool is not None
    description = tool.description or ""
    for field in (
        "vmcore_retention",
        "server_time",
        "eligible_at",
        "protected_until",
        "retired_at",
    ):
        assert field in description
    assert "vmcore_retired" in description and "runs.get" in description
    assert "infrastructure_failure" in description
    if name.startswith("artifacts."):
        assert "download_expires_at" in description


@pytest.mark.parametrize("visible", [False, True])
def test_retired_raw_read_has_no_url_or_cross_project_detail(
    migrated_url: str, visible: bool
) -> None:
    async def check() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            await _seed_raw_vmcore_row(pool, run_id)
            async with pool.connection() as conn:
                await conn.execute("UPDATE runs SET vmcore_retired_at=now() WHERE id=%s", (run_id,))
            store = _FakeStore()
            response = await fetch_raw(
                pool,
                _ctx(projects=("proj",) if visible else ("other",)),
                run_id=run_id,
                asset=RawAsset.VMCORE,
                store_factory=lambda: store,
            )
            assert response.error_category == "not_found"
            assert response.refs == {} and store.presigned_keys == []
            assert response.data.get("reason") == ("vmcore_retired" if visible else None)
            assert response.suggested_next_actions == (["runs.get"] if visible else [])

    asyncio.run(check())


@pytest.mark.parametrize("gone", [False, True])
def test_a_vmlinux_link_names_the_current_version_if_none_is_recorded(
    migrated_url: str, gone: bool
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _seed_run_with_vmlinux(pool)
            if gone:  # the object is still in the store, but its removal has finished in KDIVE
                async with pool.connection() as conn:
                    await conn.execute("DELETE FROM artifacts")
            store = _FakeStore()
            resp = await fetch_raw(
                pool, _ctx(), run_id=run_id, asset=RawAsset.VMLINUX, store_factory=lambda: store
            )
            assert store.presigned_versions == ["test-version"]
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT object_key FROM object_downloads")
                kept = await cur.fetchall()
                audits = (await conn.execute("SELECT 1 FROM audit_log")).rowcount
        if gone:
            assert resp.data["reason"] == "removed" and resp.refs == {}
            assert (kept, audits) == ([], 0)
        else:
            assert "download_expires_at" in resp.data
            assert (kept, audits) == ([(_VMLINUX_REF,)], 1)

    asyncio.run(_run())
