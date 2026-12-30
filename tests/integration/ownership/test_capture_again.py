"""A capture that failed or was canceled may be asked for again, for the same crash (#3943)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest

from kdive.db import migrate
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind, dispatch_lane_for_kind
from kdive.jobs.handlers.artifacts import vmcore
from kdive.mcp.responses import ToolResponse
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.security import audit
from kdive.services.effects import EffectResult, ReturnUnsaved
from tests.integration.ownership.converted import Scene, cancel, request_capture, run_scene

type _Dsns = Callable[[str], str]


def _run(
    url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]], *, max_attempts: int = 1
) -> None:
    run_scene(url, dsns, JobKind.CAPTURE_VMCORE, drive, max_attempts=max_attempts)


async def _ask(world: Scene, **options: Any) -> ToolResponse:
    (run,) = await world.rows("SELECT id FROM runs")
    return await request_capture(world.pool, run["id"], **options)


async def _fail(world: Scene) -> None:
    no_core = CategorizedError("no core", category=ErrorCategory.READINESS_FAILURE)
    with patch.object(FaultInjectRetrieve, "capture", side_effect=no_core):
        assert await world.work() is not None
    await _jobs(world, "failed")


async def _jobs(world: Scene, *states: str) -> None:
    rows = await world.rows(
        "SELECT state FROM jobs WHERE kind <> 'force_crash' ORDER BY created_at"
    )
    assert [row["state"] for row in rows] == list(states)


async def _pairs(world: Scene) -> list[dict[str, Any]]:
    return await world.rows(
        "SELECT state, raw_key, redacted_key FROM vmcore_capture_executions ORDER BY created_at"
    )


async def _captured_again(world: Scene, asked: ToolResponse) -> None:
    """Expect that the same job runs once more and publishes the only core of the Run."""
    assert (asked.status, asked.object_id) == ("queued", str(world.job.id)), asked
    before = dict(world.store.objects)
    assert await world.work() is not None
    await _jobs(world, "succeeded")
    pairs = await _pairs(world)
    assert [pair["state"] for pair in pairs] == ["capturing", "published"]
    published = {pairs[-1]["raw_key"], pairs[-1]["redacted_key"]}
    assert published.isdisjoint(before)
    assert set(world.store.objects) == before.keys() | published
    assert {key: world.store.objects[key] for key in before} == before, "an object was replaced"
    named = await world.rows("SELECT object_key FROM artifacts WHERE owner_kind = 'runs'")
    assert {row["object_key"] for row in named} == published


async def _requests(world: Scene) -> list[str]:
    rows = await world.rows(
        "SELECT transition FROM audit_log WHERE tool = 'vmcore.fetch' "
        "AND transition <> 'capture_vmcore' ORDER BY ts"
    )
    return [row["transition"] for row in rows]


def test_an_unfinished_capture_is_returned_and_not_restarted(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        before = await _requests(world)
        assert before == ["capture_vmcore:queued:kdump"], "the first request is audited"
        waiting = await _ask(world)
        assert (waiting.status, waiting.object_id) == ("queued", str(world.job.id))
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            running = await _ask(world)
            assert (running.status, running.object_id) == ("running", str(world.job.id))
            await _jobs(world, "running")
            world.end_call()
        await _jobs(world, "succeeded")
        assert await _requests(world) == before

    _run(migrated_url, authority_role_dsns, drive)


def test_a_restart_is_audited_with_the_user_who_asked(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await _fail(world)
        await _ask(world, principal="second")
        (entry,) = await world.rows(
            "SELECT object_kind, object_id, transition FROM audit_log WHERE principal = 'second'"
        )
        (run,) = await world.rows("SELECT id FROM runs")
        assert entry == {
            "object_kind": "runs",
            "object_id": run["id"],
            "transition": "capture_vmcore:queued:kdump",
        }
        (job,) = await world.rows("SELECT authorizing FROM jobs WHERE kind = 'capture_vmcore'")
        assert job["authorizing"]["principal"] == "user-1", "the job keeps its first requester"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_restart_and_its_audit_entry_are_saved_together(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await _fail(world)
        with (
            patch.object(audit, "record", side_effect=OSError("connection lost")),
            pytest.raises(OSError, match="connection lost"),
        ):
            await _ask(world, principal="second")
        await _jobs(world, "failed")

    _run(migrated_url, authority_role_dsns, drive)


def test_a_capture_that_migration_0228_failed_is_made_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    script = (migrate.SCHEMA_DIR / "0228_vmcore_captures.sql").read_text()
    end_captures = script[script.index("    UPDATE public.jobs\n") :].split(";\n    GET ")[0]

    async def drive(world: Scene) -> None:
        await world.owner.execute("UPDATE jobs SET attempt = 1")  # waits for another attempt
        await world.owner.execute(end_captures.encode())
        (job,) = await world.rows(
            "SELECT state, failure_context->>'failure_detail_reason' AS reason FROM jobs "
            "WHERE kind = 'capture_vmcore'"
        )
        assert job == {"state": "failed", "reason": "capture_not_repeated"}
        asked = await _ask(world)
        assert (asked.status, asked.object_id) == ("queued", str(world.job.id)), asked
        assert await world.work() is not None
        await _jobs(world, "succeeded")
        assert [pair["state"] for pair in await _pairs(world)] == ["published"]

    _run(migrated_url, authority_role_dsns, drive)


def test_a_failed_capture_is_made_again(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        await _fail(world)
        await _captured_again(world, await _ask(world))

    _run(migrated_url, authority_role_dsns, drive)


def test_a_canceled_capture_is_made_again_after_its_call_has_ended(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await cancel(world)
            refused = await _ask(world)
            assert refused.error_category == "conflict"
            assert refused.data["reason"] == "system_held"
            await _jobs(world, "canceled")
            world.end_call()
        await _captured_again(world, await _ask(world))

    _run(migrated_url, authority_role_dsns, drive)


def test_objects_of_a_lost_capture_are_not_replaced(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The worker died when both objects were saved, and the job has no attempt left."""

    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.reconcile()
        refused = await _ask(world)
        assert refused.data["reason"] == "system_held"
        await _jobs(world, "failed")
        await world.witness_end(killed)
        world.end_call()
        await world.reconcile()
        await world.reconcile()
        await _jobs(world, "failed")
        assert len(world.store.objects) == 2
        await _captured_again(world, await _ask(world))

    _run(migrated_url, authority_role_dsns, drive)


