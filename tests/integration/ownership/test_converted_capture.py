"""What must hold for a vmcore capture, before a real provider may run one (#3943)."""

from __future__ import annotations

import asyncio
from base64 import b64encode
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.db.repositories import ARTIFACTS
from kdive.domain.capacity.state import RunState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Artifact, Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind, dispatch_lane_for_kind
from kdive.jobs.capture_spool import remove_ended_captures
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import jobs as jobs_tools
from kdive.providers.fault_inject import work
from kdive.providers.fault_inject._common import SYNTHETIC_BUILD_ID, fake_core
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.ports.capture_spool import CaptureSpoolPort
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.reconciler.cleanup.artifacts.vmcore_retention import sweep_vmcore_retention
from kdive.security.authz.rbac import Role
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, cancel, request_capture, run_scene
from tests.reconciler.conftest import seed_run
from tests.store.conftest import minio_store as minio_store
from tests.support.object_store import CreateOnlyStore

type _Dsns = Callable[[str], str]
type _Drive = Callable[[Scene], Awaitable[None]]

# How far the provider came: after no object, after the raw one, or after both.
_STEPS = {0: "nothing", 1: "partial", 2: "completed"}


def _run(url: str, dsns: _Dsns, drive: _Drive, *, max_attempts: int = 3) -> None:
    run_scene(url, dsns, JobKind.CAPTURE_VMCORE, drive, max_attempts=max_attempts)


async def _expect(world: Scene, *, job: str, results: list[str | None], published: bool) -> None:
    """Expect one journal row for each change, of which only the last may be published."""
    calls = len(world.accepted)
    await world.expect(job=job, system="crashed", results=results, calls=calls, domain=True)
    rows = await world.rows(
        "SELECT v.* FROM effects e LEFT JOIN vmcore_capture_executions v ON v.change_id = e.id "
        "WHERE e.operation = 'capture_vmcore' ORDER BY e.begun_at"
    )
    states = ["capturing"] * len(results)
    if published:
        states[-1] = "published"
    assert [row["state"] for row in rows] == states
    artifacts = await world.rows(
        "SELECT object_key FROM artifacts WHERE owner_kind = 'runs' ORDER BY sensitivity DESC"
    )
    audited = await world.rows("SELECT 1 FROM audit_log WHERE transition = 'capture_vmcore'")
    assert len(audited) == int(published)
    if not published:
        assert artifacts == []
        return
    keys = [rows[-1]["raw_key"], rows[-1]["redacted_key"]]
    assert [row["object_key"] for row in artifacts] == keys
    core = fake_core(world.system, *world.guests[domain_name(world.system)].dumped)
    assert [world.store.objects[key] for key in keys] == [core, core]


async def _repeated(world: Scene, first: str) -> None:
    """Expect that the next attempt captures the same crash again, into new objects."""
    await world.lease_expired()
    assert await world.work() is not None
    await _expect(world, job="succeeded", results=[first, "completed"], published=True)
    assert await world.work() is None


async def _worker_killed(world: Scene, steps: int) -> None:
    killed = await world.kill_worker_during_the_call()
    await world.lease_expired()
    await world.reconcile()
    await world.held()
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()  # the worker is dead, but the provider is not done
    world.end_call(steps=steps)
    await world.reconcile()
    await _expect(world, job="running", results=[_STEPS[steps]], published=False)
    await _repeated(world, _STEPS[steps])


async def _late_completion(world: Scene, steps: int) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.called()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call(steps=steps)
    # The worker does not ask how far a failed call came.
    returned = "completed" if steps == 2 else "partial"
    await _expect(world, job="running", results=[returned], published=False)
    await _repeated(world, returned)


async def _canceled(world: Scene, steps: int) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        world.end_call(steps=steps)
    assert await world.work() is None, "a canceled capture was repeated"
    await world.reconcile()
    returned = "completed" if steps == 2 else "partial"
    await _expect(world, job="canceled", results=[returned], published=False)


