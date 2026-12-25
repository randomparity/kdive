"""What must hold for a recorded operation before a real provider may run it (#3940).

Each case in ``PROVED_ON_FAKE`` runs here, for each operation that claims it, with real workers,
queue, database roles and reconciler passes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import psycopg
import pytest
from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.domain.operations.jobs import Job, JobKind, dispatch_lane_for_kind
from kdive.jobs import worker
from kdive.jobs.handlers import systems
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.models import HandlerRegistry
from kdive.mcp.tools import jobs as jobs_tools
from kdive.providers.fault_inject import work
from kdive.security.authz.rbac import Role
from kdive.security.secrets.redaction import SecretRedactionFilter
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services import effects
from kdive.services.effects import EffectOperation
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, scene
from tests.support.worker_fence import claim_job

PROVISION, TEARDOWN = EffectOperation.PROVISION, EffectOperation.TEARDOWN
BOTH = pytest.mark.parametrize("operation", [PROVISION, TEARDOWN])
type _Dsns = Callable[[str], str]


async def _settled(world: Scene, *, results: list[str | None], calls: int) -> None:
    provision = world.operation is PROVISION
    await world.expect(
        job="succeeded",
        system="ready" if provision else "torn_down",
        results=results,
        calls=calls,
        domain=provision,
    )


async def _removed(world: Scene, *, job: str, results: list[str | None], calls: int) -> None:
    """Run the teardown queued for a failed provision, and expect nothing to remain."""
    claimed = await world.work()
    assert claimed is not None and claimed.kind == "teardown"
    await world.expect(job=job, system="failed", results=results, calls=calls, domain=False)


async def _worker_killed(world: Scene) -> None:
    killed = await world.kill_worker_during_the_call()
    await world.lease_expired()
    await world.reconcile()
    await world.held()
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()  # the worker is dead, but the provider is not done
    world.end_call()
    await world.held()
    await world.reconcile()
    assert await world.work() is not None
    await _settled(world, results=["completed"], calls=1)


async def _late_completion(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.called()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call()
    waiting = "provisioning" if world.operation is PROVISION else "tearing_down"
    await world.expect(
        job="running",
        system=waiting,
        results=["completed"],
        calls=1,
        domain=world.operation is PROVISION,
    )
    assert await world.work() is not None
    await _settled(world, results=["completed"], calls=1)


async def _cancel(world: Scene) -> None:
    response = await jobs_tools.cancel_job(
        world.pool, request_context(Role.ADMIN), str(world.job.id)
    )
    assert response.status == "canceled", response.data


async def _canceled(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await _cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        world.end_call()
    await world.reconcile()
    if world.operation is PROVISION:
        await _removed(world, job="canceled", results=["completed", "completed"], calls=2)
    else:
        await world.expect(
            job="canceled", system="torn_down", results=["completed"], calls=1, domain=False
        )


async def _unknown_result(world: Scene) -> None:
    killed = await world.kill_worker_during_the_call()
    world.end_call(steps=1 if world.operation is PROVISION else 0)
    world.accepted.clear()  # the provider kept no record
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()
    await world.reboot()
    await world.reconcile()
    if world.operation is PROVISION:
        await _removed(world, job="failed", results=["unknown", "completed"], calls=1)
    else:
        assert await world.work() is None, "an unknown teardown was repeated by itself"
        await world.restart_teardown()
        assert await world.work() is not None
        await _settled(world, results=["unknown", "completed"], calls=1)


_CASES: dict[FakeCase, Callable[[Scene], Awaitable[None]]] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


def _run(
    url: str,
    dsns: _Dsns,
    operation: EffectOperation,
    drive: Callable[[Scene], Awaitable[None]],
    *,
    max_attempts: int = 3,
) -> None:
    async def run() -> None:
        async with (
            asyncio.timeout(120),
            scene(url, dsns, operation, max_attempts=max_attempts) as world,
        ):
            await drive(world)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("operation", "case"),
    [(operation, case) for operation, cases in PROVED_ON_FAKE.items() for case in sorted(cases)],
)
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation, case: FakeCase
) -> None:
    _run(migrated_url, authority_role_dsns, operation, _CASES[case])


def test_every_operation_claims_every_case() -> None:
    assert dict(PROVED_ON_FAKE) == {op: frozenset(FakeCase) for op in EffectOperation}


@BOTH
def test_an_undisturbed_call(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)
        await world.reconcile()
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_a_call_that_ended_without_effect_after_its_worker_died(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        await world.lease_expired()
        assert await world.work() is not None
        await _settled(world, results=["nothing", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_a_failure_after_the_lease_expired_repeats_only_a_teardown(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True, renew=False))
            await world.called()
            await world.lease_expired()
            world.end_call(steps=0)
        assert await world.work() is not None
        if operation is TEARDOWN:
            await _settled(world, results=["partial", "completed"], calls=2)
        else:
            await world.expect(
                job="failed", system="failed", results=["partial"], calls=1, domain=False
            )

    _run(migrated_url, authority_role_dsns, operation, drive)


def test_a_system_torn_down_before_its_provision_call_is_not_provisioned(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The teardown ran after the handler first read the System, and has already finished."""

    async def drive(world: Scene) -> None:
        async def torn_down_meanwhile(*_args: Any) -> tuple[tuple[()], None]:
            await world.owner.execute(
                "UPDATE systems SET state = 'torn_down' WHERE id = %s", (world.system,)
            )
            return (), None

        with patch.object(systems, "_bootstrap_key_material", torn_down_meanwhile):
            assert await world.work() is not None
        await world.expect(job="succeeded", system="torn_down", results=[], calls=0, domain=False)

    _run(migrated_url, authority_role_dsns, PROVISION, drive)


