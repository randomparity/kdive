"""Worker handlers for snapshot/restore/delete (#1254, ADR-0378).

Drives the handlers directly against a migrated Postgres with a fake Snapshotter, so the
ledger/state transitions are exercised without a live guest.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import (
    ALLOCATIONS,
    RESOURCES,
    SNAPSHOTS,
    SYSTEMS,
    snapshot_by_name,
    snapshots_for_system,
)
from kdive.domain.capacity.state import (
    AllocationState,
    JobState,
    ResourceStatus,
    SnapshotState,
    SystemState,
)
from kdive.domain.catalog.resources import Resource, ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation, Snapshot, System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers.systems import (
    reprovision_handler,
    restore_handler,
    snapshot_delete_handler,
    snapshot_handler,
    teardown_handler,
)
from kdive.jobs.payloads import Authorizing, ReprovisionPayload, TeardownPayload
from kdive.jobs.provider_context import clear_provider_kind, take_provider_kind
from kdive.profiles.provisioning import ProvisioningProfile, profile_digest
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.shared.runtime_paths import domain_name_for
from kdive.security.audit import args_digest
from tests.mcp.systems_support import (
    PROVISIONING_PROFILE,
    FakeProvisioning,
    provider_resolver,
)
from tests.support.object_store import INERT_OBJECT_STORE
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_DT = datetime(2026, 7, 17, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _bind_worker_handler_calls(
    authority_role_dsns: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Replace every direct handler act in this module with its worker-login execution."""
    worker_dsn = authority_role_dsns("kdive_worker")

    def via_worker(handler: Any) -> Any:
        @functools.wraps(handler)
        async def call(_owner: AsyncConnection, *args: Any, **kwargs: Any) -> Any:
            worker_pool = _pool(worker_dsn)
            await worker_pool.open()
            try:
                async with worker_pool.connection() as worker:
                    await worker.set_autocommit(True)  # the worker runs handlers in autocommit
                    try:
                        result = await handler(worker, *args, **kwargs)
                    except Exception as error:
                        captured = error
                    else:
                        captured = None
                if captured is not None:
                    raise captured
                return result
            finally:
                await worker_pool.close()

        return call

    for name in (
        "snapshot_handler",
        "restore_handler",
        "snapshot_delete_handler",
        "teardown_handler",
        "reprovision_handler",
    ):
        monkeypatch.setitem(globals(), name, via_worker(globals()[name]))
    yield


class _FakeSnapshotter:
    def __init__(
        self, *, create_error: Exception | None = None, revert_error: Exception | None = None
    ) -> None:
        self.created: list[tuple[str, str, bool]] = []
        self.reverted: list[tuple[str, str, bool]] = []
        self.deleted: list[tuple[str, str]] = []
        self.deleted_all: list[str] = []
        self._create_error = create_error
        self._revert_error = revert_error

    def create(self, domain_name: str, name: str, *, include_memory: bool) -> None:
        self.created.append((domain_name, name, include_memory))
        if self._create_error is not None:
            raise self._create_error

    def revert(self, domain_name: str, name: str, *, start_paused: bool) -> None:
        self.reverted.append((domain_name, name, start_paused))
        if self._revert_error is not None:
            raise self._revert_error

    def delete(self, domain_name: str, name: str) -> None:
        self.deleted.append((domain_name, name))

    def delete_all(self, domain_name: str) -> None:
        self.deleted_all.append(domain_name)


async def _seed_system(
    pool: AsyncConnectionPool,
    state: SystemState,
    *,
    provisioning_profile: dict[str, object] | None = None,
    domain_name: str | None = "kdive-x",
) -> UUID:
    async with pool.connection() as conn:
        res = await RESOURCES.insert(
            conn,
            Resource(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                kind=ResourceKind.LOCAL_LIBVIRT,
                pool="local-libvirt",
                cost_class="local",
                status=ResourceStatus.AVAILABLE,
                host_uri="qemu:///system",
            ),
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
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                allocation_id=alloc.id,
                state=state,
                provisioning_profile=provisioning_profile or {},
                domain_name=domain_name,
            ),
        )
    return system.id


async def _seed_snapshot(
    pool: AsyncConnectionPool, system_id: UUID, name: str, state: SnapshotState
) -> UUID:
    async with pool.connection() as conn:
        row = await SNAPSHOTS.insert(
            conn,
            Snapshot(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                system_id=system_id,
                name=name,
                include_memory=True,
                state=state,
            ),
        )
    return row.id


