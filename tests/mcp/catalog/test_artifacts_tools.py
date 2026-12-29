"""artifacts.* tool tests — handlers called directly with an injected pool."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from fastmcp.server.auth.providers.jwt import JWTVerifier
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.downloads import begin_removal
from kdive.artifacts.storage import FetchedArtifact, HeadResult
from kdive.artifacts.vmcore_retention import CLOCK_ALLOWANCE
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.assembly.app import build_app
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools._common import encode_ts_uuid_cursor
from kdive.mcp.tools.catalog.artifacts.reads import (
    _MAX_WINDOWED_FETCH_BYTES,
    ARTIFACT_GET_WINDOW_DEFAULT_BYTES,
    ARTIFACT_GET_WINDOW_MAX_BYTES,
    ArtifactsGetRequest,
    ArtifactsListRequest,
    artifacts_get,
    artifacts_list,
)
from kdive.security.authz.rbac import AuthorizationError, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.clock import STORE_MTIME, signed_url
from tests.db_waits import commit_soon
from tests.integration._seed import seed_unbound_running_run
from tests.mcp._seed import seed_crashed_system
from tests.mcp.conftest import AUDIENCE, ISSUER, make_keypair
from tests.mcp.json_data import data_bool, data_int, data_str


def _tool_schema(tool_name: str) -> dict[str, Any]:
    """One tool's advertised parameter schema from a DB-free built app."""
    pool = AsyncConnectionPool("postgresql://unused", open=False)
    kp = make_keypair()
    verifier = JWTVerifier(public_key=kp.public_key, issuer=ISSUER, audience=AUDIENCE)
    app = build_app(pool, verifier=verifier, secret_registry=SecretRegistry())
    tool = asyncio.run(app.get_tool(tool_name))
    assert tool is not None
    return tool.parameters


def _ctx(
    role: Role | None = Role.OPERATOR, *, projects: tuple[str, ...] = ("proj",)
) -> RequestContext:
    roles = {"proj": role} if role is not None else {}
    return RequestContext(principal="u", agent_session="s", projects=projects, roles=roles)


async def _get(pool: AsyncConnectionPool, ctx: RequestContext, **kwargs: Any):
    store_factory = kwargs.pop("store_factory", None)
    request = ArtifactsGetRequest.model_validate(kwargs)
    if store_factory is None:
        return await artifacts_get(pool, ctx, request=request)
    return await artifacts_get(pool, ctx, request=request, store_factory=store_factory)


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _seed_system_with_artifacts(pool: AsyncConnectionPool) -> tuple[str, str, str]:
    """Insert a System and a sensitive + redacted artifact owned by it.

    Returns (system_id, sensitive_artifact_id, redacted_artifact_id).
    """
    sys_id = await seed_crashed_system(pool)
    ids: list[str] = []
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        for name, sens in (("vmcore", "sensitive"), ("vmcore-redacted", "redacted")):
            await cur.execute(
                "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                "retention_class) VALUES ('systems', %s, %s, 'e', %s, 'vmcore') RETURNING id",
                (sys_id, f"k/systems/{sys_id}/{name}", sens),
            )
            row = await cur.fetchone()
            assert row is not None
            ids.append(str(row["id"]))
    return sys_id, ids[0], ids[1]


async def _seed_quarantined_artifact(pool: AsyncConnectionPool, sys_id: str) -> str:
    """Insert a quarantined artifact owned by an existing System; return its id."""
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('systems', %s, %s, 'e', 'quarantined', 'console') "
            "RETURNING id",
            (sys_id, f"k/systems/{sys_id}/console-quarantined"),
        )
        row = await cur.fetchone()
        assert row is not None
        return str(row["id"])


class _SearchStore:
    def __init__(
        self,
        data: bytes,
        *,
        size: int | None = None,
        sensitivity: Sensitivity = Sensitivity.REDACTED,
        head_sensitivity: Sensitivity | None = Sensitivity.REDACTED,
        head_error: CategorizedError | None = None,
        get_error: CategorizedError | None = None,
        presign_error: CategorizedError | None = None,
        missing_head: bool = False,
    ) -> None:
        self.data = data
        self.size = len(data) if size is None else size
        self.sensitivity = sensitivity
        self.head_sensitivity = head_sensitivity
        self.head_error = head_error
        self.get_error = get_error
        self.presign_error = presign_error
        self.missing_head = missing_head
        self.headed = False
        self.got = False
        self.presigned_key: str | None = None
        self.presigned_expires_in: int | None = None

    def head(self, key: str, *, version_id: str | None = None) -> HeadResult | None:
        self.headed = True
        if self.head_error is not None:
            raise self.head_error
        if self.missing_head:
            return None
        return HeadResult(
            size_bytes=self.size,
            checksum_sha256=None,
            etag="e",
            sensitivity=self.head_sensitivity,
            last_modified=STORE_MTIME,
            version_id="test-version",
        )

    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact:
        self.got = True
        if self.get_error is not None:
            raise self.get_error
        assert etag == "e"
        return FetchedArtifact(self.data, self.sensitivity, "console")

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
        self.presigned_key = key
        self.presigned_expires_in = expires_in
        if self.presign_error is not None:
            raise self.presign_error
        return signed_url(key, expires_in=expires_in, version_id=version_id)


