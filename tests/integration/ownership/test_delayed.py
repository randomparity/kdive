"""Accepted effects survive actual worker death and retain attributable replacement history."""

from dataclasses import replace
from uuid import uuid4

import pytest

from tests.integration.ownership.delayed import exercise, require_hold
from tests.integration.ownership.resources import Bucket


@pytest.mark.parametrize("kind", ["provision", "capture", "teardown"])
def test_effect_finishes_after_observed_worker_death(
    migrated_url: str, bucket: Bucket, kind: str
) -> None:
    result = exercise(migrated_url, bucket, kind)
    assert result.dead_before_effect
    assert result.adopted == result.first.identity
    assert result.hold.owner == result.first.actor
    require_hold(result.hold, result.first)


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