def test_a_published_core_is_returned_although_the_worker_did_not_learn_of_it(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    save_end = vmcore.save_end

    async def lose_the_answer(conn: Any, job: Any, change: Any, *args: Any, **kwargs: Any) -> Any:
        await save_end(conn, job, change, *args, **kwargs)
        raise ReturnUnsaved(change, EffectResult.COMPLETED) from OSError("connection lost")

    async def drive(world: Scene) -> None:
        with patch.object(vmcore, "save_end", lose_the_answer):
            assert await world.work() is not None
        await _jobs(world, "succeeded")
        saved = dict(world.store.objects)
        asked = await _ask(world)
        assert (asked.status, asked.object_id) == ("succeeded", str(world.job.id))
        assert await world.work() is None
        assert [pair["state"] for pair in await _pairs(world)] == ["published"]
        assert world.store.objects == saved

    _run(migrated_url, authority_role_dsns, drive)


def test_a_system_that_is_no_longer_crashed_is_not_captured_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await _fail(world)
        await world.request_teardown()
        assert await world.work(lane=dispatch_lane_for_kind(JobKind.TEARDOWN)) is not None
        refused = await _ask(world)
        assert refused.error_category == "configuration_error"
        assert refused.data["current_status"] == "torn_down"
        await _jobs(world, "failed", "succeeded")

    _run(migrated_url, authority_role_dsns, drive)


def test_an_old_idempotency_key_gives_the_old_answer(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        first = await _ask(world, key="first")
        await _fail(world)
        again = await _ask(world, key="first")
        assert again.model_dump() == first.model_dump()
        await _jobs(world, "failed")
        await _captured_again(world, await _ask(world, key="second"))

    _run(migrated_url, authority_role_dsns, drive)


def test_two_callers_restart_a_job_once(
    migrated_url: str, authority_role_dsns: _Dsns, caplog: pytest.LogCaptureFixture
) -> None:
    async def drive(world: Scene) -> None:
        await _fail(world)
        before = await _requests(world)
        with caplog.at_level(logging.INFO, logger="kdive.jobs.queue"):
            answers = await asyncio.gather(_ask(world), _ask(world))
        assert {UUID(answer.object_id) for answer in answers} == {world.job.id}
        restarts = [record for record in caplog.records if "recycled job" in record.getMessage()]
        assert len(restarts) == 1
        assert await _requests(world) == [*before, "capture_vmcore:queued:kdump"]
        await _captured_again(world, answers[0])
        assert await world.work() is None

    _run(migrated_url, authority_role_dsns, drive)
