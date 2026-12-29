"""Stack and disassembly debug-op registration."""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import replace
from typing import Annotated

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools.debug.operations.memory import OUTSIDE_LINEAR_MAP_REQUIREMENT
from kdive.mcp.tools.debug.operations.runtime import (
    CapabilityRequirement,
    DebugRuntimeResolver,
    _EngineOp,
    _gdbmi_maturity,
    run_engine_op_with_resolver,
)
from kdive.providers.ports.debug import GdbMiAttachment, GdbMiEngine
from kdive.providers.shared.debug_common.gdbmi.commands.disassembly import MAX_INSTRUCTION_BYTES
from kdive.providers.shared.debug_common.gdbmi.commands.stack import (
    MAX_FRAME_VARIABLES,
    MAX_VARIABLE_TEXT,
)
from kdive.providers.shared.debug_common.gdbmi.policy.capabilities import in_ppc64_linear_map
from kdive.serialization import JsonValue


def register(app: FastMCP, pool: AsyncConnectionPool, runtime: DebugRuntimeResolver) -> None:
    _register_debug_backtrace(app, pool, runtime)
    _register_debug_read_frame(app, pool, runtime)
    _register_debug_disassemble(app, pool, runtime)


def _with_variable_bounds[F: Callable[..., object]](func: F) -> F:
    """Interpolate read_frame's enforced variable bounds into its docstring (ADR-0781)."""
    if func.__doc__ is None:
        raise AssertionError("debug.read_frame states its variable bounds in its docstring")
    func.__doc__ = func.__doc__.format(
        max_variables=MAX_FRAME_VARIABLES, max_text=MAX_VARIABLE_TEXT
    )
    return func


def _with_instruction_bytes[F: Callable[..., object]](func: F) -> F:
    """Interpolate the bytes gdb reads per instruction into disassemble's docstring."""
    if func.__doc__ is None:
        raise AssertionError("debug.disassemble states its read window in its docstring")
    func.__doc__ = func.__doc__.format(instruction_bytes=MAX_INSTRUCTION_BYTES)
    return func


def _backtrace_op(session_id: str, max_frames: int) -> _EngineOp:
    def op(engine: GdbMiEngine, attachment: GdbMiAttachment) -> ToolResponse:
        result = engine.backtrace(attachment, max_frames=max_frames)
        frames: list[JsonValue] = [
            frame.model_dump(mode="json", exclude_none=True) for frame in result.frames
        ]
        return ToolResponse.success(
            session_id,
            "walked",
            suggested_next_actions=["debug.read_frame", "debug.read_registers"],
            data={
                "thread_id": engine.read_thread_id(attachment),
                "frame_count": len(frames),
                "truncated": result.truncated,
                "frames": frames,
            },
        )

    return op


def _read_frame_op(session_id: str, level: int) -> _EngineOp:
    def op(engine: GdbMiEngine, attachment: GdbMiAttachment) -> ToolResponse:
        frame = engine.read_frame(attachment, level=level)
        return ToolResponse.success(
            session_id,
            "read",
            suggested_next_actions=["debug.read_registers", "debug.read_memory"],
            data={
                "level": level,
                "frame": frame.model_dump(mode="json", exclude_none=True, exclude={"truncated"}),
                "truncated": frame.truncated,
            },
        )

    return op


def _disassemble_op(
    session_id: str, symbol: str | None, address: int | None, instruction_count: int
) -> _EngineOp:
    def op(engine: GdbMiEngine, attachment: GdbMiAttachment) -> ToolResponse:
        result = engine.disassemble(
            attachment, symbol=symbol, address=address, instruction_count=instruction_count
        )
        instructions: list[JsonValue] = [
            insn.model_dump(mode="json", exclude_none=True) for insn in result.instructions
        ]
        return ToolResponse.success(
            session_id,
            "disassembled",
            suggested_next_actions=["debug.read_memory", "debug.read_registers"],
            data={
                "instruction_count": len(instructions),
                "truncated": result.truncated,
                "instructions": instructions,
            },
        )

    return op


def _disassemble_symbol_in_map_op(
    session_id: str, symbol: str, instruction_count: int, refusal: ToolResponse
) -> _EngineOp:
    """Resolve ``symbol`` and disassemble only if the window gdb would read is in the map."""

    def op(engine: GdbMiEngine, attachment: GdbMiAttachment) -> ToolResponse:
        address = engine.resolve_symbol(attachment, symbol)
        if not in_ppc64_linear_map(address, instruction_count * MAX_INSTRUCTION_BYTES):
            return refusal
        return _disassemble_op(session_id, None, address, instruction_count)(engine, attachment)

    return op


