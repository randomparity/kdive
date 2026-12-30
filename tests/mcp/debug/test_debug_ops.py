"""debug.* gdb-MI tool tests — handlers driven with a real seeded session + a fake attach seam.

The direct-runtime Debug-plane helper plus the op factories are the unit of testing: a `live`
`DebugSession` is seeded in the migrated DB, and a fake `AttachSeam` returns a `GdbMiAttachment`
over a scripted fake `MiController`, so the gate, lock, attach-once behavior, envelopes, §5a
`data["code"]` discriminators, and `end_session` reap are exercised without gdb or a socket.
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastmcp import Client, FastMCP
from psycopg_pool import AsyncConnectionPool

import kdive.mcp.tools.debug.operations.breakpoints as ops_breakpoints
import kdive.mcp.tools.debug.operations.execution as ops_execution
import kdive.mcp.tools.debug.operations.memory as ops_memory
import kdive.mcp.tools.debug.operations.modules as ops_modules
import kdive.mcp.tools.debug.operations.registrar as debug_ops_registrar
import kdive.mcp.tools.debug.operations.runtime as debug_runtime
import kdive.mcp.tools.debug.operations.stack as ops_stack
import kdive.mcp.tools.debug.operations.threads as ops_threads
import kdive.mcp.tools.debug.operations.watchpoints as ops_watchpoints
from kdive.domain.capacity.state import DebugSessionState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.auth import RequestContext
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import (
    DebugEngineRuntime,
    run_engine_op_with_runtime,
)
from kdive.mcp.tools.debug.sessions import lifecycle as debug_tools
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import DebugCapabilities, ProviderRuntime
from kdive.providers.ports.debug import DebuggerStalled, GdbMiAttachFailure, GdbMiAttachment
from kdive.providers.shared.debug_common.gdbmi.core.engine import GdbMiEngine
from kdive.providers.shared.debug_common.gdbmi.core.mi_controller import timeout_error
from kdive.security import audit
from kdive.security.authz.rbac import AuthorizationError, Role
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.mcp.debug.session_support import (
    PROFILE_POLICY,
    fixed_runtimes,
    idle_changes,
    live_profile,
    recorded_server,
    request_context,
    seed_live_session,
    unrecorded_runtime,
)
from tests.mcp.debug.session_support import (
    pool as open_pool,
)
from tests.mcp.systems_support import provider_resolver
from tests.support.effects import hold_system, release_hold


class _FakeMiController:
    def __init__(self, responses: dict[str, list[dict[str, object]]] | None = None) -> None:
        self._responses = responses or {}
        self.written: list[str] = []
        self.exited = False

    def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
        del timeout_sec
        self.written.append(command)
        return self._responses.get(
            command, [{"type": "result", "message": "done", "payload": None}]
        )

    def read(self, *, timeout_sec: float) -> list[dict[str, object]]:
        del timeout_sec
        return []

    def get_gdb_response(
        self, *, timeout_sec: float, raise_error_on_timeout: bool = True
    ) -> list[dict[str, object]]:
        del timeout_sec, raise_error_on_timeout
        return []

    def kill(self) -> None:
        self.exited = True


class _CountingAttach:
    """A fake `AttachSeam` that records how many times it spawns an engine."""

    def __init__(self, controller: _FakeMiController | None = None) -> None:
        self.controller = controller or _FakeMiController()
        self.calls = 0

    def __call__(
        self, *, host: str, port: int, run_id: str, transcript_path: Path
    ) -> GdbMiAttachment:
        del host, port, run_id
        self.calls += 1
        return GdbMiAttachment(
            controller=self.controller,
            rsp_host="127.0.0.1",
            rsp_port=1234,
            transcript_path=transcript_path,
        )


def _raising_attach(*, host: str, port: int, run_id: str, transcript_path: Path) -> GdbMiAttachment:
    del host, port, transcript_path
    from kdive.domain.errors import CategorizedError, ErrorCategory

    raise CategorizedError(
        "no live host", category=ErrorCategory.MISSING_DEPENDENCY, details={"run_id": run_id}
    )


def _runtime(attach: Any) -> DebugEngineRuntime:
    return unrecorded_runtime(
        engine=GdbMiEngine(), attach=attach, transcript_dir=Path(tempfile.mkdtemp())
    )


async def _recorded_runtime(
    pool: AsyncConnectionPool, attach: _CountingAttach, *, attached: str | None = None
) -> DebugEngineRuntime:
    """Return the runtime of a server that records changes, with gdb ``attached`` to a session."""
    resolver, owner = await recorded_server(pool, engine=GdbMiEngine(), attach_seam=attach)
    kind = ResourceKind.FAULT_INJECT
    runtime = owner.runtime_for_binding(ProviderBinding(kind=kind, runtime=resolver.resolve(kind)))
    assert isinstance(runtime, DebugEngineRuntime)
    if attached is not None:
        gdb = GdbMiAttachment(attach.controller, "127.0.0.1", 1, runtime._transcript_dir / "t")
        runtime._registry.register(attached, gdb)
    return runtime


def _session_handlers(runtime: DebugEngineRuntime) -> debug_tools.DebugSessionHandlers:
    return debug_tools.DebugSessionHandlers.from_resolver(
        provider_resolver(connector=_FakeConnector(), profile_policy=PROFILE_POLICY),
        runtime_resolver=fixed_runtimes(runtime),
        secret_registry=SecretRegistry(),
    )


_OP_FACTORIES: dict[str, Any] = {
    "set_breakpoint": ops_breakpoints._set_breakpoint_op,
    "clear_breakpoint": ops_breakpoints._clear_breakpoint_op,
    "list_breakpoints": ops_breakpoints._list_breakpoints_op,
    "read_memory": ops_memory._read_memory_op,
    "read_registers": ops_memory._read_registers_op,
    "resolve_symbol": ops_memory._resolve_symbol_op,
    "continue": ops_execution._continue_op,
    "interrupt": ops_execution._interrupt_op,
    "advance": ops_execution._advance_op,
    "backtrace": ops_stack._backtrace_op,
    "read_frame": ops_stack._read_frame_op,
    "list_threads": ops_threads._list_threads_op,
    "select_thread": ops_threads._select_thread_op,
    "disassemble": ops_stack._disassemble_op,
    "set_watchpoint": ops_watchpoints._set_watchpoint_op,
    "list_watchpoints": ops_watchpoints._list_watchpoints_op,
    "clear_watchpoint": ops_watchpoints._clear_watchpoint_op,
    "list_modules": ops_modules._list_modules_op,
    "load_module_symbols": ops_modules._load_module_symbols_op,
}


def _op_for(op: str, runtime: DebugEngineRuntime, session_id: str, **kwargs: Any) -> Any:
    del runtime
    return _OP_FACTORIES[op](session_id, **kwargs)


# --- happy paths ---------------------------------------------------------------------------


def test_set_breakpoint_returns_set(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-break-insert panic": [
                        {"type": "result", "message": "done", "payload": {"bkpt": {"number": "1"}}}
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("set_breakpoint", runtime, session_id, location="panic"),
                audit=debug_runtime._op_audit("debug.set_breakpoint"),
            )
        assert resp.status == "set"
        assert resp.data["number"] == "1"
        assert "debug.continue" in resp.suggested_next_actions

    asyncio.run(_run())


async def _audit_rows(pool: AsyncConnectionPool, object_id: str) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT principal, tool, object_kind, object_id::text, project, transition "
            "FROM audit_log WHERE object_id = %s ORDER BY ts DESC",
            (object_id,),
        )
        return await cur.fetchall()


def test_op_audit_descriptor_covers_only_mutating_and_sensitive_ops() -> None:
    # The audited set is the state-mutating engine ops + the sensitive raw-memory read. Pinning
    # the exact set catches drift: an added privileged op is unaudited until listed, and a bounded
    # read wrongly added here would start emitting per-op rows.
    assert {
        "debug.read_memory",
        "debug.set_breakpoint",
        "debug.clear_breakpoint",
        "debug.set_watchpoint",
        "debug.clear_watchpoint",
        "debug.continue",
        "debug.interrupt",
        "debug.advance",
        "debug.load_module_symbols",
        "debug.select_thread",
    } == debug_runtime._AUDITED_OPS
    assert debug_runtime._op_audit("debug.read_memory", address="0x1", byte_count=4) == (
        debug_runtime._OpAudit(
            tool="debug.read_memory",
            transition="read_memory",
            args={"address": "0x1", "byte_count": 4},
        )
    )
    for bounded in ("debug.backtrace", "debug.read_registers", "debug.resolve_symbol"):
        assert debug_runtime._op_audit(bounded) is None


def test_op_audit_transition_override_keeps_one_transition_per_operation() -> None:
    # `debug.advance` folds four operations behind one tool name. Without the override the
    # derived transition would be a flat `advance` for all four, so the audit trail would no
    # longer say which one ran.
    transitions = {
        mode: debug_runtime._op_audit(
            "debug.advance", f"advance:{mode}", mode=mode, timeout_sec=1.0
        )
        for mode in ("into", "over", "instruction", "out")
    }
    assert {t.transition for t in transitions.values() if t is not None} == {
        "advance:into",
        "advance:over",
        "advance:instruction",
        "advance:out",
    }
    assert transitions["out"] == debug_runtime._OpAudit(
        tool="debug.advance",
        transition="advance:out",
        args={"mode": "out", "timeout_sec": 1.0},
    )


async def _call_registered_debug_tool(
    pool: AsyncConnectionPool,
    runtime: DebugEngineRuntime,
    *,
    tool: str,
    arguments: dict[str, object],
    ctx: RequestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> ToolResponse:
    """Register the gdb-MI tools and invoke one through the FastMCP transport (the wrapper path)."""
    for module in (
        ops_breakpoints,
        ops_memory,
        ops_execution,
        ops_stack,
        ops_threads,
        ops_watchpoints,
        ops_modules,
    ):
        monkeypatch.setattr(module, "current_context", lambda: ctx)
    app: FastMCP = FastMCP(name="t")
    debug_ops_registrar.register(app, pool, fixed_runtimes(runtime))
    async with Client(app) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    assert result.structured_content is not None
    return ToolResponse.model_validate(result.structured_content)


def test_registered_set_breakpoint_handler_writes_audit_row(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drive a mutating op through the REGISTERED wrapper, not the direct-runtime helper, so the
    # handler's own `audit=_op_audit("debug.set_breakpoint", ...)` wiring is exercised end-to-end.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-break-insert panic": [
                        {"type": "result", "message": "done", "payload": {"bkpt": {"number": "1"}}}
                    ]
                }
            )
            attach = _CountingAttach(controller)
            runtime = await _recorded_runtime(pool, attach, attached=session_id)
            resp = await _call_registered_debug_tool(
                pool,
                runtime,
                tool="debug.set_breakpoint",
                arguments={"session_id": session_id, "location": "panic"},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.status == "set"
        assert len(rows) == 1
        assert rows[0][1] == "debug.set_breakpoint"
        assert rows[0][5] == "set_breakpoint"

    asyncio.run(_run())


def test_read_memory_writes_audit_row(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-read-memory-bytes 0x1000 4": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"memory": [{"contents": "deadbeef"}]},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_memory", runtime, session_id, address=0x1000, byte_count=4),
                audit=debug_runtime._op_audit("debug.read_memory", address="0x1000", byte_count=4),
            )
            rows = await _audit_rows(pool, session_id)
        assert len(rows) == 1
        principal, tool, object_kind, object_id, project, transition = rows[0]
        assert (principal, tool, object_kind, object_id, project, transition) == (
            "user-1",
            "debug.read_memory",
            "debug_sessions",
            session_id,
            "proj",
            "read_memory",
        )

    asyncio.run(_run())


def test_non_audited_op_writes_no_audit_row(migrated_url: str) -> None:
    # A bounded read passes no audit descriptor (its handler calls _op_audit, which returns None).
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_CountingAttach())
            await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_registers", runtime, session_id, registers=["rip"]),
                audit=debug_runtime._op_audit("debug.read_registers"),
            )
            rows = await _audit_rows(pool, session_id)
        assert rows == []

    asyncio.run(_run())


def test_gate_failure_writes_no_audit_row(migrated_url: str) -> None:
    # A non-live session is rejected by the gate before the op runs, so no audit row is written
    # even though an audit descriptor was supplied.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.DETACHED)
            runtime = _runtime(_CountingAttach())
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_memory", runtime, session_id, address=0x1000, byte_count=4),
                audit=debug_runtime._op_audit("debug.read_memory", address="0x1000", byte_count=4),
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.status == "error"
        assert rows == []

    asyncio.run(_run())


def test_read_memory_returns_verbatim_hex(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-read-memory-bytes 0x1000 4": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"memory": [{"contents": "deadbeef"}]},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_memory", runtime, session_id, address=0x1000, byte_count=4),
            )
        assert resp.status == "read"
        assert resp.data["memory_hex"] == "deadbeef"  # bytes verbatim, not redacted
        assert resp.data["byte_count"] == 4
        assert resp.data["address"] == "0x1000"

    asyncio.run(_run())


def test_read_registers_returns_direct_values(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-list-register-names": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"register-names": ["rax", "rbx", "rcx"]},
                        }
                    ],
                    "-data-list-register-values x": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "register-values": [
                                    {"number": "0", "value": "0xdead"},
                                    {"number": "2", "value": "0xcafe"},
                                ]
                            },
                        }
                    ],
                    "-thread-list-ids": _thread_ids("1"),
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_registers", runtime, session_id, registers=["rax", "rcx"]),
            )
        assert resp.status == "read"
        assert resp.data == {"rax": "0xdead", "rcx": "0xcafe", "thread_id": "1"}

    asyncio.run(_run())


def test_read_memory_over_cap_is_rejected_without_attach(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_memory", runtime, session_id, address=0x10, byte_count=4097),
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["code"] == "bad_read_range"
        # The attach DID happen (the cap is enforced in the engine op), but no MI read command ran.
        assert attach.controller.written == []

    asyncio.run(_run())


def test_continue_returns_stopped(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {"-exec-continue": [{"type": "result", "message": "running", "payload": None}]}
            )
            # No reads scripted -> resume times out -> interrupt -> no stop -> transport_stall.
            controller._responses["-exec-interrupt"] = [
                {"type": "result", "message": "done", "payload": None}
            ]
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("continue", runtime, session_id, timeout_sec=1),
                audit=debug_runtime._op_audit("debug.continue"),
            )
        # A silent link surfaces as INFRASTRUCTURE_FAILURE (the handler maps the engine error).
        assert resp.status == "error"
        assert resp.error_category == "infrastructure_failure"
        assert resp.data["code"] == "transport_stall"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("mode", "verb", "reason"),
    [
        ("into", "-exec-step", "end-stepping-range"),
        ("over", "-exec-next", "end-stepping-range"),
        ("instruction", "-exec-step-instruction", "end-stepping-range"),
        ("out", "-exec-finish", "function-finished"),
    ],
)
def test_advance_mode_dispatches_its_gdb_verb(
    mode: str, verb: str, reason: str, migrated_url: str
) -> None:
    # Each mode must reach its own gdb-MI verb: the consolidation is only safe if the four
    # dispatches survive it, so pin mode -> written command, not just "something stopped".
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            # The command's own reader captures ^running + *stopped, so resume returns without poll.
            controller = _FakeMiController(
                {
                    verb: [
                        {"type": "result", "message": "running", "payload": None},
                        {"type": "notify", "message": "stopped", "payload": {"reason": reason}},
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("advance", runtime, session_id, mode=mode, timeout_sec=1),
                audit=debug_runtime._op_audit("debug.advance"),
            )
        assert resp.status == "stopped"
        assert resp.data["reason"] == reason
        assert resp.data["timed_out"] is False
        # One converged breadcrumb list for every mode, and it must name the surviving tool.
        assert resp.suggested_next_actions == [
            "debug.read_registers",
            "debug.backtrace",
            "debug.advance",
            "debug.continue",
        ]
        assert controller.written == [verb]

    asyncio.run(_run())


def test_advance_rejects_an_unknown_mode(migrated_url: str) -> None:
    # The schema enum blocks this over MCP; an in-process caller must still get a failure
    # envelope rather than a bare KeyError out of the engine thread.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_CountingAttach(_FakeMiController({})))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("advance", runtime, session_id, mode="sideways", timeout_sec=1),
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_advance_out_surfaces_outermost_frame_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-exec-finish": [
                        {
                            "type": "result",
                            "message": "error",
                            "payload": {"msg": '"finish" not meaningful in the outermost frame.'},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("advance", runtime, session_id, mode="out", timeout_sec=1),
                audit=debug_runtime._op_audit("debug.advance"),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("mode", "verb"),
    [
        ("into", "-exec-step"),
        ("over", "-exec-next"),
        ("instruction", "-exec-step-instruction"),
        ("out", "-exec-finish"),
    ],
)
def test_advance_writes_one_audit_row_per_mode(
    mode: str, verb: str, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drive each mode through the REGISTERED wrapper so its `audit=_op_audit(...)` wiring is
    # exercised end-to-end; a name missing from _AUDITED_OPS fails here (no row written).
    # The transition carries the mode (`advance:into`, ...) so folding four tools into one does
    # not collapse four distinct operations into a single audit transition.

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    verb: [
                        {"type": "result", "message": "running", "payload": None},
                        {
                            "type": "notify",
                            "message": "stopped",
                            "payload": {"reason": "end-stepping-range"},
                        },
                    ]
                }
            )
            attach = _CountingAttach(controller)
            runtime = await _recorded_runtime(pool, attach, attached=session_id)
            resp = await _call_registered_debug_tool(
                pool,
                runtime,
                tool="debug.advance",
                arguments={"session_id": session_id, "mode": mode, "timeout_sec": 1},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.status == "stopped"
        assert len(rows) == 1
        assert rows[0][1] == "debug.advance"
        assert rows[0][5] == f"advance:{mode}"

    asyncio.run(_run())


def test_select_thread_writes_one_audit_row(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController({"-thread-info 2": _thread_info("2")})
            runtime = _runtime(_CountingAttach(controller))
            resp = await _call_registered_debug_tool(
                pool,
                runtime,
                tool="debug.select_thread",
                arguments={"session_id": session_id, "thread_id": 2},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            rows = await _audit_rows(pool, session_id)
        assert resp.status == "selected"
        assert len(rows) == 1
        assert (rows[0][1], rows[0][5]) == ("debug.select_thread", "select_thread")

    asyncio.run(_run())


def test_resolve_symbol_returns_resolved(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-evaluate-expression &d_hash_shift": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"value": "(int *) 0x1234 <d_hash_shift>"},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("resolve_symbol", runtime, session_id, name="d_hash_shift"),
            )
        assert resp.status == "resolved"
        assert resp.data["symbol"] == "d_hash_shift"
        assert resp.data["address"] == "0x1234"
        assert "debug.read_memory" in resp.suggested_next_actions

    asyncio.run(_run())


def test_resolve_symbol_bad_name_rejected_without_command(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("resolve_symbol", runtime, session_id, name="not a name"),
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["code"] == "bad_symbol_name"
        # The bad name is rejected in the engine op before any MI command is written.
        assert attach.controller.written == []

    asyncio.run(_run())


def test_resolve_symbol_inlined_is_symbol_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-evaluate-expression &inlined_helper": [
                        {
                            "type": "result",
                            "message": "error",
                            "payload": {"msg": 'No symbol "inlined_helper" in current context.'},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("resolve_symbol", runtime, session_id, name="inlined_helper"),
            )
        # An inlined / optimized-away symbol is a non-retryable symbol_not_found with the inline
        # hint — the attach is fine, so retrying is pointless (ADR-0307).
        assert resp.status == "error"
        assert resp.error_category == "symbol_not_found"
        assert resp.retryable is False
        assert resp.data["code"] == "symbol_not_found"
        assert "inlined or optimized away" in str(resp.data["hint"])

    asyncio.run(_run())


def test_backtrace_returns_walked(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-stack-list-frames": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "stack": [
                                    {
                                        "frame": {
                                            "level": "0",
                                            "func": "panic",
                                            "addr": "0xffffffff81000000",
                                            "file": "kernel/panic.c",
                                            "line": "42",
                                        }
                                    },
                                    {"frame": {"level": "1", "func": "do_exit"}},
                                ]
                            },
                        }
                    ],
                    "-thread-list-ids": _thread_ids("1"),
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("backtrace", runtime, session_id, max_frames=64),
            )
        assert resp.status == "walked"
        assert resp.data["thread_id"] == "1"
        assert resp.data["frame_count"] == 2
        assert resp.data["truncated"] is False
        frames = cast("list[dict[str, Any]]", resp.data["frames"])
        assert frames[0]["func"] == "panic"
        assert frames[0]["line"] == 42
        assert "debug.read_frame" in resp.suggested_next_actions

    asyncio.run(_run())


def test_backtrace_running_inferior_is_categorized(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-stack-list-frames": [
                        {
                            "type": "result",
                            "message": "error",
                            "payload": {
                                "msg": "Cannot execute this command while the target is running."
                            },
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("backtrace", runtime, session_id, max_frames=64),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "inferior_running"

    asyncio.run(_run())


def test_read_frame_returns_read(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-stack-list-frames 2 2": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "stack": [
                                    {
                                        "frame": {
                                            "level": "2",
                                            "func": "schedule",
                                            "addr": "0xffffffff8100a000",
                                        }
                                    }
                                ]
                            },
                        }
                    ],
                    "-thread-list-ids": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"current-thread-id": "1"},
                        }
                    ],
                    "-stack-list-variables --thread 1 --frame 2 --simple-values": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "variables": [
                                    {"name": "fd", "arg": "1", "type": "int", "value": "7"}
                                ]
                            },
                        }
                    ],
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("read_frame", runtime, session_id, level=2),
            )
        assert resp.status == "read"
        assert resp.data["level"] == 2
        assert resp.data["truncated"] is False
        frame = cast("dict[str, Any]", resp.data["frame"])
        assert frame["func"] == "schedule"
        assert frame["args"] == [{"name": "fd", "type": "int", "value": "7"}]
        assert frame["locals"] == []
        assert "truncated" not in frame

    asyncio.run(_run())


def _thread_info(*ids: str) -> list[dict[str, object]]:
    rows = [
        {"id": n, "target-id": f"Thread 1.{n}", "details": f"CPU#{int(n) - 1} [halted ]"}
        for n in ids
    ]
    return [
        {
            "type": "result",
            "message": "done",
            "payload": {"threads": rows, "current-thread-id": "1"},
        }
    ]


def test_list_and_select_thread_report_the_selection(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {"-thread-info": _thread_info("1", "2"), "-thread-info 2": _thread_info("2")}
            )
            runtime = _runtime(_CountingAttach(controller))

            async def call(op: str, **kwargs: Any) -> ToolResponse:
                return await run_engine_op_with_runtime(
                    pool,
                    request_context(),
                    session_id,
                    runtime,
                    _op_for(op, runtime, session_id, **kwargs),
                )

            before = await call("list_threads")
            assert before.status == "listed"
            assert before.data["thread_count"] == 2
            assert before.data["current_thread_id"] == "1"
            assert "selected_thread_id" not in before.data
            selected = await call("select_thread", thread_id=2)
            assert selected.status == "selected"
            assert selected.data["thread_id"] == "2"
            after = await call("list_threads")
            assert after.data["selected_thread_id"] == "2"

    asyncio.run(_run())


def _thread_ids(current: str) -> list[dict[str, Any]]:
    return [{"type": "result", "message": "done", "payload": {"current-thread-id": current}}]


def _register_values(value: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "result",
            "message": "done",
            "payload": {"register-values": [{"number": "0", "value": value}]},
        }
    ]


_REGISTER_NAMES: list[dict[str, Any]] = [
    {"type": "result", "message": "done", "payload": {"register-names": ["rax"]}}
]


def test_select_thread_null_clears_the_selection(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {"-thread-info": _thread_info("1", "2"), "-thread-info 2": _thread_info("2")}
            )
            runtime = _runtime(_CountingAttach(controller))

            async def call(op: str, **kwargs: Any) -> ToolResponse:
                return await run_engine_op_with_runtime(
                    pool,
                    request_context(),
                    session_id,
                    runtime,
                    _op_for(op, runtime, session_id, **kwargs),
                )

            await call("select_thread", thread_id=2)
            written = len(controller.written)
            cleared = await call("select_thread", thread_id=None)
            assert cleared.status == "cleared"
            assert cleared.data == {"thread_id": None}
            assert len(controller.written) == written, "clearing sent an MI command"
            assert "selected_thread_id" not in (await call("list_threads")).data
            again = await call("select_thread", thread_id=None)
            assert (again.status, again.data) == ("cleared", {"thread_id": None})

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("selected", "echoed", "register_command"),
    [
        (None, "1", "-data-list-register-values x"),
        (2, "2", "-data-list-register-values --thread 2 x"),
    ],
)
def test_read_registers_echoes_the_thread_it_read(
    selected: int | None, echoed: str, register_command: str, migrated_url: str
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-thread-info 2": _thread_info("2"),
                    "-thread-list-ids": _thread_ids("1"),
                    "-data-list-register-names": _REGISTER_NAMES,
                    register_command: _register_values("0xdead"),
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            for op, kwargs in (
                ("select_thread", {"thread_id": selected}),
                ("read_registers", {"registers": ["rax"]}),
            ):
                resp = await run_engine_op_with_runtime(
                    pool,
                    request_context(),
                    session_id,
                    runtime,
                    _op_for(op, runtime, session_id, **kwargs),
                )
            assert resp.data == {"rax": "0xdead", "thread_id": echoed}
            assert ("-thread-list-ids" in controller.written) is (selected is None)

    asyncio.run(_run())


@pytest.mark.parametrize(("selected", "echoed"), [(None, "1"), (2, "2")])
def test_backtrace_echoes_the_thread_it_walked(
    selected: int | None, echoed: str, migrated_url: str
) -> None:
    frames: list[dict[str, object]] = [
        {"type": "result", "message": "done", "payload": {"stack": [{"level": "0"}]}}
    ]
    command = "-stack-list-frames" + ("" if selected is None else f" --thread {selected}")

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-thread-info 2": _thread_info("2"),
                    "-thread-list-ids": _thread_ids("1"),
                    command: frames,
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            for op, kwargs in (
                ("select_thread", {"thread_id": selected}),
                ("backtrace", {"max_frames": 4}),
            ):
                resp = await run_engine_op_with_runtime(
                    pool,
                    request_context(),
                    session_id,
                    runtime,
                    _op_for(op, runtime, session_id, **kwargs),
                )
            assert resp.status == "walked"
            assert resp.data["thread_id"] == echoed

    asyncio.run(_run())


def test_select_thread_unknown_thread_fails(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController({"-thread-info 9": _thread_info()})
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("select_thread", runtime, session_id, thread_id=9),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "unknown_thread"

    asyncio.run(_run())


def test_disassemble_returns_disassembled(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-disassemble -s 0x1000 -e 0x1080 -- 0": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "asm_insns": [
                                    {
                                        "address": "0x1000",
                                        "inst": "nop",
                                        "func-name": "f",
                                        "offset": "0",
                                    },
                                ]
                            },
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "disassemble",
                    runtime,
                    session_id,
                    symbol=None,
                    address=0x1000,
                    instruction_count=8,
                ),
            )
        assert resp.status == "disassembled"
        assert resp.data["instruction_count"] == 1
        assert resp.data["truncated"] is False
        insns = cast("list[dict[str, Any]]", resp.data["instructions"])
        assert insns[0]["inst"] == "nop"
        assert "debug.read_memory" in resp.suggested_next_actions

    asyncio.run(_run())


def test_disassemble_no_instructions_is_categorized(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-data-disassemble -s 0x1000 -e 0x1080 -- 0": [
                        {"type": "result", "message": "done", "payload": {"asm_insns": []}}
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "disassemble",
                    runtime,
                    session_id,
                    symbol=None,
                    address=0x1000,
                    instruction_count=8,
                ),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "no_instructions"

    asyncio.run(_run())


def test_set_watchpoint_returns_watching(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-break-watch *(char(*)[8])0x1000": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"wpt": {"number": "2", "exp": "*(char(*)[8])0x1000"}},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "set_watchpoint", runtime, session_id, symbol=None, address=0x1000, byte_count=8
                ),
                audit=debug_runtime._op_audit("debug.set_watchpoint"),
            )
        assert resp.status == "watching"
        assert resp.data["number"] == "2"
        assert resp.data["byte_count"] == 8
        assert "debug.continue" in resp.suggested_next_actions

    asyncio.run(_run())


def test_list_watchpoints_returns_listed(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-break-list": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "BreakpointTable": {
                                    "body": [
                                        {
                                            "bkpt": {
                                                "number": "2",
                                                "type": "hw watchpoint",
                                                "what": "*(char(*)[8])0x1000",
                                            }
                                        }
                                    ]
                                }
                            },
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_watchpoints", runtime, session_id),
            )
        assert resp.status == "listed"
        assert resp.data["count"] == 1

    asyncio.run(_run())


def test_list_breakpoints_lists_rows(migrated_url: str) -> None:
    breakpoint_row = {
        "number": "1",
        "type": "breakpoint",
        "addr": "0xffffffff81000010",
        "func": "panic",
    }
    watchpoint_row = {"number": "2", "type": "hw watchpoint", "what": "*(char(*)[8])0x1000"}
    multiple_row = {
        "number": "3",
        "type": "breakpoint",
        "addr": "<MULTIPLE>",
        "locations": [
            {"number": "3.1", "addr": "0xc0000000006b0fc8", "func": "vfs_read"},
            {"number": "3.2", "addr": "0xc0000000006b1020", "func": "vfs_read"},
        ],
    }
    rows = [breakpoint_row, watchpoint_row, multiple_row]

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-break-list": [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {
                                "BreakpointTable": {"body": [{"bkpt": row} for row in rows]}
                            },
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
        assert resp.status == "listed"
        assert resp.data == {"count": 3, "breakpoints": rows}

    asyncio.run(_run())


def test_clear_watchpoint_returns_cleared(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController({})
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("clear_watchpoint", runtime, session_id, number="2"),
                audit=debug_runtime._op_audit("debug.clear_watchpoint"),
            )
        assert resp.status == "cleared"

    asyncio.run(_run())


def test_set_watchpoint_unsupported_is_categorized(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {
                    "-break-watch *(char(*)[8])0x1000": [
                        {
                            "type": "result",
                            "message": "error",
                            "payload": {"msg": "Target does not support hardware watchpoints."},
                        }
                    ]
                }
            )
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "set_watchpoint", runtime, session_id, symbol=None, address=0x1000, byte_count=8
                ),
                audit=debug_runtime._op_audit("debug.set_watchpoint"),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "watchpoint_unsupported"

    asyncio.run(_run())


# --- gate + §5a codes ----------------------------------------------------------------------


def test_bad_session_id(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            runtime = _runtime(_CountingAttach())
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                "not-a-uuid",
                runtime,
                _op_for("list_breakpoints", runtime, "not-a-uuid"),
            )
        assert resp.error_category == "configuration_error"
        assert resp.data["code"] == "bad_session_id"

    asyncio.run(_run())


def test_unknown_session(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            sid = str(uuid4())
            runtime = _runtime(_CountingAttach())
            resp = await run_engine_op_with_runtime(
                pool, request_context(), sid, runtime, _op_for("list_breakpoints", runtime, sid)
            )
        assert resp.data["code"] == "unknown_session"

    asyncio.run(_run())


def test_cross_project_session_is_unknown(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_CountingAttach())
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(projects=("other",)),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
        assert resp.data["code"] == "unknown_session"

    asyncio.run(_run())


def test_non_operator_raises(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_CountingAttach())
            with pytest.raises(AuthorizationError):
                await run_engine_op_with_runtime(
                    pool,
                    request_context(Role.VIEWER),
                    session_id,
                    runtime,
                    _op_for("list_breakpoints", runtime, session_id),
                )

    asyncio.run(_run())


def test_non_live_session_is_not_live(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.DETACHED)
            runtime = _runtime(_CountingAttach())
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
        assert resp.data["code"] == "not_live"
        assert resp.data["current_status"] == "detached"

    asyncio.run(_run())


def test_missing_dependency_attach_surfaces_as_debug_attach_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_raising_attach)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["run_id"]

    asyncio.run(_run())


# --- attach-once + reap --------------------------------------------------------------------


def test_attach_runs_once_for_concurrent_ops(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            ops = [
                run_engine_op_with_runtime(
                    pool,
                    request_context(),
                    session_id,
                    runtime,
                    _op_for("list_breakpoints", runtime, session_id),
                )
                for _ in range(2)
            ]
            results = await asyncio.gather(*ops)
        assert all(r.status == "listed" for r in results)
        assert attach.calls == 1  # the per-session lock serializes; only one op attaches

    asyncio.run(_run())


def test_provider_debug_runtime_cache_uses_binding_cache_key() -> None:
    resolver = debug_runtime.DebugRuntimeResolver(
        cast(ProviderResolver, object()), changes=idle_changes()
    )
    first_attach = _CountingAttach()
    first_provider = cast(
        ProviderRuntime,
        SimpleNamespace(debug=DebugCapabilities(engine=GdbMiEngine(), attach_seam=first_attach)),
    )
    runtime = resolver.runtime_for_binding(
        ProviderBinding(kind=ResourceKind.LOCAL_LIBVIRT, runtime=first_provider)
    )
    assert isinstance(runtime, DebugEngineRuntime)

    second_provider = cast(
        ProviderRuntime,
        SimpleNamespace(
            debug=DebugCapabilities(engine=GdbMiEngine(), attach_seam=_CountingAttach())
        ),
    )
    same_runtime = resolver.runtime_for_binding(
        ProviderBinding(kind=ResourceKind.LOCAL_LIBVIRT, runtime=second_provider)
    )
    assert isinstance(same_runtime, DebugEngineRuntime)

    assert same_runtime is runtime


def test_provider_debug_runtime_cache_separates_resource_names() -> None:
    resolver = debug_runtime.DebugRuntimeResolver(
        cast(ProviderResolver, object()), changes=idle_changes()
    )
    first_provider = cast(
        ProviderRuntime,
        SimpleNamespace(
            debug=DebugCapabilities(engine=GdbMiEngine(), attach_seam=_CountingAttach())
        ),
    )
    first = resolver.runtime_for_binding(
        ProviderBinding(
            kind=ResourceKind.REMOTE_LIBVIRT,
            runtime=first_provider,
            resource_name="host-a",
        )
    )
    assert isinstance(first, DebugEngineRuntime)

    second_provider = cast(
        ProviderRuntime,
        SimpleNamespace(
            debug=DebugCapabilities(engine=GdbMiEngine(), attach_seam=_CountingAttach())
        ),
    )
    second = resolver.runtime_for_binding(
        ProviderBinding(
            kind=ResourceKind.REMOTE_LIBVIRT,
            runtime=second_provider,
            resource_name="host-b",
        )
    )
    assert isinstance(second, DebugEngineRuntime)

    assert second is not first


def test_provider_debug_runtime_fails_when_debug_capability_absent() -> None:
    resolver = debug_runtime.DebugRuntimeResolver(
        cast(ProviderResolver, object()), changes=idle_changes()
    )
    provider = cast(ProviderRuntime, SimpleNamespace(debug=None))

    response = resolver.runtime_for_binding(
        ProviderBinding(kind=ResourceKind.FAULT_INJECT, runtime=provider),
        object_id="session-1",
    )

    assert isinstance(response, ToolResponse)
    assert response.status == "error"
    assert response.error_category == "debug_attach_failure"
    assert response.data["reason"] == "provider_debug_unavailable"


@pytest.mark.parametrize("variant", ["upper", "hex"])
def test_end_session_reaps_engine(migrated_url: str, variant: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            from uuid import UUID

            session_id = session_id.upper() if variant == "upper" else UUID(session_id).hex
            attach = _CountingAttach()
            runtime = _runtime(attach)
            await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
            # The engine is registered; end_session must exit + drop it.
            handlers = _session_handlers(runtime)
            resp = await handlers.end_session(pool, request_context(), session_id)
            assert resp.status == "detached"
            assert attach.controller.exited is True
            # A subsequent op on the now-detached session is rejected at the state gate.
            follow = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
        assert follow.data["code"] == "not_live"

    asyncio.run(_run())


def test_end_session_reap_is_noop_without_engine(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_CountingAttach())
            handlers = _session_handlers(runtime)
            resp = await handlers.end_session(pool, request_context(), session_id)
        assert resp.status == "detached"  # reap of a never-attached session is a no-op
        assert "guest_execution" not in resp.data

    asyncio.run(_run())


class _FakeConnector:
    def open_transport(self, system: Any, kind: str) -> Any:
        del system, kind
        raise NotImplementedError

    def close_transport(self, handle: Any) -> None:
        del handle


# --- module symbols (#923, ADR-0278) --------------------------------------------------------

from kdive.providers.shared.debug_common.gdbmi.policy.debuginfo import ModuleDebuginfo  # noqa: E402


def _module_walk_responses() -> dict[str, list[dict[str, object]]]:
    # One-module walk: offset 8, head 0x1000, ext4 at 0x2000 (node 0x2008), terminating at head.
    def ev(value: str) -> list[dict[str, object]]:
        return [{"type": "result", "message": "done", "payload": {"value": value}}]

    # The engine double-quotes each expression as one MI argument (module casts contain spaces,
    # which gdb/MI would otherwise tokenize into several arguments); key the fake to that form.
    def de(expr: str) -> str:
        return f'-data-evaluate-expression "{expr}"'

    return {
        de("&((struct module *)0)->list"): ev("0x8"),
        de("&modules"): ev("0x1000"),
        de("modules.next"): ev("0x2008"),
        de("((struct module *)0x2000)->name"): ev('"ext4"'),
        de("((struct module *)0x2000)->mem[0].base"): ev("0x2000"),
        de("((struct module *)0x2000)->srcversion"): ev('"SRC1"'),
        de("((struct list_head *)0x2008)->next"): ev("0x1000"),
    }


def _runtime_with_resolver(attach: Any, info: ModuleDebuginfo) -> DebugEngineRuntime:
    def resolver(attachment: GdbMiAttachment, module: str) -> ModuleDebuginfo:
        return info

    return unrecorded_runtime(
        engine=GdbMiEngine(module_debuginfo_resolver=resolver),
        attach=attach,
        transcript_dir=Path(tempfile.mkdtemp()),
    )


def test_list_modules_returns_listed(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(_module_walk_responses())
            runtime = _runtime(_CountingAttach(controller))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_modules", runtime, session_id),
            )
        assert resp.status == "listed"
        assert resp.data["count"] == 1
        assert resp.data["truncated"] is False
        assert resp.data["decode_errors"] == 0
        modules = cast(list[dict[str, Any]], resp.data["modules"])
        assert modules[0]["name"] == "ext4"
        assert "debug.load_module_symbols" in resp.suggested_next_actions

    asyncio.run(_run())


def test_load_module_symbols_returns_loaded(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(_module_walk_responses())
            info = ModuleDebuginfo(path=Path("/x/ext4.ko"), srcversion="SRC1", build_id=None)
            runtime = _runtime_with_resolver(_CountingAttach(controller), info)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "load_module_symbols", runtime, session_id, module="ext4", expected_base=None
                ),
            )
        assert resp.status == "loaded"
        assert resp.data["module"] == "ext4"
        assert resp.data["base_address"] == "0x2000"
        assert resp.data["symbols_loaded"] is True
        assert resp.data["identity_verified"] is True

    asyncio.run(_run())


def test_load_module_symbols_stale_is_categorized(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(_module_walk_responses())
            info = ModuleDebuginfo(path=Path("/x/ext4.ko"), srcversion="SRC1", build_id=None)
            runtime = _runtime_with_resolver(_CountingAttach(controller), info)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "load_module_symbols", runtime, session_id, module="ext4", expected_base=0x9999
                ),
            )
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "stale_module_address"

    asyncio.run(_run())


# --- capability refusals (ADR-0712) ----------------------------------------------------------


def _stopping(verb: str, reason: str) -> dict[str, list[dict[str, object]]]:
    return {
        verb: [
            {"type": "result", "message": "running", "payload": None},
            {"type": "notify", "message": "stopped", "payload": {"reason": reason}},
        ]
    }


@pytest.mark.parametrize("accel", ["kvm", None])
@pytest.mark.parametrize("mode", ["into", "over", "instruction"])
def test_capability_refuses_single_step_advance_on_ppc64le_kvm(
    mode: str, accel: str | None, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pseries gdbstub under KVM never stops after a single-step (#2739), so the refusal must
    # come before any gdb/MI command: the guest stays halted and nothing is audited as done.
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(
                pool, state=DebugSessionState.LIVE, profile=live_profile("ppc64le"), accel=accel
            )
            attach = _CountingAttach(_FakeMiController(_stopping("-exec-finish", "done")))
            runtime = await _recorded_runtime(pool, attach)
            resp = await _call_registered_debug_tool(
                pool,
                runtime,
                tool="debug.advance",
                arguments={"session_id": session_id, "mode": mode, "timeout_sec": 1.0},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            rows = await _audit_rows(pool, session_id)
            assert attach.calls == 0
            assert attach.controller.written == []

            # In a mode that works here the call leaves an entry, so `rows` could have held one.
            accepted = await _call_registered_debug_tool(
                pool,
                runtime,
                tool="debug.advance",
                arguments={"session_id": session_id, "mode": "out", "timeout_sec": 1.0},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            assert accepted.status == "stopped", accepted
            transitions = [row[5] for row in await _audit_rows(pool, session_id)]
            assert transitions == ["advance:out", "attach"]
        assert resp.status == "error"
        assert resp.error_category == "not_implemented"
        assert resp.retryable is False
        assert resp.data == {
            "code": "single_step_unsupported",
            "arch": "ppc64le",
            "accel": accel,
            "mode": mode,
        }
        assert resp.suggested_next_actions == [
            "debug.advance",
            "debug.set_breakpoint",
            "debug.continue",
        ]
        assert rows == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("arch", "mode", "verb", "reason"),
    [
        ("ppc64le", "out", "-exec-finish", "function-finished"),
        ("x86_64", "into", "-exec-step", "end-stepping-range"),
        ("x86_64", "instruction", "-exec-step-instruction", "end-stepping-range"),
    ],
)
def test_capability_allows_out_and_x86_64_advance(
    arch: str,
    mode: str,
    verb: str,
    reason: str,
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(
                pool, state=DebugSessionState.LIVE, profile=live_profile(arch), accel="kvm"
            )
            controller = _FakeMiController(_stopping(verb, reason))
            resp = await _call_registered_debug_tool(
                pool,
                _runtime(_CountingAttach(controller)),
                tool="debug.advance",
                arguments={"session_id": session_id, "mode": mode, "timeout_sec": 1.0},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
        assert resp.status == "stopped", resp
        assert resp.data["reason"] == reason
        assert controller.written == [verb]

    asyncio.run(_run())


def test_capability_refuses_watchpoint_on_ppc64le_kvm(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(
                pool, state=DebugSessionState.LIVE, profile=live_profile("ppc64le"), accel="kvm"
            )
            attach = _CountingAttach()
            resp = await _call_registered_debug_tool(
                pool,
                _runtime(attach),
                tool="debug.set_watchpoint",
                arguments={"session_id": session_id, "address": 0x1000, "byte_count": 8},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
        assert resp.status == "error"
        assert resp.error_category == "not_implemented"
        assert resp.data == {"code": "watchpoint_unsupported", "arch": "ppc64le", "accel": "kvm"}
        assert resp.suggested_next_actions == ["debug.set_breakpoint", "debug.continue"]
        assert attach.controller.written == []

    asyncio.run(_run())


def test_capability_allows_watchpoint_on_x86_64_kvm(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(
                pool, state=DebugSessionState.LIVE, profile=live_profile("x86_64"), accel="kvm"
            )
            command = "-break-watch *(char(*)[8])0x1000"
            controller = _FakeMiController(
                {
                    command: [
                        {
                            "type": "result",
                            "message": "done",
                            "payload": {"wpt": {"number": "2", "exp": "*(char(*)[8])0x1000"}},
                        }
                    ]
                }
            )
            resp = await _call_registered_debug_tool(
                pool,
                _runtime(_CountingAttach(controller)),
                tool="debug.set_watchpoint",
                arguments={"session_id": session_id, "address": 0x1000, "byte_count": 8},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
        assert resp.status == "watching", resp
        assert controller.written == [command]

    asyncio.run(_run())


@pytest.mark.parametrize("denied", [False, True])
def test_end_session_preserves_or_retries_cleanup(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    from unittest.mock import AsyncMock, Mock

    from kdive.domain.errors import ErrorCategory
    from kdive.providers.ports.debug import GdbController

    async def check() -> None:
        async with open_pool(migrated_url) as pool:
            sid = await seed_live_session(pool, state=DebugSessionState.LIVE)
            root = tmp_path / "symbols"
            root.mkdir()
            controller = Mock(spec=GdbController)
            attachment = GdbMiAttachment(
                controller, "127.0.0.1", 1, tmp_path / "transcript", staging_dir=root
            )
            runtime = unrecorded_runtime(
                engine=GdbMiEngine(), attach=_CountingAttach(), transcript_dir=tmp_path
            )
            runtime._registry.register(sid, attachment)
            if denied:
                monkeypatch.setattr(
                    debug_tools,
                    "_detach_locked",
                    AsyncMock(
                        return_value=ToolResponse.failure(sid, ErrorCategory.CONFIGURATION_ERROR)
                    ),
                )
            else:
                controller.write.return_value = [{"type": "result", "message": "done"}]
                controller.kill.side_effect = [OSError("synthetic"), None]
            handlers = _session_handlers(runtime)
            result = await handlers.end_session(pool, request_context(), sid.upper())
            assert root.exists() and runtime._registry.get(sid) is attachment
            if denied:
                controller.kill.assert_not_called()
            else:
                assert result.data["reason"] == "debug_cleanup_pending"
                assert result.suggested_next_actions == ["debug.end_session", "debug.get_session"]
                assert (
                    await handlers.end_session(pool, request_context(), sid)
                ).status == "detached"
                assert not root.exists() and runtime._registry.get(sid) is None

    asyncio.run(check())


def test_end_session_reports_a_failed_halt_with_pending_cleanup(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from kdive.providers.ports.debug import GdbController

    async def check() -> None:
        async with open_pool(migrated_url) as pool:
            sid = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = Mock(spec=GdbController)
            controller.kill.side_effect = OSError("synthetic kill")
            attachment = GdbMiAttachment(controller, "127.0.0.1", 1, tmp_path / "transcript")
            attachment.execution = "running"
            engine = GdbMiEngine()
            monkeypatch.setattr(engine, "interrupt", Mock(side_effect=OSError("synthetic halt")))
            runtime = unrecorded_runtime(
                engine=engine, attach=_CountingAttach(), transcript_dir=tmp_path
            )
            runtime._registry.register(sid, attachment)
            result = await _session_handlers(runtime).end_session(pool, request_context(), sid)
            assert result.data["reason"] == "debug_cleanup_pending"
            assert result.data["guest_execution"] == "unknown"
            assert runtime._registry.get(sid) is attachment

    asyncio.run(check())


# --- a guest left running between calls (#3244) ----------------------------------------------


class _RunningAttach(_CountingAttach):
    """An attach seam whose attachment a background continue has left running."""

    def __call__(
        self, *, host: str, port: int, run_id: str, transcript_path: Path
    ) -> GdbMiAttachment:
        attachment = super().__call__(
            host=host, port=port, run_id=run_id, transcript_path=transcript_path
        )
        attachment.execution = "running"
        return attachment


_SIGINT_STOP: dict[str, object] = {
    "type": "notify",
    "message": "stopped",
    "payload": {"reason": "signal-received", "signal-name": "SIGINT"},
}
_INTERRUPT_STOPS: dict[str, list[dict[str, object]]] = {
    "-exec-interrupt": [{"type": "result", "message": "done"}, _SIGINT_STOP]
}

_GUARDED_OPS: dict[str, dict[str, Any]] = {
    "set_breakpoint": {"location": "panic"},
    "clear_breakpoint": {"number": "1"},
    "list_breakpoints": {},
    "read_memory": {"address": 0x1000, "byte_count": 4},
    "read_registers": {"registers": ["rip"]},
    "resolve_symbol": {"name": "panic"},
    "advance": {"mode": "out", "timeout_sec": 1.0},
    "backtrace": {"max_frames": 4},
    "read_frame": {"level": 0},
    "list_threads": {},
    "select_thread": {"thread_id": 1},
    "disassemble": {"symbol": "panic", "address": None, "instruction_count": 4},
    "set_watchpoint": {"symbol": "jiffies_64", "address": None, "byte_count": 8},
    "list_watchpoints": {},
    "clear_watchpoint": {"number": "1"},
    "list_modules": {},
    "load_module_symbols": {"module": "loop", "expected_base": None},
}


def test_guarded_ops_cover_every_op_but_continue_and_interrupt() -> None:
    assert set(_GUARDED_OPS) == set(_OP_FACTORIES) - {"continue", "interrupt"}


@pytest.mark.parametrize("op", sorted(_GUARDED_OPS))
def test_a_running_guest_refuses_every_other_op_before_any_command(
    op: str, migrated_url: str
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _RunningAttach()
            runtime = _runtime(attach)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(op, runtime, session_id, **_GUARDED_OPS[op]),
            )
        assert resp.status == "error"
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "inferior_running"
        assert resp.suggested_next_actions == ["debug.interrupt", "debug.continue"]
        assert attach.controller.written == []

    asyncio.run(_run())


def test_continue_without_waiting_returns_running(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _FakeMiController(
                {"-exec-continue": [{"type": "result", "message": "running"}]}
            )
            attach = _CountingAttach(controller)
            runtime = await _recorded_runtime(pool, attach, attached=session_id)
            resp = await _call_registered_debug_tool(
                pool,
                runtime,
                tool="debug.continue",
                arguments={"session_id": session_id, "wait": False, "timeout_sec": 5.0},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            async with pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT d.run_id::text, a.args_digest FROM debug_sessions d "
                    "JOIN audit_log a ON a.object_id = d.id WHERE d.id = %s",
                    (session_id,),
                )
                rows = await cur.fetchall()
        assert (resp.status, resp.error_category) == ("running", None)
        assert resp.suggested_next_actions == ["debug.interrupt", "debug.continue"]
        assert controller.written == ["-exec-continue"]
        [(run_id, digest)] = rows
        assert digest == audit.args_digest(
            {"session_id": session_id, "run_id": run_id, "timeout_sec": 5.0, "wait": False}
        )

    asyncio.run(_run())


def test_interrupt_reports_it_halted_a_running_guest(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _RunningAttach(_FakeMiController(_INTERRUPT_STOPS))
            runtime = _runtime(attach)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("interrupt", runtime, session_id),
                while_running=True,
                audit=debug_runtime._op_audit("debug.interrupt"),
            )
        assert resp.status == "stopped"
        assert resp.data == {
            "halted_by": "interrupt",
            "reason": "signal-received",
            "timed_out": False,
        }
        assert attach.controller.written == ["-exec-interrupt"]

    asyncio.run(_run())


def test_interrupt_on_a_halted_guest_reports_already_halted(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("interrupt", runtime, session_id),
                while_running=True,
                audit=debug_runtime._op_audit("debug.interrupt"),
            )
        assert resp.status == "stopped"
        assert resp.data == {"halted_by": "already_halted", "timed_out": False}
        assert attach.controller.written == []

    asyncio.run(_run())


def test_a_stalled_interrupt_names_its_recovery(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_RunningAttach())
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("interrupt", runtime, session_id),
                while_running=True,
                audit=debug_runtime._op_audit("debug.interrupt"),
            )
        assert resp.error_category == "infrastructure_failure"
        assert resp.data["code"] == "transport_stall"
        assert resp.suggested_next_actions == ["debug.end_session", "debug.start_session"]

    asyncio.run(_run())


def test_a_refused_interrupt_names_ending_the_session(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            refused = {
                "-exec-interrupt": [
                    {"type": "result", "message": "error", "payload": {"msg": "closed"}}
                ]
            }
            runtime = _runtime(_RunningAttach(_FakeMiController(cast(Any, refused))))
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("interrupt", runtime, session_id),
                while_running=True,
                audit=debug_runtime._op_audit("debug.interrupt"),
            )
        assert resp.error_category == "debug_attach_failure"
        assert resp.data["code"] == "interrupt_refused"
        assert resp.suggested_next_actions == ["debug.end_session"]

    asyncio.run(_run())


def test_a_cancelled_op_keeps_the_session_lock_until_its_engine_call_ends(
    migrated_url: str,
) -> None:
    # A cancelled request must not free the lock while its thread still drives gdb, or the next
    # op would write the same gdb/MI stream (#3244).
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def blocking_op(engine: Any, attachment: GdbMiAttachment) -> ToolResponse:
        del engine, attachment
        calls.append("first-start")
        entered.set()
        release.wait(timeout=30)
        calls.append("first-end")
        return ToolResponse.success("s", "listed")

    def second_op(engine: Any, attachment: GdbMiAttachment) -> ToolResponse:
        del engine, attachment
        calls.append("second")
        return ToolResponse.success("s", "listed")

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            runtime = _runtime(_CountingAttach())
            lock = runtime.lock_for(session_id)
            first = asyncio.create_task(
                run_engine_op_with_runtime(
                    pool, request_context(), session_id, runtime, blocking_op
                )
            )
            await asyncio.to_thread(entered.wait, 30)
            try:
                first.cancel()
                await asyncio.sleep(0.2)
                assert lock.locked(), "the cancelled op freed the lock under a running thread"
                second = asyncio.create_task(
                    run_engine_op_with_runtime(
                        pool, request_context(), session_id, runtime, second_op
                    )
                )
                await asyncio.sleep(0.2)
                assert calls == ["first-start"]
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert (await second).status == "listed"
        assert calls == ["first-start", "first-end", "second"]

    asyncio.run(_run())


def test_an_op_queued_behind_an_ended_session_attaches_nothing(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            lock = runtime.lock_for(session_id)
            await lock.acquire()
            queued = asyncio.create_task(
                run_engine_op_with_runtime(
                    pool,
                    request_context(),
                    session_id,
                    runtime,
                    _op_for("list_breakpoints", runtime, session_id),
                )
            )
            await asyncio.sleep(0.2)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE debug_sessions SET state = 'detached' WHERE id = %s", (session_id,)
                )
            lock.release()
            resp = await queued
        assert resp.data["code"] == "not_live"
        assert attach.calls == 0

    asyncio.run(_run())


class _ThreadRecordingController(_FakeMiController):
    def __init__(self, responses: dict[str, list[dict[str, object]]] | None = None) -> None:
        super().__init__(responses)
        self.threads: list[str] = []

    def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
        self.threads.append(threading.current_thread().name)
        return super().write(command, timeout_sec=timeout_sec)


async def _end_running_session(
    pool: AsyncConnectionPool, controller: _FakeMiController
) -> tuple[ToolResponse, _RunningAttach]:
    session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
    attach = _RunningAttach(controller)
    runtime = _runtime(attach)
    await run_engine_op_with_runtime(
        pool,
        request_context(),
        session_id,
        runtime,
        _op_for("continue", runtime, session_id, timeout_sec=0.0, wait=False),
        while_running=True,
        audit=debug_runtime._op_audit("debug.continue"),
    )
    resp = await _session_handlers(runtime).end_session(pool, request_context(), session_id)
    return resp, attach


def test_end_session_halts_a_running_guest_before_gdb_leaves_it(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            controller = _ThreadRecordingController(_INTERRUPT_STOPS)
            resp, attach = await _end_running_session(pool, controller)
        assert resp.status == "detached"
        assert resp.data["guest_execution"] == "running"
        assert attach.controller.written == ["-exec-interrupt", "-target-detach"]
        assert attach.controller.exited is True
        assert controller.threads and threading.main_thread().name not in controller.threads

    asyncio.run(_run())


def test_end_session_reports_unknown_execution_when_the_halt_stalls(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            resp, attach = await _end_running_session(pool, _FakeMiController())
        assert resp.status == "detached"
        assert resp.data["guest_execution"] == "unknown"
        assert attach.controller.exited is True

    asyncio.run(_run())


def test_end_session_of_a_halted_guest_sends_no_interrupt(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("list_breakpoints", runtime, session_id),
            )
            resp = await _session_handlers(runtime).end_session(pool, request_context(), session_id)
        assert resp.status == "detached" and resp.data["guest_execution"] == "running"
        assert attach.controller.written[-1] == "-target-detach"
        assert "-exec-interrupt" not in attach.controller.written

    asyncio.run(_run())


# --- a held System (#3940) --------------------------------------------------------------------


async def _hold_session_system(pool: AsyncConnectionPool, session_id: str) -> UUID:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT r.system_id FROM debug_sessions d JOIN runs r ON r.id = d.run_id "
            "WHERE d.id = %s",
            (session_id,),
        )
        row = await cursor.fetchone()
        assert row is not None
        effect, _worker = await hold_system(conn, row[0])
    return effect


def _assert_held(response: ToolResponse) -> None:
    assert response.error_category == "conflict"
    assert response.data["reason"] == "system_held"
    assert "recovery" in response.data


def test_a_held_system_refuses_engine_ops_before_gdb_attaches(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = _CountingAttach()
            runtime = _runtime(attach)
            await _hold_session_system(pool, session_id)
            response = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for("interrupt", runtime, session_id),
                while_running=True,
            )
            _assert_held(response)
            assert attach.calls == 0

    asyncio.run(_run())


async def _running_session(
    pool: AsyncConnectionPool, state: DebugSessionState
) -> tuple[str, DebugEngineRuntime, _FakeMiController, GdbMiAttachment]:
    """Seed a session whose guest a background continue has left running."""
    session_id = await seed_live_session(pool, state=state)
    controller = _FakeMiController(_INTERRUPT_STOPS)
    runtime = _runtime(_raising_attach)
    attachment = GdbMiAttachment(controller, "127.0.0.1", 1, runtime._transcript_dir / "t")
    attachment.execution = "running"
    runtime._registry.register(session_id, attachment)
    return session_id, runtime, controller, attachment


@pytest.mark.parametrize("state", [DebugSessionState.LIVE, DebugSessionState.DETACHED])
def test_end_session_leaves_a_held_systems_guest_alone(
    migrated_url: str, state: DebugSessionState
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id, runtime, controller, _ = await _running_session(pool, state)
            effect = await _hold_session_system(pool, session_id)
            handlers = _session_handlers(runtime)
            _assert_held(await handlers.end_session(pool, request_context(), session_id))
            assert controller.written == [] and not controller.exited
            async with pool.connection() as conn:
                await release_hold(conn, effect)
            ended = await handlers.end_session(pool, request_context(), session_id)
            assert ended.status == "detached"
            assert controller.written == ["-exec-interrupt", "-target-detach"]
            assert controller.exited

    asyncio.run(_run())


@pytest.mark.parametrize("pending", [False, True])
def test_the_cleanup_sweep_waits_for_a_held_system(migrated_url: str, pending: bool) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id, runtime, controller, attachment = await _running_session(
                pool, DebugSessionState.DETACHED
            )
            attachment.cleanup_pending = pending
            effect = await _hold_session_system(pool, session_id)
            await runtime.sweep_once(pool)
            assert controller.written == [] and not controller.exited
            async with pool.connection() as conn:
                await release_hold(conn, effect)
            await runtime.sweep_once(pool)
            left = [] if pending else ["-exec-interrupt", "-target-detach"]
            assert controller.written == left and controller.exited

    asyncio.run(_run())


# --- a gdb that does not answer (#3989) ------------------------------------------------------


class _StuckController(_FakeMiController):
    """A gdb that answers nothing after its attach and may resist being killed."""

    def __init__(self, *, resists: int = 0, dead: bool = False) -> None:
        super().__init__()
        self.resists = resists
        self.dead = dead
        self.kills = 0

    def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
        self.written.append(command)
        raise BrokenPipeError if self.dead else timeout_error(command, timeout_sec)

    def kill(self) -> None:
        self.kills += 1
        if self.kills <= self.resists:
            raise OSError("still there")
        self.exited = True


class _Recorder:
    """Stands for ``DebugChanges``, which passes the error of the call on."""

    def __init__(self) -> None:
        self.stalls: list[DebuggerStalled] = []

    async def __call__(
        self, session: Any, operation: Any, call: Any, request: Any, failed: Any
    ) -> Any:
        del session, operation, request, failed
        try:
            return await asyncio.to_thread(call)
        except DebuggerStalled as stall:
            self.stalls.append(stall)
            raise


async def _call(
    pool: AsyncConnectionPool, runtime: DebugEngineRuntime, session: str, op: str, **kwargs: Any
) -> ToolResponse:
    return await run_engine_op_with_runtime(
        pool,
        request_context(),
        session,
        runtime,
        _op_for(op, runtime, session, **kwargs),
        while_running=op == "interrupt",
        audit=debug_runtime._op_audit(f"debug.{op}"),
    )


@pytest.mark.parametrize("dead", [False, True], ids=["silent", "dead"])
@pytest.mark.parametrize("op", ["interrupt", "read_memory"])
def test_a_session_whose_gdb_stalled_takes_no_more_calls(
    migrated_url: str, op: str, dead: bool
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller = _StuckController(dead=dead)
            seam = _RunningAttach if op == "interrupt" else _CountingAttach
            attach, recorder = seam(controller), _Recorder()
            runtime = _runtime(attach)
            runtime._record = recorder
            stalled = await _call(pool, runtime, session_id, op, **_GUARDED_OPS.get(op, {}))
            assert stalled.data["code"] == "transport_stall"
            assert controller.exited and not runtime.owned_session_ids()
            assert [stall.reached_guest for stall in recorder.stalls] == [True] * (
                op == "interrupt"
            )

            written = list(controller.written)
            for later in ("read_memory", "interrupt"):
                refused = await _call(
                    pool, runtime, session_id, later, **_GUARDED_OPS.get(later, {})
                )
                assert refused.data["code"] == "debugger_lost"
                assert refused.suggested_next_actions == [
                    "debug.end_session",
                    "debug.start_session",
                ]
            assert attach.calls == 1 and controller.written == written
            ended = await _session_handlers(runtime).end_session(
                pool, request_context(), session_id
            )
            assert ended.status == "detached" and ended.data["guest_execution"] == "unknown"

    asyncio.run(_run())


def test_a_gdb_that_resists_is_ended_without_a_halt(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller, recorder = _StuckController(resists=3), _Recorder()
            runtime = _runtime(_RunningAttach(controller))
            runtime._record = recorder
            await _call(pool, runtime, session_id, "interrupt")
            (stall,) = recorder.stalls
            assert not stall.end_gdb() and runtime.owned_session_ids() == (session_id,)
            with pytest.raises(OSError, match="still there"):
                await asyncio.to_thread(runtime.reap, session_id)
            assert stall.end_gdb() and stall.end_gdb()
            assert controller.kills == 4 and not runtime.owned_session_ids()
            assert controller.written == ["-exec-interrupt"]

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("command", "reached_guest"),
    [("-target-select remote 127.0.0.1:1234", True), ("-gdb-set confirm off", False)],
)
@pytest.mark.parametrize("cleaned", [True, False])
def test_an_attach_that_stalls_says_whether_it_reached_the_guest(
    migrated_url: str, command: str, reached_guest: bool, cleaned: bool
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller, recorder = _StuckController(), _Recorder()

            def attach(**kwargs: Any) -> GdbMiAttachment:
                attachment = _CountingAttach(controller)(**kwargs)
                cause = CategorizedError(
                    "no answer",
                    category=ErrorCategory.DEBUG_ATTACH_FAILURE,
                    details={"command": command, "stalled": True},
                )
                failure = GdbMiAttachFailure(attachment, cause)
                attachment.failed = True  # as the engine does
                if cleaned:
                    raise cause from failure
                raise failure

            runtime = _runtime(attach)
            runtime._record = recorder
            resp = await _call(
                pool, runtime, session_id, "read_memory", **_GUARDED_OPS["read_memory"]
            )
            assert resp.data["code"] == "transport_stall"
            (stall,) = recorder.stalls
            assert stall.reached_guest is reached_guest and stall.end_gdb()
            assert controller.exited is not cleaned and not runtime.owned_session_ids()
            resp = await _call(
                pool, runtime, session_id, "read_memory", **_GUARDED_OPS["read_memory"]
            )
            assert resp.data["code"] == "debugger_lost"

    asyncio.run(_run())


def test_a_gdb_that_dies_during_a_wait_leaves_its_command_behind(migrated_url: str) -> None:
    """The resume may still lie in the socket, so its change must not end as if gdb had answered."""

    class Dying(_StuckController):
        def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
            if command == "-exec-continue":
                self.written.append(command)
                return [{"type": "result", "message": "running"}]
            return super().write(command, timeout_sec=timeout_sec)

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            controller, recorder = Dying(dead=True), _Recorder()
            runtime = _runtime(_CountingAttach(controller))
            runtime._record = recorder
            resp = await _call(pool, runtime, session_id, "continue", timeout_sec=1.0)
            assert resp.data["code"] == "transport_stall"
            assert controller.written == ["-exec-continue", "-exec-interrupt"]
            assert [stall.reached_guest for stall in recorder.stalls] == [True]
            assert controller.exited and not runtime.owned_session_ids()

    asyncio.run(_run())


def test_an_attach_that_fails_before_gdb_starts_loses_no_session(migrated_url: str) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            attach = Mock(side_effect=ConnectionError("the object store is away"))
            runtime = _runtime(attach)
            for _ in range(2):
                with pytest.raises(ConnectionError):
                    await _call(
                        pool, runtime, session_id, "read_memory", **_GUARDED_OPS["read_memory"]
                    )
            assert attach.call_count == 2

    asyncio.run(_run())


# --- reads outside the ppc64le linear map (ADR-0878, #4062) ----------------------------------

_LINEAR_START = 0xC000_0000_0000_0000
_LINEAR_END = 0xC000_3D00_0000_0000


def _call_on(
    url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    arch: str,
    accel: str | None,
    tool: str,
    arguments: dict[str, object],
    responses: dict[str, list[dict[str, object]]] | None = None,
) -> tuple[ToolResponse, _CountingAttach, list[Any]]:
    async def _run() -> tuple[ToolResponse, _CountingAttach, list[Any]]:
        async with open_pool(url) as pool:
            session_id = await seed_live_session(
                pool, state=DebugSessionState.LIVE, profile=live_profile(arch), accel=accel
            )
            attach = _CountingAttach(_FakeMiController(responses))
            resp = await _call_registered_debug_tool(
                pool,
                _runtime(attach),
                tool=tool,
                arguments={"session_id": session_id, **arguments},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
            return resp, attach, await _audit_rows(pool, session_id)

    return asyncio.run(_run())


@pytest.mark.parametrize("accel", ["kvm", None])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("debug.list_modules", {}), ("debug.load_module_symbols", {"module": "ext4"})],
)
def test_capability_refuses_module_tools_on_ppc64le_kvm(
    tool: str,
    arguments: dict[str, object],
    accel: str | None,
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resp, attach, rows = _call_on(
        migrated_url,
        monkeypatch,
        arch="ppc64le",
        accel=accel,
        tool=tool,
        arguments=arguments,
    )
    assert resp.error_category == "not_implemented", resp
    assert resp.data == {"code": "module_memory_unsupported", "arch": "ppc64le", "accel": accel}
    assert resp.detail is not None and "introspect.run" in resp.detail
    assert (attach.calls, rows) == (0, [])


@pytest.mark.parametrize(
    ("address", "byte_count"),
    [
        (0x10000, 8),
        (_LINEAR_START - 1, 1),
        (_LINEAR_START - 1, 2),
        (_LINEAR_END - 8, 9),
        (_LINEAR_END, 1),
        (0xC008_0000_0041_0780, 8),
        (2**64 - 4, 8),
        (_LINEAR_START, 2**64),
    ],
)
def test_read_memory_refuses_a_range_outside_the_linear_map(
    address: int, byte_count: int, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp, attach, rows = _call_on(
        migrated_url,
        monkeypatch,
        arch="ppc64le",
        accel="kvm",
        tool="debug.read_memory",
        arguments={"address": address, "byte_count": byte_count},
    )
    assert resp.error_category == "not_implemented", resp
    assert resp.data == {
        "code": "address_outside_linear_map",
        "arch": "ppc64le",
        "accel": "kvm",
    }
    assert resp.detail is not None and "introspect.script" in resp.detail
    assert (attach.calls, rows) == (0, [])


@pytest.mark.parametrize(
    ("arch", "accel", "address", "byte_count"),
    [
        ("ppc64le", "kvm", _LINEAR_START, 8),
        ("ppc64le", "kvm", _LINEAR_END - 1, 1),
        ("ppc64le", "kvm", _LINEAR_END - 8, 8),
        ("ppc64le", "tcg", 0x10000, 8),
        ("x86_64", "kvm", 0x10000, 8),
    ],
)
def test_read_memory_reaches_gdb_inside_the_map_and_on_other_platforms(
    arch: str,
    accel: str,
    address: int,
    byte_count: int,
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = f"-data-read-memory-bytes 0x{address:x} {byte_count}"
    payload = {"memory": [{"contents": "00" * byte_count}]}
    resp, attach, rows = _call_on(
        migrated_url,
        monkeypatch,
        arch=arch,
        accel=accel,
        tool="debug.read_memory",
        arguments={"address": address, "byte_count": byte_count},
        responses={command: [{"type": "result", "message": "done", "payload": payload}]},
    )
    assert attach.controller.written == [command]
    # So the refusals above, which leave no entry, would fail if they left one.
    assert (resp.error_category, [row[1] for row in rows]) == (None, ["debug.read_memory"])


def test_read_memory_of_no_bytes_stays_a_range_error(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp, attach, _rows = _call_on(
        migrated_url,
        monkeypatch,
        arch="ppc64le",
        accel="kvm",
        tool="debug.read_memory",
        arguments={"address": _LINEAR_START, "byte_count": 0},
    )
    assert resp.data["code"] == "bad_read_range", resp
    assert attach.controller.written == []


@pytest.mark.parametrize(("arch", "accel"), [("ppc64le", "tcg"), ("x86_64", "kvm")])
def test_module_tools_still_list_on_other_platforms(
    arch: str, accel: str, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resp, attach, _rows = _call_on(
        migrated_url,
        monkeypatch,
        arch=arch,
        accel=accel,
        tool="debug.list_modules",
        arguments={},
    )
    assert attach.controller.written, "no gdb/MI command ran"


def _gdb_error(msg: str) -> list[dict[str, object]]:
    return [{"type": "result", "message": "error", "payload": {"msg": msg}}]


_MODULE_EVAL = '-data-evaluate-expression "((struct module *)0x2000)->{}"'
_ADD_SYMBOLS = '-interpreter-exec console "add-symbol-file /x/ext4.ko 0x2000"'
_SECRET = "hunter2-module-secret"  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("failing", "code"),
    [
        (
            [_MODULE_EVAL.format("mem[0].base"), _MODULE_EVAL.format("core_layout.base")],
            "module_decode_failed",
        ),
        (['-data-evaluate-expression "modules.next"'], "module_decode_failed"),
        ([_ADD_SYMBOLS], "add_symbol_failed"),
    ],
    ids=["base-field", "walk", "add-symbol-file"],
)
def test_module_errors_keep_gdbs_reason_redacted_and_capped(
    failing: list[str], code: str, migrated_url: str
) -> None:
    reason = f"Cannot access memory at address 0xc008000000410900 {_SECRET} /x/ext4.ko " + "x" * 500
    if failing != [_ADD_SYMBOLS]:
        reason = reason.replace("/x/ext4.ko ", "")
    responses = _module_walk_responses() | dict.fromkeys(failing, _gdb_error(reason))
    layout_error = "There is no member named core_layout."
    if len(failing) == 2:
        # The second field fails for its own reason, which must not hide the first one.
        responses[failing[1]] = _gdb_error(layout_error)
        reason = reason[:200]
        responses[failing[0]] = _gdb_error(reason)
    registry = SecretRegistry()
    registry.register(_SECRET, scope=None)
    info = ModuleDebuginfo(path=Path("/x/ext4.ko"), srcversion="SRC1", build_id=None)
    runtime = unrecorded_runtime(
        engine=GdbMiEngine(
            redactor=Redactor(registry=registry), module_debuginfo_resolver=lambda _a, _m: info
        ),
        attach=_CountingAttach(_FakeMiController(responses)),
        transcript_dir=Path(tempfile.mkdtemp()),
    )

    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(pool, state=DebugSessionState.LIVE)
            resp = await run_engine_op_with_runtime(
                pool,
                request_context(),
                session_id,
                runtime,
                _op_for(
                    "load_module_symbols", runtime, session_id, module="ext4", expected_base=None
                ),
            )
        assert resp.data["code"] == code, resp
        gdb_reason = cast(str, resp.data["gdb_reason"])
        assert "Cannot access memory at address 0xc008000000410900" in gdb_reason
        assert _SECRET not in gdb_reason
        assert len(gdb_reason) <= 300
        assert "/x/ext4.ko" not in gdb_reason
        assert (layout_error in gdb_reason) is (len(failing) == 2)

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("address", "instruction_count"),
    [
        (0x10000, 4),
        (_LINEAR_START - 1, 4),
        (_LINEAR_END - 63, 4),
        (_LINEAR_END, 1),
        (0xC008_0000_0041_0780, 4),
        (2**64 - 8, 1),
    ],
)
def test_disassemble_refuses_an_address_window_outside_the_linear_map(
    address: int, instruction_count: int, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp, attach, rows = _call_on(
        migrated_url,
        monkeypatch,
        arch="ppc64le",
        accel="kvm",
        tool="debug.disassemble",
        arguments={"address": address, "instruction_count": instruction_count},
    )
    assert resp.error_category == "not_implemented", resp
    assert resp.data["code"] == "address_outside_linear_map"
    assert (attach.calls, rows) == (0, [])


@pytest.mark.parametrize(
    ("arch", "accel", "address"),
    [
        ("ppc64le", "kvm", _LINEAR_START),
        ("ppc64le", "kvm", _LINEAR_END - 64),
        ("ppc64le", "tcg", 0x10000),
        ("x86_64", "kvm", 0x10000),
    ],
)
def test_disassemble_reaches_gdb_inside_the_map_and_on_other_platforms(
    arch: str, accel: str, address: int, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _resp, attach, _rows = _call_on(
        migrated_url,
        monkeypatch,
        arch=arch,
        accel=accel,
        tool="debug.disassemble",
        arguments={"address": address, "instruction_count": 4},
    )
    assert attach.controller.written == [
        f"-data-disassemble -s 0x{address:x} -e 0x{address + 64:x} -- 0"
    ]


@pytest.mark.parametrize(
    ("address", "inside"),
    [(_LINEAR_START + 0x1000, True), (0x1000, False), (_LINEAR_END - 63, False)],
)
def test_disassemble_checks_where_a_symbol_resolves(
    address: int, inside: bool, migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with open_pool(migrated_url) as pool:
            session_id = await seed_live_session(
                pool, state=DebugSessionState.LIVE, profile=live_profile("ppc64le"), accel="kvm"
            )
            payload = {"value": f"0x{address:x} <somewhere>"}
            controller = _FakeMiController(
                {
                    "-data-evaluate-expression &somewhere": [
                        {"type": "result", "message": "done", "payload": payload}
                    ]
                }
            )
            resp = await _call_registered_debug_tool(
                pool,
                _runtime(_CountingAttach(controller)),
                tool="debug.disassemble",
                arguments={"session_id": session_id, "symbol": "somewhere", "instruction_count": 4},
                ctx=request_context(),
                monkeypatch=monkeypatch,
            )
        reads = [c for c in controller.written if c.startswith("-data-disassemble")]
        assert bool(reads) is inside, controller.written
        assert (resp.data.get("code") == "address_outside_linear_map") is not inside, resp

    asyncio.run(_run())


@pytest.mark.parametrize(
    "target", [{}, {"symbol": "panic", "address": 0x1000}], ids=["neither", "both"]
)
def test_disassemble_without_one_target_reads_nothing_on_ppc64le_kvm(
    target: dict[str, object], migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp, attach, _rows = _call_on(
        migrated_url,
        monkeypatch,
        arch="ppc64le",
        accel="kvm",
        tool="debug.disassemble",
        arguments=target,
    )
    assert resp.data["code"] == "bad_target", resp
    assert attach.controller.written == []