def test_artifacts_list_returns_redacted_only(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await artifacts_list(pool, _ctx(), ArtifactsListRequest(system_id=sys_id))
        ids = {r.object_id for r in resp.items}
        assert ids == {red_id}  # the sensitive row is never surfaced

    asyncio.run(_run())


def test_artifacts_list_bounded_page_carries_truncated_and_null_cursor(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, _ = await _seed_system_with_artifacts(pool)
            resp = await artifacts_list(pool, _ctx(), ArtifactsListRequest(system_id=sys_id))
        assert resp.data["truncated"] is False
        assert resp.data["next_cursor"] is None  # a page that fits carries no continuation
        assert "total" not in resp.data  # keyset lists report truncation, not a page-size total

    asyncio.run(_run())


@pytest.mark.parametrize(
    "first_cursor", [pytest.param(None, id="none"), pytest.param("", id="empty")]
)
def test_artifacts_list_keyset_paginates_over_limit(
    migrated_url: str, first_cursor: str | None
) -> None:
    """An over-limit System scope surfaces truncated + next_cursor and pages without overlap."""

    async def _seed_console(pool: AsyncConnectionPool, sys_id: str, name: str) -> str:
        async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                "retention_class) VALUES ('systems', %s, %s, 'e', 'redacted', 'console') "
                "RETURNING id",
                (sys_id, f"k/systems/{sys_id}/{name}"),
            )
            row = await cur.fetchone()
            assert row is not None
            return str(row["id"])

    async def _run() -> tuple[set[str], list[str], bool, bool]:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            seeded = {await _seed_console(pool, sys_id, f"console-{i:03d}") for i in range(3)}
            first = await artifacts_list(
                pool, _ctx(), ArtifactsListRequest(system_id=sys_id, limit=2, cursor=first_cursor)
            )
            assert first.status == "ok"
            cursor = first.data["next_cursor"]
            assert isinstance(cursor, str)
            second = await artifacts_list(
                pool, _ctx(), ArtifactsListRequest(system_id=sys_id, limit=2, cursor=cursor)
            )
        collected = [r.object_id for r in first.items] + [r.object_id for r in second.items]
        return seeded, collected, bool(first.data["truncated"]), bool(second.data["truncated"])

    seeded, collected, first_truncated, second_truncated = asyncio.run(_run())
    assert first_truncated is True
    assert second_truncated is False
    assert len(collected) == 3  # no overlap across the two pages
    assert set(collected) == seeded


@pytest.mark.parametrize(
    "cursor",
    [
        pytest.param("not-a-valid-cursor", id="malformed"),
        pytest.param(encode_ts_uuid_cursor("jobs.list", STORE_MTIME, UUID(int=1)), id="wrong-tool"),
    ],
)
def test_artifacts_list_rejects_foreign_cursor(migrated_url: str, cursor: str) -> None:
    """Nonempty malformed and wrong-tool cursors cannot restart pagination."""

    async def _run() -> Any:
        async with _pool(migrated_url) as pool:
            sys_id, _, _ = await _seed_system_with_artifacts(pool)
            return await artifacts_list(
                pool, _ctx(), ArtifactsListRequest(system_id=sys_id, cursor=cursor)
            )

    resp = asyncio.run(_run())
    assert resp.status == "error"
    assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR
    assert data_str(resp, "reason") == "invalid_cursor"


def test_artifacts_list_requires_viewer_role(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, _ = await _seed_system_with_artifacts(pool)
            with pytest.raises(AuthorizationError):
                await artifacts_list(pool, _ctx(role=None), ArtifactsListRequest(system_id=sys_id))

    asyncio.run(_run())


def test_artifacts_get_redacted_returns_ref(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(pool, _ctx(), artifact_id=red_id)
        assert resp.status != "error" and resp.refs

    asyncio.run(_run())


async def _seed_run_build_log(pool: AsyncConnectionPool) -> str:
    """Insert an unbound (no-System) Run and a redacted Run-owned build-log artifact; return id."""
    run_id = await seed_unbound_running_run(pool)
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('runs', %s, %s, 'e', 'redacted', 'build-log') RETURNING id",
            (run_id, f"proj/runs/{run_id}/build-log"),
        )
        row = await cur.fetchone()
        assert row is not None
        return str(row["id"])


def test_artifacts_get_serves_run_owned_build_log(migrated_url: str) -> None:
    # The issue acceptance: a Run-owned build-log (no System bound) is fetchable via artifacts.get,
    # which serves its redacted bytes inline (#770, ADR-0238).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            artifact_id = await _seed_run_build_log(pool)
            store = _SearchStore(b"ld: undefined reference to `foo'\n")
            resp = await _get(pool, _ctx(), artifact_id=artifact_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert data_str(resp, "content") == "ld: undefined reference to `foo'\n"

    asyncio.run(_run())


def test_artifacts_get_run_build_log_cross_project_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            artifact_id = await _seed_run_build_log(pool)
            resp = await _get(pool, _ctx(projects=("other",)), artifact_id=artifact_id)
        assert resp.status == "error"

    asyncio.run(_run())


def test_artifacts_get_inlines_small_redacted_content(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"panic: redacted log\n")
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert data_str(resp, "content") == "panic: redacted log\n"
        assert data_bool(resp, "content_truncated") is False
        assert "next_offset" not in resp.data  # whole object fits the window
        assert data_int(resp, "size_bytes") == len(b"panic: redacted log\n")
        assert "download_uri" not in resp.refs and store.presigned_key is None

    asyncio.run(_run())


def test_artifacts_get_default_window_caps_large_console(migrated_url: str) -> None:
    # Criterion 1: a >16 KiB (but in-ceiling) object returns at most the default
    # window inline, flags truncation, and advances next_offset.
    async def _run() -> None:
        body = b"L" * 20_000
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(body)
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert len(data_str(resp, "content")) == ARTIFACT_GET_WINDOW_DEFAULT_BYTES
        assert data_bool(resp, "content_truncated") is True
        assert data_int(resp, "next_offset") == ARTIFACT_GET_WINDOW_DEFAULT_BYTES
        assert data_int(resp, "size_bytes") == 20000
        assert "download_uri" not in resp.refs

    asyncio.run(_run())


def test_artifacts_get_pages_to_completion(migrated_url: str) -> None:
    # Criterion 2: paging by next_offset yields each window; concatenation equals
    # the source and the final window has no next_offset.
    async def _run() -> None:
        body = bytes((i % 26) + 65 for i in range(5_000))  # ASCII A–Z, byte==char
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)

            collected = b""
            offset = 0
            seen_final = False
            for _ in range(100):  # bound the loop defensively
                store = _SearchStore(body)
                resp = await _get(
                    pool,
                    _ctx(),
                    artifact_id=red_id,
                    store_factory=lambda bound=store: bound,
                    byte_offset=offset,
                    max_bytes=2_000,
                )
                collected += data_str(resp, "content").encode("utf-8")
                if data_bool(resp, "content_truncated") is False:
                    assert "next_offset" not in resp.data
                    seen_final = True
                    break
                offset = data_int(resp, "next_offset")
        assert seen_final
        assert collected == body

    asyncio.run(_run())


def test_artifacts_get_caps_window_at_token_safe_ceiling(migrated_url: str) -> None:
    # #835 (ADR-0257): an explicit max_bytes at/above the inline cap is still bounded
    # to the hard 24 KiB token-safe ceiling so the result cannot overflow the client
    # token budget. Truncation flags + next_offset signal the clamp so the caller pages.
    async def _run() -> None:
        body = b"L" * 40_000  # > ceiling, <= fetch ceiling
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(body)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: store,
                max_bytes=65536,
            )
        assert resp.status == "available"
        assert len(data_str(resp, "content")) == ARTIFACT_GET_WINDOW_MAX_BYTES
        assert data_bool(resp, "content_truncated") is True
        assert data_int(resp, "next_offset") == ARTIFACT_GET_WINDOW_MAX_BYTES
        assert data_int(resp, "size_bytes") == 40000

    asyncio.run(_run())


def test_artifacts_get_pages_past_ceiling_to_completion(migrated_url: str) -> None:
    # #835: even with an over-ceiling max_bytes, next_offset paging still reaches the
    # rest of the object; concatenating the ASCII windows reproduces the source.
    async def _run() -> None:
        body = bytes((i % 26) + 65 for i in range(60_000))  # ASCII A–Z, byte==char
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            collected = b""
            offset = 0
            seen_final = False
            for _ in range(100):  # bound the loop defensively
                store = _SearchStore(body)
                resp = await _get(
                    pool,
                    _ctx(),
                    artifact_id=red_id,
                    store_factory=lambda bound=store: bound,
                    byte_offset=offset,
                    max_bytes=65536,  # over the ceiling every call
                )
                window = data_str(resp, "content").encode("utf-8")
                assert len(window) <= ARTIFACT_GET_WINDOW_MAX_BYTES  # ceiling honored each page
                collected += window
                if data_bool(resp, "content_truncated") is False:
                    assert "next_offset" not in resp.data
                    seen_final = True
                    break
                offset = data_int(resp, "next_offset")
        assert seen_final
        assert collected == body

    asyncio.run(_run())


def test_artifacts_get_explicit_max_below_ceiling_is_exact(migrated_url: str) -> None:
    # #835: the ceiling must not shrink a sub-ceiling explicit request.
    async def _run() -> None:
        body = b"M" * 20_000
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(body)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: store,
                max_bytes=8_000,
            )
        assert len(data_str(resp, "content")) == 8_000
        assert data_bool(resp, "content_truncated") is True
        assert data_int(resp, "next_offset") == 8000

    asyncio.run(_run())


