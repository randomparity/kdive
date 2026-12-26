"""Immutable, content-addressed Investigation build generations (ADR-0531)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from psycopg import AsyncConnection

from kdive.artifacts.storage import HeadResult
from kdive.db.repositories import INVESTIGATION_BUILDS
from kdive.domain.lifecycle.records import InvestigationBuild, Run
from kdive.serialization import JsonValue, ensure_json_value
from kdive.services.runs.steps import BuildStepResult

_BUILD_REF_RE = re.compile(
    r"^(?P<digest>[0-9a-f]{64})\."
    r"(?P<generation>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)
_CANONICAL_DOCUMENT_VERSION = 1
_EXTERNAL_BOOT_DOCUMENT_VERSION = 2


@dataclass(frozen=True, slots=True)
class BuildPublication:
    """The selected build generation and whether this caller created it."""

    build: InvestigationBuild
    created: bool


def canonical_build_document(
    run: Run,
    result: BuildStepResult,
    heads: Mapping[str, HeadResult],
    *,
    verified_identities: Mapping[str, JsonValue] | None = None,
    external_boot_evidence: Mapping[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    """Build content identity from validator-backed checksums, including multipart evidence."""
    checksums: dict[str, JsonValue] = {}
    for name, key in sorted(result.refs().items()):
        head = heads.get(key)
        identity = verified_identities.get(key) if verified_identities is not None else None
        checksum = head.checksum_sha256 if head is not None else None
        if head is None or (identity is None and checksum is None):
            raise ValueError(f"validated HEAD checksum is required for {name}")
        checksums[name] = identity or {"checksum_sha256": checksum}
    document = {
        "version": (
            _EXTERNAL_BOOT_DOCUMENT_VERSION
            if external_boot_evidence is not None
            else _CANONICAL_DOCUMENT_VERSION
        ),
        "target_kind": run.target_kind.value,
        "build_profile": dict(run.build_profile),
        "artifacts": checksums,
        "build_id": result.build_id,
        "cmdline": result.cmdline,
        "provenance": result.build_provenance,
    }
    if external_boot_evidence is not None:
        document["external_boot_evidence"] = dict(external_boot_evidence)
    return cast("dict[str, JsonValue]", ensure_json_value(document, path="canonical build"))


def parse_build_ref(value: str) -> tuple[str, UUID]:
    """Parse a canonical ``<sha256>.<lowercase UUID>`` build reference."""
    match = _BUILD_REF_RE.fullmatch(value)
    if match is None:
        raise ValueError("build_ref must be <64 lowercase hex digest>.<lowercase UUID>")
    return match["digest"], UUID(match["generation"])


async def publish_or_reuse_build(
    conn: AsyncConnection,
    *,
    run: Run,
    result: BuildStepResult,
    heads: Mapping[str, HeadResult],
    verified_identities: Mapping[str, JsonValue] | None = None,
    external_boot_evidence: Mapping[str, JsonValue] | None = None,
    retention: timedelta,
) -> BuildPublication:
    """Select or insert one immutable build generation under the caller's Investigation lock."""
    canonical_document = canonical_build_document(
        run,
        result,
        heads,
        verified_identities=verified_identities,
        external_boot_evidence=external_boot_evidence,
    )
    encoded_document = json.dumps(canonical_document, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded_document.encode("utf-8")).hexdigest()
    artifact_versions = _artifact_versions(result, heads)

    async with conn.cursor() as cur:
        await cur.execute("SELECT clock_timestamp()")
        row = await cur.fetchone()
    if row is None:  # Invariant: SELECT clock_timestamp() returns exactly one row.
        raise RuntimeError("SELECT clock_timestamp() returned no row")
    now = row[0]

    existing = await INVESTIGATION_BUILDS.active_by_digest(conn, run.investigation_id, digest, now)
    if existing is not None:
        if existing.canonical_document != canonical_document:
            raise RuntimeError("matching build digest has a different canonical document")
        return BuildPublication(build=existing, created=False)

    generation = uuid4()
    build = InvestigationBuild(
        investigation_id=run.investigation_id,
        generation=generation,
        build_ref=f"{digest}.{generation}",
        content_digest=digest,
        canonical_document=canonical_document,
        build_result=result.dump(),
        artifacts=artifact_versions,
        target_kind=run.target_kind,
        build_profile=run.build_profile,
        state="active",
        expires_at=now + retention,
        created_at=now,
        updated_at=now,
    )
    return BuildPublication(build=await INVESTIGATION_BUILDS.insert(conn, build), created=True)


async def resolve_build(
    conn: AsyncConnection, investigation_id: UUID, build_ref: str
) -> InvestigationBuild | None:
    """Return a build generation only when it belongs to ``investigation_id``."""
    return await INVESTIGATION_BUILDS.get(conn, investigation_id, build_ref)


async def keep_active_build(conn: AsyncConnection, investigation_id: UUID, build_ref: str) -> bool:
    """Return whether the build is active, and let nothing retire it before this transaction ends.

    The retirement locks the same row before it looks for users of the build. So it either comes
    first and this sees its result, or it comes later and sees what this transaction saved.
    """
    cursor = await conn.execute(
        "SELECT state FROM investigation_builds "
        "WHERE investigation_id = %s AND build_ref = %s FOR SHARE",
        (investigation_id, build_ref),
    )
    row = await cursor.fetchone()
    return row is not None and row[0] == "active"


async def resolve_build_expiry(
    conn: AsyncConnection,
    *,
    run_id: UUID,
    investigation_id: UUID,
    build_ref: str,
) -> datetime | None:
    """Resolve a reusable deadline after catalog reclamation without crossing tenants."""
    row = await (
        await conn.execute(
            "SELECT expires_at FROM investigation_builds "
            "WHERE investigation_id = %s AND build_ref = %s",
            (investigation_id, build_ref),
        )
    ).fetchone()
    if row is not None:
        return row[0]
    row = await (
        await conn.execute(
            "SELECT (result->>'expires_at')::timestamptz FROM run_steps "
            "WHERE run_id = %s AND step = 'build' AND result->>'build_ref' = %s",
            (run_id, build_ref),
        )
    ).fetchone()
    if row is not None and row[0] is not None:
        return row[0]
    row = await (
        await conn.execute(
            "SELECT expires_at FROM investigation_build_tombstones "
            "WHERE investigation_id = %s AND build_ref = %s",
            (investigation_id, build_ref),
        )
    ).fetchone()
    return None if row is None else row[0]


def _artifact_versions(
    result: BuildStepResult, heads: Mapping[str, HeadResult]
) -> dict[str, dict[str, str]]:
    versions: dict[str, dict[str, str]] = {}
    for name, key in sorted(result.refs().items()):
        head = heads.get(key)
        if head is None:
            raise ValueError(f"validated HEAD is required for {name}")
        versions[name] = {"key": key, "version_id": head.version_id}
    return versions