def test_an_admin_restarts_a_canceled_teardown(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await _cancel(world)
            world.end_call(steps=0)
        await world.reconcile()
        await world.expect(
            job="canceled", system="tearing_down", results=["partial"], calls=1, domain=True
        )
        assert await world.work() is None, "a canceled teardown restarted by itself"
        await world.restart_teardown()
        assert await world.work() is not None
        await _settled(world, results=["partial", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, TEARDOWN, drive)


def test_a_teardown_restarted_during_its_hold_runs_after_an_unknown_result(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await _cancel(world)
        await world.restart_teardown()
        await world.held(job="queued")
        world.end_call(steps=0)
        world.accepted.clear()  # the provider kept no record
        await world.witness_end(killed)
        await world.reboot()
        await world.reconcile()
        await world.expect(
            job="queued", system="tearing_down", results=["unknown"], calls=0, domain=True
        )
        assert await world.work() is not None
        await _settled(world, results=["unknown", "completed"], calls=1)

    _run(migrated_url, authority_role_dsns, TEARDOWN, drive)


def test_a_forced_teardown_does_not_skip_a_hold(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await _cancel(world)
            await world.restart_teardown(force=True)
            await world.held(job="queued")
            world.end_call()
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, TEARDOWN, drive)


@BOTH
def test_a_provider_error_is_logged_although_its_job_has_ended(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    operation: EffectOperation,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await _cancel(world)
            world.end_call(steps=0)

    secrets = SecretRegistry()
    secrets.register("ended early", scope=None)
    caplog.handler.addFilter(redaction := SecretRedactionFilter(secrets))
    try:
        _run(migrated_url, authority_role_dsns, operation, drive)
    finally:
        caplog.handler.removeFilter(redaction)
    (record,) = [r for r in caplog.records if "result dropped" in r.getMessage()]
    assert record.exc_text is not None
    assert f"fault-inject {operation} [REDACTED] on" in record.exc_text


@BOTH
def test_a_timeout_does_not_end_the_call(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        await world.held(job="queued")
        world.end_call()
        await world.reconcile()
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_a_canceled_handler_does_not_end_the_call(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    """The handler's task ends, as when a worker shuts down, but its thread is still calling."""

    async def drive(world: Scene) -> None:
        task = asyncio.create_task(world.work(delayed=True, renew=False))
        await world.called()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call()
        await world.reconcile()
        await world.held()  # nothing proves yet that the worker is finished
        await world.witness_end(world.names[0])
        await world.reconcile()
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_a_witness_outage_keeps_the_hold(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        world.end_call()
        await world.reboot()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        await world.witness_end(killed)
        await world.reconcile()
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_losing_every_database_session_during_the_call(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    """The handler's session and its locks are gone; the worker saves the reply on a new one."""

    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await world.owner.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
            await world.held()
            world.end_call()
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@pytest.mark.parametrize("max_attempts", [3, 1])
def test_a_provision_that_an_older_version_left_unfinished(
    migrated_url: str, authority_role_dsns: _Dsns, max_attempts: int
) -> None:
    """docs/operating/install.md tells operators what to expect of these."""

    async def drive(world: Scene) -> None:
        await claim_job(world.owner, world.job)
        await world.owner.execute("UPDATE jobs SET lease_expires_at = now() - interval '1 second'")
        await world.reconcile()
        claimed = await world.work()
        if max_attempts > 1:
            await _settled(world, results=["completed"], calls=1)
        else:
            assert claimed is None, "nothing records that a teardown is needed"
            await world.expect(job="failed", system="failed", results=[], calls=0, domain=False)

    _run(migrated_url, authority_role_dsns, PROVISION, drive, max_attempts=max_attempts)


@BOTH
def test_an_unconfirmed_begin_makes_no_call_and_leaves_no_hold(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    """The change was saved, but the database's reply was lost."""

    @asynccontextmanager
    async def reply_lost(conn: AsyncConnection, job: Job, system: UUID) -> AsyncGenerator[None]:
        async with effects.before_call(conn, job, system):
            yield
        raise effects.BeginUnconfirmed(job, system) from psycopg.OperationalError("reply lost")

    async def drive(world: Scene) -> None:
        with patch.object(systems, "before_call", reply_lost):
            assert await world.work() is not None
        assert not world.accepted, "the call was made although its change was not confirmed"
        assert await world.work() is not None
        await _settled(world, results=["nothing", "completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_a_worker_waits_for_the_database_to_save_a_reply(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        save, outages = effects.ReturnUnsaved.save, 2

        async def after_an_outage(unsaved: effects.ReturnUnsaved, *args: Any, **kwargs: Any):
            nonlocal outages
            if outages:
                outages -= 1
                raise psycopg.OperationalError("the database is down")
            await save(unsaved, *args, **kwargs)

        name = "_mark_ready" if operation is PROVISION else "settle_torn_down"
        with (
            patch.object(worker, "_FIRST_SAVE_RETRY_SECONDS", 0),
            patch.object(systems, name, side_effect=psycopg.OperationalError("down")),
            patch.object(effects.ReturnUnsaved, "save", after_an_outage),
        ):
            assert await world.work() is not None
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@BOTH
def test_a_reply_is_saved_after_the_database_was_read_only(
    migrated_url: str,
    authority_role_dsns: _Dsns,
    operation: EffectOperation,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """As during a failover, every new session is refused writes until the standby is promoted."""

    async def read_only(world: Scene, value: str) -> None:
        name = world.owner.info.dbname
        await world.owner.execute(
            f'ALTER DATABASE "{name}" SET default_transaction_read_only = {value}'.encode()
        )
        await world.owner.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )

    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            try:
                await read_only(world, "on")
                world.end_call()
                async with asyncio.timeout(30):
                    while "read-only transaction" not in caplog.text:
                        await asyncio.sleep(0.01)
            finally:  # Later tests use the same database.
                await read_only(world, "off")
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


@pytest.mark.parametrize(
    "error",
    [
        psycopg.OperationalError("the database is down"),
        psycopg.errors.ReadOnlySqlTransaction("cannot execute UPDATE in a read-only transaction"),
    ],
    ids=["down", "read-only"],
)
def test_a_worker_that_stops_during_an_outage_does_not_wait_for_the_database(
    error: psycopg.Error,
) -> None:
    async def drive(stopping: worker.Worker) -> None:
        assert stopping._stop_event is not None
        asyncio.get_running_loop().call_later(0.1, stopping._stop_event.set)
        with patch.object(worker, "_FIRST_SAVE_RETRY_SECONDS", 60):
            async with asyncio.timeout(5):
                with pytest.raises(type(error)):
                    await stopping._save(_Refused(error))
        assert stopping._stop_event.is_set(), "the save was not tried again"

    asyncio.run(_with_worker(drive))


@pytest.mark.parametrize(
    "error",
    [
        psycopg.errors.InsufficientPrivilege("permission denied"),
        psycopg.errors.InFailedSqlTransaction("the transaction is aborted"),
    ],
)
def test_a_permanent_database_error_ends_the_wait_for_a_save(error: psycopg.Error) -> None:
    async def drive(running: worker.Worker) -> None:
        async with asyncio.timeout(5):
            with pytest.raises(type(error)):
                await running._save(_Refused(error))

    asyncio.run(_with_worker(drive))


class _Refused(effects.Unsaved):
    def __init__(self, error: psycopg.Error) -> None:
        super().__init__("not saved")
        self.error = error

    async def save(self, conn: AsyncConnection, *, credential: SecretStr) -> None:
        raise self.error


async def _with_worker(drive: Callable[[worker.Worker], Awaitable[None]]) -> None:
    built = worker.Worker(
        MagicMock(check=AsyncMock(), max_size=8),
        HandlerRegistry(),
        worker_id="w",
        incarnation_credential=SecretStr("c"),
        secret_registry=SecretRegistry(),
    )
    built._stop_event = asyncio.Event()
    await drive(built)


@BOTH
def test_a_database_error_while_saving_the_end_releases_the_hold(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        name = "_mark_ready" if operation is PROVISION else "settle_torn_down"
        error = psycopg.errors.DeadlockDetected("deadlock detected")
        with patch.object(systems, name, side_effect=error):
            assert await world.work() is not None
        await world.expect(
            job="queued",
            system="provisioning" if operation is PROVISION else "tearing_down",
            results=["completed"],
            calls=1,
            domain=operation is PROVISION,
        )
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, operation, drive)


def test_a_failed_provision_saves_the_system_and_job_together(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async def fail_the_call() -> None:
            await world.called()
            world.end_call(steps=0)

        error = psycopg.errors.DeadlockDetected("deadlock detected")
        with patch.object(systems, "audit_transition", side_effect=error):
            await asyncio.gather(world.work(delayed=True), fail_the_call())
        await world.expect(
            job="queued", system="provisioning", results=["partial"], calls=1, domain=False
        )
        assert await world.work() is not None
        await world.expect(
            job="failed", system="failed", results=["partial"], calls=1, domain=False
        )

    _run(migrated_url, authority_role_dsns, PROVISION, drive)


@BOTH
def test_a_change_recovered_after_the_last_attempt(
    migrated_url: str, authority_role_dsns: _Dsns, operation: EffectOperation
) -> None:
    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.reconcile()
        await world.held(job="failed")
        world.end_call()
        await world.witness_end(killed)
        await world.reconcile()
        if operation is PROVISION:
            await _removed(world, job="failed", results=["completed", "completed"], calls=2)
        else:
            await world.expect(
                job="failed", system="torn_down", results=["completed"], calls=1, domain=False
            )

    _run(migrated_url, authority_role_dsns, operation, drive, max_attempts=1)


def test_an_unknown_teardown_after_the_last_attempt_waits_for_an_admin(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.reconcile()
        await world.held(job="failed")
        world.end_call(steps=0)
        world.accepted.clear()  # the provider kept no record
        await world.witness_end(killed)
        await world.reboot()
        await world.reconcile()
        assert await world.work() is None, "an unknown teardown was repeated by itself"
        (job,) = await world.rows(
            "SELECT failure_context->>'teardown_recovery_reason' AS reason FROM jobs"
        )
        assert job["reason"] == "teardown_result_unknown"
        await world.restart_teardown()
        assert await world.work() is not None
        await _settled(world, results=["unknown", "completed"], calls=1)

    _run(migrated_url, authority_role_dsns, TEARDOWN, drive, max_attempts=1)


def test_a_provision_that_a_teardown_overtook_makes_no_call(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The provision job reads its System before the teardown, and its last change during it."""

    async def drive(world: Scene) -> None:
        original = systems.last_change

        async def overtaken(*args: Any) -> Any:
            await world.request_teardown()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(
                    world.work(delayed=True, lane=dispatch_lane_for_kind(JobKind.TEARDOWN))
                )
                await world.called()
                last = await original(*args)
                world.end_call()
            assert last is not None and last.result is None
            return last

        with patch.object(systems, "last_change", overtaken):
            await world.work()
        assert await world.rows("SELECT kind, state FROM jobs ORDER BY kind") == [
            {"kind": "provision", "state": "succeeded"},
            {"kind": "teardown", "state": "succeeded"},
        ]
        assert await world.rows("SELECT state FROM systems") == [{"state": "torn_down"}]
        assert len(world.accepted) == 1

    _run(migrated_url, authority_role_dsns, PROVISION, drive)
