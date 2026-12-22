"""Two admitted execution paths and separately counted admission refusals."""

import pytest

from tests.integration.ownership.kdump import admitted, refused
from tests.integration.ownership.resources import Bucket


@pytest.mark.parametrize("fault", [False, True])
def test_admitted_kdump(migrated_url: str, bucket: Bucket, fault: bool) -> None:
    admitted(migrated_url, bucket, fault=fault)


@pytest.mark.parametrize("reason", ["state", "project"])
def test_admission_refusals_are_not_execution(
    migrated_url: str, bucket: Bucket, reason: str
) -> None:
    refused(migrated_url, bucket, reason)
