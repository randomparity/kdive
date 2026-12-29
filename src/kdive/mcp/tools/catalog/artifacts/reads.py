"""Redacted-only artifact list/get handlers."""

from __future__ import annotations

import asyncio
import gzip
import logging
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import LiteralString, NamedTuple, Protocol
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

import kdive.config as config
from kdive.artifacts.downloads import BEING_REMOVED, DownloadLink, DownloadStore, grant_download
from kdive.artifacts.storage import FetchedArtifact, HeadResult
from kdive.artifacts.vmcore_retention import (
    VMCORE_VERSION_GONE,
    await_vmcore_io,
    protect_vmcore_url,
    published_vmcore,
    require_vmcore_available,
    vmcore_retention_view,
    vmcore_version_gone,
)
from kdive.config.core_settings import (
    ARTIFACT_DOWNLOAD_TTL_SECONDS,
    ARTIFACT_INLINE_MAX_BYTES,
)
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import RUNS
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.log import bind_context
from kdive.mcp.responses import InvalidEnvelopeError, ToolResponse
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT as _DEFAULT_LIST_LIMIT
from kdive.mcp.tools._common import InvalidCursor as _InvalidCursor
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import clamp_list_limit as _clamp_list_limit
from kdive.mcp.tools._common import config_error as _config_error
from kdive.mcp.tools._common import decode_ts_uuid_cursor as _decode_ts_uuid_cursor
from kdive.mcp.tools._common import encode_ts_uuid_cursor as _encode_ts_uuid_cursor
from kdive.mcp.tools._common import invalid_cursor_error as _invalid_cursor_error
from kdive.mcp.tools._common import not_found as _not_found
from kdive.security import audit
from kdive.security.artifacts.artifact_jump import JumpDirection, jump_find, resolve_anchor
from kdive.security.artifacts.artifact_search import (
    ArtifactSearchInputError,
    parse_literal_terms,
)
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, require_role
from kdive.serialization import JsonValue
from kdive.services.artifacts.listing import (
    RedactedArtifact,
    list_redacted_system_artifacts,
)
from kdive.store.objectstore import (
    object_store_from_env,
)

_log = logging.getLogger(__name__)

# The largest object pulled whole into memory for an `artifacts.get` window or `find` search
# (ADR-0247, ADR-0283). Larger objects omit inline content from a plain read and reject a `find`
# (`artifact_too_large`); `refs.download_uri` serves them.
_MAX_WINDOWED_FETCH_BYTES = 1024 * 1024
# The default inline window `artifacts.get` returns when the caller names no `max_bytes`
# (ADR-0247): 16 KiB ≈ 4k–5k tokens, sized to the tool-result token budget rather than the
# 64 KiB `KDIVE_ARTIFACT_INLINE_MAX_BYTES` byte cap (which still bounds the per-call window).
ARTIFACT_GET_WINDOW_DEFAULT_BYTES = 16 * 1024
# Hard, non-configurable token-safe ceiling on a single `artifacts.get` window
# (ADR-0257, #835). The MCP client bounds a tool-result in tokens (~25k); the server
# bounds the window in bytes. The REDACTED artifacts served inline are line-oriented
# text (console, redacted dmesg, build-log), so JSON escaping stays near 1:1 and
# 24 KiB is <= ~8.3k tokens worst case (ADR-0247: 64 KiB ~ 16k–22k tokens, i.e.
# <= ~0.336 tokens/byte) — about a third of the ceiling, leaving room for the rest
# of the envelope. Unlike `KDIVE_ARTIFACT_INLINE_MAX_BYTES` this is not
# operator-tunable, so the token-safety bound holds regardless of the caller's
# `max_bytes` or the configured inline cap (which can only lower the window further).
ARTIFACT_GET_WINDOW_MAX_BYTES = 24 * 1024
_GET_SQL: LiteralString = (
    "SELECT id, object_key, owner_kind, owner_id, retention_class FROM artifacts "
    "WHERE id = %s AND owner_kind IN ('systems', 'runs') AND sensitivity = %s"
)
# The owning row's project, keyed by the artifact's owner_kind. A System-owned artifact (console,
# vmcore) resolves through `systems`; a Run-owned build-log (ADR-0238) resolves through `runs`,
# which carries the build's project even when no System is bound yet (system_id nullable, ADR-0169).
_PROJECT_SQL_BY_OWNER_KIND: dict[str, LiteralString] = {
    "systems": "SELECT project FROM systems WHERE id = %s",
    "runs": "SELECT project FROM runs WHERE id = %s",
}