def _job(kind: JobKind, system_id: UUID, payload: dict[str, object]) -> Job:
    return Job(
        id=uuid4(),
        created_at=_DT,
        updated_at=_DT,
        kind=kind,
        payload={"system_id": str(system_id), **payload},
        state=JobState.RUNNING,
        max_attempts=3,
        authorizing={"principal": "user-1", "agent_session": None, "project": "proj"},
        dedup_key=f"{system_id}:{kind.value}:x",
    )


async def _claimed_teardown(conn: AsyncConnection, system_id: UUID) -> Job:
    return await enqueue_and_claim(
        conn,
        JobKind.TEARDOWN,
        TeardownPayload(system_id=str(system_id)),
        Authorizing(principal="user-1", project="proj"),
        f"{system_id}:teardown",
    )


def _pool(url: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(url, min_size=1, max_size=2, open=False)


async def _sys_state(conn: AsyncConnection, sid: UUID) -> SystemState:
    row = await SYSTEMS.get(conn, sid)
    assert row is not None
    return row.state


async def _snap_state(conn: AsyncConnection, snap_id: UUID) -> SnapshotState:
    row = await SNAPSHOTS.get(conn, snap_id)
    assert row is not None
    return row.state


async def _audit_rows(conn: AsyncConnection, object_id: UUID) -> list[tuple[object, ...]]:
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT tool, object_kind, object_id, transition, args_digest, project "
            "FROM audit_log WHERE object_id = %s ORDER BY ts",
            (object_id,),
        )
        return list(await cur.fetchall())


