"""Debug provider contracts and gdb/MI records."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field

from kdive.domain.errors import CategorizedError
from kdive.providers.ports._common import ProviderModel


class GdbFrame(ProviderModel):
    """One stack frame from a gdb/MI stop record."""

    level: int | None = None
    func: str | None = None
    addr: str | None = None
    file: str | None = None
    line: int | None = None


class GdbVariable(ProviderModel):
    """One frame argument or local from gdb/MI ``-stack-list-variables --simple-values``."""

    name: str
    type: str | None = None
    value: str | None = None


class GdbFrameDetail(GdbFrame):
    """A selected frame with its arguments and locals, bounded (ADR-0781)."""

    args: list[GdbVariable] = Field(default_factory=list)
    locals: list[GdbVariable] = Field(default_factory=list)
    truncated: bool = False


class GdbThread(ProviderModel):
    """One gdbstub thread (a QEMU vCPU) from gdb/MI ``-thread-info`` (ADR-0819)."""

    id: str
    target_id: str | None = None
    details: str | None = None
    name: str | None = None
    state: str | None = None
    func: str | None = None
    addr: str | None = None


class GdbThreadList(ProviderModel):
    """The bounded thread list plus gdb's current and kdive's selected thread."""

    threads: list[GdbThread]
    truncated: bool = False
    current_thread_id: str | None = None
    selected_thread_id: str | None = None


class GdbStopRecord(ProviderModel):
    """A parsed gdb/MI stop record."""

    reason: str | None = None
    signal_name: str | None = None
    bkptno: str | None = None
    stopped_thread: str | None = None
    frame: GdbFrame | None = None
    timed_out: bool = False


# What halted the guest, as debug.interrupt reports it (#3244): its own SIGINT stop, any other
# stop observed during a run, the first gdb attachment, or nothing because the guest was halted.
type HaltCause = Literal["interrupt", "stop_event", "attach", "already_halted"]


class GdbHalt(ProviderModel):
    """The outcome of ``GdbMiEngine.interrupt``: the cause and the stop when one was observed."""

    halted_by: HaltCause
    stop: GdbStopRecord | None = None


class GdbBacktrace(ProviderModel):
    """A bounded, parsed gdb/MI stack backtrace."""

    frames: list[GdbFrame]
    truncated: bool = False


class GdbInstruction(ProviderModel):
    """One disassembled instruction from a gdb/MI ``-data-disassemble`` result."""

    address: str | None = None
    inst: str | None = None
    func_name: str | None = None
    offset: int | None = None


class GdbDisassembly(ProviderModel):
    """A bounded, parsed gdb/MI disassembly window."""

    instructions: list[GdbInstruction]
    truncated: bool = False


class GdbBreakpointLocation(ProviderModel):
    """One place of a breakpoint that gdb resolved to several places."""

    number: str
    addr: str | None = None
    func: str | None = None


class GdbBreakpointRef(ProviderModel):
    """One gdb/MI breakpoint reference."""

    number: str
    type: str | None = None
    addr: str | None = None
    func: str | None = None
    what: str | None = None
    enabled: bool | None = None
    locations: list[GdbBreakpointLocation] | None = None


class GdbWatchpointRef(ProviderModel):
    """One gdb/MI watchpoint reference."""

    number: str
    type: str | None = None
    expr: str | None = None
    addr: str | None = None
    enabled: bool | None = None


class GdbModule(ProviderModel):
    """One loaded kernel module from a live gdbstub session (ADR-0278)."""

    name: str | None = None
    base_address: str | None = None
    symbols_loaded: bool | None = None
    identity_verified: bool | None = None


class GdbModuleList(ProviderModel):
    """A bounded, parsed list of loaded kernel modules (ADR-0278)."""

    modules: list[GdbModule]
    truncated: bool = False
    decode_errors: int = 0


class GdbController(Protocol):
    """Controller operations a gdb/MI attachment exposes."""

    def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
        """Write one gdb/MI command and return records emitted before the prompt.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` when the prompt does not arrive
                before ``timeout_sec``. Callers that interpret error records should surface
                gdb/MI command failures as ``DEBUG_ATTACH_FAILURE``.
        """
        ...

    def read(self, *, timeout_sec: float) -> list[dict[str, object]]:
        """Read pending gdb/MI records without sending a command.

        Unlike :meth:`write` and :meth:`get_gdb_response`, this is the non-raising sibling:
        a read timeout is non-fatal and returns an empty list, so polling callers can
        distinguish "no records yet" from a command timeout without catching an error.
        """
        ...

    def get_gdb_response(
        self, *, timeout_sec: float, raise_error_on_timeout: bool = True
    ) -> list[dict[str, object]]:
        """Read records until the prompt or timeout.

        Args:
            timeout_sec: Maximum wait for a prompt.
            raise_error_on_timeout: If true, timeout raises; if false, timeout returns
                an empty list.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` when ``raise_error_on_timeout``
                is true and no prompt arrives before ``timeout_sec``.
        """
        ...

    def kill(self) -> None:
        """End gdb without letting it send anything more, and return once it is gone.

        A gdb that is asked to end detaches first, which resumes the guest.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` if the process is not known to be gone.
        """
        ...


# The guest's execution state as the engine last observed it (#3244). ``running`` means "not
# known to be halted": it is set before any resume is written and cleared only by a stop.
type GdbExecution = Literal["attach_halted", "halted", "running"]


@dataclass
class GdbMiAttachment:
    """A live gdb/MI attachment plus endpoint and transcript metadata.

    ``execution`` is written only by the engine, inside engine calls that the Debug-plane runtime
    serializes per session.
    """

    controller: GdbController
    rsp_host: str
    rsp_port: int
    transcript_path: Path
    records: list[object] = field(default_factory=list)
    run_id: str = ""
    loaded_modules: set[str] = field(default_factory=set)
    guest_arch: str | None = None
    execution: GdbExecution = "halted"

    # The CPU a contributor selected with ``select_thread`` (ADR-0819); stack and register
    # reads pass it to gdb as ``--thread``. None keeps gdb's own current thread.
    selected_thread: str | None = None

    staging_dir: Path | None = None
    cleanup_pending: bool = False
    controller_exited: bool = False
    #: gdb failed during a command, so it may only be killed.
    failed: bool = False


class GdbMiAttachFailure(Exception):
    """An attach failure whose partial resources still require owned cleanup (ADR-0799)."""

    def __init__(self, attachment: GdbMiAttachment | None, cause: BaseException) -> None:
        super().__init__("GDB attachment setup failed")
        self.attachment = attachment
        self.cause = cause
        self.staging_dir: Path | None = None


def gdb_answered(error: BaseException) -> bool:
    """Say whether this error of a gdb call leaves no command without an answer.

    Not after a timeout, nor after an error that the engine did not expect: gdb may have died.
    """
    return (
        isinstance(error, CategorizedError)
        and error.details.get("code") != "transport_stall"
        and "stalled" not in error.details
    )


class DebuggerStalled(CategorizedError):
    """gdb did not answer a command, so its session takes no more calls.

    A later answer could be taken for the answer to the next command. ``reached_guest`` is false if
    gdb had not tried to connect yet. ``end_gdb`` kills gdb and says whether its process is gone; it
    may be called again.
    """

    def __init__(
        self, stall: CategorizedError, *, reached_guest: bool, end_gdb: Callable[[], bool]
    ) -> None:
        super().__init__(
            f"{stall}; end this session and start a new one",
            category=stall.category,
            details={**stall.details, "code": "transport_stall"},
        )
        self.reached_guest = reached_guest
        self.end_gdb = end_gdb


class GdbMiEngine(Protocol):
    """Debug operation engine over a live gdb/MI attachment."""

    def set_breakpoint(self, attachment: GdbMiAttachment, location: str) -> GdbBreakpointRef:
        """Set a breakpoint through gdb/MI.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid locations,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def clear_breakpoint(self, attachment: GdbMiAttachment, number: str) -> None:
        """Clear a breakpoint through gdb/MI.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid breakpoint numbers,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def list_breakpoints(self, attachment: GdbMiAttachment) -> list[GdbBreakpointRef]:
        """List breakpoints through gdb/MI.

        Raises:
            CategorizedError: ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def read_memory(self, attachment: GdbMiAttachment, *, address: int, byte_count: int) -> bytes:
        """Read guest memory through gdb/MI.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid address/count values,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI read failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def read_registers(
        self, attachment: GdbMiAttachment, register_names: list[str]
    ) -> dict[str, object]:
        """Read selected registers through gdb/MI.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for empty or invalid register names,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI read failures, or ``INFRASTRUCTURE_FAILURE``
                for command timeouts.
        """
        ...

    def resolve_symbol(self, attachment: GdbMiAttachment, name: str) -> int:
        """Resolve a bare C symbol name to its address through gdb/MI.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for a non-identifier name,
                ``DEBUG_ATTACH_FAILURE`` for a gdb error or an unparseable address value, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def continue_(self, attachment: GdbMiAttachment, *, timeout_sec: float) -> GdbStopRecord:
        """Resume execution and return a stop record.

        If the requested wait times out, the provider interrupts execution and returns the
        resulting stop with ``timed_out=True``. If no stop arrives after the interrupt, the
        provider raises instead of returning ``None``. On a guest already running from
        ``continue_background`` it sends no resume and waits for that run's stop.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid timeout values,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def step(self, attachment: GdbMiAttachment, *, timeout_sec: float) -> GdbStopRecord:
        """Step one source line, into called functions, and return the resulting stop.

        Same resume/wait/interrupt-on-timeout semantics as ``continue_``. In a region with no
        function-bounds symbol gdb returns ``^error`` (``Cannot find bounds of current
        function``), surfaced as ``DEBUG_ATTACH_FAILURE``; use ``step_instruction`` there.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid timeout values,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def next(self, attachment: GdbMiAttachment, *, timeout_sec: float) -> GdbStopRecord:
        """Step one source line, over called functions, and return the resulting stop.

        Same semantics and symbol-poor behavior as ``step``.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid timeout values,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def step_instruction(self, attachment: GdbMiAttachment, *, timeout_sec: float) -> GdbStopRecord:
        """Step one machine instruction and return the resulting stop.

        Works without line tables, so it is the fallback for symbol-poor regions.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid timeout values,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def finish(self, attachment: GdbMiAttachment, *, timeout_sec: float) -> GdbStopRecord:
        """Resume until the current (innermost) frame returns and return the resulting stop.

        Acts on gdb's selected frame (frame #0 after any stop). In the outermost frame gdb
        returns ``^error``, surfaced as ``DEBUG_ATTACH_FAILURE``. A frame that does not return
        within the wait interrupts back with ``timed_out=True``, like ``continue_``.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid timeout values,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def continue_background(self, attachment: GdbMiAttachment) -> GdbStopRecord | None:
        """Resume without waiting; return a stop the resume reply already carried, else None.

        ``None`` leaves the guest running. On a guest already running it sends nothing.

        Raises:
            CategorizedError: ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def interrupt(self, attachment: GdbMiAttachment) -> GdbHalt:
        """Halt a running guest and report what halted it.

        A halted guest returns ``attach`` or ``already_halted`` without sending a command.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` / ``transport_stall`` when a running
                guest reports no stop after the interrupt; ``DEBUG_ATTACH_FAILURE`` /
                ``interrupt_refused`` when gdb answers the interrupt with ``^error``.
        """
        ...

    def detach(self, attachment: GdbMiAttachment) -> None:
        """Halt a running guest, remove gdb's breakpoints from it and resume it without gdb.

        After an error the guest may run with breakpoints or stay halted.
        """
        ...

    def backtrace(self, attachment: GdbMiAttachment, *, max_frames: int) -> GdbBacktrace:
        """Walk the stopped inferior's stack through gdb/MI, bounded to ``max_frames``.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_frame_count`` for an out-of-range
                ``max_frames`` (raised before any MI command); ``DEBUG_ATTACH_FAILURE`` /
                ``inferior_running`` when the target is running, ``no_frames`` when gdb returns
                no usable frame data, or for other gdb/MI command failures;
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def list_threads(self, attachment: GdbMiAttachment) -> GdbThreadList:
        """List gdbstub threads (QEMU vCPUs) through gdb/MI, bounded to 128 (ADR-0819).

        Raises:
            CategorizedError: ``DEBUG_ATTACH_FAILURE`` / ``malformed_thread_info`` for a reply
                with no thread list or a thread without a numeric id, ``no_threads`` for an empty
                list, or for other gdb/MI command failures; ``INFRASTRUCTURE_FAILURE`` for
                command timeouts.
        """
        ...

    def select_thread(
        self, attachment: GdbMiAttachment, *, thread_id: int | None
    ) -> GdbThread | None:
        """Select the thread later register and stack reads act on, or clear it (ADR-0819, 0824).

        Sends no ``-thread-select``: it checks the id with ``-thread-info`` and records it on
        the attachment, so gdb's own current thread is untouched. ``None`` sends no MI command,
        returns ``None`` and sets the attachment back to gdb's implicit current thread.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_thread_id`` for a non-positive or
                non-integer id (raised before any MI command); ``DEBUG_ATTACH_FAILURE`` /
                ``unknown_thread`` when gdb lists no such thread, ``malformed_thread_info`` for
                a thread row without a numeric id, or other gdb/MI command failures;
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def read_thread_id(self, attachment: GdbMiAttachment) -> str:
        """The thread a read uses: the selection, else gdb's current thread (ADR-0824).

        Raises:
            CategorizedError: ``DEBUG_ATTACH_FAILURE`` / ``no_current_thread`` when no thread is
                selected and gdb reports no current one, or for other gdb/MI command failures;
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def read_frame(self, attachment: GdbMiAttachment, *, level: int) -> GdbFrameDetail:
        """Inspect one selected stack frame by ``level``, with its arguments and locals.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_frame_level`` for a negative or
                non-integer ``level`` (raised before any MI command); ``DEBUG_ATTACH_FAILURE`` /
                ``inferior_running`` when the target is running, ``no_frame_at_level`` when no
                frame exists at ``level``, ``no_current_thread`` when gdb reports no current
                thread, ``no_frame_variables`` when gdb returns no variable list, or for other
                gdb/MI command failures;
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def disassemble(
        self,
        attachment: GdbMiAttachment,
        *,
        symbol: str | None,
        address: int | None,
        instruction_count: int,
    ) -> GdbDisassembly:
        """Disassemble a bounded forward instruction window around a symbol or address.

        Exactly one of ``symbol`` / ``address`` must be given. Bounds the response to
        ``instruction_count`` (slicing an oversized range), with ``truncated`` when more
        instructions follow.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_instruction_count`` for an
                out-of-range count, ``bad_target`` when not exactly one of symbol/address is
                given, ``bad_address`` for an out-of-range address, ``bad_symbol_name`` (via
                ``resolve_symbol``) for a non-identifier name (all raised before the disassemble
                command); ``DEBUG_ATTACH_FAILURE`` / ``no_instructions`` when gdb returns no
                usable instruction data or the address is unreadable; ``INFRASTRUCTURE_FAILURE``
                for command timeouts.
        """
        ...

    def set_watchpoint(
        self,
        attachment: GdbMiAttachment,
        *,
        symbol: str | None,
        address: int | None,
        byte_count: int,
    ) -> GdbWatchpointRef:
        """Set a hardware **write** watchpoint on a bare symbol or explicit address.

        Exactly one of ``symbol`` / ``address`` must be given; ``byte_count`` must be one of
        ``{1, 2, 4, 8}``. The watch expression is constructed from the resolved numeric address,
        never a caller expression.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_byte_count`` for an unsupported size,
                ``bad_target`` when not exactly one of symbol/address is given, ``bad_address`` for
                an out-of-range address, ``bad_symbol_name`` (via ``resolve_symbol``) for a
                non-identifier name (all before any MI command); ``DEBUG_ATTACH_FAILURE`` /
                ``inferior_running`` when the target is running, ``watchpoint_unsupported`` when the
                target refuses the watchpoint at set time, ``no_watchpoint_record`` for a malformed
                ``-break-watch`` result, or for other gdb/MI command failures;
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def list_watchpoints(self, attachment: GdbMiAttachment) -> list[GdbWatchpointRef]:
        """List watchpoints (only watchpoints, not breakpoints) through gdb/MI.

        Raises:
            CategorizedError: ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures or
                ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def clear_watchpoint(self, attachment: GdbMiAttachment, number: str) -> None:
        """Clear a watchpoint by number through gdb/MI.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_watchpoint_id`` for a non-numeric id,
                ``DEBUG_ATTACH_FAILURE`` for gdb/MI command failures, or ``INFRASTRUCTURE_FAILURE``
                for command timeouts.
        """
        ...

    def list_modules(self, attachment: GdbMiAttachment, *, max_modules: int) -> GdbModuleList:
        """List loaded kernel modules by walking the ``modules`` list (ADR-0278).

        Walks the kernel module list via internally-constructed expressions (never caller text),
        bounded to ``max_modules`` (``truncated`` when more follow). A single undecodable row is
        skipped and counted in ``decode_errors``; ``symbols_loaded`` reflects what this session
        loaded.

        Raises:
            CategorizedError: ``DEBUG_ATTACH_FAILURE`` / ``inferior_running`` when the target is
                running, ``module_decode_failed`` when the list head or base-address field cannot
                be read; ``INFRASTRUCTURE_FAILURE`` for command timeouts.
        """
        ...

    def load_module_symbols(
        self, attachment: GdbMiAttachment, *, module: str, expected_base: int | None
    ) -> GdbModule:
        """Load symbols for one loaded module via ``add-symbol-file`` (ADR-0278).

        Re-reads the module's current base, verifies the artifact ``.ko``'s identity against the
        running module, then loads at the freshly-read base — never a passed-in address.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` / ``bad_module_name`` for a non-identifier
                module, ``no_module_debuginfo`` when the ``.ko`` is unavailable;
                ``DEBUG_ATTACH_FAILURE`` / ``module_not_loaded`` when the module is not in the live
                list, ``stale_module_address`` when ``expected_base`` differs from the live base,
                ``module_binary_mismatch`` when the ``.ko`` identity differs from the running
                module, ``add_symbol_failed`` for a gdb error; ``INFRASTRUCTURE_FAILURE`` on a
                timeout.
        """
        ...


class AttachSeam(Protocol):
    """Lazy attach seam returning a live gdb/MI attachment."""

    def __call__(
        self, *, host: str, port: int, run_id: str, transcript_path: Path
    ) -> GdbMiAttachment: ...
