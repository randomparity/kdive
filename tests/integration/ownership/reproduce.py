"""Run explicitly by path. Move each recovered invariant into ordinary CI with #3921."""

import pytest

from tests.integration.ownership.cases import experiment
from tests.integration.ownership.faults import exercise
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.test_faults import MISSING


@pytest.mark.parametrize("method", MISSING)
def test_missing_fault(migrated_url: str, bucket: Bucket, method: str) -> None:
    exercise(migrated_url, bucket, method, fault=True)


@pytest.mark.parametrize(
    ("point", "loss"),
    [
        ("before-create", False),
        ("after-create", False),
        ("after-create", True),
        ("after-write", False),
        ("before-destroy", False),
        ("after-destroy", False),
        ("after-destroy", True),
    ],
)
def test_unsafe_replay(migrated_url: str, bucket: Bucket, point: str, loss: bool) -> None:
    experiment(migrated_url, bucket, point, loss=loss).require_safe()


@pytest.mark.parametrize("point", ["before-destroy", "after-destroy"])
@pytest.mark.parametrize("probe", ["early", "late", "duty"])
def test_unresolved_cleanup(migrated_url: str, bucket: Bucket, point: str, probe: str) -> None:
    experiment(migrated_url, bucket, point, probe=probe)


def test_stale_cleanup(migrated_url: str, bucket: Bucket) -> None:
    outcome = experiment(migrated_url, bucket, "before-destroy")
    for effect in outcome.effects:
        outcome.require_authority(effect)