def test_artifacts_get_offset_past_end_is_empty(migrated_url: str) -> None:
    # Criterion 3: byte_offset at/past the object end terminates paging cleanly.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            for offset in (5, 99):  # at end and well past end
                store = _SearchStore(b"hello")
                resp = await _get(
                    pool,
                    _ctx(),
                    artifact_id=red_id,
                    store_factory=lambda bound=store: bound,
                    byte_offset=offset,
                )
                assert resp.status == "available"
                assert data_str(resp, "content") == ""
                assert data_bool(resp, "content_truncated") is False
                assert "next_offset" not in resp.data

    asyncio.run(_run())


def test_artifacts_get_multibyte_split_decodes_with_replacement(migrated_url: str) -> None:
    # Criterion 4: a window edge splitting a 2-byte char decodes (replacement), never raises.
    async def _run() -> None:
        body = "é".encode() * 100  # 200 bytes, each char 2 bytes
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(body)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: store,
                max_bytes=15,  # odd → lands mid-character
            )
        assert resp.status == "available"
        content = data_str(resp, "content")
        assert content.startswith("é" * 7)
        assert content.endswith("�")  # the split byte
        assert data_bool(resp, "content_truncated") is True
        assert data_int(resp, "next_offset") == 15

    asyncio.run(_run())


