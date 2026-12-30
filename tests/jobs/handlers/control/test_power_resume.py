"""The control.power RESUME worker path: paused->ready, failed resume->failed (#1254, ADR-0378)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.db.locks import LockScope, try_advisory_xact_lock
from kdive.db.repositories import ALLOCATIONS, RESOURCES, SYSTEMS
from kdive.domain.capacity.state import AllocationState, JobState, ResourceStatus, SystemState
from kdive.domain.catalog.resources import Resource, ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation, System
from kdive.domain.operations.jobs import Job, JobKind, PowerAction
from kdive.jobs.handlers.control import control
from kdive.jobs.provider_context import take_provider_kind
from kdive.providers.shared.runtime_paths import domain_name_for
from kdive.security.audit import args_digest
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.mcp.systems_support import provider_resolver

_DT = datetime(2026, 7, 17, tzinfo=UTC)


class _FakeControl:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, PowerAction]] = []
        self._error = error

    def power(self, domain_name: str, action: PowerAction) -> None:
        self.calls.append((domain_name, action))
        if self._error is not None:
            raise self._error


class _ResumesConcurrently:
    """A control whose ``power`` commits ``paused->ready`` from a side connection first.

    Simulates a redelivery/other worker that wins the race: by the time the handler re-reads
    under the lock, the System is already READY (not PAUSED), so the handler must NOT re-audit.
    """

    def __init__(self, url: str, system_id: UUID) -> None:
        self._url = url
        self._system_id = system_id
        self.calls: list[tuple[str, PowerAction]] = []

    def power(self, domain_name: str, action: PowerAction) -> None:
        self.calls.append((domain_name, action))
        with psycopg.connect(self._url) as conn:
            conn.execute(
                "UPDATE systems SET state = %s WHERE id = %s",
                (SystemState.READY.value, str(self._system_id)),
            )


async def _fetch_audit(pool: AsyncConnectionPool, sid: UUID) -> list[tuple]:
    query: LiteralString = (
        "SELECT tool, object_kind, transition, args_digest FROM audit_log "
        "WHERE object_id = %s ORDER BY ts"
    )
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(query, (sid,))
        return await cur.fetchall()


async def _seed_system(
    pool: AsyncConnectionPool, state: SystemState, *, domain_name: str | None = "kdive-x"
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
                provisioning_profile={},
                domain_name=domain_name,
            ),
        )
    return system.id


def _resume_job(system_id: UUID) -> Job:
    return Job(
        id=uuid4(),
        created_at=_DT,
        updated_at=_DT,
        kind=JobKind.POWER,
        payload={"system_id": str(system_id), "action": "resume"},
        state=JobState.RUNNING,
        max_attempts=3,
        authorizing={"principal": "user-1", "agent_session": None, "project": "proj"},
        dedup_key=f"{system_id}:power:resume:x",
    )


async def _sys_state(conn: AsyncConnection, sid: UUID) -> SystemState:
    row = await SYSTEMS.get(conn, sid)
    assert row is not None
    return row.state


# A resume records no change, so it uses neither.
power_handler = partial(
    control.power_handler,
    secret_registry=SecretRegistry(),
    incarnation_credential=SecretStr("unused"),
)


def _pool(url: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(url, min_size=1, max_size=2, open=False)


def test_resume_commits_paused_to_ready(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED)
            control = _FakeControl()
            resolver = provider_resolver(controller=control)
            async with worker_pool.connection() as conn:
                result = await power_handler(conn, _resume_job(sid), resolver=resolver)
            async with owner_pool.connection() as conn:
                assert await _sys_state(conn, sid) is SystemState.READY
            # The handler returns the resolved system id and tags the provider kind for metrics.
            assert result == str(sid)
            assert take_provider_kind() == "local-libvirt"
            assert control.calls == [("kdive-x", PowerAction.RESUME)]
            # Exactly one paused->ready audit row, with the exact tool/object/transition/args.
            rows = await _fetch_audit(owner_pool, sid)
            assert rows == [
                (
                    "control.power",
                    "systems",
                    "paused->ready",
                    args_digest({"system_id": str(sid), "action": PowerAction.RESUME.value}),
                )
            ]
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


def test_resume_holds_system_fence_through_provider_and_state_commit(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    class BlockedControl(_FakeControl):
        def __init__(self) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def power(self, domain_name: str, action: PowerAction) -> None:
            assert action is PowerAction.RESUME
            self.started.set()
            assert self.release.wait(timeout=5)
            super().power(domain_name, action)

    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED)
            control = BlockedControl()
            resolver = provider_resolver(controller=control)

            async def run_resume() -> None:
                async with worker_pool.connection() as conn:
                    await power_handler(conn, _resume_job(sid), resolver=resolver)

            resume_task = asyncio.create_task(run_resume())
            assert await asyncio.to_thread(control.started.wait, 2)
            try:
                async with owner_pool.connection() as probe, probe.transaction():
                    assert not await try_advisory_xact_lock(probe, LockScope.SYSTEM, sid)
                async with owner_pool.connection() as conn:
                    assert await _sys_state(conn, sid) is SystemState.PAUSED
            finally:
                control.release.set()
            await resume_task
            async with owner_pool.connection() as conn:
                assert await _sys_state(conn, sid) is SystemState.READY
            assert control.calls == [("kdive-x", PowerAction.RESUME)]
            assert len(await _fetch_audit(owner_pool, sid)) == 1
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


def test_resume_uses_derived_domain_when_unnamed(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    # A System with no stored domain_name resolves the domain via domain_name_for(system.id);
    # the derived name (not None/some other id) is what the provider resume is driven with.
    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED, domain_name=None)
            control = _FakeControl()
            resolver = provider_resolver(controller=control)
            async with worker_pool.connection() as conn:
                await power_handler(conn, _resume_job(sid), resolver=resolver)
            assert control.calls == [(domain_name_for(sid), PowerAction.RESUME)]
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


def test_resume_skips_state_and_audit_when_already_ready_after_power(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    # If a concurrent delivery commits paused->ready while control.power runs, the handler's
    # re-read under the lock sees READY (not PAUSED) and must skip the state write AND the audit:
    # the guard is `system is not None AND state is PAUSED`, never a lone existence check.
    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_dsn = authority_role_dsns("kdive_worker")
        worker_pool = _pool(worker_dsn)
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED)
            control = _ResumesConcurrently(worker_dsn, sid)
            resolver = provider_resolver(controller=control)
            async with worker_pool.connection() as conn:
                result = await power_handler(conn, _resume_job(sid), resolver=resolver)
            async with owner_pool.connection() as conn:
                assert await _sys_state(conn, sid) is SystemState.READY
            assert result == str(sid)
            assert control.calls == [("kdive-x", PowerAction.RESUME)]
            # No second paused->ready audit row: the concurrent delivery already owned it.
            assert await _fetch_audit(owner_pool, sid) == []
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


def test_failed_resume_leaves_paused_for_retry(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    # A control.power fault must NOT condemn a healthy paused guest to FAILED: it re-raises (the
    # job retries) and leaves the System PAUSED — a determinate, recoverable landing.
    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED)
            err = CategorizedError("boom", category=ErrorCategory.CONTROL_FAILURE)
            resolver = provider_resolver(controller=_FakeControl(error=err))
            async with worker_pool.connection() as conn:
                raised = False
                try:
                    await power_handler(conn, _resume_job(sid), resolver=resolver)
                except CategorizedError:
                    raised = True
                assert raised
            async with owner_pool.connection() as conn:
                assert await _sys_state(conn, sid) is SystemState.PAUSED
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


def test_resume_redelivered_after_commit_is_noop(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    # A resume job only exists because admission saw PAUSED; a worker-time READY means a prior
    # delivery already committed paused->ready, so the re-run is an idempotent no-op success — not
    # a terminal refusal that would dead-letter a resume that actually succeeded.
    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.READY)
            control = _FakeControl()
            resolver = provider_resolver(controller=control)
            async with worker_pool.connection() as conn:
                result = await power_handler(conn, _resume_job(sid), resolver=resolver)
                assert result == str(sid)
            async with owner_pool.connection() as conn:
                assert await _sys_state(conn, sid) is SystemState.READY  # untouched
            assert control.calls == []  # never touched the guest
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


def test_resume_surfaces_a_missing_worker_update_grant(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """The converted handler act phase exposes a worker-role grant regression raw."""

    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED)
            async with owner_pool.connection() as owner:
                await owner.execute("REVOKE UPDATE ON systems FROM kdive_worker")
            try:
                async with worker_pool.connection() as worker:
                    with pytest.raises(InsufficientPrivilege):
                        await power_handler(
                            worker,
                            _resume_job(sid),
                            resolver=provider_resolver(controller=_FakeControl()),
                        )
            finally:
                async with owner_pool.connection() as owner:
                    await owner.execute("GRANT UPDATE ON systems TO kdive_worker")
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())


@pytest.mark.anyio
@pytest.mark.parametrize("provider_fails", [False, True])
async def test_cancelled_resume_drains_provider_under_system_fence(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    provider_fails: bool,
) -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    provider_error = RuntimeError("power failed after cancellation")
    metric_tags: list[str | None] = []

    class BlockedControl(_FakeControl):
        def power(self, domain_name: str, action: PowerAction) -> None:
            assert action is PowerAction.RESUME
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            super().power(domain_name, action)

    control = BlockedControl(error=provider_error if provider_fails else None)
    resolver = provider_resolver(controller=control)
    async with (
        _pool(migrated_url) as owner_pool,
        _pool(authority_role_dsns("kdive_worker")) as worker_pool,
    ):
        sid = await _seed_system(owner_pool, SystemState.PAUSED)
        job = _resume_job(sid)
        async with worker_pool.connection() as conn:
            assert not conn.autocommit

            async def run_power() -> None:
                try:
                    await power_handler(conn, job, resolver=resolver)
                finally:
                    metric_tags.append(take_provider_kind())

            task = asyncio.create_task(run_power())
            try:
                await asyncio.wait_for(entered.wait(), 5)
                for message in ("cancel power", "cancel power again"):
                    task.cancel(message)
                    await asyncio.sleep(0)
                    assert not task.done()
                    assert conn.autocommit
                    async with owner_pool.connection() as probe, probe.transaction():
                        assert not await try_advisory_xact_lock(probe, LockScope.SYSTEM, sid)
                release.set()
                with pytest.raises(asyncio.CancelledError) as raised:
                    await asyncio.wait_for(task, 5)
                assert raised.value.args == ("cancel power",)
                assert not conn.autocommit
                async with owner_pool.connection() as probe, probe.transaction():
                    assert await try_advisory_xact_lock(probe, LockScope.SYSTEM, sid)
                    expected = SystemState.PAUSED if provider_fails else SystemState.READY
                    assert await _sys_state(probe, sid) is expected
                assert metric_tags == ["local-libvirt"]
                assert control.calls == [("kdive-x", PowerAction.RESUME)]
                expected_audits = int(not provider_fails)
                assert len(await _fetch_audit(owner_pool, sid)) == expected_audits
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_a_queued_resume_job_is_refused_for_ppc64le(
    migrated_url: str, authority_role_dsns: Callable[[str], str], arch: str
) -> None:
    async def scenario() -> None:
        owner_pool = _pool(migrated_url)
        worker_pool = _pool(authority_role_dsns("kdive_worker"))
        await owner_pool.open()
        await worker_pool.open()
        try:
            sid = await _seed_system(owner_pool, SystemState.PAUSED)
            async with owner_pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET provisioning_profile = %s WHERE id = %s",
                    (Jsonb({"arch": arch}), sid),
                )
            controller = _FakeControl()
            resolver = provider_resolver(controller=controller)
            async with worker_pool.connection() as conn:
                if arch == "x86_64":
                    await power_handler(conn, _resume_job(sid), resolver=resolver)
                else:
                    with pytest.raises(CategorizedError) as refused:
                        await power_handler(conn, _resume_job(sid), resolver=resolver)
                    assert refused.value.details["capability"] == "snapshots"
            async with owner_pool.connection() as conn:
                expected = SystemState.READY if arch == "x86_64" else SystemState.PAUSED
                assert await _sys_state(conn, sid) is expected
            assert bool(controller.calls) == (arch == "x86_64")
        finally:
            await worker_pool.close()
            await owner_pool.close()

    asyncio.run(scenario())
