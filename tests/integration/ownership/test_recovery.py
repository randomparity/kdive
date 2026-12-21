"""Real ownership controls. No VM and no pre-expired job fixture."""

import asyncio
from dataclasses import replace
from threading import Event
from unittest.mock import Mock
from uuid import UUID, uuid4

import psycopg
import pytest

from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.db.repositories import ARTIFACTS
from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import AllocationRequestPayload, ResourceById
from tests.integration.conftest import open_pool
from tests.integration.ownership.cases import check_stop, experiment
from tests.integration.ownership.evidence import (
    Outcome,
    captures,
    require_held,
    require_stop,
    settlement,
    verify_pair,
)
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.workers import Actor, Attempt, Shared, interrupt


@pytest.mark.parametrize("kind", ["provision", "capture", "teardown"])
def test_normal(migrated_url: str, bucket: Bucket, kind: str) -> None:
    outcome = experiment(migrated_url, bucket, kind)
    outcome.require_safe()
    if kind != "capture":
        with pytest.raises(AssertionError, match="missing or duplicate"):
            replace(outcome, effects=outcome.effects * 2).require_safe()
        with pytest.raises(AssertionError, match="missing or duplicate"):
            replace(outcome, effects=()).require_safe()


@pytest.mark.parametrize("point", ["before-create", "before-ack", "after-write", "before-destroy"])
def test_loss(migrated_url: str, bucket: Bucket, point: str) -> None:
    outcome = experiment(migrated_url, bucket, point, loss=True)
    outcome.require_safe()
    with pytest.raises(AssertionError, match="stale settlement"):
        settlement(migrated_url, outcome.actors[0], outcome.system)
    if point == "before-destroy":
        (effect,) = outcome.effects
        stale = replace(effect, actor=outcome.actors[0])
        with pytest.raises(AssertionError, match="unauthorized effect"):
            replace(outcome, effects=(stale,)).require_safe()
        with pytest.raises(AssertionError, match="without cleanup duty"):
            replace(outcome, effects=(replace(effect, duty=False),)).require_safe()
    if point == "after-write":
        winner = outcome.effects[1]
        with psycopg.connect(migrated_url) as conn:
            row = conn.execute(
                "SELECT run_id,id,job_id,job_attempt,method,raw_key,redacted_key,state,"
                "raw_version_id,redacted_version_id FROM vmcore_capture_executions "
                "WHERE id=%s",
                (winner.target,),
            ).fetchone()
        assert row
        verify_pair(bucket.open(), row[0], winner, row[1:])
        with pytest.raises(AssertionError, match="published wrong version"):
            verify_pair(bucket.open(), row[0], winner, (*row[1:-1], "wrong"))
        with pytest.raises(AssertionError, match="execution identity"):
            verify_pair(bucket.open(), row[0], winner, (uuid4(), *row[2:]))
        asyncio.run(check_losing_claim(migrated_url, bucket, row[0], outcome))


async def check_losing_claim(url: str, bucket: Bucket, run: UUID, outcome: Outcome) -> None:
    async with open_pool(url) as pool:
        loser = outcome.effects[0].pair[1]
        async with pool.connection() as conn:
            await ARTIFACTS.insert(
                conn,
                register_artifact_row(loser, owner_kind="systems", owner_id=outcome.system),
            )
        with pytest.raises(AssertionError, match="capture claims"):
            await captures(
                pool, bucket.open(), run, outcome.effects, states=["retired", "published"]
            )


def test_late_ack(migrated_url: str, bucket: Bucket) -> None:
    experiment(migrated_url, bucket, "before-ack").require_safe()


def test_actionable_stop(migrated_url: str) -> None:
    denied, _, system = check_stop(migrated_url)
    with pytest.raises(AssertionError, match="action"):
        require_stop(denied.model_copy(update={"suggested_next_actions": []}), system)
    with pytest.raises(AssertionError, match="reason"):
        require_stop(denied.model_copy(update={"data": {**denied.data, "reason": "other"}}), system)
    with pytest.raises(AssertionError, match="early grant"):
        require_held(ToolResponse.success(str(uuid4()), "granted"))


