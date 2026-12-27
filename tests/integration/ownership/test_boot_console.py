"""Each boot attempt keeps a console text that no other attempt can touch (#3942).

Real workers run the boot jobs under their own database role. The provider and the object store are
fakes; the store has no way to overwrite an object.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest

from kdive.artifacts.storage import (
    ConditionalArtifactWriteRequest,
    ConditionalCreateConflict,
    ConditionalCreateResult,
    ObjectVersion,
    VersionBatch,
    VersionPage,
)
from kdive.db.repositories import ARTIFACTS
from kdive.domain.catalog.artifacts import Artifact
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import jobs as jobs_tools
from kdive.providers.fault_inject.guest import BootScript
from kdive.reconciler.cleanup.system_object_versions import sweep_local_system_object_versions
from kdive.security.authz.rbac import Role
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene
from tests.integration.ownership.current_install import (
    first,
    guest,
    job_row,
    request_boot,
    run_installed,
)
from tests.support.object_store import CreateOnlyStore

type _Dsns = Callable[[str], str]

_EXPECTED = '{"kind": "console_crash", "pattern": "Kernel panic"}'
_PANIC = b"Kernel panic - not syncing: test\n"


async def _saved(world: Scene) -> dict[str, bytes]:
    """Return the text of each saved console by row id; no object may lack a row."""
    rows = await world.rows("SELECT * FROM artifacts WHERE retention_class = 'console'")
    assert {row["object_key"] for row in rows} == set(world.store.objects)
    assert {row["run_id"] for row in rows} <= {first(world)}
    assert {row["owner_id"] for row in rows} <= {world.system}
    return {str(row["id"]): world.store.objects[row["object_key"]] for row in rows}


async def _expect_crash(world: Scene, script: BootScript) -> None:
    await world.owner.execute(
        "UPDATE runs SET expected_boot_failure = %s WHERE id = %s", (_EXPECTED, first(world))
    )
    world.script_boot(script)


async def _step(world: Scene) -> dict[str, Any] | None:
    rows = await world.rows(
        "SELECT result FROM run_steps WHERE run_id = %s AND step = 'boot'", first(world)
    )
    return rows[0]["result"] if rows else None


@asynccontextmanager
async def _worker_after_its_upload(
    world: Scene, work: Callable[[], Awaitable[Any]]
) -> AsyncGenerator[None]:
    """Run ``work`` until it has uploaded its console; let it go on when the block ends."""
    uploaded, may_go_on = threading.Event(), threading.Event()

    def stop() -> None:
        world.store.before_reply = None  # only this upload waits
        uploaded.set()
        assert may_go_on.wait(30)

    world.store.before_reply = stop

    async def run() -> None:
        await work()

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(run())
        try:
            assert await asyncio.to_thread(uploaded.wait, 30)
            yield
        finally:
            may_go_on.set()


async def _installed_and_boot_requested(world: Scene) -> ToolResponse:
    assert await world.work() is not None
    return await request_boot(world, first(world))


def test_each_attempt_keeps_its_own_console(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        requested = await _installed_and_boot_requested(world)
        world.script_boot(BootScript(console=b"first\n", ready=False))
        await world.work()
        (earlier,) = await _saved(world)
        world.script_boot(BootScript(console=b"second\n"))
        await world.owner.execute("UPDATE jobs SET state = 'queued' WHERE state <> 'succeeded'")
        await world.work()

        assert (await job_row(world, requested))["state"] == "succeeded"
        saved = await _saved(world)
        assert saved.pop(earlier) == b"first\n"
        step = await _step(world)
        assert step is not None
        assert saved == {step["evidence_artifact_id"]: b"second\n"}

    run_installed(migrated_url, authority_role_dsns, drive)


def test_a_late_worker_saves_no_evidence_and_the_next_attempt_waits_for_it(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        requested = await _installed_and_boot_requested(world)
        world.script_boot(BootScript(console=b"late\n", ready=False))
        async with _worker_after_its_upload(world, lambda: world.work(renew=False)):
            world.script_boot(BootScript(console=b"next\n"))
            await world.owner.execute(
                "SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM lease_expires_at - "
                "clock_timestamp()) + 0.01)) FROM jobs WHERE id = %s",
                (UUID(requested.object_id),),
            )
            assert await world.work() is None, "another boot began before the late one had ended"
        assert await _saved(world) == {}
        assert await world.work() is not None
        step = await _step(world)
        assert step is not None and step["boot_outcome"] == "ready"
        assert (await job_row(world, requested))["state"] == "succeeded"
        assert await _saved(world) == {step["evidence_artifact_id"]: b"next\n"}

    run_installed(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("crash", [False, True], ids=["ready", "crash-after-ready"])
@pytest.mark.parametrize("event", ["canceled", "lease-expired", "system-gone"])
def test_a_console_is_not_saved_after(
    migrated_url: str, authority_role_dsns: _Dsns, event: str, crash: bool
) -> None:
    async def drive(world: Scene) -> None:
        if crash:
            await _expect_crash(world, BootScript(console=b"kdive-ready\n" + _PANIC))
        job = (await _installed_and_boot_requested(world)).object_id
        async with _worker_after_its_upload(world, world.work):
            if event == "canceled":
                answer = await jobs_tools.cancel_job(world.pool, request_context(Role.ADMIN), job)
                assert answer.status == "canceled", answer
            elif event == "lease-expired":
                await world.owner.execute(
                    "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
                    (UUID(job),),
                )
            else:
                await world.owner.execute(
                    "UPDATE systems SET state = 'failed' WHERE id = %s", (world.system,)
                )
            assert len(world.store.objects) == 1

        assert guest(world).generation > 0
        assert await _saved(world) == {}
        if crash:
            assert await _step(world) is None, "a crash without evidence was recorded"

    run_installed(migrated_url, authority_role_dsns, drive)


class _LostReply(CreateOnlyStore):
    """The client sent the request twice, because the first reply did not arrive."""

    def create_if_absent(self, request: ConditionalArtifactWriteRequest) -> ConditionalCreateResult:
        super().create_if_absent(request)
        return ConditionalCreateConflict(request.key)


def test_an_upload_whose_reply_was_lost_is_saved(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        world.store = _LostReply()
        await _installed_and_boot_requested(world)
        await world.work()
        step = await _step(world)
        assert step is not None
        assert await _saved(world) == {step["evidence_artifact_id"]: b"kdive-ready\n"}

    run_installed(migrated_url, authority_role_dsns, drive)


class _Down(CreateOnlyStore):
    def create_if_absent(self, request: ConditionalArtifactWriteRequest) -> ConditionalCreateResult:
        raise CategorizedError("store is down", category=ErrorCategory.INFRASTRUCTURE_FAILURE)


class _Swept:
    """What the reconciler's sweep needs of the store of a Scene."""

    def __init__(self, store: CreateOnlyStore) -> None:
        self._store = store

    def list_version_page(self, prefix: str, **_page: Any) -> VersionPage:
        keys = sorted(key for key in self._store.objects if key.startswith(prefix))
        return VersionPage(tuple(map(self._version, keys)), False, None, None)

    def capture_exact_versions(self, key: str, limit: int) -> VersionBatch:
        assert limit > 0
        return VersionBatch(key, (self._version(key),), True)

    def delete_batch(self, batch: VersionBatch) -> bool:
        self._store.delete_version(batch.key, "v1")
        return True

    @staticmethod
    def _version(key: str) -> ObjectVersion:
        return ObjectVersion(
            key=key,
            version_id="v1",
            last_modified=datetime.now(UTC),
            etag="etag",
            is_latest=True,
            is_delete_marker=False,
        )


