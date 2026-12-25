"""Run explicitly by path. Move each recovered invariant into ordinary CI with #3921."""

from tests.integration.ownership.cases import experiment
from tests.integration.ownership.resources import Bucket


def test_unsafe_capture_replay(migrated_url: str, bucket: Bucket) -> None:
    """Owned by #3943."""
    experiment(migrated_url, bucket, "after-write").require_safe()