_ARTIFACT_ID_DESCRIPTION = "The redacted artifact to fetch (sensitive ids are not-found)."
_FIND_DESCRIPTION = (
    "Optional literal search terms; omit for a plain windowed read. '|' separates alternatives "
    "(e.g. 'BUG: KASAN|Call Trace'); the nearest term in direction is returned with "
    "data.match_offset, data.match_line and the surrounding data.content. When present, "
    "data.next_offset continues beyond the matched line in direction. Stop when "
    "data.match_found is false or data.next_offset is absent, including on a successful hit. "
    "Per-line literal substring, "
    "case-sensitive, no regex and no Unicode normalization — match the artifact's exact bytes "
    "(kernel signatures are ASCII). An artifact above the fetch ceiling cannot be searched and "
    "is rejected with configuration_error data.reason=artifact_too_large, never a silent "
    "match_found=false."
)
_BYTE_OFFSET_DESCRIPTION = (
    "Start byte of the window, or of the search cursor when find is set (0-based). With "
    "direction=forward (default) a negative value starts from the beginning; with "
    "direction=backward the window (or search) runs up from this byte and an omitted (0) or "
    "negative value means end-of-artifact. Page with the returned data.next_offset until "
    "data.content_truncated is false. With find, stop when data.match_found is false or "
    "data.next_offset is absent; continuation skips the matched line."
)
_MAX_BYTES_DESCRIPTION = (
    "Maximum inline window bytes, or surrounding content bytes on a find match; default "
    f"{ARTIFACT_GET_WINDOW_DEFAULT_BYTES}, sized to the tool-result token budget. The server "
    "caps the window at the smaller of a hard "
    f"{ARTIFACT_GET_WINDOW_MAX_BYTES}-byte token-safe ceiling and "
    "KDIVE_ARTIFACT_INLINE_MAX_BYTES, so a larger value still returns at most "
    f"{ARTIFACT_GET_WINDOW_MAX_BYTES} bytes with data.next_offset to page the rest; an "
    "artifact above the fetch ceiling omits inline content — use refs.download_uri for the "
    "whole object. Store or redaction failures set data.content_unavailable and "
    "omit download_uri."
)
_GET_DIRECTION_DESCRIPTION = (
    "Cursor direction for paging and for find. forward starts at byte_offset (the artifact "
    "start when omitted). backward starts at end-of-artifact when byte_offset is omitted (read "
    "the tail and page up); a positive byte_offset bounds it."
)


_DOWNLOAD_LINK_DESCRIPTION = (
    "Set true to also get refs.download_uri, a signed link to the whole object. Each link is "
    "audited. Without it a link is returned only when the artifact is too large to return inline."
)


class ArtifactsGetRequest(ToolPayload):
    """Request payload for ``artifacts.get`` byte-window reads and literal jump searches."""

    artifact_id: str = Field(description=_ARTIFACT_ID_DESCRIPTION)
    find: str | None = Field(default=None, description=_FIND_DESCRIPTION)
    byte_offset: int = Field(default=0, description=_BYTE_OFFSET_DESCRIPTION)
    max_bytes: int = Field(
        default=ARTIFACT_GET_WINDOW_DEFAULT_BYTES,
        description=_MAX_BYTES_DESCRIPTION,
    )
    direction: JumpDirection = Field(default="forward", description=_GET_DIRECTION_DESCRIPTION)
    download_link: bool = Field(default=False, description=_DOWNLOAD_LINK_DESCRIPTION)


class _SearchStore(DownloadStore, Protocol):
    def head(self, key: str, *, version_id: str | None = None) -> HeadResult | None: ...
    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact: ...


class _AuthorizedArtifact(NamedTuple):
    key: str
    project: str
    vmcore_run_id: UUID | None = None