def test_artifacts_get_clamps_out_of_range_window(migrated_url: str) -> None:
    # Criterion 5: a negative byte_offset reads from the start; max_bytes<=0 floors
    # to a 1-byte window. Neither raises.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"abcdef")
            neg = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, byte_offset=-3
            )
            store2 = _SearchStore(b"abcdef")
            zero = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store2, max_bytes=0
            )
        assert data_str(neg, "content") == "abcdef"  # negative offset → from start
        assert data_bool(neg, "content_truncated") is False
        assert data_str(zero, "content") == "a"  # max_bytes<=0 → 1-byte window
        assert data_bool(zero, "content_truncated") is True
        assert data_int(zero, "next_offset") == 1

    asyncio.run(_run())


def test_artifacts_get_clamps_window_to_lowered_inline_cap(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Criterion 6: the configured inline cap bounds the window even when max_bytes is larger.
    monkeypatch.setenv("KDIVE_ARTIFACT_INLINE_MAX_BYTES", "8192")

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"Z" * 32_768)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: store,
                max_bytes=64 * 1024,
            )
        assert len(data_str(resp, "content")) == 8192  # clamped to the configured cap
        assert data_bool(resp, "content_truncated") is True
        assert data_int(resp, "next_offset") == 8192

    asyncio.run(_run())


def test_artifacts_get_degenerate_zero_cap_does_not_loop(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A nonsensical inline cap of 0 yields an empty window; truncation requires forward
    # progress, so no next_offset is advertised and a paging caller cannot loop.
    monkeypatch.setenv("KDIVE_ARTIFACT_INLINE_MAX_BYTES", "0")

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"some redacted body")
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert data_str(resp, "content") == ""
        assert data_bool(resp, "content_truncated") is False
        assert "next_offset" not in resp.data

    asyncio.run(_run())


def test_artifacts_get_over_ceiling_omits_even_with_window(migrated_url: str) -> None:
    # Criterion 7: an object above the fetch ceiling omits content (download_uri only),
    # even when a window is requested; it is never fetched.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"", size=_MAX_WINDOWED_FETCH_BYTES + 1)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: store,
                byte_offset=10,
                max_bytes=100,
            )
        assert resp.status == "available"
        assert "content" not in resp.data
        assert data_str(resp, "content_omitted") == "artifact_too_large"
        assert "versionId=test-version" in resp.refs["download_uri"]
        assert store.got is False

    asyncio.run(_run())


def test_artifacts_get_at_ceiling_is_windowed(migrated_url: str) -> None:
    # Edge: an object exactly at the fetch ceiling is windowed (fetched), not omitted.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"X" * 100, size=_MAX_WINDOWED_FETCH_BYTES)
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert "content" in resp.data
        assert "content_omitted" not in resp.data
        assert store.got is True

    asyncio.run(_run())


