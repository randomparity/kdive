"""Shared artifact value types used across storage, provider, and MCP boundaries."""

from __future__ import annotations

from base64 import b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import IO, NamedTuple

from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory


def validate_key_component(label: str, value: str) -> str:
    """Validate one object-key path component: non-empty, no ``/`` or control characters.

    Reused by callers that fold a value into a filesystem path or object key before it reaches
    :func:`artifact_key`, so a traversal-bearing component (``/`` or ``..`` with a slash) is
    rejected with a named ``CONFIGURATION_ERROR`` at the boundary rather than escaping a path.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` if ``value`` is empty or has an illegal char.
    """
    if not value:
        raise CategorizedError(
            f"artifact key component {label!r} must not be empty",
            category=ErrorCategory.CONFIGURATION_ERROR,
        )
    if "/" in value or any(ord(char) < 0x20 for char in value):
        raise CategorizedError(
            f"artifact key component {label!r} has an illegal character: {value!r}",
            category=ErrorCategory.CONFIGURATION_ERROR,
        )
    return value


def artifact_key(tenant: str, kind: str, object_id: str, name: str) -> str:
    parts = [
        validate_key_component("tenant", tenant),
        validate_key_component("kind", kind),
        validate_key_component("object_id", object_id),
        validate_key_component("name", name),
    ]
    return "/".join(parts)


def owner_prefix(tenant: str, kind: str, object_id: str) -> str:
    parts = [
        validate_key_component("tenant", tenant),
        validate_key_component("kind", kind),
        validate_key_component("object_id", object_id),
    ]
    return "/".join(parts) + "/"


def chunk_key(prefix: str, name: str, part_number: int) -> str:
    """The object key for chunk ``part_number`` of a chunked artifact.

    Returns ``<prefix><name>.partNNNN`` where ``prefix`` is an :func:`owner_prefix` result
    (trailing ``/``) and ``part_number`` is 1-based and zero-padded to four digits. This is
    the single source of the chunk-key format used by both ``create_upload`` (mint) and
    reassembly (read) so the two sites cannot drift (ADR-0104 §1).

    Raises:
        CategorizedError: ``part_number`` is not positive
            (:attr:`~kdive.domain.errors.ErrorCategory.CONFIGURATION_ERROR`).
    """
    if part_number < 1:
        raise CategorizedError(
            f"chunk part_number must be >= 1, got {part_number}",
            category=ErrorCategory.CONFIGURATION_ERROR,
        )
    return f"{prefix}{name}.part{part_number:04d}"


class StoredArtifact(NamedTuple):
    """A put result: the row's ``key``/``etag`` plus the class written to the object.

    ``sha256_b64`` is the digest that a conditional create sent with the object, if it had one.
    """

    key: str
    etag: str
    sensitivity: Sensitivity
    retention_class: str
    version_id: str
    sha256_b64: str | None = None


@dataclass(frozen=True, slots=True)
class ConditionalCreateConflict:
    """A conditional create lost because an object already occupies its key."""

    key: str


type ConditionalCreateResult = StoredArtifact | ConditionalCreateConflict


class MultipartCompletion(NamedTuple):
    """Identity returned when a multipart upload creates its final immutable version."""

    etag: str
    version_id: str


@dataclass(frozen=True, kw_only=True, slots=True)
class ArtifactWriteRequest:
    """Artifact write identity, metadata, and bytes."""

    tenant: str
    owner_kind: str
    owner_id: str
    name: str
    data: bytes
    sensitivity: Sensitivity
    retention_class: str
    content_encoding: str | None = None
    sha256_b64: str | None = None

    def key(self) -> str:
        return artifact_key(self.tenant, self.owner_kind, self.owner_id, self.name)


@dataclass(frozen=True, kw_only=True, slots=True)
class ConditionalArtifactWriteRequest:
    """Conditional bytes or file write to a validated destination (ADR-0786)."""

    key: str
    data: bytes | Path
    metadata: Mapping[str, str]
    sensitivity: Sensitivity
    retention_class: str
    sha256_b64: str | None = None

    def digest(self) -> str | None:
        """The base64 SHA-256 of ``data``. For a file it is known only if the caller gave it."""
        if self.sha256_b64 is None and isinstance(self.data, bytes):
            return b64encode(sha256(self.data).digest()).decode("ascii")
        return self.sha256_b64