@pytest.mark.parametrize("authority", [True, False], ids=["authority", "capacity"])
@pytest.mark.parametrize(
    "change",
    [{"error_category": ErrorCategory.INFRASTRUCTURE_FAILURE.value}, {"retryable": True}],
    ids=["wrong-category", "retryable"],
)
def test_wrong_denial(migrated_url: str, authority: bool, change: dict[str, str | bool]) -> None:
    stop, held, system = check_stop(migrated_url)
    with pytest.raises(AssertionError):
        if authority:
            require_stop(stop.model_copy(update=change), system)
        else:
            require_held(held.model_copy(update=change))


@pytest.mark.parametrize("point", ["before-create", "before-destroy"])
def test_missing_barrier(point: str) -> None:
    reached = Mock(spec=Event)
    reached.wait.return_value = False
    shared = Shared({}, [], [], reached, Event(), Event())
    run = Attempt("", Bucket("", ("", "", "")), Actor(uuid4(), "a", 1), "", shared, point)
    with pytest.raises(AssertionError, match=f"missed {point}"):
        interrupt(run)


def test_retirement_preserves_winner(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.store.objectstore import ObjectStore
    from tests.integration.ownership import cases

    sweep = cases.sweep_vmcore_retention

    async def retire_winner(conn: psycopg.AsyncConnection, store: ObjectStore, days: int) -> int:
        count = await sweep(conn, store, days)
        await conn.execute(
            "UPDATE runs SET vmcore_retired_at=clock_timestamp() WHERE id IN "
            "(SELECT run_id FROM vmcore_capture_executions WHERE state='published')"
        )
        return count

    monkeypatch.setattr(cases, "sweep_vmcore_retention", retire_winner)
    with pytest.raises(AssertionError, match="winning Run"):
        experiment(migrated_url, bucket, "after-write", loss=True)


@pytest.mark.parametrize("phantom_grant", [True, False])
def test_false_admission(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch, phantom_grant: bool
) -> None:
    from tests.integration.ownership import cases

    async def wrong_response(
        pool: object, ctx: object, *, project: str, request: AllocationRequestPayload
    ) -> ToolResponse:
        assert isinstance(request.resource, ResourceById)
        resource_id = request.resource.resource_id
        if phantom_grant:
            return ToolResponse.success(
                str(uuid4()), "granted", data={"resource_id": resource_id, "project": project}
            )
        return ToolResponse.failure(
            str(uuid4()),
            ErrorCategory.ALLOCATION_DENIED,
            data={"reason": "at_capacity", "cap": "1", "in_use": "1"},
        )

    monkeypatch.setattr(cases, "request_allocation", wrong_response)
    with pytest.raises(AssertionError, match="competitor"):
        if phantom_grant:
            experiment(migrated_url, bucket, "teardown")
        else:
            check_stop(migrated_url)


@pytest.mark.parametrize("change_id", [True, False])
def test_protected_catalog(migrated_url: str, bucket: Bucket, change_id: bool) -> None:
    from tests.integration.ownership.cases import protected_artifact
    from tests.integration.ownership.evidence import protected
    from tests.integration.ownership.resources import seed_system

    async def mutate() -> None:
        store = bucket.open()
        async with open_pool(migrated_url) as pool:
            saved = await protected_artifact(pool, await seed_system(pool), store)
            async with pool.connection() as conn:
                if change_id:
                    await conn.execute(
                        "UPDATE artifacts SET id=%s WHERE object_key=%s",
                        (uuid4(), saved.stored.key),
                    )
                else:
                    await conn.execute(
                        "UPDATE artifacts SET retention_class='other' WHERE object_key=%s",
                        (saved.stored.key,),
                    )
            with pytest.raises(AssertionError, match="protected catalog"):
                await protected(pool, store, saved, pending=True)

    asyncio.run(mutate())
