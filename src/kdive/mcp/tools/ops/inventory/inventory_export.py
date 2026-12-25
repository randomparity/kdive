"""Full inventory export and writeback MCP tool."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import TYPE_CHECKING, Annotated

from fastmcp import FastMCP
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

import kdive.config as config
from kdive.config.core_settings import INVENTORY_WRITEBACK, MAX_INVENTORY_EXPORT_BYTES
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.inventory.serialize import read_inventory_snapshot, serialize_inventory
from kdive.inventory.writeback import (
    MountedFileWriteback,
    WritebackTarget,
    assert_persistable,
    resolve_writeback_target,
)
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.platform_auth import actor_for, audit_platform_denial, held_platform_roles
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.security import audit
from kdive.security.authz.rbac import AuthorizationError, PlatformRole, require_platform_role
from kdive.serialization import JsonValue

if TYPE_CHECKING:
    from collections.abc import Callable

    from kdive.security.authz.context import RequestContext

_EXPORT_SYSTEMS_OBJECT_ID = "systems_toml_export"
_EXPORT_SYSTEMS_TOOL = "ops.export_systems_toml"
_EXPORT_SYSTEMS_SCOPE = "all-inventory"
_WRITEBACK_SYSTEMS_SCOPE = "all-inventory-writeback"

# How long the write thread waits for the event loop to save one audit entry. It exceeds the
# connection pool's own 30-second wait. A loop that has stopped cannot hold the thread for longer.
_AUDIT_TIMEOUT_SECONDS = 60.0

_log = logging.getLogger(__name__)


async def export_systems_toml(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    persist: bool = False,
    document: str | None = None,
    resolve_target: Callable[[], WritebackTarget | None] = resolve_writeback_target,
) -> ToolResponse:
    """Serialize live inventory to ``systems.toml``, optionally persisting it.

    ``persist=True`` requires configured writeback and refuses unresolved placeholders before any
    write.
    """
    with bind_context(principal=ctx.principal):
        try:
            require_platform_role(ctx, PlatformRole.PLATFORM_OPERATOR)
        except AuthorizationError:
            await audit_platform_denial(
                pool, ctx, tool=_EXPORT_SYSTEMS_TOOL, scope=_EXPORT_SYSTEMS_SCOPE
            )
            return _denied(_EXPORT_SYSTEMS_OBJECT_ID)
        if document is not None and not persist:
            return _export_config_error(
                "a document was supplied without persist=true; nothing would store it"
            )
        async with pool.connection() as conn:
            snapshot = await read_inventory_snapshot(conn)
            toml = serialize_inventory(snapshot)
            if not persist:
                await _audit_inventory_read(conn, ctx)
                return _export_ok(toml)
            target = resolve_target()
            if not isinstance(target, MountedFileWriteback):
                return await _persist_export(conn, ctx, toml, document, target)
        return await _persist_file_export(pool, ctx, toml, document, target)


async def _persist_export(
    conn: AsyncConnection,
    ctx: RequestContext,
    toml: str,
    document: str | None,
    target: WritebackTarget | None,
) -> ToolResponse:
    """Validate, write, and audit a ``persist=True`` export; return the outcome envelope."""
    to_write = document if document is not None else toml
    if target is None:
        return _export_config_error(
            f"writeback is disabled; set {INVENTORY_WRITEBACK.name} to one of "
            f"configmap/file to persist (off by default)"
        )
    try:
        _bound_document(to_write)
        assert_persistable(to_write)
        await target.write(to_write)
    except CategorizedError as exc:
        await _audit_inventory_write(conn, ctx, target.target_kind, outcome="failed")
        return ToolResponse.failure_from_error(
            _EXPORT_SYSTEMS_OBJECT_ID, exc, suggested_next_actions=[_EXPORT_SYSTEMS_TOOL]
        )
    await _audit_inventory_write(conn, ctx, target.target_kind, outcome="applied")
    return _export_ok(toml, persisted=True, target=target.target_kind)


async def _persist_file_export(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    toml: str,
    document: str | None,
    target: MountedFileWriteback,
) -> ToolResponse:
    """Write the inventory file under its lock, with an audit entry before and after (#3982)."""
    to_write = document if document is not None else toml
    recorder = _FileWriteAudit(pool, ctx, to_write)
    try:
        _bound_document(to_write)
        assert_persistable(to_write)
        await target.write(to_write, recorder=recorder)
    except CategorizedError as exc:
        if not recorder.started:
            async with pool.connection() as conn:
                await _audit_inventory_write(conn, ctx, target.target_kind, outcome="failed")
        return ToolResponse.failure_from_error(
            _EXPORT_SYSTEMS_OBJECT_ID, exc, suggested_next_actions=[_EXPORT_SYSTEMS_TOOL]
        )
    return _export_ok(toml, persisted=True, target=target.target_kind)


class _FileWriteAudit:
    """Save an audit entry before a file write and its outcome after, from the write thread.

    The entries are saved on the event loop that created this object, not in the request's task, so
    canceling the request does not lose the outcome.
    """

    def __init__(self, pool: AsyncConnectionPool, ctx: RequestContext, text: str) -> None:
        self.started = False
        self._pool = pool
        self._ctx = ctx
        self._digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self._loop = asyncio.get_running_loop()

    def __enter__(self) -> None:
        self.started = True
        try:
            self._save("attempted")
        except Exception as exc:
            _log.exception("could not save the attempt to export sha256:%s", self._digest)
            raise CategorizedError(
                "the audit entry for this export could not be saved; nothing was written",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            ) from exc

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> None:
        outcome = "applied" if exc_type is None else "failed"
        try:
            self._save(outcome)
        except Exception as exc:
            # A canceled request has no caller left, so the log may be the only report.
            _log.exception(
                "could not save the %s outcome of the inventory file export sha256:%s",
                outcome,
                self._digest,
            )
            if exc_type is None:
                raise CategorizedError(
                    f"the inventory file was replaced (sha256 {self._digest}), but its audit "
                    f"outcome could not be saved",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                ) from exc

    def _save(self, outcome: str) -> None:
        future = asyncio.run_coroutine_threadsafe(self._commit(outcome), self._loop)
        try:
            future.result(timeout=_AUDIT_TIMEOUT_SECONDS)
        finally:
            future.cancel()

    async def _commit(self, outcome: str) -> None:
        async with self._pool.connection() as conn:
            await _audit_inventory_write(
                conn,
                self._ctx,
                MountedFileWriteback.target_kind,
                outcome=outcome,
                scope=f"{_WRITEBACK_SYSTEMS_SCOPE}:{outcome}:sha256:{self._digest}",
            )


def _bound_document(text: str) -> None:
    """Reject a document past the inventory file size cap."""
    cap = int(config.require(MAX_INVENTORY_EXPORT_BYTES))
    size = len(text.encode("utf-8"))
    if size > cap:
        raise CategorizedError(
            f"document is {size} bytes, over the {MAX_INVENTORY_EXPORT_BYTES.name} cap "
            f"({cap} bytes)",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"variable": MAX_INVENTORY_EXPORT_BYTES.name, "size": size, "cap": cap},
        )