def test_artifacts_get_omits_oversized_content_keeps_uri(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"", size=_MAX_WINDOWED_FETCH_BYTES + 1)
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert "content" not in resp.data
        assert data_str(resp, "content_omitted") == "artifact_too_large"
        assert "versionId=test-version" in resp.refs["download_uri"]
        assert store.got is False  # never fetched the oversized body

    asyncio.run(_run())


def test_artifacts_get_rejects_non_redacted_fetch(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"panic", sensitivity=Sensitivity.SENSITIVE)
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        # The redaction gate: a sensitive object at a redacted row's key is drift.
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert store.got is True

    asyncio.run(_run())


def test_artifacts_get_rejects_non_redacted_head_before_uri(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            # Object metadata says sensitive though the DB row says redacted (drift):
            # the URI must NOT be minted and the body must NOT be fetched.
            store = _SearchStore(b"panic", head_sensitivity=Sensitivity.SENSITIVE)
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert store.presigned_key is None  # URI never minted
        assert store.got is False  # body never fetched

    asyncio.run(_run())


def test_artifacts_get_oversized_honors_head_redaction_gate(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            # An oversized object whose metadata says sensitive: no URI, drift error.
            store = _SearchStore(
                b"", size=_MAX_WINDOWED_FETCH_BYTES + 1, head_sensitivity=Sensitivity.SENSITIVE
            )
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert store.presigned_key is None
        assert store.got is False

    asyncio.run(_run())


def test_artifacts_get_degrades_when_store_factory_errors(migrated_url: str) -> None:
    error = CategorizedError("store unavailable", category=ErrorCategory.CONFIGURATION_ERROR)

    def _raise_store() -> _SearchStore:
        raise error

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=_raise_store)
        # Metadata envelope still returns; only the content/URI enrichment degrades.
        assert resp.status == "available"
        assert resp.refs["object"]
        assert "download_uri" not in resp.refs
        assert "content" not in resp.data
        assert data_str(resp, "content_unavailable") == "store_error"

    asyncio.run(_run())


def test_artifacts_get_degrades_on_store_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(
                b"panic",
                head_error=CategorizedError(
                    "store down", category=ErrorCategory.INFRASTRUCTURE_FAILURE
                ),
            )
            resp = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
        assert resp.status == "available"
        assert resp.refs["object"]
        assert "download_uri" not in resp.refs
        assert "content" not in resp.data
        assert data_str(resp, "content_unavailable") == "store_error"

    asyncio.run(_run())


def test_a_link_that_cannot_be_signed_is_an_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(
                b"panic",
                presign_error=CategorizedError(
                    "presign down", category=ErrorCategory.INFRASTRUCTURE_FAILURE
                ),
            )
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, download_link=True
            )
        assert resp.error_category == "infrastructure_failure"
        assert resp.refs == {}

    asyncio.run(_run())