def test_snapshot_success_drives_row_available_and_leaves_system_ready(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "before-bug", SnapshotState.CREATING)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            runtime = replace(
                resolver.resolve(ResourceKind.LOCAL_LIBVIRT),
                system_handle=lambda _id, _name: SystemHandle("snapshot-target"),
            )
            resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
            async with pool.connection() as conn:
                await snapshot_handler(
                    conn,
                    _job(
                        JobKind.SNAPSHOT,
                        sid,
                        {
                            "snapshot_id": str(snap_id),
                            "name": "before-bug",
                            "include_memory": True,
                        },
                    ),
                    resolver=resolver,
                )
                assert await _snap_state(conn, snap_id) is SnapshotState.AVAILABLE
                assert await _sys_state(conn, sid) is SystemState.READY
            assert snapshotter.created == [("snapshot-target", "before-bug", True)]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_snapshot_provider_error_marks_row_failed(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.CREATING)
            err = CategorizedError("boom", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter(create_error=err))
            async with pool.connection() as conn:
                raised = False
                try:
                    await snapshot_handler(
                        conn,
                        _job(
                            JobKind.SNAPSHOT,
                            sid,
                            {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                        ),
                        resolver=resolver,
                    )
                except CategorizedError as exc:
                    raised = True
                    assert exc.terminal is True  # a failed capture dead-letters, does not retry
                assert raised
                async with pool.connection() as observer:
                    assert await _snap_state(observer, snap_id) is SnapshotState.FAILED
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_snapshot_retry_after_available_is_idempotent(migrated_url: str) -> None:
    # A completion-window worker crash re-delivers a SNAPSHOT job whose row already reached
    # `available`; the re-run must be a no-op success, not an available->available IllegalTransition
    # that dead-letters a snapshot that actually succeeded.
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                result = await snapshot_handler(
                    conn,
                    _job(
                        JobKind.SNAPSHOT,
                        sid,
                        {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                    ),
                    resolver=resolver,
                )
                assert result == str(snap_id)
                assert await _snap_state(conn, snap_id) is SnapshotState.AVAILABLE
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_snapshot_on_non_ready_system_fails_row_without_capturing(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.REPROVISIONING)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.CREATING)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await snapshot_handler(
                    conn,
                    _job(
                        JobKind.SNAPSHOT,
                        sid,
                        {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                    ),
                    resolver=resolver,
                )
                assert await _snap_state(conn, snap_id) is SnapshotState.FAILED
            assert snapshotter.created == []
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_restore_running_returns_system_to_ready(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.RESTORING)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await restore_handler(
                    conn,
                    _job(JobKind.RESTORE, sid, {"name": "cp", "start_paused": False}),
                    resolver=resolver,
                )
                assert await _sys_state(conn, sid) is SystemState.READY
            assert snapshotter.reverted == [("kdive-x", "cp", False)]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_restore_paused_lands_system_in_paused(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.RESTORING)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                await restore_handler(
                    conn,
                    _job(JobKind.RESTORE, sid, {"name": "cp", "start_paused": True}),
                    resolver=resolver,
                )
                assert await _sys_state(conn, sid) is SystemState.PAUSED
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_restore_provider_error_fails_the_system(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.RESTORING)
            err = CategorizedError("boom", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter(revert_error=err))
            async with pool.connection() as conn:
                raised = False
                try:
                    await restore_handler(
                        conn,
                        _job(JobKind.RESTORE, sid, {"name": "cp", "start_paused": False}),
                        resolver=resolver,
                    )
                except CategorizedError as exc:
                    raised = True
                    assert exc.terminal is True  # dead-letters; a retry must not report success
                assert raised
                async with pool.connection() as observer:
                    assert await _sys_state(observer, sid) is SystemState.FAILED
                    # The failure audits systems.restore with the restoring->failed transition.
                    assert await _audit_rows(observer, sid) == [
                        (
                            "systems.restore",
                            "systems",
                            sid,
                            "restoring->failed",
                            args_digest({"system_id": str(sid)}),
                            "proj",
                        ),
                    ]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_delete_removes_libvirt_snapshot_and_ledger_row(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await snapshot_delete_handler(
                    conn,
                    _job(
                        JobKind.DELETE_SNAPSHOT,
                        sid,
                        {"snapshot_id": str(snap_id), "name": "cp"},
                    ),
                    resolver=resolver,
                )
                assert await snapshot_by_name(conn, sid, "cp") is None
            assert snapshotter.deleted == [("kdive-x", "cp")]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_delete_snapshot_redelivery_after_name_reuse_is_noop(migrated_url: str) -> None:
    # ABA guard: a stale DELETE_SNAPSHOT redelivery whose target row was already deleted and whose
    # name was reused by a NEW snapshot must not destroy the new checkpoint. The handler anchors on
    # snapshot_id, so a name-match with a different id is a no-op.
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            old_id = uuid4()  # the original snapshot, already deleted (row is gone)
            new_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await snapshot_delete_handler(
                    conn,
                    _job(
                        JobKind.DELETE_SNAPSHOT,
                        sid,
                        {"snapshot_id": str(old_id), "name": "cp"},
                    ),
                    resolver=resolver,
                )
                row = await snapshot_by_name(conn, sid, "cp")
                assert row is not None and row.id == new_id  # the new checkpoint survives
            assert snapshotter.deleted == []  # never touched the new libvirt snapshot
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_teardown_deletes_all_snapshots_and_ledger_rows(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            await _seed_snapshot(pool, sid, "available-cp", SnapshotState.AVAILABLE)
            await _seed_snapshot(pool, sid, "creating-orphan", SnapshotState.CREATING)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(provisioner=FakeProvisioning(), snapshotter=snapshotter)
            async with pool.connection() as conn:
                await run_claimed(
                    teardown_handler,
                    conn,
                    await _claimed_teardown(conn, sid),
                    resolver=resolver,
                    artifact_store=INERT_OBJECT_STORE,
                )
                assert await _sys_state(conn, sid) is SystemState.TORN_DOWN
                assert await snapshots_for_system(conn, sid) == []
            assert snapshotter.deleted_all == ["kdive-x"]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_teardown_of_a_restoring_system_succeeds(migrated_url: str) -> None:
    # A slow multi-GB revert holds the System in RESTORING; an admin teardown (or orphan repair)
    # must reap it, not hit an IllegalTransition — RESTORING holds a live domain like CRASHING.
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.RESTORING)
            resolver = provider_resolver(provisioner=FakeProvisioning())
            async with pool.connection() as conn:
                await run_claimed(
                    teardown_handler,
                    conn,
                    await _claimed_teardown(conn, sid),
                    resolver=resolver,
                    artifact_store=INERT_OBJECT_STORE,
                )
                assert await _sys_state(conn, sid) is SystemState.TORN_DOWN
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_reprovision_deletes_snapshot_ledger_rows(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(
                pool, SystemState.REPROVISIONING, provisioning_profile=PROVISIONING_PROFILE
            )
            await _seed_snapshot(pool, sid, "stale-cp", SnapshotState.AVAILABLE)
            fingerprint = profile_digest(ProvisioningProfile.parse(PROVISIONING_PROFILE))
            resolver = provider_resolver(provisioner=FakeProvisioning())
            async with pool.connection() as conn:
                job = await enqueue_and_claim(
                    conn,
                    JobKind.REPROVISION,
                    ReprovisionPayload(system_id=str(sid), profile_digest=fingerprint),
                    Authorizing(principal="user-1", project="proj"),
                    f"{sid}:reprovision",
                )
                await run_claimed(reprovision_handler, conn, job, resolver=resolver)
                assert await _sys_state(conn, sid) is SystemState.READY
                assert await snapshot_by_name(conn, sid, "stale-cp") is None
        finally:
            await pool.close()

    asyncio.run(scenario())


# --- #1415 mutation sweep: pin return ids, provider-kind tags, audit rows, derived-domain -------


def test_snapshot_success_returns_id_and_tags_provider_kind(migrated_url: str) -> None:
    clear_provider_kind()

    async def scenario() -> tuple[str | None, str | None, str]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.CREATING)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                result = await snapshot_handler(
                    conn,
                    _job(
                        JobKind.SNAPSHOT,
                        sid,
                        {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                    ),
                    resolver=resolver,
                )
            return result, take_provider_kind(), str(snap_id)
        finally:
            await pool.close()

    result, kind, snap_id = asyncio.run(scenario())
    assert result == snap_id
    assert kind == "local-libvirt"


def test_snapshot_non_ready_returns_snapshot_id(migrated_url: str) -> None:
    async def scenario() -> tuple[str | None, str]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.REPROVISIONING)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.CREATING)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                result = await snapshot_handler(
                    conn,
                    _job(
                        JobKind.SNAPSHOT,
                        sid,
                        {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                    ),
                    resolver=resolver,
                )
            return result, str(snap_id)
        finally:
            await pool.close()

    result, snap_id = asyncio.run(scenario())
    assert result == snap_id  # the handler returns the snapshot id, not str(None)


def test_snapshot_unnamed_system_uses_derived_domain(migrated_url: str) -> None:
    async def scenario() -> tuple[list[tuple[str, str, bool]], UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY, domain_name=None)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.CREATING)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await snapshot_handler(
                    conn,
                    _job(
                        JobKind.SNAPSHOT,
                        sid,
                        {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                    ),
                    resolver=resolver,
                )
            return snapshotter.created, sid
        finally:
            await pool.close()

    created, sid = asyncio.run(scenario())
    assert created == [(domain_name_for(sid), "cp", True)]


def test_snapshot_unsupported_provider_reports_system_id(migrated_url: str) -> None:
    async def scenario() -> tuple[CategorizedError, UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.CREATING)
            resolver = provider_resolver(snapshotter=None, supports_snapshots=False)
            async with pool.connection() as conn:
                try:
                    await snapshot_handler(
                        conn,
                        _job(
                            JobKind.SNAPSHOT,
                            sid,
                            {"snapshot_id": str(snap_id), "name": "cp", "include_memory": True},
                        ),
                        resolver=resolver,
                    )
                except CategorizedError as exc:
                    return exc, sid
                raise AssertionError("expected CategorizedError")
        finally:
            await pool.close()

    exc, sid = asyncio.run(scenario())
    assert str(exc) == "provider does not support snapshots"
    assert exc.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.details["system_id"] == str(sid)


def test_restore_returns_system_id_and_audits(migrated_url: str) -> None:
    clear_provider_kind()

    async def scenario() -> tuple[str | None, str | None, list[tuple[object, ...]], UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.RESTORING)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                result = await restore_handler(
                    conn,
                    _job(JobKind.RESTORE, sid, {"name": "cp", "start_paused": False}),
                    resolver=resolver,
                )
                audit = await _audit_rows(conn, sid)
            return result, take_provider_kind(), audit, sid
        finally:
            await pool.close()

    result, kind, audit, sid = asyncio.run(scenario())
    assert result == str(sid)
    assert kind == "local-libvirt"
    assert audit == [
        (
            "systems.restore",
            "systems",
            sid,
            "restoring->ready",
            args_digest({"system_id": str(sid)}),
            "proj",
        ),
    ]


def test_restore_unnamed_system_uses_derived_domain(migrated_url: str) -> None:
    async def scenario() -> tuple[list[tuple[str, str, bool]], UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.RESTORING, domain_name=None)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await restore_handler(
                    conn,
                    _job(JobKind.RESTORE, sid, {"name": "cp", "start_paused": False}),
                    resolver=resolver,
                )
            return snapshotter.reverted, sid
        finally:
            await pool.close()

    reverted, sid = asyncio.run(scenario())
    assert reverted == [(domain_name_for(sid), "cp", False)]


def test_delete_returns_system_id_and_tags_provider_kind(migrated_url: str) -> None:
    clear_provider_kind()

    async def scenario() -> tuple[str | None, str | None, UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                result = await snapshot_delete_handler(
                    conn,
                    _job(JobKind.DELETE_SNAPSHOT, sid, {"snapshot_id": str(snap_id), "name": "cp"}),
                    resolver=resolver,
                )
            return result, take_provider_kind(), sid
        finally:
            await pool.close()

    result, kind, sid = asyncio.run(scenario())
    assert result == str(sid)
    assert kind == "local-libvirt"


def test_delete_noop_returns_system_id(migrated_url: str) -> None:
    async def scenario() -> tuple[str | None, UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY)
            await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            resolver = provider_resolver(snapshotter=_FakeSnapshotter())
            async with pool.connection() as conn:
                result = await snapshot_delete_handler(
                    conn,
                    _job(JobKind.DELETE_SNAPSHOT, sid, {"snapshot_id": str(uuid4()), "name": "cp"}),
                    resolver=resolver,
                )
            return result, sid
        finally:
            await pool.close()

    result, sid = asyncio.run(scenario())
    assert result == str(sid)  # stale redelivery is a no-op that still returns the system id


def test_delete_unnamed_system_uses_derived_domain(migrated_url: str) -> None:
    async def scenario() -> tuple[list[tuple[str, str]], UUID]:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, SystemState.READY, domain_name=None)
            snap_id = await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            async with pool.connection() as conn:
                await snapshot_delete_handler(
                    conn,
                    _job(JobKind.DELETE_SNAPSHOT, sid, {"snapshot_id": str(snap_id), "name": "cp"}),
                    resolver=resolver,
                )
            return snapshotter.deleted, sid
        finally:
            await pool.close()

    deleted, sid = asyncio.run(scenario())
    assert deleted == [(domain_name_for(sid), "cp")]


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
@pytest.mark.parametrize("kind", [JobKind.SNAPSHOT, JobKind.RESTORE, JobKind.DELETE_SNAPSHOT])
def test_queued_snapshot_jobs_are_refused_for_a_ppc64le_system(
    migrated_url: str, kind: JobKind, arch: str
) -> None:
    state = SystemState.RESTORING if kind is JobKind.RESTORE else SystemState.READY
    handler_name = {
        JobKind.SNAPSHOT: "snapshot_handler",
        JobKind.RESTORE: "restore_handler",
        JobKind.DELETE_SNAPSHOT: "snapshot_delete_handler",
    }[kind]
    extras: dict[JobKind, dict[str, object]] = {
        JobKind.SNAPSHOT: {"include_memory": True},
        JobKind.RESTORE: {"start_paused": False},
        JobKind.DELETE_SNAPSHOT: {},
    }

    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(pool, state, provisioning_profile={"arch": arch})
            snap_state = (
                SnapshotState.CREATING if kind is JobKind.SNAPSHOT else SnapshotState.AVAILABLE
            )
            snap_id = await _seed_snapshot(pool, sid, "cp", snap_state)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter)
            ids = {} if kind is JobKind.RESTORE else {"snapshot_id": str(snap_id)}
            job = _job(kind, sid, {**ids, "name": "cp", **extras[kind]})
            async with pool.connection() as conn:
                if arch == "x86_64":
                    await globals()[handler_name](conn, job, resolver=resolver)
                else:
                    with pytest.raises(CategorizedError) as refused:
                        await globals()[handler_name](conn, job, resolver=resolver)
                    assert refused.value.details["reason"] == "capability_unsupported"
                    assert refused.value.terminal
                    # Nothing was reverted, so a refused restore gives the System back.
                    assert await _sys_state(conn, sid) is SystemState.READY
            called = snapshotter.created + snapshotter.reverted + snapshotter.deleted
            assert len(called) == (1 if arch == "x86_64" else 0)
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_teardown_of_a_ppc64le_system_still_removes_its_snapshots(migrated_url: str) -> None:
    async def scenario() -> None:
        pool = _pool(migrated_url)
        await pool.open()
        try:
            sid = await _seed_system(
                pool, SystemState.READY, provisioning_profile={"arch": "ppc64le"}
            )
            await _seed_snapshot(pool, sid, "cp", SnapshotState.AVAILABLE)
            snapshotter = _FakeSnapshotter()
            resolver = provider_resolver(snapshotter=snapshotter, provisioner=FakeProvisioning())
            async with pool.connection() as conn:
                job = await _claimed_teardown(conn, sid)
                await run_claimed(
                    teardown_handler,
                    conn,
                    job,
                    resolver=resolver,
                    artifact_store=INERT_OBJECT_STORE,
                )
                assert await _sys_state(conn, sid) is SystemState.TORN_DOWN
                assert await snapshots_for_system(conn, sid) == []
            assert len(snapshotter.deleted_all) == 1
        finally:
            await pool.close()

    asyncio.run(scenario())
