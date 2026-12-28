"""Shared constants for the fault-inject provider planes."""

from __future__ import annotations

from typing import Protocol

from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    ConditionalArtifactWriteRequest,
    ConditionalCreateResult,
    FetchedArtifact,
    StoredArtifact,
)
from kdive.artifacts.vmcore_retention import read_recorded_vmcore

TENANT = "fault-inject"
SYNTHETIC_BUILD_ID = "fa017" + "0" * 35


class StorePort(Protocol):
    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact: ...

    def create_if_absent(
        self, request: ConditionalArtifactWriteRequest
    ) -> ConditionalCreateResult: ...

    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact: ...


def read_fake_core(store: StorePort, key: str, version_id: str) -> bytes:
    """Read a stored core as a real provider does before it analyzes one."""
    return read_recorded_vmcore(
        lambda ref, version: store.get_artifact(ref, None, version_id=version).data,
        key,
        version_id,
    )
