"""FastMCP registration for debug session and debug-op tools."""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.domain.capacity.state import DebugSessionState
from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT as _DEFAULT_LIST_LIMIT
from kdive.mcp.tools._common import MAX_LIST_LIMIT as _MAX_LIST_LIMIT
from kdive.mcp.tools.debug.operations.runtime import DebugRuntimeResolver, with_halt_bounds
from kdive.mcp.tools.debug.sessions.lifecycle import (
    _GDBSTUB,
    DebugSessionHandlers,
)
from kdive.mcp.tools.debug.sessions.read import SessionsListRequest as _SessionsListRequest
from kdive.mcp.tools.debug.sessions.read import get_session as _get_session
from kdive.mcp.tools.debug.sessions.read import list_sessions as _list_sessions
from kdive.observability.debug_session_telemetry import DebugSessionTelemetry
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.secrets.secret_registry import SecretRegistry


class _DebugSessionsListPayload(ToolPayload):
    """Public payload for ``debug.list_sessions`` filters."""

    run_id: str | None = Field(default=None, description="Only sessions for this Run id.")
    system_id: str | None = Field(default=None, description="Only sessions on this System id.")
    project: str | None = Field(
        default=None,
        description="Only sessions in this project (within your membership).",
    )
    state: DebugSessionState | None = Field(
        default=None,
        description="Only sessions in this lifecycle state.",
    )
    limit: int = Field(
        default=_DEFAULT_LIST_LIMIT,
        description=f"Maximum rows returned (capped at {_MAX_LIST_LIMIT}).",
    )
    cursor: str | None = Field(
        default=None, description="Opaque continuation cursor from a prior page's next_cursor."
    )


def register(
    app: FastMCP,
    pool: AsyncConnectionPool,
    *,
    resolver: ProviderResolver,
    runtime: DebugRuntimeResolver,
    secret_registry: SecretRegistry,
    telemetry: DebugSessionTelemetry | None = None,
) -> None:
    """Register the ``debug.*`` tools on ``app``, bound to ``pool``."""
    from kdive.mcp.tools.debug.operations.registrar import register as register_debug_ops

    handlers = DebugSessionHandlers.from_resolver(
        resolver,
        runtime_resolver=runtime,
        secret_registry=secret_registry,
        telemetry=telemetry,
    )

    @app.tool(
        name="debug.start_session",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def debug_start_session(
        run_id: Annotated[str, Field(description="The booted Run to attach a debug session to.")],
        transport: Annotated[
            str,
            Field(description="Transport kind: `gdbstub` (default) or `drgn-live`."),
        ] = _GDBSTUB,
    ) -> ToolResponse:
        """Reserve a single-attach transport and insert a live DebugSession. Requires contributor.

        For local/remote libvirt `gdbstub`, this resolves and validates the endpoint without
        connecting to the debugger. A live session does not guarantee current reachability.
        The first actual GDB operation attaches, validates the protocol, and may halt the guest;
        an unreachable or invalid target is reported then as a categorized attach failure.

        Refused after a reprovision or an install of another Run, because the guest may no longer
        run the kernel that this Run booted; `data.reason` and the next action say what to do.
        After a debugger call with an unknown result, or if the server was lost while gdb was
        attached, it is refused with `debugger_result_unknown`.
        A `gdbstub` session is refused on remote libvirt (`provider_change_not_recoverable`) and if
        the server does not run as a systemd service (`service_run_missing`).

        A `gdbstub` session on a System whose guest architecture differs from the worker host's
        (e.g. a ppc64le guest on an x86_64 host) needs a multiarch-capable gdb on the worker; a
        later debug op failing with `missing_dependency` naming `gdb-multiarch` means installing
        it (or a multiarch gdb build) — the `multiarch_gdb` doctor check reports this ahead of time.

        A run that declared an `expected_boot_failure` is attachable over `gdbstub` when its boot
        probed the provisioned stub and found it answering — `runs.get` reports that as `gdbstub`
        in `available_capture` rather than in `inert_capture`. Check that field before attaching:
        the probe runs only on a boot that failed readiness with a kernel panic, so a run
        downgraded to an expected crash after reaching readiness is never probed and the attach
        is refused. `drgn-live` is never admitted against a crashed guest, which has no running
        sshd.

        0.6.0 switches the `drgn-live` transport off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        return await handlers.start_session(
            pool, current_context(), run_id=run_id, transport=transport
        )

    @app.tool(
        name="debug.end_session",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    @with_halt_bounds
    async def debug_end_session(
        session_id: Annotated[str, Field(description="The DebugSession to detach and close.")],
    ) -> ToolResponse:
        """Detach the session and clean up its local GDB process/symbol files. Contributor.

        If gdb was attached, it removes its breakpoints and watchpoints and lets the guest run, also
        a guest that it had halted. The guest of a paused System stays halted. A running guest is
        halted for a moment first, which can take up to {halt_s} seconds. data.guest_execution
        says how the guest was left: 'running', 'halted' or 'unknown'. It is 'unknown' if gdb did
        not answer now or earlier, or if the guest was powered off, installed, booted or
        replaced, or was already in an unknown state.

        infrastructure_failure with reason=debug_cleanup_pending means the durable session may
        already be detached but local cleanup is incomplete. Retry debug.end_session after the
        host failure clears; debug.get_session reports durable state. Background cleanup retries
        every 30 monotonic seconds after a completed owner sweep; DB failures/active operations
        can defer cleanup, so this is not a completion deadline. Abrupt owner death has no
        automatic orphan-recovery guarantee.
        """
        return await handlers.end_session(pool, current_context(), session_id)

    @app.tool(
        name="debug.get_session",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def debug_get_session(
        session_id: Annotated[str, Field(description="The DebugSession to inspect.")],
    ) -> ToolResponse:
        """Return one visible debug session for recovery. Requires viewer."""
        return await _get_session(pool, current_context(), session_id)

    @app.tool(
        name="debug.list_sessions",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def debug_list_sessions(
        request: Annotated[
            _DebugSessionsListPayload | None,
            Field(description="Debug session list filters."),
        ] = None,
    ) -> ToolResponse:
        """List the caller's debug sessions, filterable by run/system/project/state. Viewer."""
        payload = request or _DebugSessionsListPayload()
        list_request = _SessionsListRequest(
            run_id=payload.run_id,
            system_id=payload.system_id,
            project=payload.project,
            state=payload.state,
            limit=payload.limit,
            cursor=payload.cursor,
        )
        return await _list_sessions(pool, current_context(), list_request)

    register_debug_ops(app, pool, runtime)
