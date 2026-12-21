"""Share the suite backend but own a separate versioned bucket per case."""

import os
from collections.abc import Iterator
from uuid import uuid4

import pytest

from tests.integration.ownership.resources import Bucket
from tests.store.conftest import (
    _acquire_seaweedfs_endpoint,
    _await_ready,
    _empty_bucket,
    _s3_client,
)


class PrivateSetting(str):
    """Keep fixture credentials out of pytest function argument displays."""

    def __repr__(self) -> str:
        return "<private>"


@pytest.fixture(name="migrated_url")
def private_database_url(migrated_url: str) -> str:
    return PrivateSetting(migrated_url)


@pytest.fixture(scope="session")
def endpoint_settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str, str]]:
    with _acquire_seaweedfs_endpoint(
        tmp_path_factory, require_docker=os.environ.get("KDIVE_REQUIRE_DOCKER") == "1"
    ) as settings:
        endpoint, access, secret = settings
        yield PrivateSetting(endpoint), PrivateSetting(access), PrivateSetting(secret)


@pytest.fixture
def bucket(endpoint_settings: tuple[str, str, str]) -> Iterator[Bucket]:
    bucket = Bucket(f"kdive-test-{uuid4().hex}", endpoint_settings)
    client = _s3_client(*endpoint_settings)
    _await_ready(client)
    client.create_bucket(Bucket=bucket.name)
    try:
        client.put_bucket_versioning(
            Bucket=bucket.name, VersioningConfiguration={"Status": "Enabled"}
        )
        bucket.open().validate_versioning()
        yield bucket
    finally:
        _empty_bucket(client, bucket.name)
        client.delete_bucket(Bucket=bucket.name)
