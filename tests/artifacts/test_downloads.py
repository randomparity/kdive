"""A signed link names one version and keeps its object, or it is not given out (#3942)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts import downloads
from kdive.artifacts.downloads import (
    CLOCK_ALLOWANCE,
    begin_removal,
    finish_removal,
    grant_download,
    lock_artifact_row,
)
from kdive.artifacts.storage import HeadResult, ObjectListing
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.reconciler.cleanup.artifacts import artifact_retention as retention
from kdive.reconciler.cleanup.images import repair_leaked_images
from kdive.services.images.retention import repair_expired_private_images
from kdive.services.systems.reclaim import reclaim_system_core_after_provider_teardown
from tests.clock import FrozenClock, signed_url
from tests.reconciler.conftest import connect, seed_run, seed_system
from tests.reconciler.image_catalog_support import insert_image_row

type _Dsns = Callable[[str], str]
type _Row = tuple[datetime | None, datetime | None] | None
_KEY = "local/reports/r/report.csv"


class _Store:
    """Signs links and records what is deleted. ``incomplete`` cuts a removal off."""

    def __init__(self, *objects: str) -> None:
        self.objects = list(objects)
        self.deleted: list[str] = []
        self.incomplete = False
        self.signing_took = timedelta()

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
        left = expires_in - int(self.signing_took.total_seconds())
        return signed_url(key, expires_in=left, version_id=version_id)

    def delete_retired_key_batch(self, key: str, limit: int) -> bool:
        if self.incomplete:
            return False
        self.deleted.append(key)
        return True

    def delete_version(self, key: str, version_id: str) -> None:
        self.deleted.append(key)

    def list_image_objects(self) -> list[ObjectListing]:
        return [ObjectListing(key=key, last_modified=_OLD) for key in self.objects]

    def head(self, key: str) -> HeadResult | None:
        return HeadResult(1, None, "e", _OLD, "v1") if key in self.objects else None

    def head_present(self, key: str) -> bool:
        return key in self.objects

    def put_artifact(self, request: Any) -> Any:
        raise AssertionError("a cleanup writes no object")


_OLD = datetime(2026, 1, 1, tzinfo=UTC)


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    async with AsyncConnectionPool(url, min_size=1, max_size=4, open=False) as pool:
        yield pool


async def _artifact(url: str, key: str = _KEY, owner: str = "reports", **row: object) -> None:
    values = {"owner_id": uuid4(), "retention_class": "report", "created_at": _OLD} | row
    async with await connect(url) as conn:
        await conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class, created_at) VALUES (%s, %s, %s, 'e', 'redacted', %s, %s)",
            (owner, values["owner_id"], key, values["retention_class"], values["created_at"]),
        )


async def _state(url: str, key: str = _KEY) -> _Row:
    async with await connect(url) as conn:
        cur = await conn.execute(
            "SELECT protected_until, removal_started_at FROM object_downloads "
            "WHERE object_key = %s",
            (key,),
        )
        return await cur.fetchone()


async def _expire(url: str) -> None:
    async with await connect(url) as conn:
        await conn.execute("UPDATE object_downloads SET protected_until = now()")


async def _grant(
    pool: AsyncConnectionPool,
    store: _Store,
    key: str = _KEY,
    also: Callable[[psycopg.AsyncConnection], Awaitable[None]] | None = None,
) -> downloads.DownloadLink:
    async def confirm(conn: psycopg.AsyncConnection) -> None:
        await lock_artifact_row(conn, key)
        if also is not None:
            await also(conn)

    return await grant_download(pool, store, key, "v7", confirm=confirm)


def test_a_link_names_its_version_and_keeps_the_object_past_its_expiry(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def run() -> None:
        await _artifact(migrated_url)
        async with _pool(authority_role_dsns("kdive_server")) as pool:
            link = await _grant(pool, _Store())
        query = parse_qs(urlsplit(link.url).query)
        assert query["versionId"] == ["v7"]
        signed = datetime.strptime(query["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        assert link.expires_at == signed + timedelta(seconds=900)
        assert await _state(migrated_url) == (link.expires_at + timedelta(minutes=15), None)

    asyncio.run(run())


def test_a_shorter_link_does_not_shorten_the_protection(migrated_url: str) -> None:
    async def run() -> None:
        await _artifact(migrated_url)
        store = _Store()
        async with _pool(migrated_url) as pool:
            longer = await _grant(pool, store)
            store.signing_took = timedelta(seconds=600)
            await _grant(pool, store)
        assert await _state(migrated_url) == (longer.expires_at + CLOCK_ALLOWANCE, None)

    asyncio.run(run())


def test_a_link_that_expired_while_it_was_signed_is_not_given_out(migrated_url: str) -> None:
    async def run() -> None:
        await _artifact(migrated_url)
        store = _Store()
        store.signing_took = timedelta(seconds=899)

        async def wait(conn: psycopg.AsyncConnection) -> None:
            await conn.execute("SELECT pg_sleep(2)")

        async with _pool(migrated_url) as pool:
            with pytest.raises(CategorizedError, match="expired before it could be saved"):
                await _grant(pool, store, also=wait)
        assert await _state(migrated_url) is None

    asyncio.run(run())


@pytest.mark.parametrize("ahead", [timedelta(minutes=-2), timedelta(minutes=2)])
def test_the_clock_that_signed_a_link_decides_whether_it_has_expired(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, ahead: timedelta
) -> None:
    server = FrozenClock(datetime.now(UTC) + ahead)
    monkeypatch.setattr(downloads, "datetime", server)
    monkeypatch.setattr("tests.clock.datetime", server)

    async def run() -> None:
        await _artifact(migrated_url)
        store = _Store()
        store.signing_took = timedelta(seconds=840)
        async with _pool(migrated_url) as pool:
            with monkeypatch.context() as slow:
                slow.setattr(
                    downloads, "datetime", FrozenClock(server.now() + timedelta(minutes=1))
                )
                with pytest.raises(CategorizedError, match="expired before it could be saved"):
                    await _grant(pool, store)
            assert await _state(migrated_url) is None
            link = await _grant(pool, store)
        assert (link.server_time, link.expires_at) == (
            server.now(),
            server.now().replace(microsecond=0) + timedelta(minutes=1),
        )
        async with await connect(migrated_url) as conn:
            assert not await downloads.begin_removal(conn, [_KEY])

    asyncio.run(run())


@pytest.mark.parametrize("moment", ["statement", "commit"])
def test_a_lost_transaction_gives_no_link(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    protect = downloads.protect_download

    async def then_lose(
        conn: psycopg.AsyncConnection, key: str, url: str
    ) -> downloads.DownloadLink:
        link = await protect(conn, key, url)
        await lose(conn)
        return link

    async def lose(conn: psycopg.AsyncConnection) -> None:
        async with await connect(migrated_url) as other:
            await other.execute("SELECT pg_terminate_backend(%s, 5000)", (conn.info.backend_pid,))

    async def run() -> None:
        await _artifact(migrated_url)
        if moment == "commit":
            monkeypatch.setattr(downloads, "protect_download", then_lose)
        async with _pool(migrated_url) as pool:
            with pytest.raises(CategorizedError) as error:
                await _grant(pool, _Store(), also=lose if moment == "statement" else None)
        assert error.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
        assert "not given out" in str(error.value)
        assert await _state(migrated_url) is None

    asyncio.run(run())


def test_a_grant_that_is_not_committed_yet_stops_the_removal(migrated_url: str) -> None:
    async def run() -> None:
        await _artifact(migrated_url)
        store, granted, go_on = _Store(), asyncio.Event(), asyncio.Event()
        protect = downloads.protect_download

        async def pause(
            conn: psycopg.AsyncConnection, key: str, url: str
        ) -> downloads.DownloadLink:
            link = await protect(conn, key, url)
            granted.set()
            await go_on.wait()
            return link

        async with _pool(migrated_url) as pool, await connect(migrated_url) as conn:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(downloads, "protect_download", pause)
                grant = asyncio.create_task(_grant(pool, store))
                await granted.wait()
                sweep = asyncio.create_task(retention.gc_report_artifacts(conn, store, timedelta()))
                await asyncio.sleep(0.3)
                assert not sweep.done()
                go_on.set()
                await grant
                assert await sweep == 0
        assert store.deleted == []

    asyncio.run(run())


def test_a_grant_that_meets_a_finished_removal_finds_the_object_gone(migrated_url: str) -> None:
    async def run() -> None:
        await _artifact(migrated_url)
        store = _Store()
        async with _pool(migrated_url) as pool, await connect(migrated_url) as conn:
            async with conn.transaction():
                assert await begin_removal(conn, [_KEY])
            async with conn.transaction():
                await conn.execute("DELETE FROM artifacts")
                await finish_removal(conn, [_KEY])
                grant = asyncio.create_task(_grant(pool, store))
                await asyncio.sleep(0.3)
                assert not grant.done()
            with pytest.raises(CategorizedError) as error:
                await grant
        assert error.value.details == {"reason": "removed"}
        assert await _state(migrated_url) is None

    asyncio.run(run())


def test_a_removal_that_was_cut_off_is_finished_later_and_gives_no_link_meanwhile(
    migrated_url: str,
) -> None:
    async def run() -> None:
        await _artifact(migrated_url)
        store = _Store()
        store.incomplete = True
        async with _pool(migrated_url) as pool, await connect(migrated_url) as conn:
            assert await retention.gc_report_artifacts(conn, store, timedelta()) == 0
            begun = await _state(migrated_url)
            assert begun is not None and begun[1] is not None
            with pytest.raises(CategorizedError) as error:
                await _grant(pool, store)
            assert error.value.details == {"reason": "being_removed"}
            assert await retention.gc_object_downloads(conn) == 0, "the mark was forgotten"
            store.incomplete = False
            assert await retention.gc_report_artifacts(conn, store, timedelta()) == 1
        assert store.deleted == [_KEY]
        assert await _state(migrated_url) is None

    asyncio.run(run())


def test_the_reconciler_deletes_protections_that_have_ended(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def run() -> None:
        for key in ("ended", "valid"):
            await _artifact(migrated_url, key)
        async with _pool(migrated_url) as pool:
            await _grant(pool, _Store(), "ended")
            await _expire(migrated_url)
            await _grant(pool, _Store(), "valid")
        async with await connect(migrated_url) as conn:
            assert await begin_removal(conn, ["orphan"])
        async with await connect(authority_role_dsns("kdive_reconciler")) as conn:
            assert await retention.gc_object_downloads(conn) == 2
        assert await _state(migrated_url, "ended") is None
        assert await _state(migrated_url, "orphan") is None
        assert await _state(migrated_url, "valid") is not None

    asyncio.run(run())


@dataclass(frozen=True)
class _Path:
    """One way in which an object is removed: seed it, then sweep."""

    role: str
    key: str
    seed: Callable[[str, str], Awaitable[Any]]
    sweep: Callable[[psycopg.AsyncConnection, _Store, Any], Awaitable[object]]


async def _seed_report(url: str, key: str) -> None:
    await _artifact(url, key)


async def _seed_build(url: str, key: str) -> None:
    async with await connect(url) as conn:
        run = await seed_run(conn, system_id=await seed_system(conn))
    await _artifact(url, key, "runs", owner_id=run, retention_class="build")


async def _seed_generation(url: str, key: str) -> None:
    investigation, generation = uuid4(), uuid4()
    async with await connect(url) as conn:
        await conn.execute(
            "INSERT INTO investigations (id, principal, project, title, state) "
            "VALUES (%s, 'p', 'proj', 't', 'active')",
            (investigation,),
        )
        await conn.execute(
            "INSERT INTO investigation_builds (investigation_id, generation, build_ref, "
            "content_digest, canonical_document, build_result, artifacts, target_kind, "
            "build_profile, expires_at) VALUES (%s, %s, %s, %s, '{}', '{}', %s, 'local-libvirt', "
            "'{}', now() - interval '1 second')",
            (
                investigation,
                generation,
                f"{'b' * 64}.{generation}",
                "b" * 64,
                Jsonb({"vmlinux": {"key": key, "version_id": "v1"}}),
            ),
        )
    await _artifact(url, key, "investigations", owner_id=investigation, retention_class="build")


async def _seed_console(url: str, key: str) -> UUID:
    async with await connect(url) as conn:
        system = await seed_system(conn, system_state=SystemState.TORN_DOWN)
    await _artifact(url, key, "systems", owner_id=system, retention_class="console")
    return system


async def _seed_private_image(url: str, key: str) -> UUID:
    async with await connect(url) as conn:
        image = await insert_image_row(
            conn,
            visibility="private",
            owner="proj",
            kernel_config_key=key,
            expires_in=timedelta(hours=1),
        )
        await conn.execute("UPDATE image_catalog SET expires_at = now() - interval '1 minute'")
    return image


async def _seed_leaked(url: str, key: str) -> None:
    """The row of the image is gone, as after ``images.delete``."""


async def _teardown(conn: psycopg.AsyncConnection, store: _Store, system: UUID) -> None:
    await reclaim_system_core_after_provider_teardown(
        conn,
        store,
        system,
        reclaim_snapshot_ledger=False,
        reclaim_device_ledger=False,
        discharge_mutation_obligations=False,
    )


_REPORT = _Path(
    "kdive_reconciler",
    _KEY,
    _seed_report,
    lambda conn, store, _: retention.gc_report_artifacts(conn, store, timedelta(days=7)),
)
_PATHS = {
    "report": _REPORT,
    "report, by ops.reconcile_now": replace(_REPORT, role="kdive_server"),
    "old build": _Path(
        "kdive_reconciler",
        "local/runs/r/vmlinux",
        _seed_build,
        lambda conn, store, _: retention.gc_expired_build_artifacts(conn, store, timedelta(1)),
    ),
    "reusable build": _Path(
        "kdive_reconciler",
        "local/investigations/i/vmlinux",
        _seed_generation,
        lambda conn, store, _: retention.gc_expired_build_artifacts(conn, store, timedelta(1)),
    ),
    "gone System": _Path(
        "kdive_reconciler",
        "local/systems/s/console-part-0-0",
        _seed_console,
        lambda conn, store, _: retention.gc_system_artifacts(conn, store),
    ),
    "teardown": _Path("kdive_worker", "local/systems/s/console-part-0-0", _seed_console, _teardown),
    "expired private image": _Path(
        "kdive_reconciler",
        "images/i/x86_64.config",
        _seed_private_image,
        lambda conn, store, _: repair_expired_private_images(conn, store),
    ),
    "deleted image": _Path(
        "kdive_reconciler",
        "images/i/x86_64.config",
        _seed_leaked,
        lambda conn, store, _: repair_leaked_images(conn, store, timedelta(hours=1)),
    ),
}


@pytest.mark.parametrize("path", _PATHS.values(), ids=_PATHS.keys())
def test_a_removal_waits_for_a_valid_link_and_says_until_when(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    caplog: pytest.LogCaptureFixture,
    path: _Path,
) -> None:
    async def run() -> None:
        seeded = await path.seed(migrated_url, path.key)
        store = _Store(path.key)
        async with await connect(migrated_url) as conn:
            url = store.presign_get(path.key, expires_in=900, version_id="v1")
            link = await downloads.protect_download(conn, path.key, url)

        async def sweep() -> None:
            # A pooled connection, as the services use it: the mark must be committed in between.
            async with _pool(authority_role_dsns(path.role)) as pool, pool.connection() as conn:
                await path.sweep(conn, store, seeded)

        with caplog.at_level(logging.INFO, logger=downloads.__name__):
            await sweep()
        assert store.deleted == []
        assert await _state(migrated_url, path.key) == (link.expires_at + CLOCK_ALLOWANCE, None)
        (waiting,) = [r.getMessage() for r in caplog.records if "waits for a" in r.getMessage()]
        assert path.key in waiting
        assert str((link.expires_at + CLOCK_ALLOWANCE).date()) in waiting
        await _expire(migrated_url)
        await sweep()
        assert path.key in store.deleted

    asyncio.run(run())


@pytest.mark.parametrize("path", _PATHS.values(), ids=_PATHS.keys())
def test_no_link_is_given_once_the_first_object_may_be_gone(
    migrated_url: str, authority_role_dsns: _Dsns, path: _Path
) -> None:
    """The mark is committed before the store is called, except where the image row is held."""

    async def run() -> None:
        seeded = await path.seed(migrated_url, path.key)
        seen: list[bool] = []

        def look() -> None:
            with psycopg.connect(migrated_url, autocommit=True) as other:
                row = other.execute(
                    "SELECT removal_started_at IS NOT NULL FROM object_downloads "
                    "WHERE object_key = %s",
                    (path.key,),
                ).fetchone()
                locked = other.execute("SELECT id FROM image_catalog").rowcount > (
                    other.execute("SELECT id FROM image_catalog FOR KEY SHARE SKIP LOCKED").rowcount
                )
                rows = other.execute(
                    "SELECT 1 FROM artifacts WHERE object_key = %s "
                    "UNION ALL SELECT 1 FROM image_catalog WHERE kernel_config_key = %s",
                    (path.key, path.key),
                ).rowcount
            seen.append(row == (True,) or locked or rows == 0)

        class Store(_Store):
            def delete_retired_key_batch(self, key: str, limit: int) -> bool:
                look()
                return True

            def delete_version(self, key: str, version_id: str) -> None:
                look()

        store = Store(path.key)
        async with _pool(authority_role_dsns(path.role)) as pool, pool.connection() as conn:
            await path.sweep(conn, store, seeded)
        assert seen and all(seen)

    asyncio.run(run())
