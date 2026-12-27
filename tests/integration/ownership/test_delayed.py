"""Accepted effects survive actual worker death and retain attributable replacement history."""

import time
from dataclasses import replace
from uuid import uuid4

import pytest

from tests.integration.ownership import delayed
from tests.integration.ownership.delayed import exercise, require_hold
from tests.integration.ownership.execution import Executor, Observation, Operation
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.workers import CONFIG, Actor


@pytest.mark.parametrize("kind", ["provision", "capture", "teardown"])
def test_effect_finishes_after_observed_worker_death(
    migrated_url: str, bucket: Bucket, kind: str
) -> None:
    result = exercise(migrated_url, bucket, kind)
    assert result.dead_before_effect
    assert result.adopted == result.first.identity
    assert result.hold.owner == result.first.actor
    require_hold(result.hold, result.first)


def test_capture_write_outlasting_the_lease_keeps_the_claim_proof(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    advance = Executor.advance
    slowed: list[Operation] = []

    def slow_write(executor: Executor, operation: Operation, stage: str) -> Observation:
        if stage == "raw":
            time.sleep(CONFIG.lease.total_seconds() + 0.1)
            slowed.append(operation)
        return advance(executor, operation, stage)

    monkeypatch.setattr(Executor, "advance", slow_write)
    result = exercise(migrated_url, bucket, "capture")
    assert slowed == [result.first]
    assert result.dead_before_effect


def test_submission_checks_outlasting_the_lease_keep_the_claim_proof(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    accept = delayed.accepted
    slowed: list[Operation] = []

    def slow_accept(executor: Executor, actor: Actor) -> Operation:
        operation = accept(executor, actor)
        time.sleep(CONFIG.lease.total_seconds() + 0.1)
        slowed.append(operation)
        return operation

    monkeypatch.setattr(delayed, "accepted", slow_accept)
    result = exercise(migrated_url, bucket, "capture")
    assert slowed == [result.first]
    assert result.dead_before_effect


def _early_writes(
    executor: Executor, operation: Operation, stages: tuple[str, ...], advance
) -> dict:
    buffered = {}
    for stage in stages:
        event = advance(executor, operation, stage)
        assert executor.channel.journal.pop() == event
        buffered[operation.identity, stage] = event
    return buffered


def _release_buffered(
    executor: Executor, operation: Operation, stage: str, buffered: dict, advance
) -> tuple[Observation, bool]:
    event = buffered.pop((operation.identity, stage), None)
    if event is None:
        return advance(executor, operation, stage), False
    event = replace(event, sequence=len(executor.history()) + 1)
    executor.channel.journal.append(event)
    executor.channel.events.put(event)
    return event, True


@pytest.mark.parametrize("reverse", [False, True])
def test_capture_replacement_preserves_history_in_both_orders(
    migrated_url: str, bucket: Bucket, reverse: bool
) -> None:
    result = exercise(migrated_url, bucket, "capture", replacement=True, reverse=reverse)
    assert result.second is not None
    assert result.first.actor.job == result.second.actor.job
    assert (result.first.invocation.attempt, result.second.invocation.attempt) == (1, 2)
    assert result.first.execution != result.second.execution
    expected = (result.second, result.first) if reverse else (result.first, result.second)
    assert result.completion_order == expected
    assert result.prefix_preserved


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("point", ["accepted-raw", "accepted-pair", "between-completions"])
def test_replacement_rejects_early_writes_with_delayed_observations(
    migrated_url: str,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    reverse: bool,
    point: str,
) -> None:
    accept = delayed.accepted
    advance = Executor.advance
    operations: list[Operation] = []
    buffered = {}
    injected = False
    withheld_released = False

    def accepted(executor: Executor, actor: Actor) -> Operation:
        nonlocal injected
        operation = accept(executor, actor)
        operations.append(operation)
        if len(operations) == 2 and point.startswith("accepted"):
            later = operations[0] if reverse else operation
            if point == "accepted-raw":
                buffered.update(_early_writes(executor, operation, ("raw",), advance))
            else:
                stages = ("redacted",) if reverse else ("raw", "redacted")
                buffered.update(_early_writes(executor, later, stages, advance))
            injected = True
        return operation

    def released(executor: Executor, operation: Operation, stage: str):
        nonlocal injected, withheld_released
        event, resumed = _release_buffered(executor, operation, stage, buffered, advance)
        withheld_released = withheld_released or resumed
        if len(operations) == 2 and point == "between-completions" and not injected:
            earlier, later = reversed(operations) if reverse else operations
            if operation == earlier and stage == "complete":
                stages = ("redacted",)
                if not executor.observations(later, "raw"):
                    stages = ("raw", "redacted")
                buffered.update(_early_writes(executor, later, stages, advance))
                injected = True
        return event

    monkeypatch.setattr(delayed, "accepted", accepted)
    monkeypatch.setattr(Executor, "advance", released)
    with pytest.raises(AssertionError, match="write before released barrier"):
        exercise(migrated_url, bucket, "capture", replacement=True, reverse=reverse)
    assert injected and not withheld_released, "violation detected only after the withheld release"


@pytest.mark.parametrize("change", ["owner", "reason", "missing", "action", "withheld"])
def test_generic_or_unactionable_hold_is_rejected(
    migrated_url: str, bucket: Bucket, change: str
) -> None:
    result = exercise(migrated_url, bucket, "provision")
    altered = {
        "owner": replace(result.hold.owner, worker=str(uuid4())),
        "reason": "other",
        "missing": (),
        "action": "retry",
        "withheld": (),
    }
    with pytest.raises(AssertionError):
        require_hold(replace(result.hold, **{change: altered[change]}), result.first)
