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
        audits = await (
            await owner.execute(
                "SELECT principal, tool, transition FROM audit_log WHERE object_id = %s "
                "ORDER BY tool",
                (system,),
            )
        ).fetchall()
        expected = [("system:reconciler", "systems.provision", "provisioning->failed")]
        if teardowns:
            expected.append(("system:reconciler", "systems.teardown", "teardown:queued"))
            assert await _row(
                owner,
                "SELECT authorizing->>'principal', payload FROM jobs WHERE dedup_key = %s",
                f"{system}:teardown",
            ) == ("alice", {"system_id": str(system), **_CONSUMED})
        assert audits == expected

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


_UNKNOWN_MESSAGE = {
    "provision": "the provision was interrupted and its result is unknown; it is not repeated "
    "automatically; recovery fails the System and queues a teardown of what is left, unless one "
    "was already requested; call systems.teardown only if that job fails or is canceled",
    "teardown": "the teardown was interrupted and its result is unknown; it is not repeated "
    "automatically; call systems.teardown to repeat it",
}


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
@pytest.mark.parametrize(
    ("job_state", "category"),
    [
        ("queued", "infrastructure_failure"),
        ("running", "infrastructure_failure"),
        ("failed", "lease_expired"),
    ],
)
def test_an_unknown_result_ends_the_job_and_says_that_no_retry_follows(
    migrated_url: str, dsn: str, operation: str, job_state: str, category: str
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(
            owner,
            operation,
            job_state=job_state,
            job_category="lease_expired" if job_state == "failed" else None,
        )
        await owner.execute(
            "UPDATE jobs SET failure_context = jsonb_build_object('teardown_recovery_reason', "
            "'teardown_automatic_replay_available') WHERE id = %s AND state = 'failed' "
            "AND kind = 'teardown'",
            (job,),
        )
        await _recover_as_unknown(owner, pool, worker)
        assert await _row(
            owner,
            "SELECT state, error_category, failure_context->>'failure_detail_reason', "
            "failure_context->>'teardown_recovery_reason', "
            "failure_context->>'failure_message' FROM jobs WHERE id = %s",
            job,
        ) == (
            "failed",
            category,
            "change_result_unknown",
            "teardown_result_unknown" if operation == "teardown" else None,
            _UNKNOWN_MESSAGE[operation],
        )
        async with pool.connection() as conn:
            if operation == "provision":
                assert await settle_systems_of_ended_jobs(conn, _Store()) == 1
                return
            assert await repair_stalled_tearing_down_systems(conn) == 0
        assert await _row(owner, "SELECT state FROM jobs WHERE id = %s", job) == ("failed",)

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize("operation", ["provision", "teardown"])
def test_an_unknown_result_keeps_what_the_provider_said(
    migrated_url: str, dsn: str, operation: str
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(owner, operation, job_category="control_failure")
        await owner.execute(
            "UPDATE jobs SET failure_context = %s WHERE id = %s",
            (Jsonb({"failure_message": "end of file", "failure_detail_step": "destroy"}), job),
        )
        await _recover_as_unknown(owner, pool, worker)
        (category, context) = await _row(
            owner, "SELECT error_category, failure_context FROM jobs WHERE id = %s", job
        )
        assert category == "control_failure"
        assert context["failure_message"] == f"end of file; {_UNKNOWN_MESSAGE[operation]}"
        assert context["failure_detail_step"] == "destroy"

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize("teardown", ["queued", "running", "failed", "canceled", "succeeded"])
def test_an_existing_teardown_job_is_left_alone(migrated_url: str, dsn: str, teardown: str) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        system, provision, _worker = await _seed(owner, "provision", result="partial")
        await owner.execute(
            "INSERT INTO jobs (kind, state, max_attempts, authorizing, payload, dedup_key) "
            "SELECT 'teardown', %s, 3, authorizing, payload, %s FROM jobs WHERE id = %s",
            (teardown, f"{system}:teardown", provision),
        )
        query: LiteralString = "SELECT * FROM jobs WHERE kind = 'teardown'"
        before = await _row(owner, query)
        async with pool.connection() as conn:
            assert await settle_systems_of_ended_jobs(conn, _Store()) == 1
        assert await _row(owner, query) == before
        assert await _row(
            owner, "SELECT count(*) FROM audit_log WHERE transition = 'teardown:queued'"
        ) == (0,)

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize(
    ("result", "marker", "admitted"),
    [
        ("partial", None, 1),
        ("nothing", None, 1),
        ("unknown", None, 0),
        ("partial", _CONSUMED, 0),
    ],
)
def test_the_automatic_retry_of_a_teardown_needs_a_known_result(
    migrated_url: str, dsn: str, result: str, marker: dict[str, str] | None, admitted: int
) -> None:
    """The job ended on its last attempt, before the result of its change was recovered."""

    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, _worker = await _seed(
            owner,
            "teardown",
            job_category="lease_expired",
            attempt=3,
            result=result,
            marker=marker,
        )
        await owner.execute(
            "UPDATE jobs SET failure_context = jsonb_build_object('teardown_recovery_reason', "
            "'teardown_automatic_replay_available') WHERE id = %s",
            (job,),
        )
        async with pool.connection() as conn:
            assert await repair_stalled_tearing_down_systems(conn) == admitted
            assert await repair_stalled_tearing_down_systems(conn) == 0

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize("operation", ["provision", "teardown"])
@pytest.mark.parametrize(
    ("job_state", "attempt"), [("queued", 1), ("running", 2)], ids=["returned", "running"]
)
def test_an_unknown_change_is_not_repeated_by_a_later_claim(
    migrated_url: str, dsn: str, operation: str, job_state: str, attempt: int
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(owner, operation, job_state=job_state, attempt=attempt)
        await owner.execute("UPDATE jobs SET claim_number = 2 WHERE id = %s", (job,))
        await _recover_as_unknown(owner, pool, worker)
        assert await _row(owner, "SELECT state FROM jobs WHERE id = %s", job) == ("failed",)

    _drive(migrated_url, dsn, body)


@pytest.mark.parametrize("operation", ["provision", "teardown"])
@pytest.mark.parametrize("claim", [1, 2])
def test_an_unknown_result_leaves_a_canceled_job_alone(
    migrated_url: str, dsn: str, operation: str, claim: int
) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(owner, operation, job_state="canceled", attempt=claim)
        await owner.execute("UPDATE jobs SET claim_number = %s WHERE id = %s", (claim, job))
        before = await _row(owner, "SELECT * FROM jobs WHERE id = %s", job)
        await _recover_as_unknown(owner, pool, worker)
        assert await _row(owner, "SELECT * FROM jobs WHERE id = %s", job) == before

    _drive(migrated_url, dsn, body)


def test_an_unknown_result_does_not_fail_a_restarted_job(migrated_url: str, dsn: str) -> None:
    async def body(owner: AsyncConnection, pool: AsyncConnectionPool) -> None:
        _system, job, worker = await _seed(owner, "teardown", job_state="canceled")
        await owner.execute("UPDATE jobs SET state = 'queued', attempt = 0 WHERE id = %s", (job,))
        before = await _row(owner, "SELECT * FROM jobs WHERE id = %s", job)
        await _recover_as_unknown(owner, pool, worker)
        assert await _row(owner, "SELECT * FROM jobs WHERE id = %s", job) == before

    _drive(migrated_url, dsn, body)
