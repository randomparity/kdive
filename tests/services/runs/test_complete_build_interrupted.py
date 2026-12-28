"""Interrupted uploads against the publication of an external build (#3942, ADR-0902).

Late objects, lost replies and lost servers, each on one store that keeps every version of an
object, with the production validator. What a Run publishes must be the bytes that were checked.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import threading
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import (
    HeadResult,
    MultipartCompletion,
    ObjectVersion,
    PresignedUpload,
    PresignPutRequest,
    VersionBatch,
    VersionPage,
    chunk_key,
)
from kdive.artifacts.uploads import upload_manifest
from kdive.artifacts.uploads.uploads import ChunkEntry, ManifestEntry
from kdive.domain.capacity.state import RunState
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.catalog.artifacts import uploads as upload_tools
from kdive.mcp.tools.lifecycle.runs.cancel import cancel_run
from kdive.mcp.tools.lifecycle.runs.complete_build import CompleteBuildHandlers
from kdive.reconciler.cleanup.uploads.uploads import repair_abandoned_uploads
from tests.clock import STORE_MTIME
from tests.mcp.complete_build_support import (
    ctx,
    elf_with_build_id,
    pool,
    run_by_id,
    seed_external_run_with_manifest,
    valid_combined_kernel_tar,
)
from tests.mcp.systems_support import provider_resolver

_KERNEL = valid_combined_kernel_tar()
_SPLIT = len(_KERNEL) // 2
_CHUNKS = (_KERNEL[:_SPLIT], _KERNEL[_SPLIT:])
# A gzip stream may carry a second, empty member: other bytes with the same valid content.
_OTHER_KERNEL = _KERNEL + gzip.compress(b"")
_BUILD_ID = "0123456789abcdef"


def _sha256(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def _single(name: str, data: bytes) -> ManifestEntry:
    return ManifestEntry(name, _sha256(data), len(data))


def _chunked(chunks: Sequence[bytes]) -> ManifestEntry:
    return ManifestEntry(
        "kernel",
        _sha256(b"".join(chunks)),
        sum(map(len, chunks)),
        chunks=tuple(ChunkEntry(_sha256(chunk), len(chunk)) for chunk in chunks),
    )


class _ServerLost(BaseException):
    """The server process ends here: no handler of the finalize may turn this into a reply."""


class _VersionedStore:
    """Keep every version of every object, and interrupt one call where a test asks for it.

    ``before[operation]`` runs once, before the first such call. ``lose_reply`` names operations
    whose next call takes effect but reports a transport failure.
    """

    def __init__(self) -> None:
        self.versions: dict[str, list[tuple[str, bytes, str | None]]] = {}
        self.before: dict[str, Callable[[], object]] = {}
        self.lose_reply: set[str] = set()
        self._uploads: dict[str, dict[int, bytes]] = {}
        self._issued = 0

    def put(self, key: str, data: bytes) -> str:
        return self._store(key, data, _sha256(data))

    def content(self, key: str, version_id: str) -> bytes:
        return next(data for version, data, _ in self.versions[key] if version == version_id)

    def _store(self, key: str, data: bytes, checksum: str | None) -> str:
        self._issued += 1
        version_id = f"v{self._issued}"
        self.versions.setdefault(key, []).append((version_id, data, checksum))
        return version_id

    def _reach(self, operation: str) -> None:
        hook = self.before.pop(operation, None)
        if hook is not None:
            hook()

    def _select(self, key: str, version_id: str | None) -> tuple[str, bytes, str | None] | None:
        history = self.versions.get(key, [])
        if version_id is None:
            return history[-1] if history else None
        return next((entry for entry in history if entry[0] == version_id), None)

    def head(self, key: str, *, version_id: str | None = None) -> HeadResult | None:
        found = self._select(key, version_id)
        if found is None:
            return None
        version, data, checksum = found
        return HeadResult(len(data), checksum, f"etag-{version}", STORE_MTIME, version)

    def get_range(
        self, key: str, *, start: int, length: int, version_id: str | None = None
    ) -> bytes:
        self._reach("get_range")
        found = self._select(key, version_id)
        assert found is not None
        return found[1][start : start + length]

    def delete_version(self, key: str, version_id: str) -> None:
        self._reach("delete_version")
        kept = [entry for entry in self.versions.get(key, []) if entry[0] != version_id]
        self.versions[key] = kept
        if not kept:
            del self.versions[key]

    def create_multipart_upload(
        self, key: str, *, sensitivity: Sensitivity, retention_class: str
    ) -> str:
        del key, sensitivity, retention_class
        self._reach("create_multipart_upload")
        self._issued += 1
        upload_id = f"upload-{self._issued}"
        self._uploads[upload_id] = {}
        return upload_id

    def upload_part_copy(
        self,
        key: str,
        upload_id: str,
        *,
        part_number: int,
        source_key: str,
        source_version_id: str,
    ) -> str:
        del key
        self._uploads[upload_id][part_number] = self.content(source_key, source_version_id)
        return f"part-{part_number}"

    def complete_multipart_upload(
        self, key: str, upload_id: str, parts: Sequence[tuple[int, str]]
    ) -> MultipartCompletion:
        stored = self._uploads.pop(upload_id)
        version_id = self._store(key, b"".join(stored[number] for number, _ in parts), None)
        if "complete_multipart_upload" in self.lose_reply:
            self.lose_reply.remove("complete_multipart_upload")
            raise CategorizedError(
                "complete_multipart_upload failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE
            )
        return MultipartCompletion(f"etag-{version_id}", version_id)

    def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        del key
        if self._uploads.pop(upload_id, None) is None:
            raise CategorizedError(
                "abort_multipart_upload failed: NoSuchUpload",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            )

    def presign_put(self, request: PresignPutRequest) -> PresignedUpload:
        return PresignedUpload(f"https://store.test/{request.key}", {})

    def _listed(self, key: str) -> tuple[ObjectVersion, ...]:
        history = self.versions.get(key, [])
        return tuple(
            ObjectVersion(
                key, version, STORE_MTIME, f"etag-{version}", version == history[-1][0], False
            )
            for version, _, _ in history
        )

    def iter_prefix_version_pages(self, prefix: str) -> Iterator[VersionPage]:
        keys = sorted(key for key in self.versions if key.startswith(prefix))
        yield VersionPage(tuple(v for key in keys for v in self._listed(key)), False, None, None)

    def capture_exact_versions(self, key: str, limit: int) -> VersionBatch:
        targets = self._listed(key)
        assert len(targets) <= limit
        return VersionBatch(key, targets, True)

    def delete_batch(self, batch: VersionBatch) -> bool:
        for target in batch.targets:
            self.delete_version(target.key, target.version_id)
        return True


def _prefix(run_id: UUID) -> str:
    return f"local/runs/{run_id}/"


async def _seed(
    conn_pool: AsyncConnectionPool, store: _VersionedStore, *, chunked: bool
) -> tuple[UUID, str]:
    """Seed a Run whose declared kernel is uploaded; return its id and its final kernel key."""
    entry = _chunked(_CHUNKS) if chunked else _single("kernel", _KERNEL)
    run_id = await seed_external_run_with_manifest(conn_pool, entries=[entry])
    prefix = _prefix(run_id)
    if chunked:
        for number, chunk in enumerate(_CHUNKS, start=1):
            store.put(chunk_key(prefix, "kernel", number), chunk)
    else:
        store.put(f"{prefix}kernel", _KERNEL)
    return run_id, f"{prefix}kernel"


async def _complete(
    conn_pool: AsyncConnectionPool,
    run_id: UUID,
    store: _VersionedStore,
    *,
    build_id: str | None = None,
    before_lock: Callable[[], object] = lambda: None,
) -> ToolResponse:
    """Call the tool on a server that knows nothing of earlier calls.

    A chunked finalize runs ``before_lock`` between its read of the manifest and its locks.
    """

    hooks = [before_lock]

    def _open_store() -> _VersionedStore:
        if hooks:
            hooks.pop()()
        return store

    handlers = CompleteBuildHandlers(object_store_factory=_open_store)
    return await handlers.complete_build(
        conn_pool, ctx(), str(run_id), build_id=build_id, cmdline="quiet"
    )


async def _rows(conn_pool: AsyncConnectionPool, run_id: UUID) -> dict[str, int]:
    """Count what a publication writes for the Run."""
    async with conn_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT (SELECT count(*) FROM run_steps WHERE run_id = %(run)s AND step = 'build'), "
            "(SELECT count(*) FROM artifacts a JOIN runs r ON r.id = %(run)s "
            " WHERE a.owner_id IN (r.id, r.investigation_id)), "
            "(SELECT count(*) FROM audit_log WHERE tool = 'runs.complete_build' "
            " AND object_id = %(run)s)",
            {"run": run_id},
        )
        row = await cur.fetchone()
    assert row is not None
    return dict(zip(("steps", "artifacts", "audits"), row, strict=True))


_NOTHING = {"steps": 0, "artifacts": 0, "audits": 0}
_ONE_PUBLICATION = {"steps": 1, "artifacts": 1, "audits": 1}


async def _published_version(conn_pool: AsyncConnectionPool, run_id: UUID) -> str:
    async with conn_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT result -> 'artifact_versions' ->> 'kernel' FROM run_steps "
            "WHERE run_id = %s AND step = 'build'",
            (run_id,),
        )
        row = await cur.fetchone()
    assert row is not None
    return row[0]


async def _expire_window(conn_pool: AsyncConnectionPool, run_id: UUID) -> None:
    async with conn_pool.connection() as conn:
        await conn.execute(
            "UPDATE upload_manifests SET deadline = now() - interval '1 second' "
            "WHERE owner_id = %s",
            (run_id,),
        )


@pytest.mark.parametrize(
    ("chunked", "operation", "late"),
    [
        pytest.param(True, "create_multipart_upload", "chunk", id="chunk-after-its-check"),
        pytest.param(True, "get_range", "kernel", id="assembled-kernel-during-validation"),
        pytest.param(True, "delete_version", "kernel", id="assembled-kernel-after-the-commit"),
        pytest.param(False, "get_range", "kernel", id="single-put-during-validation"),
    ],
)
def test_a_late_object_never_replaces_the_checked_version(
    migrated_url: str, chunked: bool, operation: str, late: str
) -> None:
    """An upload link of an earlier window stays valid, so another object can arrive at any time."""

    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=chunked)
            key = kernel_key if late == "kernel" else chunk_key(_prefix(run_id), "kernel", 1)
            store.before[operation] = lambda: store.put(key, b"late bytes")
            response = await _complete(conn_pool, run_id, store)

            assert response.status == "succeeded", response
            assert store.before == {}
            published = await _published_version(conn_pool, run_id)
            assert store.content(kernel_key, published) == _KERNEL
            assert store.versions[key][-1][1] == b"late bytes"

    asyncio.run(_run())


def test_a_lost_reply_of_the_assembly_publishes_nothing_until_the_retry(migrated_url: str) -> None:
    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=True)
            store.lose_reply.add("complete_multipart_upload")
            lost = await _complete(conn_pool, run_id, store)
            assert lost.error_category == ErrorCategory.INFRASTRUCTURE_FAILURE.value
            assert (await run_by_id(conn_pool, run_id)).state is RunState.CREATED
            assert await _rows(conn_pool, run_id) == _NOTHING
            unknown = store.versions[kernel_key][0][0]

            retry = await _complete(conn_pool, run_id, store)
            assert retry.status == "succeeded", retry
            assert await _rows(conn_pool, run_id) == _ONE_PUBLICATION
            published = await _published_version(conn_pool, run_id)
            assert published != unknown
            assert store.content(kernel_key, published) == _KERNEL

    asyncio.run(_run())


@pytest.mark.parametrize("chunked", [True, False])
def test_a_lost_reply_of_the_commit_is_answered_by_the_recorded_result(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, chunked: bool
) -> None:
    commit = psycopg.AsyncConnection.commit

    async def _commit_then_lose_the_reply(conn: psycopg.AsyncConnection[Any]) -> None:
        await commit(conn)
        raise psycopg.OperationalError("connection lost")

    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=chunked)

            def _arm() -> None:
                monkeypatch.setattr(psycopg.AsyncConnection, "commit", _commit_then_lose_the_reply)

            # Earlier commits on the pool must work, so the fault begins with the validation.
            store.before["get_range"] = _arm
            with pytest.raises(psycopg.OperationalError, match="connection lost"):
                await _complete(conn_pool, run_id, store)
            monkeypatch.undo()
            published = await _published_version(conn_pool, run_id)

            retry = await _complete(conn_pool, run_id, store)
            assert retry.status == "succeeded", retry
            assert retry.refs["kernel"] == kernel_key
            assert await _published_version(conn_pool, run_id) == published
            assert await _rows(conn_pool, run_id) == _ONE_PUBLICATION
            assert store.content(kernel_key, published) == _KERNEL

    asyncio.run(_run())


@pytest.mark.parametrize("chunked", [True, False])
def test_a_server_lost_before_the_commit_leaves_the_upload_to_the_next_one(
    migrated_url: str, chunked: bool
) -> None:
    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=chunked)
            store.before["get_range"] = _lose_server
            with pytest.raises(_ServerLost):
                await _complete(conn_pool, run_id, store)
            assert (await run_by_id(conn_pool, run_id)).state is RunState.CREATED
            assert await _rows(conn_pool, run_id) == _NOTHING

            retry = await _complete(conn_pool, run_id, store)
            assert retry.status == "succeeded", retry
            assert await _rows(conn_pool, run_id) == _ONE_PUBLICATION
            published = await _published_version(conn_pool, run_id)
            assert store.content(kernel_key, published) == _KERNEL

    asyncio.run(_run())


def _lose_server() -> None:
    raise _ServerLost


def test_a_server_lost_after_the_commit_leaves_only_the_chunks_to_the_reaper(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=True)
            store.before["delete_version"] = _lose_server
            with pytest.raises(_ServerLost):
                await _complete(conn_pool, run_id, store)
            published = await _published_version(conn_pool, run_id)
            assert len(store.versions) == 3

            retry = await _complete(conn_pool, run_id, store)
            assert retry.status == "succeeded", retry
            await _expire_window(conn_pool, run_id)
            async with conn_pool.connection() as conn:
                assert await repair_abandoned_uploads(conn, store) == 1
            async with conn_pool.connection() as conn:
                assert await upload_manifest.get_manifest(conn, "runs", run_id) is None
            assert list(store.versions) == [kernel_key]
            assert store.content(kernel_key, published) == _KERNEL
            assert await _rows(conn_pool, run_id) == _ONE_PUBLICATION

    asyncio.run(_run())


def test_a_cancel_during_the_validation_wins_over_a_single_put_finalize(migrated_url: str) -> None:
    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, _ = await _seed(conn_pool, store, chunked=False)
            loop = asyncio.get_running_loop()

            def _cancel() -> None:
                canceled = asyncio.run_coroutine_threadsafe(
                    cancel_run(conn_pool, ctx(), str(run_id)), loop
                ).result(timeout=30)
                assert canceled.status == RunState.CANCELED.value, canceled

            store.before["get_range"] = _cancel
            response = await _complete(conn_pool, run_id, store)
            assert response.data["current_status"] == RunState.CANCELED.value
            assert (await run_by_id(conn_pool, run_id)).state is RunState.CANCELED
            assert await _rows(conn_pool, run_id) == _NOTHING

    asyncio.run(_run())


def test_a_cancel_during_the_validation_waits_for_a_chunked_finalize(migrated_url: str) -> None:
    """The chunked finalize holds the Run lock from the assembly to its commit."""

    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, _ = await _seed(conn_pool, store, chunked=True)
            loop = asyncio.get_running_loop()
            cancels: list[Any] = []

            def _cancel() -> None:
                cancel = asyncio.run_coroutine_threadsafe(
                    cancel_run(conn_pool, ctx(), str(run_id)), loop
                )
                cancels.append(cancel)
                with pytest.raises(TimeoutError):
                    cancel.result(timeout=0.5)

            store.before["get_range"] = _cancel
            response = await _complete(conn_pool, run_id, store)
            canceled = await asyncio.wrap_future(cancels[0])
            assert response.status == "succeeded", response
            assert canceled.error_category == ErrorCategory.CONFLICT.value
            assert canceled.data["current_status"] == RunState.SUCCEEDED.value
            assert await _rows(conn_pool, run_id) == _ONE_PUBLICATION

    asyncio.run(_run())


def test_a_retry_checks_each_chunk_again_before_it_assembles(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=True)
            store.before["get_range"] = _lose_server
            with pytest.raises(_ServerLost):
                await _complete(conn_pool, run_id, store)
            assembled = list(store.versions[kernel_key])
            second = chunk_key(_prefix(run_id), "kernel", 2)
            store.put(second, bytes(len(_CHUNKS[1])))
            refused = await _complete(conn_pool, run_id, store)
            assert refused.error_category == ErrorCategory.BUILD_FAILURE.value
            assert store.versions[kernel_key] == assembled
            assert await _rows(conn_pool, run_id) == _NOTHING

            store.put(second, _CHUNKS[1])
            retry = await _complete(conn_pool, run_id, store)
            assert retry.status == "succeeded", retry
            published = await _published_version(conn_pool, run_id)
            assert store.content(kernel_key, published) == _KERNEL

    asyncio.run(_run())


_OTHER_BUILD_ID = "fedcba9876543210"


@pytest.mark.parametrize(
    ("kernel", "vmlinux", "build_id", "detail"),
    [
        pytest.param(
            valid_combined_kernel_tar(modules=False), None, None, "module", id="no-modules"
        ),
        pytest.param(
            _KERNEL,
            elf_with_build_id(bytes.fromhex(_OTHER_BUILD_ID)),
            _BUILD_ID,
            "declared build_id does not match",
            id="symbols-not-as-declared",
        ),
        pytest.param(
            _KERNEL,
            elf_with_build_id(bytes.fromhex(_OTHER_BUILD_ID)),
            _OTHER_BUILD_ID,
            "does not match boot/vmlinuz",
            id="symbols-of-another-kernel",
        ),
    ],
)
def test_a_retry_checks_symbols_and_modules_again(
    migrated_url: str,
    kernel: bytes,
    vmlinux: bytes | None,
    build_id: str | None,
    detail: str,
) -> None:
    """The first attempt is cut off after its assembly; the retry must not trust that object."""

    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            chunks = (kernel[:_SPLIT], kernel[_SPLIT:])
            entries = [_chunked(chunks)]
            if vmlinux is not None:
                entries.append(_single("vmlinux", vmlinux))
            run_id = await seed_external_run_with_manifest(conn_pool, entries=entries)
            prefix = _prefix(run_id)
            for number, chunk in enumerate(chunks, start=1):
                store.put(chunk_key(prefix, "kernel", number), chunk)
            if vmlinux is not None:
                store.put(f"{prefix}vmlinux", vmlinux)
            store.before["get_range"] = _lose_server
            with pytest.raises(_ServerLost):
                await _complete(conn_pool, run_id, store, build_id=build_id)
            assert f"{prefix}kernel" in store.versions

            refused = await _complete(conn_pool, run_id, store, build_id=build_id)
            assert refused.error_category == ErrorCategory.BUILD_FAILURE.value
            assert refused.detail is not None and detail in refused.detail
            assert (await run_by_id(conn_pool, run_id)).state is RunState.CREATED
            assert await _rows(conn_pool, run_id) == _NOTHING

    asyncio.run(_run())


type _OnPool = Callable[[AsyncConnectionPool], Awaitable[object]]


def _elsewhere(url: str, call: _OnPool) -> None:
    """Run ``call`` to its commit as another server would, while the finalize stands still."""
    failures: list[BaseException] = []

    async def _run() -> None:
        async with pool(url) as other:
            await call(other)

    def _target() -> None:
        try:
            asyncio.run(_run())
        except BaseException as exc:  # noqa: BLE001 - reported on the test's own thread
            failures.append(exc)

    thread = threading.Thread(target=_target)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert failures == []


async def _remint(
    conn_pool: AsyncConnectionPool, store: _VersionedStore, run_id: UUID, entry: ManifestEntry
) -> None:
    assert entry.chunks is not None
    declaration = {
        "name": entry.name,
        "sha256": entry.sha256,
        "size_bytes": entry.size_bytes,
        "chunks": [{"sha256": c.sha256, "size_bytes": c.size_bytes} for c in entry.chunks],
    }
    minted = await upload_tools.create_run_upload(
        conn_pool,
        ctx(),
        run_id=str(run_id),
        artifacts=[declaration],
        resolver=provider_resolver(),
        store=store,
    )
    assert minted.status == "upload_ready", minted


async def _window(conn_pool: AsyncConnectionPool, run_id: UUID) -> tuple[datetime, datetime]:
    async with conn_pool.connection() as conn:
        manifest = await upload_manifest.get_manifest(conn, "runs", run_id)
    assert manifest is not None
    return manifest.window_started_at, manifest.deadline


@pytest.mark.parametrize("same_declaration", [True, False])
def test_a_chunked_finalize_refuses_a_window_replaced_before_its_locks(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, same_declaration: bool
) -> None:
    """The refusal leaves the new window and every object alone, so the new upload completes."""
    # The mint accepts chunks only for objects above the 5 GiB limit of a single PUT.
    monkeypatch.setattr(upload_tools, "SINGLE_PUT_MAX_BYTES", 1)
    monkeypatch.setattr(upload_tools, "MIN_PART_BYTES", 1)
    kernel = _KERNEL if same_declaration else _OTHER_KERNEL
    chunks = _CHUNKS if same_declaration else (kernel[:_SPLIT], kernel[_SPLIT:])

    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=True)
            uploaded = {key: list(history) for key, history in store.versions.items()}
            started, _ = await _window(conn_pool, run_id)
            minted: list[tuple[datetime, datetime]] = []

            async def _replace(other: AsyncConnectionPool) -> None:
                await _remint(other, store, run_id, _chunked(chunks))
                minted.append(await _window(other, run_id))

            refused = await _complete(
                conn_pool, run_id, store, before_lock=lambda: _elsewhere(migrated_url, _replace)
            )
            assert refused.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            assert refused.data["reason"] == "upload_window_replaced"
            assert refused.suggested_next_actions == ["artifacts.create_run_upload"]
            assert minted[0][0] > started
            assert await _window(conn_pool, run_id) == minted[0]
            assert store.versions == uploaded
            assert await _rows(conn_pool, run_id) == _NOTHING

            if not same_declaration:
                for number, chunk in enumerate(chunks, start=1):
                    store.put(chunk_key(_prefix(run_id), "kernel", number), chunk)
            retry = await _complete(conn_pool, run_id, store)
            assert retry.status == "succeeded", retry
            published = await _published_version(conn_pool, run_id)
            assert store.content(kernel_key, published) == kernel

    asyncio.run(_run())


def test_an_extension_by_another_server_is_not_a_new_window(migrated_url: str) -> None:
    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, _ = await _seed(conn_pool, store, chunked=True)
            before = await _window(conn_pool, run_id)
            extended: list[datetime] = []

            async def _extend(other: AsyncConnectionPool) -> None:
                async with other.connection() as conn:
                    await upload_manifest.refresh_deadline(
                        conn, "runs", run_id, timedelta(hours=2), max_window=timedelta(hours=9)
                    )
                started, deadline = await _window(other, run_id)
                assert started == before[0]
                assert deadline > before[1]
                extended.append(deadline)

            response = await _complete(
                conn_pool, run_id, store, before_lock=lambda: _elsewhere(migrated_url, _extend)
            )
            assert len(extended) == 1
            assert response.status == "succeeded", response

    asyncio.run(_run())


def test_a_recorded_result_answers_before_the_replaced_window(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another server publishes the new window and is lost before it removes the manifest."""
    monkeypatch.setattr(upload_tools, "SINGLE_PUT_MAX_BYTES", 1)
    monkeypatch.setattr(upload_tools, "MIN_PART_BYTES", 1)

    async def _run() -> None:
        async with pool(migrated_url) as conn_pool:
            store = _VersionedStore()
            run_id, kernel_key = await _seed(conn_pool, store, chunked=True)
            started, _ = await _window(conn_pool, run_id)

            async def _replace_and_publish(other: AsyncConnectionPool) -> None:
                await _remint(other, store, run_id, _chunked(_CHUNKS))
                store.before["delete_version"] = _lose_server
                with pytest.raises(_ServerLost):
                    await _complete(other, run_id, store)

            response = await _complete(
                conn_pool,
                run_id,
                store,
                before_lock=lambda: _elsewhere(migrated_url, _replace_and_publish),
            )
            assert response.status == "succeeded", response
            assert response.refs["kernel"] == kernel_key
            assert await _rows(conn_pool, run_id) == _ONE_PUBLICATION
            assert len(store.versions[kernel_key]) == 1
            assert (await _window(conn_pool, run_id))[0] > started

    asyncio.run(_run())
