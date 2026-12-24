"""The reconciler settles a System whose provision or teardown job ended first (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, LiteralString
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.domain.capacity.state import SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.reconciler.repairs.effects import (
    recover_unfinished_effects,
    settle_systems_of_ended_jobs,
)
from kdive.reconciler.repairs.systems import repair_stalled_tearing_down_systems
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import add_incarnation, end_incarnation, hold_system, local_binding

_CONSUMED = {"automatic_teardown_replay_v1": "consumed"}


class _Store:
    def delete_retired_key_batch(self, key: str, limit: int) -> bool:
        raise AssertionError(f"no object belongs to this System: {key}")


async def _row(conn: AsyncConnection, query: LiteralString, *params: object) -> tuple[Any, ...]:
    row = await (await conn.execute(query, params)).fetchone()
    assert row is not None
    return row


async def _seed(
    owner: AsyncConnection,
    operation: str,
    *,
    job_state: str = "failed",
    job_category: str | None = None,
    attempt: int = 1,
    result: str | None = None,
    marker: dict[str, str] | None = None,
) -> tuple[UUID, UUID, str]:
    """Save a System, its job and that job's change; return their IDs and the worker."""
    state = SystemState.PROVISIONING if operation == "provision" else SystemState.TEARING_DOWN
    system = await seed_system(owner, system_state=state)
    await owner.execute("UPDATE resources SET kind = %s", (ResourceKind.FAULT_INJECT.value,))
    effect, worker = await hold_system(owner, system, operation=operation)
    (job,) = await _row(owner, "SELECT job_id FROM effects WHERE id = %s", effect)
    await owner.execute(
        "UPDATE jobs SET state = %s, attempt = %s, max_attempts = 3, error_category = %s, "
        "payload = %s, dedup_key = %s, authorizing = %s WHERE id = %s",
        (
            job_state,
            attempt,
            job_category,
            Jsonb({"system_id": str(system), **(marker or {})}),
            f"{system}:{operation}",
            Jsonb({"principal": "alice", "agent_session": None, "project": "proj"}),
            job,
        ),
    )
    if result is not None:
        await owner.execute(
            "UPDATE effects SET closed_at = clock_timestamp(), closed_by = 'recovery', "
            "result = %s WHERE id = %s",
            (result, effect),
        )
    return system, job, worker


def _drive(
    url: str,
    role_dsn: str,
    body: Callable[[AsyncConnection, AsyncConnectionPool], Any],
) -> None:
    async def run() -> None:
        async with (
            await connect(url) as owner,
            AsyncConnectionPool(role_dsn, min_size=1, max_size=1) as pool,
        ):
            await body(owner, pool)

    asyncio.run(run())


@pytest.fixture(params=["kdive_reconciler", "kdive_server"])
def dsn(request: pytest.FixtureRequest, authority_role_dsns: Callable[[str], str]) -> str:
    """Scheduled repair runs as the reconciler, and ``ops.reconcile_now`` as the server."""
    return authority_role_dsns(request.param)


