"""Run explicitly by path. Move each recovered invariant into ordinary CI with #3921."""

import pytest

from tests.integration.ownership.faults import exercise
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.test_faults import MISSING


@pytest.mark.parametrize("method", MISSING)
def test_missing_fault(migrated_url: str, bucket: Bucket, method: str) -> None:
    exercise(migrated_url, bucket, method, fault=True)