def test_artifacts_get_requires_viewer_role(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            with pytest.raises(AuthorizationError):
                await _get(pool, _ctx(role=None), artifact_id=red_id)

    asyncio.run(_run())


def test_artifacts_get_sensitive_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, sens_id, _ = await _seed_system_with_artifacts(pool)
            resp = await _get(pool, _ctx(), artifact_id=sens_id)
        assert resp.status == "error" and resp.error_category == "not_found"

    asyncio.run(_run())


def test_artifacts_get_cross_project_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(pool, _ctx(projects=("other",)), artifact_id=red_id)
        assert resp.status == "error" and resp.error_category == "not_found"

    asyncio.run(_run())


def test_artifacts_get_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _get(pool, _ctx(), artifact_id="nope")
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_artifacts_list_cross_project_is_empty(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, _ = await _seed_system_with_artifacts(pool)
            resp = await artifacts_list(
                pool, _ctx(projects=("other",)), ArtifactsListRequest(system_id=sys_id)
            )
        assert resp.items == []

    asyncio.run(_run())


def test_artifacts_list_malformed_system_id_is_empty(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await artifacts_list(pool, _ctx(), ArtifactsListRequest(system_id="not-a-uuid"))
        assert resp.items == []

    asyncio.run(_run())


def test_artifacts_get_excludes_quarantined(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, red_id = await _seed_system_with_artifacts(pool)
            quar_id = await _seed_quarantined_artifact(pool, sys_id)
            quar_resp = await _get(pool, _ctx(), artifact_id=quar_id)
            red_resp = await _get(pool, _ctx(), artifact_id=red_id)
        # Positive control: a redacted artifact in the same DB state IS served, so the
        # quarantined error is specifically the row-sensitivity gate.
        assert red_resp.status == "available"
        assert quar_resp.status == "error"
        assert quar_resp.error_category == "not_found"

    asyncio.run(_run())


def test_artifacts_list_excludes_quarantined(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, red_id = await _seed_system_with_artifacts(pool)
            quar_id = await _seed_quarantined_artifact(pool, sys_id)
            resp = await artifacts_list(pool, _ctx(), ArtifactsListRequest(system_id=sys_id))
        ids = {r.object_id for r in resp.items}
        assert quar_id not in ids
        assert red_id in ids

    asyncio.run(_run())


def test_artifacts_get_schema_uses_request_payload_for_window_params() -> None:
    # Criterion 10: the public tool surface has one structured request object, while
    # byte_offset/max_bytes remain discoverable inside its payload schema.
    schema = _tool_schema("artifacts.get")
    assert set(schema["properties"]) == {"request"}
    assert schema["required"] == ["request"]
    request = schema["$defs"]["ArtifactsGetRequest"]
    props = request["properties"]
    assert props["byte_offset"]["type"] == "integer"
    assert props["byte_offset"]["default"] == 0
    assert "next_offset" in str(props["byte_offset"]["description"])
    assert props["max_bytes"]["type"] == "integer"
    assert props["max_bytes"]["default"] == ARTIFACT_GET_WINDOW_DEFAULT_BYTES
    max_bytes_desc = str(props["max_bytes"]["description"])
    assert "KDIVE_ARTIFACT_INLINE_MAX_BYTES" in max_bytes_desc
    # #835: the hard token-safe ceiling is discoverable in the schema text.
    assert str(ARTIFACT_GET_WINDOW_MAX_BYTES) in max_bytes_desc


def test_get_find_forward_returns_match_window(migrated_url: str) -> None:
    body = b"boot ok\nBUG: KASAN slab-out-of-bounds\nCall Trace:\n func+0x1\n"
    store = _SearchStore(body)

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, find="BUG: KASAN"
            )
            assert resp.status == "available"
            assert data_bool(resp, "match_found") is True
            assert data_int(resp, "match_line") == 2
            assert "BUG: KASAN" in data_str(resp, "content")
            assert data_int(resp, "match_offset") == body.index(b"BUG: KASAN")

    asyncio.run(_run())


def test_get_without_find_is_the_plain_windowed_read(migrated_url: str) -> None:
    # ADR-0283: with `find` absent artifacts.get is byte-identical to the pre-fold plain
    # windowed read — the whole body inline, no match_* keys, no search branch entered.
    body = b"boot ok\nBUG: KASAN slab-out-of-bounds\nCall Trace:\n"

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: _SearchStore(body)
            )
        assert resp.status == "available"
        assert data_str(resp, "content") == body.decode()
        assert data_bool(resp, "content_truncated") is False
        assert data_int(resp, "size_bytes") == len(body)
        assert "match_found" not in resp.data
        assert "match_offset" not in resp.data
        assert "match_line" not in resp.data

    asyncio.run(_run())


def test_get_find_cursor_strictly_advances_over_repeated_matches(migrated_url: str) -> None:
    # ADR-0283 §2: next_offset is passed straight back as byte_offset and the cursor strictly
    # advances, so paging enumerates matches in order and never re-emits a boundary match.
    body = b"BUG: one\nquiet\nBUG: two\nquiet\nBUG: three\n"

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            offsets: list[int] = []
            byte_offset = 0
            for _ in range(3):
                resp = await _get(
                    pool,
                    _ctx(),
                    artifact_id=red_id,
                    store_factory=lambda: _SearchStore(body),
                    find="BUG:",
                    byte_offset=byte_offset,
                )
                assert data_bool(resp, "match_found") is True
                offsets.append(data_int(resp, "match_offset"))
                byte_offset = data_int(resp, "next_offset")
        assert offsets == sorted(set(offsets))
        assert offsets == [0, body.index(b"BUG: two"), body.index(b"BUG: three")]

    asyncio.run(_run())


def test_get_find_no_match_omits_content_and_cursor(migrated_url: str) -> None:
    store = _SearchStore(b"clean boot\nno crash here\n")

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, find="BUG:"
            )
            assert resp.status == "available"
            assert data_bool(resp, "match_found") is False
            assert "content" not in resp.data
            assert "next_offset" not in resp.data

    asyncio.run(_run())


def test_get_find_backward_defaults_to_end_of_artifact(migrated_url: str) -> None:
    body = b"BUG: first\nmid\nBUG: second\nend\n"
    store = _SearchStore(body)

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: store,
                find="BUG:",
                direction="backward",
            )
            # byte_offset omitted under direction=backward anchors at end-of-artifact, so the
            # LAST match is returned, not the first.
            assert data_int(resp, "match_offset") == body.rindex(b"BUG:")

    asyncio.run(_run())


def test_get_oversized_omits_content_but_find_rejects(migrated_url: str) -> None:
    # ADR-0283 consequences: the two branches diverge deliberately on an artifact above the
    # windowed-fetch ceiling. A plain read still succeeds with content_omitted plus a download
    # URI; `find` cannot search bytes it never fetched, so it is a configuration_error rather
    # than a match_found=false that would read as "no such crash".
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            plain = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: _SearchStore(b"", size=_MAX_WINDOWED_FETCH_BYTES + 1),
            )
            searched = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: _SearchStore(b"", size=_MAX_WINDOWED_FETCH_BYTES + 1),
                find="BUG:",
            )
        assert plain.status == "available"
        assert data_str(plain, "content_omitted") == "artifact_too_large"
        assert plain.refs["download_uri"].startswith("https://store.example/")
        assert "match_found" not in plain.data

        assert searched.status == "error"
        assert searched.error_category == "configuration_error"
        assert searched.data["reason"] == "artifact_too_large"
        assert "match_found" not in searched.data

    asyncio.run(_run())


