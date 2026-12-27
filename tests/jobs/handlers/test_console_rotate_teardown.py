"""Tests for the reclaim of console parts and the rotation cursor at System teardown (#892, #3989).

Drives ``teardown_handler`` against a migrated Postgres connection and an in-memory object store.
A failed deletion or an empty System still lets teardown succeed (best-effort).
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.console.cursor import ZERO, read_cursor
from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    HeadResult,
    StoredArtifact,
)
from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import AllocationState, SystemState
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers import systems as systems_handlers
from kdive.jobs.handlers.console import console_rotate
from kdive.jobs.payloads import Authorizing, ConsoleRotatePayload, TeardownPayload
from kdive.store.objectstore import ObjectStore
from tests.adversarial.conftest import seed_allocation, seed_resource
from tests.clock import STORE_MTIME
from tests.mcp.systems_support import provider_resolver
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_DT = datetime(2026, 1, 1, tzinfo=UTC)
_CONSOLE = b"console-line payload bytes\n" * 6000  # ~158 KiB -> several 64 KiB parts


class _FakeStore:
    """In-memory object store with rotation and bounded retired-key reclaim support."""

    def __init__(self, *, fail_delete: bool = False) -> None:
        self.objects: dict[str, tuple[bytes, Sensitivity, str, str | None]] = {}
        self.deleted: list[str] = []
        self._fail_delete = fail_delete

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        key = request.key()
        self.objects[key] = (
            request.data,
            request.sensitivity,
            request.retention_class,
            request.content_encoding,
        )
        etag = hashlib.sha256(request.data).hexdigest()
        return StoredArtifact(
            key, etag, request.sensitivity, request.retention_class, version_id="test-version"
        )

    def head(self, key: str) -> HeadResult | None:
        if key not in self.objects:
            return None
        data, sensitivity, _retention, enc = self.objects[key]
        return HeadResult(
            size_bytes=len(data),
            checksum_sha256=None,
            etag="etag",
            sensitivity=sensitivity,
            content_encoding=enc,
            last_modified=STORE_MTIME,
            version_id="test-version",
        )

    def delete_retired_key_batch(self, key: str, limit: int) -> bool:
        assert limit == 20
        if self._fail_delete:
            raise CategorizedError(
                f"retired-key batch for {key!r} failed: simulated outage",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"key": key},
            )
        self.deleted.append(key)
        self.objects.pop(key, None)
        return True


async def _claimed_teardown(pool: AsyncConnectionPool, system_id: UUID) -> Job:
    """A new claimed teardown; a repeat teardown of one System is a later request."""
    async with pool.connection() as conn:
        return await enqueue_and_claim(
            conn,
            JobKind.TEARDOWN,
            TeardownPayload(system_id=str(system_id)),
            Authorizing(principal="alice", agent_session="s", project="proj"),
            f"{system_id}:teardown:{uuid4()}",
        )


class _Provisioner:
    """A teardown-only fake provider; records the reaped domain name."""

    def __init__(self) -> None:
        self.torn_down: list[str] = []

    def teardown(self, domain_name: str) -> None:
        self.torn_down.append(domain_name)


async def _seed_ready_system(pool: AsyncConnectionPool) -> UUID:
    async with pool.connection() as conn:
        resource = await seed_resource(conn, cap=4)
        allocation = await seed_allocation(conn, resource.id, AllocationState.ACTIVE)
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="alice",
                agent_session="s",
                project="proj",
                allocation_id=allocation.id,
                state=SystemState.READY,
                provisioning_profile={},
            ),
        )
    return system.id


async def _rotate(
    pool: AsyncConnectionPool, worker_dsn: str, store: _FakeStore, system_id: UUID
) -> None:
    async with pool.connection() as conn:
        job = await enqueue_and_claim(
            conn,
            JobKind.CONSOLE_ROTATE,
            ConsoleRotatePayload(system_id=str(system_id)),
            Authorizing(principal="reconciler", project="local"),
            f"console_rotate:{system_id}",
        )
    async with await psycopg.AsyncConnection.connect(worker_dsn) as conn:
        await run_claimed(
            console_rotate.console_rotate_handler,
            conn,
            job,
            artifact_store=cast(ObjectStore, store),
        )


async def _teardown(
    pool: AsyncConnectionPool, worker_dsn: str, store: _FakeStore, system_id: UUID
) -> str:
    job = await _claimed_teardown(pool, system_id)
    prov = _Provisioner()
    resolver = provider_resolver(provisioner=prov)
    async with (
        AsyncConnectionPool(worker_dsn, min_size=1, max_size=2, open=False) as worker_pool,
        worker_pool.connection() as conn,
    ):
        result = await run_claimed(
            systems_handlers.teardown_handler,
            conn,
            job,
            resolver=resolver,
            artifact_store=cast(ObjectStore, store),
        )
    assert prov.torn_down, "domain must still be reaped"
    return cast(str, result)


async def _part_rows(pool: AsyncConnectionPool, system_id: UUID) -> list[str]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT object_key FROM artifacts WHERE owner_kind = 'systems' AND owner_id = %s "
            "ORDER BY object_key",
            (system_id,),
        )
        return [row[0] for row in await cur.fetchall()]


def test_teardown_reclaims_console_parts_and_cursor(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> tuple[list[str], list[str], list[str]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            log = tmp_path / f"{system_id}.log"
            log.write_bytes(_CONSOLE)
            monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)
            store = _FakeStore()
            await _rotate(pool, worker_dsn, store, system_id)
            before = await _part_rows(pool, system_id)
            async with pool.connection() as conn:
                assert await read_cursor(conn, system_id) != ZERO
            await _teardown(pool, worker_dsn, store, system_id)
            after = await _part_rows(pool, system_id)
            objects_after = [k for k in store.objects if "console-part-" in k]
            async with pool.connection() as conn:
                assert await read_cursor(conn, system_id) == ZERO
            return before, after, objects_after

    before, after, objects_after = asyncio.run(_run())

    assert any("console-part-" in key for key in before), "rotation must seal at least one part row"
    assert [k for k in after if "console-part-" in k] == [], "console-part rows must be reclaimed"
    # The part objects (not just their rows) are removed once their complete retired-key batch ends.
    assert objects_after == [], "console-part objects must be deleted from the store"


async def _seed_sysrq_artifact(
    pool: AsyncConnectionPool, store: _FakeStore, system_id: UUID
) -> str:
    name = f"sysrq-diagnostic-{uuid4()}"
    stored = store.put_artifact(
        ArtifactWriteRequest(
            tenant="local",
            owner_kind="systems",
            owner_id=str(system_id),
            name=name,
            data=b"sysrq dump\n",
            sensitivity=Sensitivity.REDACTED,
            retention_class="console",
        )
    )
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('systems', %s, %s, %s, 'redacted', 'console')",
            (system_id, stored.key, stored.etag),
        )
    return stored.key


def test_teardown_reclaims_sysrq_diagnostic_artifacts(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> tuple[list[str], list[str], bool]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            store = _FakeStore()
            key = await _seed_sysrq_artifact(pool, store, system_id)
            assert key in store.objects
            before = await _part_rows(pool, system_id)
            await _teardown(pool, worker_dsn, store, system_id)
            after = await _part_rows(pool, system_id)
            return before, after, key in store.objects

    before, after, still_present = asyncio.run(_run())

    assert any("sysrq-diagnostic-" in key for key in before), "fixture must seed a sysrq artifact"
    assert [k for k in after if "sysrq-diagnostic-" in k] == [], "sysrq rows must be reclaimed"
    assert not still_present, "sysrq object must be deleted at teardown"


def test_teardown_retains_only_incomplete_console_and_sysrq_rows(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> list[tuple[str, int]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            store = _FakeStore()
            console_key = f"local/systems/{system_id}/console-part-retained"
            sysrq_key = await _seed_sysrq_artifact(pool, store, system_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                    "retention_class) VALUES ('systems', %s, %s, 'etag', 'redacted', 'console')",
                    (system_id, console_key),
                )
            store.objects[console_key] = (b"console", Sensitivity.REDACTED, "console", None)

            class _SequencedStore(_FakeStore):
                def __init__(self) -> None:
                    super().__init__()
                    self.outcomes: dict[str, list[bool | Exception]] = {
                        console_key: [
                            False,
                            CategorizedError(
                                "delete failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE
                            ),
                            True,
                        ],
                        sysrq_key: [True],
                    }
                    self.calls: list[tuple[str, int]] = []

                def delete_retired_key_batch(self, key: str, limit: int) -> bool:
                    self.calls.append((key, limit))
                    outcome = self.outcomes.get(key, [True]).pop(0)
                    if isinstance(outcome, Exception):
                        raise outcome
                    if outcome:
                        self.objects.pop(key, None)
                    return outcome

            retained = _SequencedStore()
            retained.objects = store.objects
            for expected_rows in ([console_key], [console_key], []):
                assert await _teardown(pool, worker_dsn, retained, system_id) is not None
                assert await _part_rows(pool, system_id) == expected_rows
            return retained.calls

    calls = asyncio.run(_run())
    assert calls.count((calls[0][0], 20)) == 3
    assert all(limit == 20 for _key, limit in calls)


def test_teardown_retains_sysrq_row_until_retired_key_batch_completes(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> tuple[str, list[tuple[str, int]]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            base = _FakeStore()
            sysrq_key = await _seed_sysrq_artifact(pool, base, system_id)

            class _SequencedStore(_FakeStore):
                def __init__(self) -> None:
                    super().__init__()
                    self.outcomes: list[bool | Exception] = [
                        False,
                        CategorizedError(
                            "delete failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE
                        ),
                        True,
                    ]
                    self.calls: list[tuple[str, int]] = []

                def delete_retired_key_batch(self, key: str, limit: int) -> bool:
                    self.calls.append((key, limit))
                    if key != sysrq_key:
                        return True
                    outcome = self.outcomes.pop(0)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

            store = _SequencedStore()
            store.objects = base.objects
            for expected_rows in ([sysrq_key], [sysrq_key], []):
                assert await _teardown(pool, worker_dsn, store, system_id) is not None
                assert await _part_rows(pool, system_id) == expected_rows
            return sysrq_key, store.calls

    key, calls = asyncio.run(_run())
    assert [call for call in calls if call[0] == key] == [(key, 20)] * 3


def test_teardown_does_not_reclaim_the_shared_uploaded_rootfs(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    # The investigation-scoped uploaded rootfs is a SHARED, investigation-owned object (ADR-0441):
    # teardown must NOT delete its object or row — that is the reconciler sweeps' job under the
    # overlay-absence gate. A per-System teardown delete would drop a base a sibling still boots.
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> tuple[list[str], bool]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            store = _FakeStore()
            inv_id = uuid4()
            key = f"local/investigations/{inv_id}/rootfs-token"
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO investigations (id, principal, project, title, state) "
                    "VALUES (%s, 'p', 'proj', 't', 'open')",
                    (inv_id,),
                )
                await conn.execute(
                    "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, "
                    "sensitivity, retention_class) "
                    "VALUES ('investigations', %s, %s, 'e', 'sensitive', 'rootfs')",
                    (inv_id, key),
                )
            await _teardown(pool, worker_dsn, store, system_id)
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT 1 FROM artifacts WHERE object_key = %s", (key,))
                row_present = await cur.fetchone() is not None
            return store.deleted, row_present

    deleted, row_present = asyncio.run(_run())

    assert row_present, "the shared investigation-owned rootfs row must survive a System teardown"
    assert all("rootfs-" not in key for key in deleted), "the shared base must not be deleted"


def test_teardown_succeeds_with_nothing_to_clean(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> tuple[str, list[str], list[str]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            store = _FakeStore()
            result = await _teardown(pool, worker_dsn, store, system_id)
            return result, await _part_rows(pool, system_id), store.deleted

    result, rows, deleted = asyncio.run(_run())

    assert result is not None, "teardown must succeed with no console artifacts present"
    assert rows == []
    assert deleted == []


def test_teardown_survives_store_delete_failure(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_dsn = authority_role_dsns("kdive_worker")

    async def _run() -> tuple[str, list[str]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool)
            log = tmp_path / f"{system_id}.log"
            log.write_bytes(_CONSOLE)
            monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)
            await _rotate(pool, worker_dsn, _FakeStore(), system_id)
            failing = _FakeStore(fail_delete=True)
            result = await _teardown(pool, worker_dsn, failing, system_id)
            # Object delete failed before the row delete, so #768 can still reclaim the rows.
            return result, await _part_rows(pool, system_id)

    result, rows = asyncio.run(_run())

    assert result is not None, "a store delete failure must not fail the teardown job"
    assert any("console-part-" in key for key in rows), "rows survive a failed object delete"
