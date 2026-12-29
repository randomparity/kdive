"""Object stores for tests that need no S3 service."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast

from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    ConditionalArtifactWriteRequest,
    ConditionalCreateConflict,
    ConditionalCreateResult,
    HeadResult,
    StoredArtifact,
)
from kdive.store.objectstore import ObjectStore


class _InertObjectStore:
    def head(self, _key: str) -> None:
        return None

    def delete_version(self, _key: str, _version_id: str) -> None:
        return None

    def delete_retired_key_batch(self, _key: str, _limit: int) -> bool:
        return True


INERT_OBJECT_STORE = cast(ObjectStore, _InertObjectStore())


class CreateOnlyStore:
    """Keep objects in memory. It has no way to overwrite one."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.created: list[ConditionalArtifactWriteRequest] = []
        self.requests: dict[str, ArtifactWriteRequest | ConditionalArtifactWriteRequest] = {}
        self.before_reply: Callable[[], None] | None = None

    def port(self) -> ObjectStore:
        return cast(ObjectStore, self)

    def create_if_absent(self, request: ConditionalArtifactWriteRequest) -> ConditionalCreateResult:
        if request.key in self.objects:
            return ConditionalCreateConflict(request.key)
        assert isinstance(request.data, bytes)
        self.objects[request.key] = request.data
        self.requests[request.key] = request
        self.created.append(request)
        if self.before_reply is not None:
            self.before_reply()
        return StoredArtifact(
            request.key,
            "etag",
            request.sensitivity,
            request.retention_class,
            "v1",
            request.digest(),
        )

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        key = request.key()
        assert key not in self.objects
        self.objects[key] = request.data
        self.requests[key] = request
        return StoredArtifact(key, "etag", request.sensitivity, request.retention_class, "v1")

    def head(self, key: str) -> HeadResult | None:
        if key not in self.objects:
            return None
        request = self.requests[key]
        return HeadResult(
            len(self.objects[key]),
            request.digest()
            if isinstance(request, ConditionalArtifactWriteRequest)
            else request.sha256_b64,
            "etag",
            datetime.now(UTC),
            "v1",
            sensitivity=request.sensitivity,
            metadata=request.metadata
            if isinstance(request, ConditionalArtifactWriteRequest)
            else {},
        )

    def delete_version(self, key: str, version_id: str) -> None:
        assert version_id == "v1"
        del self.objects[key]

    def delete_retired_key_batch(self, key: str, _limit: int) -> bool:
        self.objects.pop(key, None)
        return True