async def _unknown_result(world: Scene, _steps: int) -> None:
    await world.lose_call()
    await _repeated(world, "unknown")


_CASES: dict[FakeCase, Callable[[Scene, int], Awaitable[None]]] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize(
    ("case", "steps"),
    [
        (case, steps)
        for case in sorted(PROVED_ON_FAKE[JobKind.CAPTURE_VMCORE])
        # Nobody can tell how far a lost call came.
        for steps in ([0] if case is FakeCase.UNKNOWN_RESULT else _STEPS)
    ],
)
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, case: FakeCase, steps: int
) -> None:
    _run(migrated_url, authority_role_dsns, lambda world: _CASES[case](world, steps))


def test_an_undisturbed_capture(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _expect(world, job="succeeded", results=["completed"], published=True)
        (row,) = await world.rows(
            "SELECT j.result_ref = a.id::text AS same FROM jobs j, artifacts a "
            "WHERE j.id = %s AND a.sensitivity = 'redacted'",
            world.job.id,
        )
        assert row["same"]
        (saved,) = await world.rows(
            "SELECT raw_key, redacted_key, raw_sha256, redacted_sha256 "
            "FROM vmcore_capture_executions"
        )
        for kind in ("raw", "redacted"):
            stored = sha256(world.store.objects[saved[f"{kind}_key"]]).digest()
            assert saved[f"{kind}_sha256"] == b64encode(stored).decode()
        assert await world.rows("SELECT 1 FROM object_write_leases") == []

    _run(migrated_url, authority_role_dsns, drive)


def test_a_teardown_waits_for_the_capture(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        lane = dispatch_lane_for_kind(JobKind.TEARDOWN)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await world.request_teardown()
            assert await world.work(lane=lane) is None, "the guest was removed while it was read"
            world.end_call()
        await _expect(world, job="succeeded", results=["completed"], published=True)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_core_without_a_build_id_is_published(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """A provider that cannot read the build ID in the core returns none (ADR 0902)."""

    async def drive(world: Scene) -> None:
        (run,) = await world.rows("SELECT id FROM runs")
        await _record_build(world, run["id"], "0" * 40)
        capture = FaultInjectRetrieve.capture

        def without_id(*args: Any, **kwargs: Any) -> CaptureOutput:
            return capture(*args, **kwargs)._replace(vmcore_build_id="")

        with patch.object(FaultInjectRetrieve, "capture", without_id):
            assert await world.work() is not None
        await _expect(world, job="succeeded", results=["completed"], published=True)

    _run(migrated_url, authority_role_dsns, drive)


def _older_than_the_crash(world: Scene) -> None:
    """Make the core on the guest disk one that was written before the recorded crash."""
    name = domain_name(world.system)
    guest = world.guests[name]
    assert guest.dumped_at is not None
    world.guests[name] = replace(guest, dumped_at=guest.dumped_at - 3600)


async def _no_crash_record(world: Scene) -> None:
    await world.rows("DELETE FROM guest_crashes RETURNING 1")


@pytest.mark.parametrize("why", ["older", "unrecorded"])
def test_a_core_that_cannot_be_of_this_crash_is_refused(
    migrated_url: str, authority_role_dsns: _Dsns, why: str
) -> None:
    async def drive(world: Scene) -> None:
        if why == "older":
            _older_than_the_crash(world)
        else:
            await _no_crash_record(world)
        while await world.work() is not None:
            pass
        await _expect(world, job="failed", results=["partial"], published=False)
        assert await _failure_reason(world) == "vmcore_older_than_crash"
        message = await _failure_message(world)
        assert "still on the guest disk" in message
        assert ("provision a new System" in message) == (why == "older")
        written = world.guests[domain_name(world.system)].dumped_at
        assert datetime.fromtimestamp(written, UTC).isoformat(timespec="milliseconds") in message
        for row in await world.rows(
            "SELECT e.begun_at FROM guest_crashes c JOIN effects e USING (id)"
        ):
            assert row["begun_at"].astimezone(UTC).isoformat(timespec="milliseconds") in message

    _run(migrated_url, authority_role_dsns, drive)


def test_a_host_dump_reads_the_guest_and_needs_no_crash_record(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await _no_crash_record(world)
        assert await world.work() is not None
        await _expect(world, job="succeeded", results=["completed"], published=True)

    run_scene(
        migrated_url,
        authority_role_dsns,
        JobKind.CAPTURE_VMCORE,
        drive,
        capture=CaptureMethod.HOST_DUMP,
    )


async def _record_build(world: Scene, run_id: UUID, build_id: str) -> None:
    await world.rows(
        "INSERT INTO run_steps (run_id, step, state, result) "
        "VALUES (%s, 'build', 'succeeded', %s) RETURNING 1",
        run_id,
        Jsonb({"build_id": build_id}),
    )


async def _failure_reason(world: Scene) -> str:
    (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
    return row["failure_context"]["failure_detail_reason"]


async def _failure_message(world: Scene) -> str:
    (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
    return row["failure_context"]["failure_message"]


def _change_guest(world: Scene, **changes: Any) -> None:
    name = domain_name(world.system)
    world.guests[name] = replace(world.guests[name], **changes)


def test_a_guest_that_still_dumps_is_left_on_and_can_be_asked_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        _change_guest(world, dumping=True)
        before = world.guests[domain_name(world.system)]
        while await world.work() is not None:
            pass
        await _expect(world, job="failed", results=["partial"] * 3, published=False)
        assert await _failure_reason(world) == "kdump_guest_still_running"
        assert world.guests[domain_name(world.system)] == before

        _change_guest(world, dumping=False)
        (run,) = await world.rows("SELECT id FROM runs")
        again = await request_capture(world.pool, run["id"], CaptureMethod.KDUMP)
        assert again.error_category is None, again
        assert await world.work() is not None
        rows = await world.rows(
            "SELECT state FROM vmcore_capture_executions WHERE state = 'published'"
        )
        assert rows == [{"state": "published"}]

    _run(migrated_url, authority_role_dsns, drive)


def test_a_core_without_a_time_is_not_accepted(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        _change_guest(world, dumped_at=None)
        while await world.work() is not None:
            pass
        await _expect(world, job="failed", results=["partial"] * 3, published=False)
        assert await _failure_reason(world) == "vmcore_time_unknown"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_core_of_another_kernel_is_left_for_the_run_that_crashed(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        (run,) = await world.rows("SELECT id FROM runs")
        await _record_build(world, run["id"], "0" * 40)
        assert await world.work() is not None
        await _expect(world, job="failed", results=["partial"], published=False)
        assert await _failure_reason(world) == "vmcore_other_kernel"
        assert SYNTHETIC_BUILD_ID in await _failure_message(world)

        async with world.pool.connection() as conn:
            crashed = await seed_run(conn, world.system, run_state=RunState.SUCCEEDED)
        await _record_build(world, crashed, SYNTHETIC_BUILD_ID)
        other = await request_capture(world.pool, crashed, CaptureMethod.KDUMP)
        assert other.error_category is None, other
        assert await world.work() is not None
        rows = await world.rows(
            "SELECT run_id, state FROM vmcore_capture_executions WHERE state = 'published'"
        )
        assert rows == [{"run_id": crashed, "state": "published"}]

    _run(migrated_url, authority_role_dsns, drive)


def _another_object(store: CreateOnlyStore, output: CaptureOutput) -> CaptureOutput:
    request = store.requests[output.raw.key]
    assert isinstance(request, ConditionalArtifactWriteRequest)
    other = store.create_if_absent(replace(request, key=f"{request.key}-other"))
    assert isinstance(other, StoredArtifact)
    return output._replace(raw=other)


def _another_version(_store: CreateOnlyStore, output: CaptureOutput) -> CaptureOutput:
    return output._replace(raw=output.raw._replace(version_id="v0"))


def _another_capture(store: CreateOnlyStore, output: CaptureOutput) -> CaptureOutput:
    request = store.requests[output.raw.key]
    assert isinstance(request, ConditionalArtifactWriteRequest)
    metadata = {**request.metadata, "vmcore-execution": str(uuid4())}
    store.requests[output.raw.key] = replace(request, metadata=metadata)
    return output


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_another_object, "inconsistent vmcore destinations"),
        (_another_version, "object identity changed"),
        (_another_capture, "object identity changed"),
    ],
)
def test_a_core_that_is_not_the_one_of_this_capture_is_not_published(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    answer: Callable[[CreateOnlyStore, CaptureOutput], CaptureOutput],
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def drive(world: Scene) -> None:
        capture = FaultInjectRetrieve.capture

        def wrong(provider: FaultInjectRetrieve, *args: Any, **kwargs: Any) -> CaptureOutput:
            return answer(world.store, capture(provider, *args, **kwargs))

        with patch.object(FaultInjectRetrieve, "capture", wrong):
            assert await world.work() is not None

        assert await world.rows("SELECT 1 FROM artifacts WHERE owner_kind = 'runs'") == []
        assert await world.rows("SELECT state FROM vmcore_capture_executions") == [
            {"state": "capturing"}
        ]
        (job,) = await world.rows("SELECT state FROM jobs WHERE id = %s", world.job.id)
        assert job["state"] != "succeeded"
        assert reason in caplog.text

    _run(migrated_url, authority_role_dsns, drive)


def test_a_lost_reply_does_not_end_the_call(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        await world.held(job="queued")
        world.end_call()
        await world.reconcile()
        assert await world.work() is not None
        await _expect(world, job="succeeded", results=["completed", "completed"], published=True)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_system_that_is_being_torn_down_is_not_captured_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=1)
        await world.reconcile()
        await world.request_teardown()
        await world.lease_expired()
        assert await world.work() is not None
        await _expect(world, job="failed", results=["partial"], published=False)

    _run(migrated_url, authority_role_dsns, drive)


def test_the_last_attempt_is_not_repeated(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call()
        await world.lease_expired()
        await world.reconcile()
        await world.reconcile()
        assert await world.work() is None
        await _expect(world, job="failed", results=["completed"], published=False)

    _run(migrated_url, authority_role_dsns, drive, max_attempts=1)


def test_a_failed_capture_frees_the_system_and_may_be_repeated(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        no_core = CategorizedError("no core", category=ErrorCategory.READINESS_FAILURE)
        with patch.object(FaultInjectRetrieve, "capture", side_effect=no_core):
            assert await world.work() is not None
        await _expect(world, job="queued", results=["partial"], published=False)
        assert await world.work() is not None
        await _expect(world, job="succeeded", results=["partial", "completed"], published=True)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("failing", ["artifact", "audit"])
def test_a_core_is_published_completely_or_not_at_all(
    migrated_url: str, authority_role_dsns: _Dsns, failing: str
) -> None:
    """The second artifact row, or the audit after both rows, cannot be saved."""

    async def drive(world: Scene) -> None:
        insert, failed = ARTIFACTS.insert, psycopg.errors.DeadlockDetected("deadlock detected")

        async def insert_raw_only(conn: psycopg.AsyncConnection, row: Artifact) -> Artifact:
            if row.sensitivity is Sensitivity.REDACTED:
                raise failed
            return await insert(conn, row)

        with (
            patch.object(type(ARTIFACTS), "insert", lambda _self, *args: insert_raw_only(*args))
            if failing == "artifact"
            else patch.object(vmcore.audit, "record", side_effect=failed)
        ):
            assert await world.work() is not None
        assert len(world.store.objects) == 2
        await _expect(world, job="queued", results=["completed"], published=False)
        assert await world.work() is not None
        await _expect(world, job="succeeded", results=["completed", "completed"], published=True)

    _run(migrated_url, authority_role_dsns, drive)


async def _someone_waits(world: Scene) -> None:
    """Wait until a session of this test's database waits for the lock of another one."""
    async with asyncio.timeout(30):
        while not await world.rows(
            "SELECT 1 FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        ):
            await asyncio.sleep(0.01)


async def _ask_to_cancel(world: Scene) -> ToolResponse:
    ctx = request_context(Role.ADMIN)
    return await jobs_tools.cancel_job(world.pool, ctx, str(world.job.id))


def test_a_cancel_before_the_publication_bars_it(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """Both objects are stored. The cancel has the job's row, and the publication waits for it."""

    async def drive(world: Scene) -> None:
        lock_job, save_end, locked = jobs_tools._locked_job_state, vmcore.save_end, asyncio.Event()

        async def lock_first(*args: Any) -> Any:
            state = await lock_job(*args)
            locked.set()
            await _someone_waits(world)
            return state

        async with asyncio.TaskGroup() as tasks:

            async def publish_second(*args: Any, **kwargs: Any) -> Any:
                assert len(world.store.objects) == 2
                canceled.append(tasks.create_task(_ask_to_cancel(world)))
                async with asyncio.timeout(30):
                    await locked.wait()
                return await save_end(*args, **kwargs)

            canceled: list[asyncio.Task[ToolResponse]] = []
            with (
                patch.object(jobs_tools, "_locked_job_state", lock_first),
                patch.object(vmcore, "save_end", publish_second),
            ):
                assert await world.work() is not None
        assert [task.result().status for task in canceled] == ["canceled"]
        await _expect(world, job="canceled", results=["completed"], published=False)
        assert await world.work() is None, "a canceled capture was repeated"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_cancel_during_the_publication_comes_too_late(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        complete = vmcore.complete_job
        canceled: list[asyncio.Task[ToolResponse]] = []

        async with asyncio.TaskGroup() as tasks:

            async def cancel_meanwhile(*args: Any, **kwargs: Any) -> Any:
                canceled.append(tasks.create_task(_ask_to_cancel(world)))
                await _someone_waits(world)
                return await complete(*args, **kwargs)

            with patch.object(vmcore, "complete_job", cancel_meanwhile):
                assert await world.work() is not None
        (answer,) = [task.result() for task in canceled]
        assert (answer.status, answer.data["current_status"]) == ("error", "succeeded")
        await _expect(world, job="succeeded", results=["completed"], published=True)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_claim_lost_before_the_publication_bars_it(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        save_end = vmcore.save_end

        async def publish_late(*args: Any, **kwargs: Any) -> Any:
            assert len(world.store.objects) == 2
            await world.lease_expired()
            await world.held()
            return await save_end(*args, **kwargs)

        with patch.object(vmcore, "save_end", publish_late):
            assert await world.work(renew=False) is not None
        await _expect(world, job="running", results=["completed"], published=False)
        await _repeated(world, "completed")

    _run(migrated_url, authority_role_dsns, drive)


def test_a_claim_that_runs_out_during_the_publication_is_not_taken_over(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        complete = vmcore.complete_job

        async def outlive_the_lease(*args: Any, **kwargs: Any) -> Any:
            await world.lease_expired()
            assert await world.work() is None, "another worker took the job"
            return await complete(*args, **kwargs)

        with patch.object(vmcore, "complete_job", outlive_the_lease):
            assert await world.work(renew=False) is not None
        await _expect(world, job="succeeded", results=["completed"], published=True)
        assert await world.work() is None

    _run(migrated_url, authority_role_dsns, drive)


def test_a_failed_kdump_is_never_replaced_by_another_method(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        asked: list[CaptureMethod] = []

        def no_core(_self: object, _system: UUID, _run: UUID, method: CaptureMethod, **_: UUID):
            asked.append(method)
            raise CategorizedError("no core", category=ErrorCategory.READINESS_FAILURE)

        with patch.object(FaultInjectRetrieve, "capture", no_core):
            while await world.work() is not None:
                pass
        assert asked == [CaptureMethod.KDUMP] * 3
        await _expect(world, job="failed", results=["partial"] * 3, published=False)
        jobs = await world.rows(
            "SELECT payload->>'method' AS method FROM jobs WHERE kind = 'capture_vmcore'"
        )
        assert jobs == [{"method": "kdump"}]

    _run(migrated_url, authority_role_dsns, drive)


def test_a_core_that_was_published_meanwhile_is_not_replaced(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """Two jobs may read the same crash with two methods, and both pass the first check."""

    async def drive(world: Scene) -> None:
        (run,) = await world.rows("SELECT id FROM runs")
        other = await request_capture(world.pool, run["id"], CaptureMethod.HOST_DUMP)
        assert other.error_category is None, other
        checked = vmcore.require_recoverable

        async def let_the_other_go_first(*args: Any, **kwargs: Any) -> Any:
            with patch.object(vmcore, "require_recoverable", checked):
                assert await world.work() is not None
            return await checked(*args, **kwargs)

        with patch.object(vmcore, "require_recoverable", let_the_other_go_first):
            assert await world.work() is not None
        rows = await world.rows("SELECT method, state FROM vmcore_capture_executions")
        assert rows == [{"method": "host_dump", "state": "published"}]
        assert len(world.accepted) == 1
        jobs = await world.rows(
            "SELECT state FROM jobs WHERE kind = 'capture_vmcore' ORDER BY created_at"
        )
        assert [row["state"] for row in jobs] == ["failed", "succeeded"]

    _run(migrated_url, authority_role_dsns, drive)


def test_objects_of_a_lost_capture_are_deleted_once_its_call_has_ended(
    migrated_url: str, authority_role_dsns: _Dsns, minio_store: ObjectStore
) -> None:
    """Without a retention time, and the core of the next attempt stays."""

    written: set[str] = set()

    async def sweep(world: Scene) -> list[str]:
        for request in world.store.created:
            written.add(request.key)
            minio_store.create_if_absent(request)
        # Only for this sweep: the passes of the scene use a store that keeps no versions.
        await world.owner.execute("INSERT INTO vmcore_retention_baseline (mode) VALUES ('fresh')")
        async with await psycopg.AsyncConnection.connect(world.dsn("kdive_reconciler")) as conn:
            await sweep_vmcore_retention(conn, minio_store, None)
        await world.owner.execute("DELETE FROM vmcore_retention_baseline")
        rows = await world.rows("SELECT state FROM vmcore_capture_executions ORDER BY created_at")
        return [row["state"] for row in rows]

    def sizes(keys: list[str]) -> list[int]:
        found = [minio_store.head(key) for key in keys]
        return [head.size_bytes for head in found if head is not None]

    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.reconcile()
        assert await sweep(world) == ["capturing"], "the call may still write"

        await world.witness_end(killed)
        world.end_call(steps=2)
        await world.reconcile()
        lost = list(world.store.objects)
        assert await sweep(world) == ["retired"]
        assert sizes(lost) == [0, 0], "only the tombstones are left"

        assert await world.work() is not None
        assert await sweep(world) == ["retired", "published"]
        published = [key for key in world.store.objects if key not in lost]
        assert sizes(published) == [len(world.store.objects[key]) for key in published]
        assert len(published) == 2

    try:
        _run(migrated_url, authority_role_dsns, drive)
    finally:
        for key in written:
            for version in minio_store.capture_exact_versions(key, 20).targets:
                minio_store.delete_version(key, version.version_id)


def _spool(world: Scene) -> CaptureSpoolPort:
    spool = world.resolver().runtimes()[0].capture_spool
    assert spool is not None
    return spool


async def _clean(world: Scene) -> int:
    """Run one cleanup pass as a worker does; return how many dumps are left."""
    async with AsyncConnectionPool(world.dsn("kdive_worker"), min_size=1) as pool:
        await remove_ended_captures(pool, _spool(world))
    return len(_spool(world).executions())


def _run_host_dump(url: str, dsns: _Dsns, drive: _Drive) -> None:
    run_scene(url, dsns, JobKind.CAPTURE_VMCORE, drive, capture=CaptureMethod.HOST_DUMP)


@pytest.mark.parametrize("ended_by", ["provider", "reboot"])
def test_the_dump_of_a_killed_worker_goes_once_its_call_has_ended(
    migrated_url: str, authority_role_dsns: _Dsns, ended_by: str
) -> None:
    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.reconcile()
        assert await _clean(world) == 1, "the worker may still live"
        await world.witness_end(killed)
        await world.reconcile()
        assert await _clean(world) == 1, "the provider may still write"
        if ended_by == "provider":
            world.end_call(steps=1)
        else:
            world.end_call(steps=0, lost=True)
            await world.reboot()
        assert await _clean(world) == 1, "nothing has recorded the end yet"
        await world.reconcile()
        assert await _clean(world) == 0
        assert await world.work() is not None
        assert _spool(world).executions() == [], "a capture that succeeds leaves nothing"

    _run_host_dump(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("lost", ["nothing", "claim", "job"])
def test_the_dump_of_a_running_capture_stays(
    migrated_url: str, authority_role_dsns: _Dsns, lost: str
) -> None:
    """The worker still uses the file, also after it lost its claim or the job was canceled."""

    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True, renew=lost != "claim"))
            await world.called()
            if lost == "claim":
                await world.lease_expired()
            elif lost == "job":
                await cancel(world)
            await world.reconcile()
            assert await _clean(world) == 1
            world.end_call()
        assert _spool(world).executions() == [], "the capture removes its own dump"

    _run_host_dump(migrated_url, authority_role_dsns, drive)


def test_the_dump_stays_when_only_the_reply_is_lost(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        assert await _clean(world) == 1
        world.end_call()
        await world.reconcile()
        assert await _clean(world) == 0

    _run_host_dump(migrated_url, authority_role_dsns, drive)


def test_a_dump_that_the_database_does_not_know_stays(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """For example after the database was replaced or restored."""

    removed: list[UUID] = []

    class Unknown:
        def executions(self) -> list[UUID]:
            return [uuid4()]

        def remove(self, execution_id: UUID) -> None:
            removed.append(execution_id)

    async def drive(world: Scene) -> None:
        async with AsyncConnectionPool(world.dsn("kdive_worker"), min_size=1) as pool:
            await remove_ended_captures(pool, Unknown())
        assert removed == []

    _run_host_dump(migrated_url, authority_role_dsns, drive)


def test_a_host_dump_of_another_systems_guest_is_refused_and_not_repeated(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        world.domains[domain_name(world.system)] = uuid4()
        assert await world.work() is not None
        assert await world.work() is None, "a refused dump was repeated"
        assert not world.accepted and not world.store.objects
        (row,) = await world.rows(
            "SELECT j.state AS job, j.error_category, s.state AS system, "
            "j.failure_context ->> 'failure_detail_reason' AS reason "
            "FROM jobs j, systems s WHERE j.id = %s",
            world.job.id,
        )
        assert (row["job"], row["system"]) == ("failed", "crashed")
        assert (row["error_category"], row["reason"]) == ("conflict", "domain_ownership_unproved")
        assert not await world.rows("SELECT 1 FROM artifacts WHERE owner_kind = 'runs'")

    _run_host_dump(migrated_url, authority_role_dsns, drive)
