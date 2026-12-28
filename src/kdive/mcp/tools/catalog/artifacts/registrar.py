"""The public `artifacts.*` MCP tool registrar."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT as _DEFAULT_LIST_LIMIT
from kdive.mcp.tools._common import MAX_LIST_LIMIT as _MAX_LIST_LIMIT
from kdive.mcp.tools.catalog.artifacts import raw_fetch as artifact_raw_fetch
from kdive.mcp.tools.catalog.artifacts import reads as artifact_reads
from kdive.mcp.tools.catalog.artifacts import uploads as artifact_uploads
from kdive.providers.core.resolver import ProviderResolver
from kdive.serialization import JsonValue


def _declaration_schema_extra(
    examples: Sequence[JsonValue], *, item_schema: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    """Advertise the upload-declaration ``item_schema`` + ``examples`` (ADR-0173).

    Merged into the ``artifacts`` array parameter's advertised JSON Schema so a black-box
    client can discover the declaration shape. Returns a fresh dict so pydantic/FastMCP
    never mutates the shared module constants. Advertisement only: the runtime parameter
    stays a permissive ``Mapping`` (``ArtifactDeclaration``), so a malformed declaration
    still reaches the ADR-0166 self-correcting validators rather than a boundary error. The
    item schema is per-owner (ADR-0439): the systems schema advertises the transport
    ``encoding``/``uncompressed_size`` its rootfs consumer strips, the run schema does not
    (runs rejects a non-identity encoding); ``examples`` carry each tool's accepted names.
    """
    return {
        "items": item_schema,
        "examples": list(examples),
    }


def register(app: FastMCP, pool: AsyncConnectionPool, *, resolver: ProviderResolver) -> None:
    """Register the `artifacts.*` tools on ``app``, bound to ``pool``."""
    _register_artifacts_list(app, pool)
    _register_artifacts_get(app, pool)
    _register_artifacts_fetch_raw(app, pool)
    _register_artifacts_create_run_upload(app, pool, resolver)
    _register_artifacts_create_investigation_upload(app, pool, resolver)


def _register_artifacts_list(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="artifacts.list",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def artifacts_list(
        system_id: Annotated[
            str, Field(description="The System whose redacted artifacts to list.")
        ],
        limit: Annotated[
            int,
            Field(
                description=(
                    f"Maximum rows returned (default {_DEFAULT_LIST_LIMIT}, capped at "
                    f"{_MAX_LIST_LIMIT})."
                )
            ),
        ] = _DEFAULT_LIST_LIMIT,
        cursor: Annotated[
            str | None,
            Field(description="Opaque continuation cursor from a prior page's data.next_cursor."),
        ] = None,
    ) -> ToolResponse:
        """List a System's redacted artifacts, newest-first. Requires viewer.

        This listing is **System-scoped**: it returns every redacted artifact owned by the System
        and so mixes all of the System's Runs and debug sessions. It is **keyset-paginated** and
        not naturally bounded — a System accrues a redacted artifact per boot/console rotation, so
        pass `limit` and page with `cursor`: when `data.truncated` is true, pass
        `data.next_cursor` back as `cursor` for the next (older) page. A cursor not minted by this
        tool is rejected with configuration_error `data.reason=invalid_cursor`, never a silent
        first page.

        Console artifacts use two naming conventions — `console-<run_id>-<id>` is the console
        text of one boot attempt of a Run (without `-<id>` if an older version saved it), and
        `console-part-<gen>-<index>-<id>` are the rotating post-readiness console parts (without
        `-<id>` for remote-libvirt, or if an older version saved them). Order parts by `<gen>`
        and `<index>`; `<id>` only names the attempt that saved them. Neither
        is correlated to a Run by this listing. To get the console artifacts
        for a specific Run, prefer `runs.get`: `refs.latest_console` jumps straight to the newest
        console artifact, and `include_console_artifacts=true` returns the full Run-scoped console
        manifest under `data.console_artifacts`.
        """
        return await artifact_reads.artifacts_list(
            pool,
            current_context(),
            artifact_reads.ArtifactsListRequest(
                system_id=system_id,
                limit=limit,
                cursor=cursor,
            ),
        )


def _register_artifacts_get(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="artifacts.get",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def artifacts_get(
        request: Annotated[
            artifact_reads.ArtifactsGetRequest,
            Field(description="Artifact id plus literal search and byte-window paging options."),
        ],
    ) -> ToolResponse:
        """Fetch a byte window of one redacted artifact, or jump to a literal match in it.
        Arguments are nested under `request` — on this surface, the only read that is; both
        `artifacts.list` and `artifacts.fetch_raw` take flat parameters.

        Returns the object ref plus a byte window of the redacted bytes inline in
        `data.content` (`[byte_offset, byte_offset + max_bytes)`, capped at a hard token-safe
        ceiling and KDIVE_ARTIFACT_INLINE_MAX_BYTES); `data.content_truncated` and
        `data.next_offset` page the rest, in `direction` (forward from the start, or backward
        from the tail).

        Pass `find` to jump to the nearest literal match instead of reading a fixed window: the
        response then carries `data.match_found` plus, on a hit, `data.match_offset`/
        `data.match_line` and the surrounding `data.content`. When present, `data.next_offset`
        continues beyond the matched line in `direction`. Stop when `data.match_found` is false
        or `data.next_offset` is absent, including on a successful hit. Use it to locate a crash
        signature in a large console log without paging the whole file.

        An artifact above the fetch ceiling sets `content_omitted` and carries a signed
        `refs.download_uri` instead. For any other artifact, set `download_link=true` to get that
        link next to the content. It is valid until `data.download_expires_at`, names one version of
        the object, keeps the object until then, and is audited. When the artifact is already
        being removed, `data.download_unavailable=being_removed` stands in place of the link. A
        `find` over an artifact above the ceiling returns configuration_error with
        `data.reason=artifact_too_large`, not an empty match. `data.content_unavailable` means that
        the content could not be read; after a store error there is no link either. Requires viewer;
        sensitive ids are not-found.

        Vmcore reads return data.vmcore_retention with server_time, policy_enabled, eligible_at,
        protected_until, retired_at and protection_reason. Timestamps are absolute UTC on the
        PostgreSQL reference clock, per Run raw/redacted pair. eligible_at is earliest possible
        reclamation, not a cleanup completion deadline; open Investigations remain protected.
        A retired authorized Run returns not_found with reason vmcore_retired; use runs.get.
        Only the object version recorded at capture is read. If it is gone, the call returns
        stale_handle with reason vmcore_version_gone; no other version is read in its place.
        Original retired bytes cannot be restored by recapture. Reads remain protected while
        their database session holds the Run lock; session loss returns infrastructure_failure
        and requires retrying the read.

        For a vmcore URL, data.download_expires_at is the issued URL's absolute validity deadline,
        with server_time as reference. The per-request TTL is seconds; the service protects the
        evidence through the signed validity interval. This does not guarantee that an external
        transfer finishes after expiration. Request a new URL through this same tool while evidence
        remains available; after retirement use runs.get.
        """
        return await artifact_reads.artifacts_get(
            pool,
            current_context(),
            request=request,
        )


def _register_artifacts_fetch_raw(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="artifacts.fetch_raw",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def artifacts_fetch_raw(
        run_id: Annotated[str, Field(description="The Run whose raw asset to fetch.")],
        asset: Annotated[
            artifact_raw_fetch.RawAsset,
            Field(description="Which raw asset to fetch: vmcore, vmlinux, or pcap."),
        ],
        artifact_id: Annotated[
            str | None,
            Field(
                description=(
                    "Select a specific pcap by id (from the capture job's refs.result); only "
                    "meaningful when asset='pcap'. Omit to fetch the newest pcap."
                )
            ),
        ] = None,
    ) -> ToolResponse:
        """Mint a presigned download URL for a Run's raw vmcore, vmlinux, or pcap. Requires
        contributor.

        Returns the URL under `refs.download_uri` with `data.asset`/`data.size_bytes`; never
        inline bytes (these are large binaries). The asset stays sensitive — egress is gated by
        project membership + contributor on the asset's owning project, not by redaction. A Run may
        own several pcaps (one per capture job); pass `artifact_id` to pick one, or omit it for the
        newest. The link names one version of the object. A vmlinux or pcap link is audited and
        keeps its object until `data.download_expires_at`; if the object is already being removed,
        the call returns not_found with reason `being_removed`.

        Vmcore reads return data.vmcore_retention with server_time, policy_enabled, eligible_at,
        protected_until, retired_at and protection_reason. Timestamps are absolute UTC on the
        PostgreSQL reference clock, per Run raw/redacted pair. eligible_at is earliest possible
        reclamation, not a cleanup completion deadline; open Investigations remain protected.
        A retired authorized Run returns not_found with reason vmcore_retired; use runs.get.
        Only the object version recorded at capture is read. If it is gone, the call returns
        stale_handle with reason vmcore_version_gone; no other version is read in its place.
        Original retired bytes cannot be restored by recapture. Reads remain protected while
        their database session holds the Run lock; session loss returns infrastructure_failure
        and requires retrying the read.

        For a vmcore URL, data.download_expires_at is the issued URL's absolute validity deadline,
        with server_time as reference. The per-request TTL is seconds; the service protects the
        evidence through the signed validity interval. This does not guarantee that an external
        transfer finishes after expiration. Request a new URL through this same tool while evidence
        remains available; after retirement use runs.get.
        """
        return await artifact_raw_fetch.fetch_raw(
            pool, current_context(), run_id=run_id, asset=asset, artifact_id=artifact_id
        )


def _register_artifacts_create_run_upload(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="artifacts.create_run_upload",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def artifacts_create_run_upload(
        run_id: Annotated[str, Field(description="The external-build Run id.")],
        artifacts: Annotated[
            list[artifact_uploads.ArtifactDeclaration],
            Field(
                description="Declared build artifacts: [{name, sha256 (base64), size_bytes}].",
                json_schema_extra=_declaration_schema_extra(
                    artifact_uploads.RUN_DECLARATION_EXAMPLES,
                    item_schema=artifact_uploads.UPLOAD_DECLARATION_ITEM_SCHEMA,
                ),
            ),
        ],
    ) -> ToolResponse:
        """Mint presigned PUTs for an external Run's build artifacts.

        Each upload item returns `refs.upload_url` plus `data.required_headers`; the client
        must send exactly those headers on the PUT and nothing else — an HTTP client that
        injects its own header (e.g. a default `Content-Type`) invalidates the signature and
        the PUT fails with `403 SignatureDoesNotMatch`. Do not fall back to a direct
        `put_object`: it stores the object without the signed `x-amz-checksum-sha256`, which
        `runs.complete_build` then rejects for having no stored checksum. `data.upload_hint`
        restates both footguns. Each call replaces the Run upload manifest, so corrections must
        redeclare every artifact that should remain part of the build.

        Deadlines: start each PUT before that item's `data.expires_at` (an ISO-8601 UTC
        instant); a transfer already in flight is not interrupted at expiry. `data.server_time`
        is the reference clock — compute remaining time as a deadline minus `server_time`, not
        from a wall clock you do not have. `data.expires_at` (the presigned-URL window) can be
        earlier than `data.manifest_deadline`, which is when the reaper reclaims the whole
        upload if it is not finalized. If a window lapses, re-call this tool to reset the
        deadline (`manifest_mode: "replace"`); see `data.on_expiry`. `chunks` are only for a
        single object larger than the 5 GiB single-PUT size limit, not a way to beat the clock.

        Build artifacts are uploaded as-is: a transport `encoding` (gzip) is not accepted on this
        lane and is rejected at declaration — it is a rootfs-only surface. See
        `artifacts.create_investigation_upload`.

        Read-back: uploaded build artifacts are not returned by `artifacts.list` (that lists a
        System's redacted artifacts). To confirm what the Run holds after `runs.complete_build`,
        read the Run with `runs.get`. Completion publishes one Investigation-owned immutable build
        and returns `data.build_ref`; pass that handle to `runs.create` for compatible Runs in the
        same Investigation instead of uploading the same build again.
        """
        return await artifact_uploads.create_run_upload(
            pool,
            current_context(),
            run_id=run_id,
            artifacts=artifacts,
            resolver=resolver,
        )


def _register_artifacts_create_investigation_upload(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="artifacts.create_investigation_upload",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def artifacts_create_investigation_upload(
        investigation_id: Annotated[
            str, Field(description="The OPEN or ACTIVE Investigation id to upload a rootfs for.")
        ],
        artifacts: Annotated[
            list[artifact_uploads.ArtifactDeclaration],
            Field(
                description=(
                    "Declared rootfs artifact: [{name, sha256 (base64), size_bytes}]. Single PUT "
                    "only (no chunks). To upload a qcow2 larger than the 5 GiB single-PUT limit, "
                    "gzip it and add encoding='gzip' + uncompressed_size (canonical qcow2 size)."
                ),
                json_schema_extra=_declaration_schema_extra(
                    artifact_uploads.SYSTEM_DECLARATION_EXAMPLES,
                    item_schema=artifact_uploads.SYSTEM_UPLOAD_DECLARATION_ITEM_SCHEMA,
                ),
            ),
        ],
    ) -> ToolResponse:
        """Mint a presigned PUT for an Investigation's uploaded rootfs. Requires contributor on
        the Investigation's project.

        The rootfs is owned by the Investigation and reusable across every System bound to it: one
        upload, referenced by content checksum, provisions many Systems and is fetched to the host
        at most once. Finalize with `investigations.complete_rootfs_upload`, which returns the
        `checksum_sha256` handle you put in each System's `{kind: "upload"}` rootfs profile.

        The upload item returns `refs.upload_url` plus `data.required_headers`; the client must
        send exactly those headers on the PUT and nothing else — an HTTP client that injects its
        own header (e.g. a default `Content-Type`) invalidates the signature and the PUT fails
        with `403 SignatureDoesNotMatch`. The presigned PUT also binds the object's
        `x-amz-checksum-sha256`; a direct `put_object` that skips it stores the bytes without
        that integrity check, so upload through the signed URL. `data.upload_hint` restates the
        header footgun.

        Deadlines: start each PUT before that item's `data.expires_at` (an ISO-8601 UTC
        instant); a transfer already in flight is not interrupted at expiry. `data.server_time`
        is the reference clock — compute remaining time as a deadline minus `server_time`, not
        from a wall clock you do not have. `data.expires_at` (the presigned-URL window) can be
        earlier than `data.manifest_deadline`, which is when the reaper reclaims the whole
        upload if it is not finalized. If a window lapses, re-call this tool to reset the
        deadline (`manifest_mode: "replace"`); see `data.on_expiry`. Re-minting resets the deadline
        but is not a way to beat the clock, and neither is chunking — the rootfs must be a single
        PUT (gzip a large qcow2 instead; see below).

        Large rootfs (transport encoding): the rootfs must be a single PUT — chunked upload is
        rejected. To upload a qcow2 whose size exceeds the 5 GiB single-PUT limit, gzip it and
        declare `encoding: "gzip"` with `uncompressed_size` set to the canonical (decompressed)
        qcow2 size in bytes. kdive strips the gzip on download, streaming and bomb-bounded, then
        verifies the qcow2 magic before it backs the guest. Constraints: gzip is the only encoding;
        `uncompressed_size` is required with it and is bounded by the 50 GiB canonical-object cap;
        encoding cannot be combined with chunks; `sha256`/`size_bytes` describe the uploaded
        (compressed) bytes. Omit `encoding` to upload a qcow2 directly.
        """
        return await artifact_uploads.create_investigation_upload(
            pool,
            current_context(),
            investigation_id=investigation_id,
            artifacts=artifacts,
            resolver=resolver,
        )