def test_the_sweep_waits_for_a_save_that_has_begun(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await _installed_and_boot_requested(world)
        insert, saving, swept = ARTIFACTS.insert, asyncio.Event(), asyncio.Event()

        async def slow(*args: Any) -> Artifact:
            row = await insert(*args)
            saving.set()
            await swept.wait()
            return row

        async def work() -> None:
            await world.work()

        with patch.object(type(ARTIFACTS), "insert", lambda _self, *args: slow(*args)):
            async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
                tasks.create_task(work())
                await saving.wait()
                await world.owner.execute(
                    "UPDATE systems SET state = 'failed' WHERE id = %s", (world.system,)
                )
                async with await psycopg.AsyncConnection.connect(
                    authority_role_dsns("kdive_reconciler"), autocommit=True
                ) as conn:
                    deleted = await sweep_local_system_object_versions(conn, _Swept(world.store))
                swept.set()

        assert deleted == 0
        assert list((await _saved(world)).values()) == [b"kdive-ready\n"]

    run_installed(migrated_url, authority_role_dsns, drive)


def _failing_insert(url: str, *, saves: bool) -> Callable[..., Awaitable[Artifact]]:
    """Fail the insert, either before the row is saved or because only the reply was lost."""
    insert = ARTIFACTS.insert

    async def fail(_conn: Any, row: Artifact) -> Artifact:
        if saves:
            async with await psycopg.AsyncConnection.connect(url) as other:
                await insert(other, row)
        raise psycopg.OperationalError("connection lost")

    return fail


_SCRIPTS = {
    "ready": BootScript(),
    "crash": BootScript(console=_PANIC, ready=False, debugger=False),
    "crash-after-ready": BootScript(console=b"kdive-ready\n" + _PANIC),
}


@pytest.mark.parametrize("boot", _SCRIPTS)
@pytest.mark.parametrize("fault", ["store", "row", "reply"])
def test_only_an_expected_crash_needs_its_console_saved(
    migrated_url: str, authority_role_dsns: _Dsns, fault: str, boot: str
) -> None:
    async def drive(world: Scene) -> None:
        crash = boot != "ready"
        if crash:
            await _expect_crash(world, _SCRIPTS[boot])
        await _installed_and_boot_requested(world)
        await world.owner.execute("UPDATE jobs SET max_attempts = 1 WHERE kind = 'boot'")
        if fault == "store":
            world.store = _Down()
            await world.work()
        else:
            insert = _failing_insert(migrated_url, saves=fault == "reply")
            with patch.object(type(ARTIFACTS), "insert", lambda _self, *args: insert(*args)):
                await world.work()

        step = await _step(world)
        if crash:
            assert step is None, "an expected crash was reported without evidence"
            (job,) = await world.rows("SELECT failure_context FROM jobs WHERE kind = 'boot'")
            reason = job["failure_context"]["failure_detail_reason"]
            assert reason == "crash_evidence_not_saved"
        else:
            assert step == {"system_id": str(world.system), "boot_outcome": "ready"}
        kept = set((await _saved(world)).values())
        assert bool(kept) == (fault == "reply"), "a saved row lost its object, or the reverse"

    run_installed(migrated_url, authority_role_dsns, drive)