async def _authorized_redacted_artifact(
    pool: AsyncConnectionPool, ctx: RequestContext, *, artifact_id: str
) -> _AuthorizedArtifact | ToolResponse:
    uid = _as_uuid(artifact_id)
    if uid is None:
        return _config_error(artifact_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            return await _authorize(conn, ctx, uid) or _not_found(artifact_id)


async def _authorize(
    conn: AsyncConnection, ctx: RequestContext, uid: UUID, *, lock: LiteralString = ""
) -> _AuthorizedArtifact | None:
    """Return the redacted artifact if the caller may read it. ``lock`` keeps its row."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_GET_SQL + lock, (uid, Sensitivity.REDACTED.value))
        row = await cur.fetchone()
        if row is None:
            return None
        project_sql = _PROJECT_SQL_BY_OWNER_KIND.get(str(row["owner_kind"]))
        if project_sql is None:
            return None
        await cur.execute(project_sql, (row["owner_id"],))
        owner = await cur.fetchone()
    if owner is None or owner["project"] not in ctx.projects:
        return None
    require_role(ctx, owner["project"], Role.VIEWER)
    return _AuthorizedArtifact(
        key=str(row["object_key"]),
        project=str(owner["project"]),
        vmcore_run_id=(
            row["owner_id"]
            if row["owner_kind"] == "runs" and row["retention_class"] == "vmcore"
            else None
        ),
    )


async def _audit_link(
    conn: AsyncConnection, ctx: RequestContext, artifact_id: str, project: str
) -> None:
    await audit.record(
        conn,
        ctx,
        audit.AuditEvent(
            tool="artifacts.get",
            object_kind="artifacts",
            object_id=UUID(artifact_id),
            transition="download_link",
            args={"artifact_id": artifact_id},
            project=project,
        ),
    )


_ARTIFACTS_LIST_TAG = "artifacts.list"


@dataclass(frozen=True, slots=True)
class ArtifactsListRequest:
    """Transport-neutral redacted artifact list request."""

    system_id: str
    limit: int = _DEFAULT_LIST_LIMIT
    cursor: str | None = None


async def artifacts_list(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    request: ArtifactsListRequest,
) -> ToolResponse:
    """Return one keyset page of the System's `redacted` artifacts (ADR-0192, ADR-0374).

    A System accumulates a redacted artifact per boot/rotation across every Run, so this list is
    **not** naturally bounded (#1238): it is keyset-paginated over ``(created_at, id) DESC`` like
    ``runs.list``. ``limit`` is clamped to the shared cap; ``data.truncated`` reports whether a
    further page exists and ``data.next_cursor`` (present iff truncated) is passed back as
    ``cursor`` to page. A nonempty ``cursor`` not minted by this tool is an ``invalid_cursor``
    ``configuration_error``, never a silent first page.
    """
    after = None
    # ADR-0192 treats None and empty text as the first page.
    if request.cursor:
        try:
            after = _decode_ts_uuid_cursor(_ARTIFACTS_LIST_TAG, request.cursor)
        except _InvalidCursor:
            return _invalid_cursor_error(request.system_id)
    page = await list_redacted_system_artifacts(
        pool,
        ctx,
        system_id=request.system_id,
        limit=_clamp_list_limit(request.limit),
        after=after,
    )
    next_cursor = (
        _encode_ts_uuid_cursor(_ARTIFACTS_LIST_TAG, page.next_key[0], page.next_key[1])
        if page.next_key is not None
        else None
    )
    return ToolResponse.collection(
        request.system_id,
        "ok",
        _artifact_list_items(page.items),
        suggested_next_actions=["artifacts.get"],
        data={"truncated": page.truncated, "next_cursor": next_cursor},
    )


def _artifact_list_items(artifacts: list[RedactedArtifact]) -> list[ToolResponse]:
    """Return redacted artifact item envelopes."""
    responses: list[ToolResponse] = []
    for artifact in artifacts:
        try:
            responses.append(
                ToolResponse.success(
                    artifact.id,
                    "available",
                    suggested_next_actions=["artifacts.get"],
                    refs={"object": artifact.object_key},
                )
            )
        except ValueError, InvalidEnvelopeError:
            _log.warning("artifact %s violates the envelope invariant; degraded", artifact.id)
    return responses


async def artifacts_get(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    request: ArtifactsGetRequest,
    store_factory: Callable[[], _SearchStore] = object_store_from_env,
) -> ToolResponse:
    """Return one `redacted` artifact's content window, or jump to a literal match in it.

    With ``find`` absent this returns a byte window:
    ``data[byte_offset : byte_offset + effective_max]`` where
    ``effective_max = min(max_bytes, KDIVE_ARTIFACT_INLINE_MAX_BYTES,
    ARTIFACT_GET_WINDOW_MAX_BYTES)`` (the last a hard 24 KiB token-safe ceiling, ADR-0257);
    ``data["content_truncated"]``/``data["next_offset"]`` page the rest. ``direction`` pages
    ``forward`` (default; ``byte_offset`` from the start) or ``backward`` (``byte_offset`` from
    end-of-artifact, the tail), so a caller can read the end and walk up.

    With ``find`` set the call jumps to the nearest literal ``|``-OR match in ``direction`` over
    the whole body (#939, ADR-0283): ``data["match_found"]`` plus, on a hit,
    ``data["match_offset"]``, ``data["match_line"]``, the surrounding ``data["content"]`` window,
    and, when present, a direction-relative ``data["next_offset"]`` beyond the matched line.
    Stop when ``match_found`` is false or ``next_offset`` is absent, including on a hit.
    Matching is byte-space literal (no regex, no Unicode normalization).

    A negative ``byte_offset`` reads from the direction's natural edge and ``max_bytes <= 0``
    floors to a 1-byte window (clamped, never rejected). Objects larger than
    ``_MAX_WINDOWED_FETCH_BYTES`` omit inline content (``content_omitted``) and are retrieved via
    ``refs["download_uri"]``, which smaller ones carry only with ``download_link`` (#3942). A
    ``find`` over one cannot search bytes that were never fetched, so it rejects with
    ``configuration_error`` ``reason=artifact_too_large`` rather than a misleading
    ``match_found=false``. A store outage degrades to a ``data["content_unavailable"]`` reason;
    the metadata envelope still returns (ADR-0140, ADR-0247). Missing or unauthorized rows return
    ``not_found``. A visible redacted row whose object metadata or fetched object is no longer
    redacted is redaction drift and returns ``configuration_error``.
    """
    authorized = await _authorized_redacted_artifact(pool, ctx, artifact_id=request.artifact_id)
    if isinstance(authorized, ToolResponse):
        return authorized
    if authorized.vmcore_run_id is None:
        try:
            return await _render_artifact_get(pool, ctx, authorized, request, store_factory)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(request.artifact_id, exc)
    try:
        async with (
            pool.connection() as conn,
            conn.transaction(),
            advisory_xact_lock(conn, LockScope.RUN, authorized.vmcore_run_id),
        ):
            run = await RUNS.get(conn, authorized.vmcore_run_id)
            if run is None or run.project not in ctx.projects:
                return _not_found(request.artifact_id)
            require_role(ctx, run.project, Role.VIEWER)
            await require_vmcore_available(conn, run.id)
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT object_key FROM artifacts WHERE id=%s AND owner_kind='runs' "
                    "AND owner_id=%s AND sensitivity='redacted' AND retention_class='vmcore'",
                    (UUID(request.artifact_id), run.id),
                )
                row = await cur.fetchone()
            execution = await published_vmcore(conn, run.id)
            if (
                row is None
                or execution is None
                or not (row[0] == authorized.key == execution.redacted_key)
            ):
                return _not_found(request.artifact_id)
            response = await _render_artifact_get(
                pool,
                ctx,
                authorized,
                request,
                store_factory,
                conn=conn,
                vmcore_version_id=execution.redacted_version_id,
            )
        return response
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(
            request.artifact_id,
            exc,
            suggested_next_actions=["runs.get"]
            if exc.details.get("reason") in {"vmcore_retired", VMCORE_VERSION_GONE}
            else None,
        )
    except psycopg.Error:
        return ToolResponse.failure_from_error(
            request.artifact_id,
            CategorizedError(
                "vmcore read lost database authority; retry the read",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            ),
        )


async def _render_artifact_get(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    authorized: _AuthorizedArtifact,
    request: ArtifactsGetRequest,
    store_factory: Callable[[], _SearchStore],
    *,
    conn: AsyncConnection | None = None,
    vmcore_version_id: str | None = None,
) -> ToolResponse:
    terms: tuple[str, ...] | None = None
    if request.find is not None:
        try:
            terms = parse_literal_terms(request.find)
        except ArtifactSearchInputError:
            return _config_error(request.artifact_id, data={"reason": "bad_search_input"})
    refs: dict[str, str] = {"object": authorized.key}
    loaded = await _load_redacted_plaintext(
        authorized.key, store_factory, conn=conn, vmcore_version_id=vmcore_version_id
    )
    if loaded.drift:
        return _config_error(request.artifact_id)
    data = (
        _window_response_data(
            loaded,
            byte_offset=request.byte_offset,
            max_bytes=request.max_bytes,
            direction=request.direction,
        )
        if terms is None
        else _find_response_data(
            loaded,
            terms=terms,
            direction=request.direction,
            byte_offset=request.byte_offset,
            max_bytes=request.max_bytes,
            artifact_id=request.artifact_id,
        )
    )
    if isinstance(data, ToolResponse):
        return data
    if loaded.version_id is not None and (request.download_link or loaded.too_large):
        try:
            link = await _grant_link(
                pool, ctx, authorized, request, store_factory(), loaded.version_id, conn=conn
            )
        except CategorizedError as exc:
            if exc.details.get("reason") != BEING_REMOVED:
                raise
            data["download_unavailable"] = BEING_REMOVED
        else:
            refs["download_uri"] = link.url
            data.update(link.times())
    if conn is not None and authorized.vmcore_run_id is not None:
        data["vmcore_retention"] = await vmcore_retention_view(conn, authorized.vmcore_run_id)
    return ToolResponse.success(
        request.artifact_id,
        "available",
        suggested_next_actions=["artifacts.get"],
        refs=refs,
        data=data,
    )


async def _grant_link(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    authorized: _AuthorizedArtifact,
    request: ArtifactsGetRequest,
    store: _SearchStore,
    version_id: str,
    *,
    conn: AsyncConnection | None,
) -> DownloadLink:
    """Give out one audited link. A vmcore keeps its own protection, under the lock of its Run."""
    if conn is not None and authorized.vmcore_run_id is not None:
        ttl = config.require(ARTIFACT_DOWNLOAD_TTL_SECONDS)
        url = await await_vmcore_io(
            conn,
            partial(store.presign_get, authorized.key, expires_in=ttl, version_id=version_id),
        )
        times = await protect_vmcore_url(conn, authorized.vmcore_run_id, url)
        await _audit_link(conn, ctx, request.artifact_id, authorized.project)
        return DownloadLink(url, *times)

    async def confirm(granting: AsyncConnection) -> None:
        uid = UUID(request.artifact_id)
        if await _authorize(granting, ctx, uid, lock=" FOR KEY SHARE") != authorized:
            raise CategorizedError("this artifact is gone", category=ErrorCategory.NOT_FOUND)
        await _audit_link(granting, ctx, request.artifact_id, authorized.project)

    return await grant_download(pool, store, authorized.key, version_id, confirm=confirm)


@dataclass(frozen=True, slots=True)
class _LoadedBody:
    """The redacted plaintext body, or a degraded/redaction-drift state, from one fetch."""

    body: bytes | None
    size_bytes: int | None
    degraded: dict[str, JsonValue] | None
    drift: bool
    version_id: str | None = None

    @property
    def too_large(self) -> bool:
        return self.degraded is not None and "content_omitted" in self.degraded


def _effective_max(max_bytes: int) -> int:
    """Clamp a requested window to the inline cap and the hard token-safe ceiling (ADR-0247)."""
    inline_cap = config.require(ARTIFACT_INLINE_MAX_BYTES)
    return min(max(max_bytes, 1), inline_cap, ARTIFACT_GET_WINDOW_MAX_BYTES)


async def _load_redacted_plaintext(
    key: str,
    store_factory: Callable[[], _SearchStore],
    *,
    conn: AsyncConnection | None = None,
    vmcore_version_id: str | None = None,
) -> _LoadedBody:
    """Fetch the redacted object and return its plaintext and version.

    Shared by the plain-window and ``find`` paths so the redaction gate lives in one place.
    Best-effort: a store failure yields a ``content_unavailable`` degrade without a version, so no
    link is given. ``drift=True`` marks a non-REDACTED head/fetched object (the
    caller maps it to ``configuration_error``). A ``gzip`` object is inflated so the body and
    all offsets describe the plaintext; a corrupt body degrades to ``decode_error``. Detection
    is strictly metadata-driven; the object key is never inspected. Inflation is bounded by
    construction (only the console-part path writes gzip, at <= 64 KiB plaintext per part), so a
    decompression bomb is out of the threat model.

    ``vmcore_version_id`` is the version that a vmcore was published with; only that one is read.

    Raises:
        CategorizedError: that recorded version is gone (:func:`vmcore_version_gone`).
    """

    async def read_io[T](operation: Callable[[], T]) -> T:
        if conn is None:
            return await asyncio.to_thread(operation)
        return await await_vmcore_io(conn, operation)

    try:
        store = store_factory()
    except CategorizedError:
        return _LoadedBody(None, None, {"content_unavailable": "store_error"}, False)
    try:
        head = await read_io(partial(store.head, key, version_id=vmcore_version_id))
        if head is None:
            if vmcore_version_id is not None:
                raise vmcore_version_gone()
            return _LoadedBody(None, None, {"content_unavailable": "store_error"}, False)
        # The redaction gate, enforced before a link is signed so it covers every size.
        if head.sensitivity is not Sensitivity.REDACTED:
            return _LoadedBody(None, None, None, True)
        if head.size_bytes > _MAX_WINDOWED_FETCH_BYTES:
            return _LoadedBody(
                None,
                head.size_bytes,
                {"size_bytes": head.size_bytes, "content_omitted": "artifact_too_large"},
                False,
                head.version_id,
            )
        fetched = await read_io(
            partial(store.get_artifact, key, head.etag, version_id=vmcore_version_id)
        )
    except CategorizedError as exc:
        if vmcore_version_id is not None and exc.category is ErrorCategory.STALE_HANDLE:
            raise vmcore_version_gone() from exc
        return _LoadedBody(None, None, {"content_unavailable": "store_error"}, False)
    if fetched.sensitivity is not Sensitivity.REDACTED:
        return _LoadedBody(None, None, None, True)
    if head.content_encoding == "gzip":
        try:
            body = gzip.decompress(fetched.data)
        except gzip.BadGzipFile, EOFError, zlib.error:
            return _LoadedBody(
                None, None, {"content_unavailable": "decode_error"}, False, head.version_id
            )
    else:
        body = fetched.data
    return _LoadedBody(body, len(body), None, False, head.version_id)


def _window_response_data(
    loaded: _LoadedBody, *, byte_offset: int, max_bytes: int, direction: JumpDirection
) -> dict[str, JsonValue]:
    """Build the plain windowed-read ``data`` (forward = today's behavior; backward = tail)."""
    if loaded.body is None:
        return loaded.degraded or {}
    body = loaded.body
    size_bytes = len(body)
    effective_max = _effective_max(max_bytes)
    if direction == "backward":
        end = resolve_anchor(size_bytes, direction="backward", byte_offset=byte_offset)
        window_start = max(0, end - effective_max)
        window = body[window_start:end]
        data: dict[str, JsonValue] = {
            "size_bytes": size_bytes,
            "content": window.decode("utf-8", errors="replace"),
            "content_truncated": window_start > 0,
        }
        if window_start > 0:
            data["next_offset"] = window_start
        return data
    byte_offset = max(byte_offset, 0)
    window = body[byte_offset : byte_offset + effective_max]
    next_offset = byte_offset + len(window)
    # Truncation requires forward progress so a paging caller never loops on a stuck cursor.
    truncated = len(window) > 0 and next_offset < size_bytes
    data = {
        "size_bytes": size_bytes,
        "content": window.decode("utf-8", errors="replace"),
        "content_truncated": truncated,
    }
    if truncated:
        data["next_offset"] = next_offset
    return data


def _find_response_data(
    loaded: _LoadedBody,
    *,
    terms: tuple[str, ...],
    direction: JumpDirection,
    byte_offset: int,
    max_bytes: int,
    artifact_id: str,
) -> dict[str, JsonValue] | ToolResponse:
    """Build the ``find`` ``data``, or reject an oversized artifact that cannot be searched."""
    if loaded.body is None:
        if loaded.too_large:
            return _config_error(
                artifact_id,
                data={"reason": "artifact_too_large", "size_bytes": loaded.size_bytes},
            )
        # Store outage: surface only the content_unavailable reason (like `artifacts.get`).
        # `match_found` is omitted because no search ran — emitting `match_found=false` would
        # read as "searched, no such signature" when the truth is "could not read the log".
        return loaded.degraded or {}
    hit = jump_find(
        loaded.body,
        terms=terms,
        direction=direction,
        byte_offset=byte_offset,
        max_bytes=_effective_max(max_bytes),
    )
    if hit is None:
        return {"size_bytes": len(loaded.body), "match_found": False}
    data: dict[str, JsonValue] = {
        "size_bytes": len(loaded.body),
        "match_found": True,
        "match_offset": hit.match_offset,
        "match_line": hit.match_line,
        "content": hit.content.decode("utf-8", errors="replace"),
    }
    if hit.next_offset is not None:
        data["next_offset"] = hit.next_offset
    return data
