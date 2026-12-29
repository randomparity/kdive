"""Objects of captures that never published a core are deleted without a retention time (#3943)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import LiteralString
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.reconciler.cleanup.artifacts.artifact_retention import gc_system_artifacts
from kdive.reconciler.cleanup.artifacts.vmcore_retention import sweep_vmcore_retention
from kdive.reconciler.cleanup.system_object_versions import sweep_local_system_object_versions
from kdive.store.objectstore import ObjectStore
from tests.reconciler.vmcore_support import seed_pair
from tests.store.conftest import minio_store as minio_store
from tests.support.effects import hold_system, release_hold

_SENSITIVITIES = (Sensitivity.SENSITIVE, Sensitivity.REDACTED)


async def _seed_leftover(
    conn: AsyncConnection,
    store: ObjectStore,
    run_id: UUID,
    *,
    state: str = "capturing",
    open_change: bool = False,
    live_job: bool = False,
) -> tuple[UUID, tuple[str, str]]:
    """Add a capture of ``run_id`` that wrote both objects and published neither."""
    row = await (await conn.execute("SELECT system_id FROM runs WHERE id=%s", (run_id,))).fetchone()
    assert row is not None
    change, _worker = await hold_system(conn, row[0], operation="capture_vmcore")
    if not open_change:
        await release_hold(conn, change)
    execution, job_id = uuid4(), uuid4()
    raw_key = f"local/runs/{run_id}/vmcore-host_dump-{execution}"
    keys = (raw_key, f"{raw_key}-redacted")
    for key, sensitivity in zip(keys, _SENSITIVITIES, strict=True):
        stored = store.create_if_absent(
            ConditionalArtifactWriteRequest(
                key=key,
                data=b"leftover-core",
                metadata={"vmcore-execution": str(execution), "vmcore-kind": "capture"},
                sensitivity=sensitivity,
                retention_class="vmcore",
            )
        )
        assert isinstance(stored, StoredArtifact)
    await conn.execute(
        "INSERT INTO "
        "jobs(id,kind,state,attempt,max_attempts,lease_expires_at,authorizing,dedup_key) "
        "VALUES (%s,'capture_vmcore',%s,1,3,now()+interval '5 minutes','{}',%s)",
        (job_id, "running" if live_job else "failed", str(job_id)),
    )
    await conn.execute(
        "INSERT INTO vmcore_capture_executions "
        "(id,run_id,job_id,job_attempt,method,raw_key,redacted_key,state,change_id) "
        "VALUES (%s,%s,%s,1,'host_dump',%s,%s,%s,%s)",
        (execution, run_id, job_id, *keys, state, change),
    )
    return execution, keys


class _World:
    """One Run with a published pair, and the store and database that hold it."""

    def __init__(self, pool: AsyncConnectionPool, store: ObjectStore) -> None:
        self.pool = pool
        self.store = store
        self.keys: list[str] = []
        self.run_id = uuid4()
        self.published = uuid4()
        self.published_keys = ("", "")

    async def seed(self) -> None:
        self.run_id, self.published, self.published_keys = await seed_pair(self.pool, self.store)
        self.keys += self.published_keys

    async def leftover(
        self, *, state: str = "capturing", open_change: bool = False, live_job: bool = False
    ) -> tuple[UUID, tuple[str, str]]:
        async with self.pool.connection() as conn:
            execution, keys = await _seed_leftover(
                conn,
                self.store,
                self.run_id,
                state=state,
                open_change=open_change,
                live_job=live_job,
            )
        self.keys += keys
        return execution, keys

    async def sweep(self, days: int | None = None) -> int:
        async with self.pool.connection() as conn:
            await conn.execute("UPDATE vmcore_capture_executions SET retry_at=NULL")
            await conn.execute("SET ROLE kdive_reconciler")
            await conn.commit()
            try:
                return await sweep_vmcore_retention(conn, self.store, days)
            finally:
                await conn.execute("RESET ROLE")

    async def state(self, execution: UUID) -> str:
        return (
            await self.row("SELECT state FROM vmcore_capture_executions WHERE id=%s", execution)
        )[0]

    async def row(self, query: LiteralString, *params: object) -> tuple:
        async with self.pool.connection() as conn:
            row = await (await conn.execute(query, params)).fetchone()
        assert row is not None
        return row

    def contents(self, keys: tuple[str, str]) -> list[list[tuple[str, int, str]]]:
        """Every version of each key: its id, size and kind."""
        found = []
        for key in keys:
            versions = []
            for entry in self.store.capture_exact_versions(key, 20).targets:
                assert not entry.is_delete_marker
                head = self.store.head(key, version_id=entry.version_id)
                assert head is not None
                versions.append((entry.version_id, head.size_bytes, head.metadata["vmcore-kind"]))
            found.append(versions)
        return found

    async def assert_only_tombstones(self, execution: UUID, keys: tuple[str, str]) -> None:
        state, *fences = await self.row(
            "SELECT state,raw_tombstone_version_id,redacted_tombstone_version_id "
            "FROM vmcore_capture_executions WHERE id=%s",
            execution,
        )
        assert state == "retired"
        assert self.contents(keys) == [[(fence, 0, "tombstone")] for fence in fences]


@asynccontextmanager
async def _world(migrated_url: str, store: ObjectStore) -> AsyncGenerator[_World]:
    async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4, open=False) as pool:
        world = _World(pool, store)
        try:
            await world.seed()
            yield world
        finally:
            for key in world.keys:
                for version in store.capture_exact_versions(key, 20).targets:
                    store.delete_version(key, version.version_id)


def _run(migrated_url: str, store: ObjectStore, check: Callable[[_World], Awaitable[None]]) -> None:
    async def body() -> None:
        async with _world(migrated_url, store) as world:
            await check(world)

    asyncio.run(body())


@pytest.mark.parametrize(
    ("state", "live_job"), [("capturing", False), ("capturing", True), ("retiring", False)]
)
def test_leftovers_go_without_a_retention_time(
    migrated_url: str, minio_store: ObjectStore, state: str, live_job: bool
) -> None:
    async def check(world: _World) -> None:
        execution, keys = await world.leftover(state=state, live_job=live_job)
        published = world.contents(world.published_keys)

        assert await world.sweep() == 1

        await world.assert_only_tombstones(execution, keys)
        assert await world.state(world.published) == "published"
        assert world.contents(world.published_keys) == published
        assert await world.row("SELECT vmcore_retired_at FROM runs WHERE id=%s", world.run_id) == (
            None,
        )
        # Later passes keep the journal row and the tombstones: they still bar a late write.
        assert await world.sweep() == 0
        await world.assert_only_tombstones(execution, keys)

    _run(migrated_url, minio_store, check)


@pytest.mark.parametrize("live_job", [True, False])
def test_a_capture_whose_call_may_still_run_is_not_a_leftover(
    migrated_url: str, minio_store: ObjectStore, live_job: bool
) -> None:
    """The job does not decide: it can end before its call does."""

    async def check(world: _World) -> None:
        execution, keys = await world.leftover(open_change=True, live_job=live_job)
        before = world.contents(keys)

        assert await world.sweep() == 0

        assert await world.state(execution) == "capturing"
        assert world.contents(keys) == before

    _run(migrated_url, minio_store, check)


def test_without_the_baseline_nothing_is_deleted(
    migrated_url: str, minio_store: ObjectStore
) -> None:
    async def check(world: _World) -> None:
        execution, keys = await world.leftover()
        before = world.contents(keys)
        async with world.pool.connection() as conn:
            await conn.execute("DELETE FROM vmcore_retention_baseline")

        assert await world.sweep() == 0
        assert await world.state(execution) == "capturing"
        assert world.contents(keys) == before
        with pytest.raises(CategorizedError, match="baseline"):
            await world.sweep(30)

    _run(migrated_url, minio_store, check)


@pytest.mark.parametrize("artifact_rows", [True, False])
def test_unsetting_the_time_stops_the_removal_of_a_published_pair(
    migrated_url: str, minio_store: ObjectStore, artifact_rows: bool
) -> None:
    async def check(world: _World) -> None:
        async with world.pool.connection() as conn:
            await conn.execute(
                "UPDATE runs SET vmcore_retired_at=now() WHERE id=%s", (world.run_id,)
            )
            await conn.execute(
                "UPDATE vmcore_capture_executions SET state='retiring' WHERE id=%s",
                (world.published,),
            )
            if not artifact_rows:
                await conn.execute("DELETE FROM artifacts WHERE owner_id=%s", (world.run_id,))
        before = world.contents(world.published_keys)

        assert await world.sweep() == 0

        assert await world.state(world.published) == "retiring"
        assert world.contents(world.published_keys) == before

    _run(migrated_url, minio_store, check)


@pytest.mark.parametrize(
    "change",
    [
        "state='capturing',published_at=NULL",
        "state='retiring',published_at=NULL",
        "state='retiring',published_at=NULL,legacy=true",
    ],
)
def test_a_pair_with_artifact_rows_is_never_a_leftover(
    migrated_url: str, minio_store: ObjectStore, change: LiteralString
) -> None:
    """The artifact rows of a core keep it in every state of its execution."""

    async def check(world: _World) -> None:
        before = world.contents(world.published_keys)
        async with world.pool.connection() as conn:
            await conn.execute(
                "UPDATE vmcore_capture_executions SET " + change + " WHERE id=%s",
                (world.published,),
            )

        assert await world.sweep() == 0

        assert world.contents(world.published_keys) == before

    _run(migrated_url, minio_store, check)


def test_an_imported_row_is_never_a_leftover(migrated_url: str, minio_store: ObjectStore) -> None:
    """Captures never write such a row, and its objects carry no mark of their owner."""

    async def check(world: _World) -> None:
        execution, keys = await world.leftover()
        before = world.contents(keys)
        async with world.pool.connection() as conn:
            await conn.execute(
                "UPDATE vmcore_capture_executions SET legacy=true WHERE id=%s", (execution,)
            )

        assert await world.sweep() == 0

        assert world.contents(keys) == before

    _run(migrated_url, minio_store, check)


@pytest.mark.parametrize("call", ["delete_version", "create_if_absent"])
@pytest.mark.parametrize("which", [0, 1], ids=["raw", "redacted"])
def test_a_removal_that_was_cut_off_is_finished_later(
    migrated_url: str,
    minio_store: ObjectStore,
    monkeypatch: pytest.MonkeyPatch,
    call: str,
    which: int,
) -> None:
    async def check(world: _World) -> None:
        execution, keys = await world.leftover()
        published = world.contents(world.published_keys)
        real = getattr(minio_store, call)

        def cut_off(target: str | ConditionalArtifactWriteRequest, *args: str) -> object:
            key = target if isinstance(target, str) else target.key
            if key == keys[which]:
                raise CategorizedError("cut off", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
            return real(target, *args)

        with monkeypatch.context() as patch:
            patch.setattr(minio_store, call, cut_off)
            with pytest.raises(CategorizedError, match="retry pending"):
                await world.sweep()
        assert await world.state(execution) == "retiring"

        assert await world.sweep() == 1

        await world.assert_only_tombstones(execution, keys)
        assert await world.state(world.published) == "published"
        assert world.contents(world.published_keys) == published
        assert await world.row(
            "SELECT count(*) FROM artifacts WHERE owner_id=%s", world.run_id
        ) == (2,)

    _run(migrated_url, minio_store, check)


@pytest.mark.parametrize("kind", ["capture", "tombstone"])
@pytest.mark.parametrize("which", [0, 1], ids=["raw", "redacted"])
def test_an_object_that_the_capture_did_not_write_stays(
    migrated_url: str, minio_store: ObjectStore, kind: str, which: int
) -> None:
    """A core of another capture, or a tombstone with content. Other leftovers still go."""

    async def check(world: _World) -> None:
        execution, keys = await world.leftover()
        key = keys[which]
        ((version, _size, _kind),) = world.contents(keys)[which]
        minio_store.delete_version(key, version)
        owner = uuid4() if kind == "capture" else execution
        written = minio_store.create_if_absent(
            ConditionalArtifactWriteRequest(
                key=key,
                data=b"not-from-this-capture",
                metadata={"vmcore-execution": str(owner), "vmcore-kind": kind},
                sensitivity=_SENSITIVITIES[which],
                retention_class="vmcore",
            )
        )
        assert isinstance(written, StoredArtifact)
        before = world.contents(keys)[which]
        other, other_keys = await world.leftover()

        for _ in range(2):
            with pytest.raises(CategorizedError, match="retry pending"):
                await world.sweep()

            assert world.contents(keys)[which] == before
            assert await world.row(
                "SELECT state,retry_at>now() FROM vmcore_capture_executions WHERE id=%s", execution
            ) == ("retiring", True)
            await world.assert_only_tombstones(other, other_keys)

    _run(migrated_url, minio_store, check)


def test_a_published_pair_outlives_its_system(migrated_url: str, minio_store: ObjectStore) -> None:
    async def check(world: _World) -> None:
        before = world.contents(world.published_keys)
        async with world.pool.connection() as conn:
            changed = await conn.execute(
                "UPDATE systems SET state='torn_down' "
                "WHERE id=(SELECT system_id FROM runs WHERE id=%s)",
                (world.run_id,),
            )
            assert changed.rowcount == 1
        async with world.pool.connection() as conn:
            await gc_system_artifacts(conn, minio_store)
        async with world.pool.connection() as conn:
            await sweep_local_system_object_versions(conn, minio_store)
        await world.sweep()

        assert await world.state(world.published) == "published"
        assert world.contents(world.published_keys) == before
        assert await world.row(
            "SELECT count(*) FROM artifacts WHERE owner_id=%s", world.run_id
        ) == (2,)

    _run(migrated_url, minio_store, check)
