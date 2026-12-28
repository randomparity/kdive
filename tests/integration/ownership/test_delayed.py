"""Accepted effects survive actual worker death."""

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


def test_a_parent_slower_than_the_lease_keeps_the_claim_proof(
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