def test_get_find_malformed_rejects(migrated_url: str) -> None:
    store = _SearchStore(b"anything")

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, find="a||b"
            )
            assert resp.status == "error"
            assert resp.data["reason"] == "bad_search_input"

    asyncio.run(_run())


def test_get_backward_no_find_is_tail(migrated_url: str) -> None:
    body = b"".join(b"line %d\n" % i for i in range(10000))  # larger than one window

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: _SearchStore(body),
                direction="backward",
            )
            assert data_str(resp, "content").endswith("line 9999\n")
            assert data_int(resp, "next_offset") > 0

    asyncio.run(_run())


def test_get_find_quarantined_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, _, _ = await _seed_system_with_artifacts(pool)
            quar_id = await _seed_quarantined_artifact(pool, sys_id)
            store = _SearchStore(b"BUG: panic")
            resp = await _get(
                pool, _ctx(), artifact_id=quar_id, store_factory=lambda: store, find="BUG:"
            )
            assert resp.status == "error"
            assert resp.error_category == "not_found"
            assert store.got is False  # excluded before any object fetch

    asyncio.run(_run())


def test_get_schema_advertises_find_and_direction() -> None:
    props = _tool_schema("artifacts.get")["$defs"]["ArtifactsGetRequest"]["properties"]
    assert "query" not in props  # ADR-0283 §1 names the parameter `find`
    find_desc = str(props["find"]["description"])
    assert "no regex" in find_desc.lower()
    assert "normalization" in find_desc.lower()
    assert "direction" in props
    assert "forward" in str(props["direction"]) and "backward" in str(props["direction"])


def test_search_text_and_find_tools_are_removed() -> None:
    # build_app + app.get_tool mirrors _tool_schema; an absent tool returns None.
    pool = AsyncConnectionPool("postgresql://unused", open=False)
    kp = make_keypair()
    verifier = JWTVerifier(public_key=kp.public_key, issuer=ISSUER, audience=AUDIENCE)
    app = build_app(pool, verifier=verifier, secret_registry=SecretRegistry())
    assert asyncio.run(app.get_tool("artifacts.search_text")) is None
    assert asyncio.run(app.get_tool("artifacts.find")) is None
    assert asyncio.run(app.get_tool("artifacts.get")) is not None


def test_get_find_store_outage_omits_match_found(migrated_url: str) -> None:
    # A transient store failure must not claim match_found=false (could-not-search != no-match);
    # it degrades exactly like a plain read: content_unavailable, no match_found.
    error = CategorizedError("head down", category=ErrorCategory.TRANSPORT_FAILURE)
    store = _SearchStore(b"BUG: KASAN", head_error=error)

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, find="BUG:"
            )
            assert resp.status == "available"
            assert resp.data["content_unavailable"] == "store_error"
            assert "match_found" not in resp.data

    asyncio.run(_run())