def _export_ok(toml: str, *, persisted: bool = False, target: str | None = None) -> ToolResponse:
    data: dict[str, JsonValue] = {"toml": toml}
    if persisted:
        data["persisted"] = True
        data["target"] = target
    return ToolResponse.success(
        _EXPORT_SYSTEMS_OBJECT_ID,
        "ok",
        suggested_next_actions=[_EXPORT_SYSTEMS_TOOL],
        data=data,
    )


def _export_config_error(message: str) -> ToolResponse:
    return ToolResponse.failure(
        _EXPORT_SYSTEMS_OBJECT_ID,
        ErrorCategory.CONFIGURATION_ERROR,
        detail=message,
        suggested_next_actions=[_EXPORT_SYSTEMS_TOOL],
    )


async def _audit_inventory_read(conn: AsyncConnection, ctx: RequestContext) -> None:
    """Audit the full-inventory export read to ``platform_audit_log``."""
    async with conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=_EXPORT_SYSTEMS_TOOL,
                scope=_EXPORT_SYSTEMS_SCOPE,
                args={"tool": _EXPORT_SYSTEMS_TOOL},
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


async def _audit_inventory_write(
    conn: AsyncConnection,
    ctx: RequestContext,
    target: str,
    *,
    outcome: str,
    scope: str = _WRITEBACK_SYSTEMS_SCOPE,
) -> None:
    """Audit a writeback attempt or its outcome to ``platform_audit_log``."""
    async with conn.transaction():
        await audit.record_platform(
            conn,
            principal=ctx.principal,
            agent_session=ctx.agent_session,
            event=audit.PlatformAuditEvent(
                tool=_EXPORT_SYSTEMS_TOOL,
                scope=scope,
                args={
                    "tool": _EXPORT_SYSTEMS_TOOL,
                    "persist": True,
                    "target": target,
                    "outcome": outcome,
                },
                platform_role=held_platform_roles(ctx),
                actor=actor_for(ctx),
            ),
        )


def _denied(object_id: str) -> ToolResponse:
    """The ``inventory.export_systems`` denial envelope; its gate is ``platform_operator``."""
    return ToolResponse.denied(object_id, missing_roles=[PlatformRole.PLATFORM_OPERATOR])


def register(app: FastMCP, pool: AsyncConnectionPool) -> None:
    """Register the full-inventory export tool on ``app``, bound to ``pool``."""

    @app.tool(
        name=_EXPORT_SYSTEMS_TOOL,
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def ops_export_systems_toml(
        persist: Annotated[
            bool,
            Field(
                description=(
                    "When true, also persist the inventory to the configured writeback target "
                    "(KDIVE_INVENTORY_WRITEBACK; off by default). A skeleton export is refused. "
                    "For a file target, a request is refused with conflict, and writes nothing, "
                    "while another export writes the file; send it again when that one ends."
                )
            ),
        ] = False,
        document: Annotated[
            str | None,
            Field(
                description=(
                    "A completed systems.toml to persist verbatim instead of the live "
                    "serialization; required for a fleet with remote_libvirt hosts whose export "
                    "is a skeleton, and to keep a local_libvirt guest_egress, authority_instance "
                    "or relocated_authority_instance, which the export omits. Requires "
                    "persist=true."
                )
            ),
        ] = None,
    ) -> ToolResponse:
        """Export the live inventory; optionally persist it to the writeback target. Operator."""
        return await export_systems_toml(
            pool, current_context(), persist=persist, document=document
        )