@pytest.mark.parametrize(
    ("job_state", "job_category", "category"),
    [
        ("canceled", None, "infrastructure_failure"),
        ("failed", "lease_expired", "infrastructure_failure"),
        ("failed", "configuration_error", "configuration_error"),
    ],
)
@pytest.mark.parametrize("result", ["completed", "partial", "unknown", "nothing"])
def test_an_ended_provision_fails_the_system_and_queues_its_removal(
    migrated_url: str,
    dsn: str,
    job_state: str,
    job_category: str | None,
    category: str,
    result: str,
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        system, _job, _worker = await _seed(
            owner, "provision", job_state=job_state, job_category=job_category, result=result
        )
        async with pool.connection() as conn:
            assert await settle_systems_of_ended_jobs(conn, _Store()) == 1
            assert await settle_systems_of_ended_jobs(conn, _Store()) == 0
        found = await _row(
            owner, "SELECT state, failure_category FROM systems WHERE id = %s", system
        )
        assert found == ("failed", category)
        (teardowns,) = await _row(
            owner,
            "SELECT count(*) FROM jobs WHERE dedup_key = %s AND state = 'queued'",
            f"{system}:teardown",
        )
        assert teardowns == (result != "nothing"), "only a change that may remain is removed"
        assert await _row(
            owner, "SELECT principal, tool, transition FROM audit_log WHERE object_id = %s", system
        ) == ("system:reconciler", "systems.provision", "provisioning->failed")

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize("job_state", ["canceled", "failed"])
def test_a_completed_teardown_is_settled_after_its_job_ended(
    migrated_url: str, authority_role_dsns: Callable[[str], str], job_state: str
) -> None:
    """Only the scheduled pass may: the server role cannot delete what the ledger lists."""

    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        system, job, _worker = await _seed(
            owner, "teardown", job_state=job_state, result="completed"
        )
        await owner.execute(
            "INSERT INTO system_devices (system_id, kind, state) VALUES (%s, 'nic', 'attached')",
            (system,),
        )
        server = authority_role_dsns("kdive_server")
        async with AsyncConnectionPool(server, min_size=1) as other, other.connection() as conn:
            assert await settle_systems_of_ended_jobs(conn, _Store()) == 0
        async with pool.connection() as conn:
            assert await settle_systems_of_ended_jobs(conn, _Store()) == 1
            assert await repair_stalled_tearing_down_systems(conn) == 0
        assert await _row(owner, "SELECT state FROM systems WHERE id = %s", system) == (
            "torn_down",
        )
        assert await _row(owner, "SELECT count(*) FROM system_devices") == (0,)
        assert await _row(owner, "SELECT state FROM jobs WHERE id = %s", job) == (job_state,)
        assert await _row(
            owner, "SELECT principal, tool, transition FROM audit_log WHERE object_id = %s", system
        ) == ("system:reconciler", "systems.teardown", "tearing_down->torn_down")

    _drive(migrated_url, authority_role_dsns("kdive_reconciler"), body)


@pytest.mark.parametrize(
    ("operation", "options"),
    [
        ("provision", {}),
        ("provision", {"job_state": "queued", "result": "completed"}),
        ("provision", {"job_state": "running", "result": "completed"}),
        ("provision", {"result": "completed", "marker": {"authority_system_v1": "x"}}),
        ("teardown", {"result": "partial"}),
        ("teardown", {"result": "unknown", "job_state": "canceled"}),
        ("teardown", {"job_state": "queued", "result": "completed"}),
    ],
    ids=[
        "held",
        "queued",
        "running",
        "authority-owned",
        "teardown-partial",
        "teardown-unknown",
        "teardown-queued",
    ],
)
def test_other_systems_are_left_alone(
    migrated_url: str, dsn: str, operation: str, options: dict[str, Any]
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        system, _job, _worker = await _seed(owner, operation, **options)
        before = await _row(owner, "SELECT state, updated_at FROM systems WHERE id = %s", system)
        async with pool.connection() as conn:
            assert await settle_systems_of_ended_jobs(conn, _Store()) == 0
        after = await _row(owner, "SELECT state, updated_at FROM systems WHERE id = %s", system)
        assert after == before

    _drive(migrated_url, dsn, body)


async def _recover_as_unknown(
    owner: AsyncConnection, pool: AsyncConnectionPool, worker: str
) -> None:
    await end_incarnation(owner, worker)
    await add_incarnation(owner, "after-reboot", local_binding(boot_id="boot-2"))
    runtime = build_runtime(invocation=ProviderInvocation.synchronous())
    resolver = ProviderResolver({ResourceKind.FAULT_INJECT: runtime})
    async with pool.connection() as conn:
        assert await recover_unfinished_effects(conn, resolver) == 1


@pytest.mark.parametrize("operation", ["provision", "teardown"])
@pytest.mark.parametrize("job_state", ["queued", "running"])
def test_an_unknown_result_fails_the_job_with_attempts_left(
    migrated_url: str, dsn: str, operation: str, job_state: str
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        system, job, worker = await _seed(owner, operation, job_state=job_state)
        await _recover_as_unknown(owner, pool, worker)
        assert await _row(
            owner,
            "SELECT state, error_category, failure_context->>'failure_detail_reason' "
            "FROM jobs WHERE id = %s",
            job,
        ) == ("failed", "infrastructure_failure", "change_result_unknown")
        async with pool.connection() as conn:
            if operation == "provision":
                assert await settle_systems_of_ended_jobs(conn, _Store()) == 1
                return
            # A teardown may be repeated: this request's one automatic retry is still unused.
            assert await repair_stalled_tearing_down_systems(conn) == 1
        assert await _row(owner, "SELECT state, attempt, payload FROM jobs WHERE id = %s", job) == (
            "queued",
            0,
            {"system_id": str(system), **_CONSUMED},
        )

    _drive(migrated_url, dsn, body)


def test_a_second_unknown_teardown_waits_for_an_admin(migrated_url: str, dsn: str) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(owner, "teardown", job_state="running", marker=_CONSUMED)
        await _recover_as_unknown(owner, pool, worker)
        async with pool.connection() as conn:
            assert await repair_stalled_tearing_down_systems(conn) == 0
        assert await _row(owner, "SELECT state FROM jobs WHERE id = %s", job) == ("failed",)

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize(
    "restarted", ["state = 'queued', attempt = 0", "state = 'running', claim_number = 2"]
)
def test_an_unknown_result_does_not_fail_a_restarted_job(
    migrated_url: str, dsn: str, restarted: LiteralString
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(owner, "teardown", job_state="canceled")
        await owner.execute("UPDATE jobs SET " + restarted + " WHERE id = %s", (job,))
        before = await _row(owner, "SELECT * FROM jobs WHERE id = %s", job)
        await _recover_as_unknown(owner, pool, worker)
        assert await _row(owner, "SELECT * FROM jobs WHERE id = %s", job) == before

    _drive(migrated_url, dsn, body)
