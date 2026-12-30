"""``ops.reconcile_now`` with the real server and reconciler accounts (ADR-0785, #4090)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import LiteralString, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.console.cursor import save_cursor
from kdive.artifacts.console.rotation import RotationState
from kdive.artifacts.storage import ObjectVersion, VersionBatch, VersionPage
from kdive.artifacts.uploads.write_lease import hold_write_lease
from kdive.domain.capacity.state import JobState, RunState, SystemState
from kdive.mcp.tools.ops.reconcile import reconcile as ops_reconcile
from kdive.providers.infra.reaping import DumpVolume, NullReaper, OrphanedCapture
from kdive.reconciler.loop import Reconciler
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import PlatformRole
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.capture_reaping_support import REMOTE, seed_capture_job, seed_chain
from tests.reconciler.conftest import connect, seed_run, seed_running_job, seed_system

_ROLES = ("kdive_server", "kdive_worker", "kdive_reconciler", "kdive_lifecycle_witness")


@pytest.mark.parametrize("role", _ROLES)
def test_only_the_server_requests_and_only_the_reconciler_answers(
    migrated_url: str, authority_role_dsns: Callable[[str], str], role: str
) -> None:
    server, reconciler = role == "kdive_server", role == "kdive_reconciler"
    statements: dict[LiteralString, bool] = {
        "SELECT * FROM reconcile_requests": server or reconciler,
        "INSERT INTO reconcile_requests (id) VALUES (gen_random_uuid())": server,
        "INSERT INTO reconcile_requests (id, finished_at, report) "
        "VALUES (gen_random_uuid(), now(), '{}')": False,
        "INSERT INTO reconcile_requests (id, requested_at) "
        "VALUES (gen_random_uuid(), now())": False,
        "UPDATE reconcile_requests SET finished_at = now(), report = '{}'": reconciler,
        "UPDATE reconcile_requests SET requested_at = now()": False,
        "DELETE FROM reconcile_requests": reconciler,
    }
    with psycopg.connect(authority_role_dsns(role), autocommit=True) as conn:
        for statement, allowed in statements.items():
            if allowed:
                conn.execute(statement)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)


class _Volumes:
    async def list_dump_volumes(self) -> list[DumpVolume]:
        return [DumpVolume("orphan.core", None, 0.0)]

    async def delete_dump_volume(self, name: str, *, expected_mtime_epoch_s: float) -> bool:
        return True


class _Captures:
    async def reclaim_capture(self, capture: OrphanedCapture) -> bool:
        return True


class _Store:
    """One rowless console part of a gone System, and every retirement succeeds."""

    def __init__(self, key: str) -> None:
        self.versions = (ObjectVersion(key, "v1", datetime.now(UTC), "etag", True, False),)

    def list_version_page(self, prefix: str, **markers: object) -> VersionPage:
        entries = self.versions if self.versions[0].key.startswith(prefix) else ()
        return VersionPage(entries, False, None, None)

    def iter_prefix_version_pages(self, prefix: str) -> list[VersionPage]:
        return [self.list_version_page(prefix)]

    def capture_exact_versions(self, key: str, limit: int) -> VersionBatch:
        return VersionBatch(key, self.versions, True)

    def delete_batch(self, batch: VersionBatch) -> bool:
        return True

    def delete_retired_key_batch(self, key: str, limit: int) -> bool:
        return True

    def delete_version(self, key: str, version_id: str) -> None:
        return None

    def iter_prefix_pages_with_mtime(self, prefix: str) -> list[list[object]]:
        return [[]]

    def list_prefix(self, prefix: str) -> list[str]:
        return []

    def head(self, key: str, **version: object) -> None:
        return None


async def _build_artifact(conn: psycopg.AsyncConnection, run_id: UUID) -> None:
    await conn.execute(
        "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
        "retention_class) VALUES ('runs', %s, %s, 'etag', 'redacted', 'build')",
        (run_id, f"local/runs/{uuid4()}"),
    )


async def _seed_work(conn: psycopg.AsyncConnection) -> UUID:
    """One row of work for nine of the repairs that the server account could not run."""
    # abandoned_jobs and stale_write_leases: a lapsed job with no attempt left, holding a lease.
    system = await seed_system(conn)
    run = await seed_run(conn, system, run_state=RunState.RUNNING)
    job = await seed_running_job(
        conn, f"{run}:capture", lease_seconds=-600, attempt=3, max_attempts=3
    )
    await hold_write_lease(conn, "runs", run, job)
    # reaped_captures.
    _, capture_run = await seed_chain(conn)
    await seed_capture_job(conn, capture_run, state=JobState.FAILED)
    # gone_console_cursors_deleted, system_artifact_rows_gc_count, local versions.
    gone = await seed_system(conn, system_state=SystemState.TORN_DOWN)
    await save_cursor(
        conn,
        gone,
        RotationState(plaintext_offset=1, carry=b"t", next_index=0, boot_gen=0, boot_id="b"),
    )
    await conn.execute(
        "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
        "retention_class) VALUES ('systems', %s, %s, 'etag', 'redacted', 'console')",
        (gone, f"local/systems/{gone}/console-part-0-0"),
    )
    # investigation_artifacts_gc_count: a closed investigation past its grace.
    closed_run = await seed_run(conn, await seed_system(conn), run_state=RunState.SUCCEEDED)
    await conn.execute(
        "UPDATE investigations SET state = 'closed', cleanup_pending_at = now() - %s "
        "WHERE id = (SELECT investigation_id FROM runs WHERE id = %s)",
        (timedelta(days=30), closed_run),
    )
    await _build_artifact(conn, closed_run)
    # expired_build_artifacts_gc_count: a run-owned build past its retention.
    old_run = await seed_run(conn, await seed_system(conn), run_state=RunState.SUCCEEDED)
    await _build_artifact(conn, old_run)
    await conn.execute(
        "UPDATE artifacts SET created_at = now() - interval '400 days' WHERE owner_id = %s",
        (old_run,),
    )
    return gone


def test_a_requested_pass_does_the_repairs_the_server_account_cannot(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    ctx = RequestContext(
        principal="op-1",
        agent_session="s",
        projects=(),
        roles={},
        platform_roles=frozenset({PlatformRole.PLATFORM_OPERATOR}),
    )

    async def _run() -> None:
        async with await connect(migrated_url) as seed:
            gone = await _seed_work(seed)
            key = f"local/systems/{gone}/console-part-0-0-{uuid4()}"
            config = make_reconcile_config(
                upload_store=_Store(key),
                dump_volume_reaper=_Volumes(),
                capture_reapers={REMOTE: _Captures()},
            )
            async with (
                AsyncConnectionPool(authority_role_dsns("kdive_server"), min_size=1) as server,
                AsyncConnectionPool(authority_role_dsns("kdive_reconciler"), min_size=1) as own,
            ):
                call = asyncio.create_task(ops_reconcile.reconcile_now(server, ctx, poll_s=0.01))
                async with asyncio.timeout(10):
                    query = "SELECT id FROM reconcile_requests"
                    while await (await seed.execute(query)).fetchone() is None:
                        await asyncio.sleep(0.01)
                await Reconciler(own, NullReaper(), config=config).run_once()
                response = await call
        assert response.data["failures"] == "", response.data
        assert response.status == "ok"
        counts = cast(dict[str, int], response.data["repair_counts"])
        worked = (
            "abandoned_jobs",
            "stale_write_leases",
            "reaped_captures",
            "reaped_dump_volumes",
            "gone_console_cursors_deleted",
            "system_artifact_rows_gc_count",
            "local_system_object_versions_deleted",
            "investigation_artifacts_gc_count",
            "expired_build_artifacts_gc_count",
        )
        assert {kind: counts[kind] for kind in worked if counts[kind] < 1} == {}

    asyncio.run(_run())
