"""Every reader of a published vmcore reads the version that capture recorded (#3943)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import NamedTuple
from urllib.request import urlopen

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import ArtifactWriteRequest, FetchedArtifact
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.auth import RequestContext
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.catalog.artifacts.raw_fetch import RawAsset, fetch_raw
from kdive.mcp.tools.catalog.artifacts.reads import ArtifactsGetRequest, artifacts_get
from kdive.mcp.tools.debug.introspection.offline import introspect_from_vmcore
from kdive.mcp.tools.lifecycle.vmcore.handlers import VmcoreHandlers
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime as build_fault_inject_runtime
from kdive.security.authz.rbac import Role, RoleDenied
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore
from tests.capture_store import journal_existing_test_pair
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.systems_support import provider_resolver
from tests.store.conftest import minio_store as minio_store

_RECORDED, _NEWER = b"recorded evidence", b"another object, written later"


class _Core(NamedTuple):
    run_id: str
    redacted_id: str
    keys: tuple[str, str]
    versions: tuple[str, str]


def _ctx(role: Role) -> RequestContext:
    return RequestContext(
        principal="u", agent_session="s", projects=("proj",), roles={"proj": role}
    )


def _put(store: ObjectStore, run_id: str, name: str, data: bytes, sens: Sensitivity) -> str:
    return store.put_artifact(
        ArtifactWriteRequest(
            tenant="local",
            owner_kind="runs",
            owner_id=run_id,
            name=name,
            data=data,
            sensitivity=sens,
            retention_class="vmcore",
        )
    ).version_id


async def _published_core(pool: AsyncConnectionPool, store: ObjectStore) -> _Core:
    """Publish a pair, then write a newer version under each of its keys."""
    system_id = await seed_crashed_system(pool)
    run_id = await seed_run_on_system(
        pool, system_id, debuginfo_ref="k/runs/r/vmlinux", build_id="deadbeef"
    )
    raw_name = "vmcore-host_dump"
    raw_key = f"local/runs/{run_id}/{raw_name}"
    objects = ((raw_name, Sensitivity.SENSITIVE), (raw_name + "-redacted", Sensitivity.REDACTED))
    raw, redacted = (_put(store, run_id, name, _RECORDED, sens) for name, sens in objects)
    for name, sens in objects:
        _put(store, run_id, name, _NEWER, sens)
    async with pool.connection() as conn:
        await journal_existing_test_pair(conn, run_id, raw_key, method=CaptureMethod.HOST_DUMP)
        await conn.execute(
            "UPDATE vmcore_capture_executions SET raw_version_id=%s, redacted_version_id=%s "
            "WHERE run_id=%s",
            (raw, redacted, run_id),
        )
        row = await (
            await conn.execute(
                "SELECT id FROM artifacts WHERE object_key=%s", (redacted_key(raw_key),)
            )
        ).fetchone()
    assert row is not None
    return _Core(run_id, str(row[0]), (raw_key, redacted_key(raw_key)), (raw, redacted))


def redacted_key(raw_key: str) -> str:
    return raw_key + "-redacted"


def _check(url: str, store: ObjectStore, body: Callable[..., Awaitable[None]]) -> None:
    async def run() -> None:
        async with AsyncConnectionPool(url, min_size=1, max_size=4, open=False) as pool:
            core = await _published_core(pool, store)
            try:
                await body(pool, core)
            finally:
                for key in core.keys:
                    for version in store.capture_exact_versions(key, 20).targets:
                        store.delete_version(key, version.version_id)

    asyncio.run(run())


async def _get(
    pool: AsyncConnectionPool, core: _Core, store: ObjectStore, **request: object
) -> ToolResponse:
    return await artifacts_get(
        pool,
        _ctx(Role.VIEWER),
        request=ArtifactsGetRequest.model_validate({"artifact_id": core.redacted_id, **request}),
        store_factory=lambda: store,
    )


async def _raw(pool: AsyncConnectionPool, core: _Core, store: ObjectStore) -> ToolResponse:
    return await fetch_raw(
        pool,
        _ctx(Role.CONTRIBUTOR),
        run_id=core.run_id,
        asset=RawAsset.VMCORE,
        store_factory=lambda: store,
    )


def _download(response: ToolResponse) -> bytes:
    with urlopen(response.refs["download_uri"], timeout=10) as reply:  # noqa: S310 - test store
        return reply.read()


def _assert_gone(response: ToolResponse) -> None:
    assert response.error_category == ErrorCategory.STALE_HANDLE
    assert response.data["reason"] == "vmcore_version_gone"
    assert response.retryable is False
    assert response.refs == {}
    assert response.suggested_next_actions == ["runs.get"]


def test_redacted_read_and_link_use_the_recorded_version(
    migrated_url: str, minio_store: ObjectStore
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        response = await _get(pool, core, minio_store, download_link=True)
        assert response.data["content"] == _RECORDED.decode()
        assert await asyncio.to_thread(_download, response) == _RECORDED
        found = await _get(pool, core, minio_store, find="recorded")
        assert found.data["match_found"] is True

    _check(migrated_url, minio_store, body)


def test_raw_link_uses_the_recorded_version(migrated_url: str, minio_store: ObjectStore) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        response = await _raw(pool, core, minio_store)
        assert await asyncio.to_thread(_download, response) == _RECORDED

    _check(migrated_url, minio_store, body)


@pytest.mark.parametrize("request_args", [{}, {"find": "another"}, {"download_link": True}])
def test_redacted_read_refuses_when_the_recorded_version_is_gone(
    migrated_url: str, minio_store: ObjectStore, request_args: dict[str, object]
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        minio_store.delete_version(core.keys[1], core.versions[1])
        _assert_gone(await _get(pool, core, minio_store, **request_args))

    _check(migrated_url, minio_store, body)


def test_raw_link_refuses_when_the_recorded_version_is_gone(
    migrated_url: str, minio_store: ObjectStore
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        minio_store.delete_version(core.keys[0], core.versions[0])
        _assert_gone(await _raw(pool, core, minio_store))

    _check(migrated_url, minio_store, body)


def test_version_deleted_between_the_two_store_reads_is_refused(
    migrated_url: str, minio_store: ObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        original = minio_store.get_artifact

        def deleted_first(
            key: str, etag: str | None, *, version_id: str | None = None
        ) -> FetchedArtifact:
            minio_store.delete_version(core.keys[1], core.versions[1])
            return original(key, etag, version_id=version_id)

        monkeypatch.setattr(minio_store, "get_artifact", deleted_first)
        _assert_gone(await _get(pool, core, minio_store))

    _check(migrated_url, minio_store, body)


def _store_down(*_args: object, **_kwargs: object) -> object:
    raise CategorizedError("store down", category=ErrorCategory.INFRASTRUCTURE_FAILURE)


def test_store_outage_is_not_reported_as_a_lost_version(
    migrated_url: str, minio_store: ObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        monkeypatch.setattr(minio_store, "head", _store_down)
        response = await _get(pool, core, minio_store)
        assert response.data["content_unavailable"] == "store_error"
        raw = await _raw(pool, core, minio_store)
        assert raw.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE
        assert raw.data.get("reason") != "vmcore_version_gone" and raw.refs == {}

    _check(migrated_url, minio_store, body)


def test_redacted_read_without_a_published_pair_is_not_found(
    migrated_url: str, minio_store: ObjectStore
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE vmcore_capture_executions SET state='retiring' WHERE run_id=%s",
                (core.run_id,),
            )
        response = await _get(pool, core, minio_store)
        assert response.error_category == ErrorCategory.NOT_FOUND and response.refs == {}

    _check(migrated_url, minio_store, body)


def _end_reader_session(url: str) -> None:
    """Terminate the session that holds the Run lock while its read is still running."""
    with psycopg.connect(url, autocommit=True) as conn:
        ended = conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname=current_database() AND state='idle in transaction'"
        ).fetchall()
    assert ended == [(True,)]


def test_redacted_content_is_discarded_after_session_loss(
    migrated_url: str, minio_store: ObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        original = minio_store.get_artifact

        def read(key: str, etag: str | None, *, version_id: str | None = None) -> FetchedArtifact:
            fetched = original(key, etag, version_id=version_id)
            _end_reader_session(migrated_url)
            return fetched

        monkeypatch.setattr(minio_store, "get_artifact", read)
        response = await _get(pool, core, minio_store)
        assert response.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE
        assert response.data == {} and response.refs == {}

    _check(migrated_url, minio_store, body)


type _Analyze = Callable[[AsyncConnectionPool, _Core, ProviderRuntime], Awaitable[ToolResponse]]


def _fake_provider(store: ObjectStore) -> ProviderRuntime:
    return build_fault_inject_runtime(store=store, invocation=ProviderInvocation.synchronous())


async def _introspect(
    pool: AsyncConnectionPool, core: _Core, runtime: ProviderRuntime
) -> ToolResponse:
    return await introspect_from_vmcore(
        pool,
        _ctx(Role.VIEWER),
        run_id=core.run_id,
        introspector=runtime.vmcore_introspector,
    )


async def _postmortem(
    pool: AsyncConnectionPool, core: _Core, runtime: ProviderRuntime
) -> ToolResponse:
    handlers = VmcoreHandlers(
        resolver=provider_resolver(crash_postmortem=runtime.crash_postmortem),
        secret_registry=SecretRegistry(),
    )
    return await handlers.postmortem_crash(pool, _ctx(Role.CONTRIBUTOR), run_id=core.run_id)


_ANALYZERS = pytest.mark.parametrize("analyze", [_introspect, _postmortem])


@_ANALYZERS
def test_analysis_reads_the_recorded_version(
    migrated_url: str,
    minio_store: ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
    analyze: _Analyze,
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        original, read = minio_store.get_artifact, list[tuple[str, bytes]]()

        def record(key: str, etag: str | None, *, version_id: str | None = None) -> FetchedArtifact:
            fetched = original(key, etag, version_id=version_id)
            read.append((key, fetched.data))
            return fetched

        monkeypatch.setattr(minio_store, "get_artifact", record)
        response = await analyze(pool, core, _fake_provider(minio_store))
        assert response.status != "error"
        assert read == [(core.keys[0], _RECORDED)]

    _check(migrated_url, minio_store, body)


@_ANALYZERS
def test_analysis_refuses_when_the_recorded_version_is_gone(
    migrated_url: str, minio_store: ObjectStore, analyze: _Analyze
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        minio_store.delete_version(core.keys[0], core.versions[0])
        _assert_gone(await analyze(pool, core, _fake_provider(minio_store)))

    _check(migrated_url, minio_store, body)


@_ANALYZERS
def test_analysis_does_not_call_an_outage_a_lost_version(
    migrated_url: str,
    minio_store: ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
    analyze: _Analyze,
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        monkeypatch.setattr(minio_store, "get_artifact", _store_down)
        response = await analyze(pool, core, _fake_provider(minio_store))
        assert response.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE
        assert response.data.get("reason") != "vmcore_version_gone"

    _check(migrated_url, minio_store, body)


@_ANALYZERS
def test_analysis_is_discarded_after_session_loss(
    migrated_url: str,
    minio_store: ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
    analyze: _Analyze,
) -> None:
    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        original = minio_store.get_artifact

        def read(key: str, etag: str | None, *, version_id: str | None = None) -> FetchedArtifact:
            fetched = original(key, etag, version_id=version_id)
            _end_reader_session(migrated_url)
            return fetched

        monkeypatch.setattr(minio_store, "get_artifact", read)
        response = await analyze(pool, core, _fake_provider(minio_store))
        assert response.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE
        assert response.data == {} and response.refs == {}

    _check(migrated_url, minio_store, body)


def test_each_reader_keeps_its_role(migrated_url: str, minio_store: ObjectStore) -> None:
    """A viewer reads redacted output and offline drgn; the raw core and crash need more."""

    async def body(pool: AsyncConnectionPool, core: _Core) -> None:
        runtime = _fake_provider(minio_store)
        assert (await _get(pool, core, minio_store)).status == "available"
        assert (await _introspect(pool, core, runtime)).status != "error"
        with pytest.raises(RoleDenied):
            await fetch_raw(
                pool,
                _ctx(Role.VIEWER),
                run_id=core.run_id,
                asset=RawAsset.VMCORE,
                store_factory=lambda: minio_store,
            )
        handlers = VmcoreHandlers(
            resolver=provider_resolver(crash_postmortem=runtime.crash_postmortem),
            secret_registry=SecretRegistry(),
        )
        with pytest.raises(RoleDenied):
            await handlers.postmortem_crash(pool, _ctx(Role.VIEWER), run_id=core.run_id)

    _check(migrated_url, minio_store, body)