@pytest.mark.parametrize("large", [False, True])
def test_run_vmcore_reads_protect_urls_and_reject_retired_ids(
    migrated_url: str, large: bool
) -> None:

    from kdive.domain.capture import CaptureMethod
    from tests.capture_store import journal_existing_test_pair
    from tests.mcp._seed import seed_run_on_system

    class Store(_SearchStore):
        def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
            return super().presign_get(key, expires_in=expires_in, version_id=version_id)

    async def check() -> None:
        async with _pool(migrated_url) as pool:
            system_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, system_id, debuginfo_ref=None, build_id=None)
            key = f"local/runs/{run_id}/vmcore-host_dump"
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO artifacts(owner_kind,owner_id,object_key,etag,"
                    "sensitivity,retention_class) "
                    "VALUES ('runs',%s,%s,'e','sensitive','vmcore')",
                    (run_id, key),
                )
                await journal_existing_test_pair(conn, run_id, key, method=CaptureMethod.HOST_DUMP)
                row = await (
                    await conn.execute(
                        "SELECT id FROM artifacts WHERE object_key=%s", (key + "-redacted",)
                    )
                ).fetchone()
                assert row is not None
                artifact_id = str(row[0])
            store = Store(b"evidence", size=_MAX_WINDOWED_FETCH_BYTES + 1 if large else None)
            if not large:
                plain = await _get(
                    pool, _ctx(), artifact_id=artifact_id, store_factory=lambda: store
                )
                assert "download_uri" not in plain.refs and store.presigned_key is None
            response = await _get(
                pool,
                _ctx(),
                artifact_id=artifact_id,
                store_factory=lambda: store,
                download_link=not large,
            )
            assert response.status == "available"
            assert isinstance(response.data["vmcore_retention"], dict)
            assert await _link_audits(pool) == [("proj", UUID(artifact_id))]
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT vmcore_download_protected_until FROM runs WHERE id=%s", (run_id,)
                    )
                ).fetchone()
                assert row is not None
                assert "download_uri" in response.refs
                protected_until = row[0] - CLOCK_ALLOWANCE
                assert protected_until.isoformat() == response.data["download_expires_at"]
                if not large:
                    assert response.data["content"] == "evidence"
                await conn.execute("UPDATE runs SET vmcore_retired_at=now() WHERE id=%s", (run_id,))
            retired = await _get(pool, _ctx(), artifact_id=artifact_id, store_factory=lambda: store)
            assert (
                retired.error_category == "not_found" and retired.data["reason"] == "vmcore_retired"
            )
            async with pool.connection() as conn:
                await conn.execute("DELETE FROM artifacts WHERE owner_id=%s", (run_id,))
            historical = await _get(
                pool, _ctx(), artifact_id=artifact_id, store_factory=lambda: store
            )
            assert historical.error_category == "not_found" and historical.refs == {}

    asyncio.run(check())


async def _link_audits(pool: AsyncConnectionPool) -> list[tuple[str, UUID]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT project, object_id FROM audit_log "
            "WHERE tool = 'artifacts.get' AND transition = 'download_link'"
        )
        return await cur.fetchall()


def test_a_link_is_given_and_audited_only_on_request(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            store = _SearchStore(b"panic")
            plain = await _get(pool, _ctx(), artifact_id=red_id, store_factory=lambda: store)
            assert "download_uri" not in plain.refs and store.presigned_key is None
            assert await _link_audits(pool) == []
            linked = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, download_link=True
            )
            assert data_str(linked, "content") == "panic"
            assert "versionId=test-version" in linked.refs["download_uri"]
            assert store.presigned_expires_in == 900  # the default lifetime
            left = datetime.fromisoformat(
                data_str(linked, "download_expires_at")
            ) - datetime.fromisoformat(data_str(linked, "server_time"))
            assert timedelta(0) < left <= timedelta(seconds=900)
            assert await _link_audits(pool) == [("proj", UUID(red_id))]

    asyncio.run(_run())


@pytest.mark.parametrize("large", [False, True])
def test_the_content_comes_without_a_link_while_the_object_is_being_removed(
    migrated_url: str, large: bool
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            async with pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT object_key FROM artifacts WHERE id = %s", (red_id,)
                )
                (key,) = await cur.fetchone() or ("",)
                assert await begin_removal(conn, [key])
            store = _SearchStore(b"panic", size=_MAX_WINDOWED_FETCH_BYTES + 1 if large else None)
            resp = await _get(
                pool, _ctx(), artifact_id=red_id, store_factory=lambda: store, download_link=True
            )
            assert resp.status == "available"
            assert resp.data["download_unavailable"] == "being_removed"
            assert "download_uri" not in resp.refs
            assert ("content" in resp.data) is not large
            assert await _link_audits(pool) == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM artifacts WHERE id = %s",
        "UPDATE systems SET project = 'other' FROM artifacts a WHERE a.id = %s",
        "UPDATE artifacts SET sensitivity = 'sensitive' WHERE id = %s",
    ],
    ids=["removed", "moved to another project", "no longer redacted"],
)
def test_what_changed_while_the_link_was_signed_is_noticed(migrated_url: str, change: str) -> None:
    removed_meanwhile = change.startswith("DELETE")

    class Store(_SearchStore):
        def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
            if removed_meanwhile:
                commit_soon(migrated_url, change, (red_id,))
            else:
                with psycopg.connect(migrated_url) as conn:
                    conn.execute(change.encode(), (red_id,))
            return super().presign_get(key, expires_in=expires_in, version_id=version_id)

    red_id = ""

    async def _run() -> None:
        nonlocal red_id
        async with _pool(migrated_url) as pool:
            _, _, red_id = await _seed_system_with_artifacts(pool)
            resp = await _get(
                pool,
                _ctx(),
                artifact_id=red_id,
                store_factory=lambda: Store(b"panic"),
                download_link=True,
            )
            assert resp.error_category == "not_found"
            assert resp.refs == {}
            assert await _link_audits(pool) == []

    asyncio.run(_run())