@dataclass(frozen=True, kw_only=True, slots=True)
class ArtifactStreamRequest:
    """A streaming artifact write: identity + metadata + an on-disk source ``path``.

    The store reads ``path`` as the PUT body so a large artifact (e.g. a spooled host_dump
    core) is uploaded at constant memory rather than read whole into RAM (ADR-0094). The
    caller owns ``path``'s lifecycle (it is typically a worker temp file deleted after the
    put). ``sha256_b64`` is the base64-encoded SHA-256 of ``path``'s bytes (the caller already
    streams the file once to compute it); the store signs it into the PUT so S3 **rejects** an
    upload whose body does not hash to it — the same end-to-end integrity binding the presigned
    kdump PUT gets, and the value ``head().checksum_sha256`` reads back for the post-put check.
    """

    tenant: str
    owner_kind: str
    owner_id: str
    name: str
    path: Path
    sha256_b64: str
    sensitivity: Sensitivity
    retention_class: str

    def key(self) -> str:
        return artifact_key(self.tenant, self.owner_kind, self.owner_id, self.name)


class FetchedArtifact(NamedTuple):
    """A fetched object's bytes and the class read back from its metadata."""

    data: bytes
    sensitivity: Sensitivity
    retention_class: str


class StreamedArtifact(NamedTuple):
    """A fetched object's streaming reader and the class read back from its metadata.

    Parallels :class:`FetchedArtifact` but yields a forward-only reader instead of a
    fully-materialized ``bytes`` body, for callers that stream the object into a consumer
    (the install combined-tar extract, ADR-0400) rather than hold it in RAM.
    """

    reader: IO[bytes]
    sensitivity: Sensitivity
    retention_class: str


class HeadResult(NamedTuple):
    """An object's stored size, base64 SHA-256 checksum if present, bare etag, mtime, and class.

    ``sensitivity`` is the class read from object metadata (``None`` when the metadata
    is absent or uninterpretable). It lets a caller gate on the object's own sensitivity
    without fetching the body — the redaction gate for the presigned-download path
    (ADR-0140), parallel to :class:`FetchedArtifact`'s post-fetch ``sensitivity``.
    ``content_encoding`` is the value of the ``content-encoding`` user-metadata key
    (``None`` when absent), written by :meth:`~ObjectStore.put_artifact` when the caller
    sets :attr:`ArtifactWriteRequest.content_encoding`.

    ``last_modified`` is the store's own mtime for the object — the same value
    :class:`ObjectListing` carries, from a single-object stat rather than a prefix listing.
    It is required rather than optional because `HeadObject` always returns `Last-Modified`,
    so a caller fencing on age (the ADR-0455 orphan sweep's per-key re-read) has no
    can't-happen branch to write.
    """

    size_bytes: int
    checksum_sha256: str | None
    etag: str
    last_modified: datetime
    version_id: str
    sensitivity: Sensitivity | None = None
    content_encoding: str | None = None
    metadata: Mapping[str, str] = MappingProxyType({})


class ObjectListing(NamedTuple):
    """One listed object key and its store last-modified time."""

    key: str
    last_modified: datetime


@dataclass(frozen=True, slots=True)
class ObjectVersion:
    """One immutable S3 data-version or delete-marker identity."""

    key: str
    version_id: str
    last_modified: datetime
    etag: str | None
    is_latest: bool
    is_delete_marker: bool


@dataclass(frozen=True, slots=True)
class VersionPage:
    """One bounded ``ListObjectVersions`` response."""

    entries: tuple[ObjectVersion, ...]
    is_truncated: bool
    next_key_marker: str | None
    next_version_id_marker: str | None


@dataclass(frozen=True, slots=True)
class VersionBatch:
    """A bounded exact-key capture that may retain older history for a later pass."""

    key: str
    targets: tuple[ObjectVersion, ...]
    history_complete: bool


class PresignedUpload(NamedTuple):
    """A presigned PUT URL plus the headers the client must send for it to validate."""

    url: str
    required_headers: dict[str, str]


@dataclass(frozen=True, kw_only=True, slots=True)
class PresignPutRequest:
    """Object-store presign identity, metadata, checksum, and expiry."""

    key: str
    sha256: str
    size_bytes: int
    sensitivity: Sensitivity
    retention_class: str
    expires_in: int

    if_absent: bool = False
    metadata: Mapping[str, str] = MappingProxyType({})