def _disassemble_requirement(
    session_id: str, symbol: str | None, address: int | None, instruction_count: int
) -> CapabilityRequirement | None:
    """What a target that reads only the linear map refuses (ADR-0878).

    A request naming both or neither target reads no memory: the engine rejects it.
    """
    if symbol is not None and address is None:
        return replace(
            OUTSIDE_LINEAR_MAP_REQUIREMENT,
            instead=functools.partial(
                _disassemble_symbol_in_map_op, session_id, symbol, instruction_count
            ),
        )
    if symbol is not None or address is None:
        return None
    if in_ppc64_linear_map(address, instruction_count * MAX_INSTRUCTION_BYTES):
        return None
    return OUTSIDE_LINEAR_MAP_REQUIREMENT


def _register_debug_backtrace(
    app: FastMCP, pool: AsyncConnectionPool, runtime: DebugRuntimeResolver
) -> None:
    @app.tool(
        name="debug.backtrace",
        annotations=_docmeta.read_only(),
        meta=_gdbmi_maturity(),
    )
    async def debug_backtrace(
        session_id: Annotated[
            str, Field(description="The live DebugSession to walk the stopped stack on.")
        ],
        max_frames: Annotated[
            int,
            Field(
                description="Maximum frames to return (1-64); the backtrace is truncated past it."
            ),
        ] = 64,
    ) -> ToolResponse:
        """Walk the stopped kernel's stack on a live DebugSession. Requires contributor.

        The target must be stopped first (halt it with debug.interrupt or hit a breakpoint); there
        is no stack to unwind while the kernel runs. Walks the CPU chosen with debug.select_thread,
        else gdb's current thread (debug.list_threads shows both). data.thread_id is the id of the
        thread that was walked.

        Known limit on a ppc64le guest under KVM, read from the code and not observed: the
        frames of a stop in user mode can be wrong, because the gdbstub reads user memory as
        physical memory.
        """
        return await run_engine_op_with_resolver(
            pool,
            current_context(),
            session_id,
            runtime,
            _backtrace_op(session_id, max_frames),
        )


def _register_debug_read_frame(
    app: FastMCP, pool: AsyncConnectionPool, runtime: DebugRuntimeResolver
) -> None:
    @app.tool(
        name="debug.read_frame",
        annotations=_docmeta.read_only(),
        meta=_gdbmi_maturity(),
    )
    @_with_variable_bounds
    async def debug_read_frame(
        session_id: Annotated[
            str, Field(description="The live DebugSession to inspect a stack frame on.")
        ],
        level: Annotated[
            int,
            Field(description="Stack frame index to inspect (0 is the innermost frame)."),
        ],
    ) -> ToolResponse:
        """Inspect one selected stack frame on a live DebugSession. Requires contributor.

        The target must be stopped first (halt it with debug.interrupt or hit a breakpoint); frame
        selection is only valid at a halt. Reads the CPU chosen with debug.select_thread, else gdb's
        current thread (debug.list_threads shows both).

        data.frame holds the frame's location plus args and locals, each a name, gdb's type and,
        for a scalar or pointer, gdb's printed value (a struct or array shows its type only). Up
        to {max_variables} variables return and each type and value is cut at {max_text}
        characters; data.truncated says whether anything was cut. gdb may follow an argument with
        a <name>@entry row holding its value at function entry.

        Known limit on a ppc64le guest under KVM, read from the code and not observed: a value
        that points to user memory can be wrong, because the gdbstub reads it as a physical
        address.
        """
        return await run_engine_op_with_resolver(
            pool,
            current_context(),
            session_id,
            runtime,
            _read_frame_op(session_id, level),
        )


def _register_debug_disassemble(
    app: FastMCP, pool: AsyncConnectionPool, runtime: DebugRuntimeResolver
) -> None:
    @app.tool(
        name="debug.disassemble",
        annotations=_docmeta.read_only(),
        meta=_gdbmi_maturity(),
    )
    @_with_instruction_bytes
    async def debug_disassemble(
        session_id: Annotated[str, Field(description="The live DebugSession to disassemble on.")],
        symbol: Annotated[
            str | None,
            Field(
                description="Bare C function/symbol name to disassemble around (or use address)."
            ),
        ] = None,
        address: Annotated[
            int | None,
            Field(description="Start address (integer) to disassemble from (or use symbol)."),
        ] = None,
        instruction_count: Annotated[
            int,
            Field(description="Instructions to return (1-256); the window is truncated past it."),
        ] = 64,
    ) -> ToolResponse:
        """Disassemble a bounded window around a symbol/address on a live DebugSession.

        The target must be stopped first (halt it with debug.interrupt or hit a breakpoint).
        Requires contributor. A ppc64le guest under KVM disassembles only a window of
        instruction_count times {instruction_bytes} bytes inside 0xc000000000000000 (included)
        to 0xc0003d0000000000 (excluded); any other returns not_implemented with code
        address_outside_linear_map. An address there above the guest's RAM is not refused and
        reads physical address space, which can be a device.
        """
        return await run_engine_op_with_resolver(
            pool,
            current_context(),
            session_id,
            runtime,
            _disassemble_op(session_id, symbol, address, instruction_count),
            requires=_disassemble_requirement(session_id, symbol, address, instruction_count),
        )
