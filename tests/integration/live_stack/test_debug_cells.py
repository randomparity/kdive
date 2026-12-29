"""Unit tests of the local debug cell oracles, bodies and rejections (no stack needed)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.dev_harness import OidcIssuer
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import _op_failure
from kdive.providers.shared.debug_common.gdbmi.core.engine import GdbMiEngine
from scripts.coverage_campaign.contract import FILTERED_LIST_BOUNDARIES, Cell, build_contract
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import debug_cells
from tests.integration.live_stack.debug_arch import PPC64LE_KVM_HV, X86_64_KVM, DebugArch
from tests.integration.live_stack.debug_cells import (
    BODIES,
    BREAK_AT,
    REFUSALS,
    REMOTE,
    TOOLS,
    DebugTarget,
    Instruction,
    Session,
    Transport,
    Truth,
    checked,
    debug_target,
    gdbstub_endpoint,
    gdbstub_profile,
    hex_value,
    next_pcs,
    parse_kallsyms,
    parse_objdump,
    rejection,
    released,
    snapshot_of,
    system_map_address,
    variant_of,
)
from tests.integration.live_stack.image_smoke import Endpoint
from tests.integration.live_stack.scenario import CellRun, ScenarioStop
from tests.integration.live_stack.tool_cells import Connect, Grants, Guest, HttpCaller, boundary_of

_TARGET = DebugTarget("cov-t", "sys-1", "run-1", "ses-1", {}, ())
_KALLSYMS = """\
ffffffff81000000 T _stext
ffffffff81200000 T vfs_read
ffffffff81200400 t vfs_read.cold
ffffffff81200800 T vfs_write
ffffffff81300000 T ksys_read
ffffffff81300100 T ksys_write
ffffffff82000000 D linux_banner
ffffffff82100000 D jiffies_64
ffffffffc0001000 t lo_release\t[loop]
ffffffffc0001200 t loop_queue_rq\t[loop]
ffffffffc0002000 t other_fn\t[other]
"""


def _truth() -> Truth:
    core, module, text = parse_kallsyms(_KALLSYMS)
    return Truth(b"Linux version 6.18.54-kdive (b@h) #1\n", core, module, text, 0xFFFFFFFFC0001000)


def test_parse_kallsyms_splits_core_and_module_text() -> None:
    core, module, text = parse_kallsyms(_KALLSYMS)
    assert core["vfs_read"] == 0xFFFFFFFF81200000 and core["linux_banner"] == 0xFFFFFFFF82000000
    assert module == {"lo_release": 0xFFFFFFFFC0001000, "loop_queue_rq": 0xFFFFFFFFC0001200}
    assert 0xFFFFFFFF82000000 not in text and text == tuple(sorted(text))


def test_parse_kallsyms_refuses_a_pointer_restricted_listing() -> None:
    with pytest.raises(AssertionError, match="pointer restriction"):
        parse_kallsyms("0000000000000000 T vfs_read\n0000000000000000 T vfs_write\n")


def test_truth_bounds_a_function_by_the_next_text_symbol() -> None:
    truth = _truth()
    assert truth.end_of("vfs_read") == 0xFFFFFFFF81200400
    assert truth.within("vfs_read", 0xFFFFFFFF812003FF)
    assert not truth.within("vfs_read", 0xFFFFFFFF81200400)
    assert not truth.within("vfs_read", 0xFFFFFFFF811FFFFF)
    with pytest.raises(AssertionError, match="names no absent"):
        truth.at("absent")


def test_system_map_address_and_hex_values() -> None:
    assert system_map_address("ffffffff81200000 T vfs_read\n", "vfs_read") == 0xFFFFFFFF81200000
    with pytest.raises(AssertionError):
        system_map_address("ffffffff81200000 T vfs_write\n", "vfs_read")
    assert hex_value("0xffffffff81200004 <vfs_read+4>") == 0xFFFFFFFF81200004
    with pytest.raises(AssertionError):
        hex_value(17)


def test_gdbstub_profile_adds_only_the_stub() -> None:
    profile = {"arch": "x86_64", "provider": {"local-libvirt": {"vcpus": 2}}}
    edited = gdbstub_profile(profile)
    assert edited["provider"] == {"local-libvirt": {"vcpus": 2, "debug": {"gdbstub": True}}}
    assert profile["provider"] == {"local-libvirt": {"vcpus": 2}}


@pytest.mark.parametrize("cross", [False, True], ids=["native", "cross-arch"])
def test_a_missing_debugger_or_dependency_blocks(cross: bool) -> None:
    # The envelope the op path really answers: the engine's error through its failure mapping.
    error = GdbMiEngine()._missing_gdb_error(is_cross_arch=cross, guest_arch="ppc64le")
    gdb = _op_failure("s", error)
    for missing in (gdb, ToolResponse.failure("s", ErrorCategory.MISSING_DEPENDENCY, detail="x")):
        with pytest.raises(ScenarioStop) as stop:
            checked(missing, "attach")
        assert stop.value.outcome is Outcome.BLOCKED
    with pytest.raises(AssertionError):
        checked(ToolResponse.failure("s", ErrorCategory.DEBUG_ATTACH_FAILURE, detail="x"), "a")


def _cells(provider: str = "local-libvirt", guest_arch: str = "x86_64") -> list[Cell]:
    return [
        c
        for c in build_contract().cells
        if c.operation in TOOLS and c.provider == provider and c.guest_arch == guest_arch
    ]


_ARCHES = {"x86_64": X86_64_KVM, "ppc64le": PPC64LE_KVM_HV}


@pytest.mark.parametrize("guest_arch", sorted(_ARCHES))
@pytest.mark.parametrize("provider", ["local-libvirt", REMOTE])
def test_rejection_covers_every_boundary_of_every_tool(provider: str, guest_arch: str) -> None:
    cells = [c for c in _cells(provider, guest_arch) if c.kind == "rejection"]
    assert len(cells) == 384
    assert not [c for c in cells if c.id.endswith("/capability")]
    pairs = {(c.operation, boundary_of(c), variant_of(c)) for c in cells}
    assert {tool for tool, _, _ in pairs} == set(TOOLS)
    for tool, boundary, variant in pairs:
        call = rejection(tool, boundary, _TARGET, variant, _ARCHES[guest_arch])
        if tool == "debug.list_sessions":
            ident = cast(Mapping[str, object], call.args["request"])["run_id"]
        else:
            ident = call.args["run_id" if tool == "debug.start_session" else "session_id"]
        own = "run-1" if tool in ("debug.list_sessions", "debug.start_session") else "ses-1"
        assert ident == (7 if boundary == "validation" else own)
        if tool == "debug.start_session":
            assert call.args["transport"] == variant
            assert variant in {"gdbstub", "drgn-live"}
        role = call.grants.roles.get("cov-t")
        filtered = (tool, boundary) in FILTERED_LIST_BOUNDARIES
        assert (call.filtered is not None) == filtered
        if boundary == "authentication":
            assert role == "viewer"
        if boundary == "authorization":
            assert role == (
                None if tool in ("debug.get_session", "debug.list_sessions") else "viewer"
            )
            assert "cov-t" in call.grants.projects
        if boundary == "project-isolation":
            assert "cov-t" not in call.grants.projects
            assert set(call.grants.roles.values()) == {"admin"}
        if boundary == "project-isolation" and not filtered:
            assert call.absent_twin is not None and call.absent_twin != call.args
            expected = "not_found" if tool == "debug.get_session" else "configuration_error"
            assert call.categories == {expected}


@pytest.mark.parametrize(("arch", "pc"), [(X86_64_KVM, "rip"), (PPC64LE_KVM_HV, "pc")])
def test_rejection_reads_the_architecture_pc(arch: DebugArch, pc: str) -> None:
    call = rejection("debug.read_registers", "authentication", _TARGET, "gdbstub", arch)
    assert call.args == {"session_id": "ses-1", "registers": [pc]}
    other = rejection("debug.read_memory", "authentication", _TARGET, "gdbstub", arch)
    assert other.args == {"session_id": "ses-1", "address": 4096, "byte_count": 8}


def test_list_sessions_control_is_a_viewer_who_knows_the_target_session() -> None:
    for boundary in ("authorization", "project-isolation"):
        control = rejection(
            "debug.list_sessions", boundary, _TARGET, "gdbstub", X86_64_KVM
        ).filtered
        assert control is not None and control.grants.roles == {"cov-t": "viewer"}
        assert asyncio.run(control.expected_item()) == "ses-1"


# --- bodies against a scripted debugger -----------------------------------------------------

_RIP = "0xffffffff81200010"
_RETURN = "0xffffffff81300020"
_Answer = Callable[[Mapping[str, object]], ToolResponse]


def _ok(status: str, **data: object) -> _Answer:
    return lambda _args: ToolResponse.success("ses-1", status, data=cast(Any, data))


@dataclass
class _Debugger:
    """The operator client and the cell's caller over one scripted debugger."""

    answers: dict[str, _Answer]
    calls: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    started: int = 0
    start_data: dict[str, object] = field(default_factory=dict)
    second_start: ToolResponse | None = None

    def answer(self, tool: str, args: Mapping[str, object]) -> ToolResponse:
        self.calls.append((tool, dict(args)))
        if tool == "debug.start_session" and self.started and self.second_start:
            return self.second_start
        if tool == "debug.start_session":
            self.started += 1
            return ToolResponse.success(
                f"ses-{self.started}", "live", data=cast(Any, self.start_data)
            )
        if tool == "debug.end_session":
            left = {"guest_execution": "running"}
            return ToolResponse.success(str(args["session_id"]), "detached", data=left)
        return self.answers[tool](args)

    async def call_tool(self, tool: str, /, **args: object) -> ToolResponse:
        return self.answer(tool, args)

    def token(self, grants: Grants) -> str:
        return "t"

    async def call(
        self, tool: str, args: Mapping[str, object], token: str, *, discover: bool = False
    ) -> ToolResponse:
        return self.answer(tool, args)


def _session(
    tool: str,
    debugger: _Debugger,
    *,
    scenario_id: str | None = None,
    provider: str = "local-libvirt",
    lane: object = None,
    platform: tuple[str, str] = ("x86_64", "kvm"),
    truth: Truth | None = None,
    kind: str = "functional",
) -> Session:
    scenario_id = scenario_id or f"tool/{tool}/gdbstub/functional"
    cell = SimpleNamespace(
        id="c",
        kind=kind,
        operation=tool,
        scenario_id=scenario_id,
        provider=provider,
        guest_arch=platform[0],
        accelerator=platform[1],
    )
    run = cast(CellRun, SimpleNamespace(cell=cell))
    guest = cast(
        Guest,
        SimpleNamespace(op=debugger, project="p", system_id="sys-1", lane=lane, key=Path("/k")),
    )
    return Session(
        run,
        guest,
        cast(HttpCaller, debugger),
        Grants("s", ("p",)),
        {"release": "6.18.54-kdive"},
        "run-1",
        Endpoint("127.0.0.1", 1),
        truth or _truth(),
        "postgresql://unused",
        Path("/fixture"),
    )


def _stopped(reason: str | None, *, timed_out: bool = False) -> _Answer:
    data: dict[str, object] = {"timed_out": timed_out}
    if reason is not None:
        data["reason"] = reason
    return lambda _args: ToolResponse.success("ses-1", "stopped", data=cast(Any, data))


def _frames(*funcs: tuple[str, str]) -> _Answer:
    frames = [{"level": i, "func": f, "addr": a} for i, (f, a) in enumerate(funcs)]
    return _ok("walked", frames=frames, frame_count=len(frames), truncated=False)


def _stop_answers(**extra: _Answer) -> dict[str, _Answer]:
    return {
        "debug.set_breakpoint": _ok("set", number="1"),
        "debug.clear_breakpoint": _ok("cleared"),
        "debug.continue": _stopped("breakpoint-hit"),
        "debug.read_registers": _ok("read", rip=_RIP, rsp="0xffffc90000a3fe00"),
        "debug.backtrace": _frames(
            (BREAK_AT, _RIP), ("ksys_read", _RETURN), ("do_syscall_64", "0xffffffff81900000")
        ),
        **extra,
    }


_PPC64LE = ("ppc64le", "kvm-hv")


def _run(
    tool: str,
    debugger: _Debugger,
    monkeypatch: pytest.MonkeyPatch,
    platform: tuple[str, str] = ("x86_64", "kvm"),
    truth: Truth | None = None,
) -> dict[str, object]:
    async def resumed(_self: Session, call: Any) -> ToolResponse:
        return cast(ToolResponse, await call)

    monkeypatch.setattr(Session, "resumed", resumed)
    session = _session(tool, debugger, platform=platform, truth=truth)

    async def body() -> dict[str, object]:
        try:
            return await BODIES[tool](session)
        finally:
            await session.end_all()

    return asyncio.run(body())


_BASE = 0xFFFFFFFF81200000
_CODE = [Instruction(_BASE + 4 * i, "push   %rbp" if i == 4 else "nop", None) for i in range(16)]


# ksys_read calls vfs_read at +0x1b and resumes at +0x20, the scripted frame 1 address.
_CALLER = [
    Instruction(0xFFFFFFFF81300000, "endbr64", None),
    Instruction(0xFFFFFFFF8130001B, "call   ffffffff81200000 <vfs_read>", _BASE),
    Instruction(0xFFFFFFFF81300020, "mov    %rax,%rbx", None),
]


def _fixture_code(monkeypatch: pytest.MonkeyPatch, code: list[Instruction] = _CODE) -> None:
    async def fixture_code(_vmlinux: Path, start: int, _stop: int) -> list[Instruction]:
        return {_BASE: code, 0xFFFFFFFF81300000: _CALLER}[start]

    monkeypatch.setattr(debug_cells, "fixture_code", fixture_code)


def _stepping(step_to: int, out_to: int) -> dict[str, _Answer]:
    landed = {"rip": _RIP}

    def registers(_args: Mapping[str, object]) -> ToolResponse:
        return ToolResponse.success("ses-1", "read", data=cast(Any, dict(landed)))

    def advance(args: Mapping[str, object]) -> ToolResponse:
        out = args["mode"] == "out"
        landed["rip"] = hex(out_to if out else step_to)
        return _stopped("function-finished" if out else "end-stepping-range")(args)

    return _stop_answers(**{"debug.read_registers": registers, "debug.advance": advance})


def test_advance_steps_to_the_fixture_boundary_then_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixture_code(monkeypatch)
    good = _Debugger(_stepping(_BASE + 0x14, int(_RETURN, 16)))
    observed = _run("debug.advance", good, monkeypatch)
    assert observed["step_matches_fixture"] is True and observed["entered_callee"] is False
    modes = [args["mode"] for tool, args in good.calls if tool == "debug.advance"]
    assert modes == ["instruction", "out"]

    skipped = _Debugger(_stepping(_BASE + 0x18, int(_RETURN, 16)))
    with pytest.raises(AssertionError, match="where the fixture binary says"):
        _run("debug.advance", skipped, monkeypatch)
    assert ("debug.end_session", {"session_id": "ses-1"}) in skipped.calls
    wrong_out = _Debugger(_stepping(_BASE + 0x14, _BASE + 0x20))
    with pytest.raises(AssertionError, match="return address"):
        _run("debug.advance", wrong_out, monkeypatch)
    # A frame 1 the binary does not call vfs_read from is caught before the step.
    frames = _frames((BREAK_AT, _RIP), ("ksys_read", "0xffffffff81300024"))
    bad_frame = _Debugger(
        {**_stepping(_BASE + 0x14, 0xFFFFFFFF81300024), "debug.backtrace": frames}
    )
    with pytest.raises(AssertionError, match="not after a vfs_read call"):
        _run("debug.advance", bad_frame, monkeypatch)


def test_next_pcs_follows_the_fixture_instruction() -> None:
    call = Instruction(_BASE + 0x10, "call   ffffffff81300000 <rw_verify_area>", 0xFFFFFFFF81300000)
    code = [*_CODE[:4], call, *_CODE[5:]]
    assert next_pcs(_CODE, _BASE + 0x10) == {_BASE + 0x14}
    assert next_pcs(code, _BASE + 0x10) == {_BASE + 0x14, 0xFFFFFFFF81300000}
    with pytest.raises(AssertionError, match="not an instruction boundary"):
        next_pcs(_CODE, _BASE + 0x11)
    ret = [*_CODE[:4], Instruction(_BASE + 0x10, "ret", None), *_CODE[5:]]
    with pytest.raises(AssertionError, match="cannot predict"):
        next_pcs(ret, _BASE + 0x10)


def test_parse_objdump_reads_addresses_text_and_targets() -> None:
    text = (
        "ffffffff81200000 <vfs_read>:\n"
        "ffffffff81200000:\tendbr64\n"
        "ffffffff81200004:\tcall   ffffffff81000100 <__fentry__>\n"
        "ffffffff81200009:\tjne    ffffffff81200040 <vfs_read+0x40>\n"
    )
    code = parse_objdump(text)
    assert [i.address for i in code] == [0xFFFFFFFF81200000, 0xFFFFFFFF81200004, 0xFFFFFFFF81200009]
    assert code[1].target == 0xFFFFFFFF81000100 and code[1].transfers()
    assert code[2].mnemonic == "jne" and not code[0].transfers()


def test_disassemble_needs_the_fixture_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture_code(monkeypatch)
    rows = [{"address": hex(i.address), "inst": i.text, "func_name": BREAK_AT} for i in _CODE]
    good = {"debug.disassemble": _ok("disassembled", instructions=rows, instruction_count=16)}
    observed = _run("debug.disassemble", _Debugger(good), monkeypatch)
    assert observed["mnemonics_agreeing"] == 16
    shifted = [{**r, "address": hex(hex_value(r["address"]) + 1)} for r in rows]
    bad = {"debug.disassemble": _ok("disassembled", instructions=shifted, instruction_count=16)}
    with pytest.raises(AssertionError, match="boundaries differ"):
        _run("debug.disassemble", _Debugger(bad), monkeypatch)


def test_list_watchpoints_compares_the_address_expression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def listed(expr: str) -> dict[str, _Answer]:
        rows = [{"number": "2", "type": "hw watchpoint", "expr": expr}]
        return {
            "debug.set_watchpoint": _ok("watching", number="2"),
            "debug.clear_watchpoint": _ok("cleared"),
            "debug.list_watchpoints": _ok("listed", count=1, watchpoints=rows),
        }

    good = listed("*(char(*)[8])0xffffffff82100000")
    assert _run("debug.list_watchpoints", _Debugger(good), monkeypatch)["count"] == 1
    with pytest.raises(AssertionError, match="listed"):
        _run("debug.list_watchpoints", _Debugger(listed("jiffies_64")), monkeypatch)


# --- unsupported cells (ADR-0878) -------------------------------------------------------------


def _run_refusal(tool: str, debugger: _Debugger, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    async def resumed(_self: Session, call: Any) -> ToolResponse:
        return cast(ToolResponse, await call)

    monkeypatch.setattr(Session, "resumed", resumed)
    session = _session(tool, debugger, kind="unsupported")

    async def body() -> dict[str, object]:
        try:
            return await REFUSALS[tool](session)
        finally:
            await session.end_all()

    return asyncio.run(body())


def _refused(code: str, **data: object) -> ToolResponse:
    return ToolResponse.failure(
        "ses-1", ErrorCategory.NOT_IMPLEMENTED, data=cast(Any, {"code": code, **data})
    )


def _refusing_advance(*, steps: bool = False, moves: bool = False) -> dict[str, _Answer]:
    """A ``debug.advance`` that refuses every single-step mode; ``out`` returns."""
    landed = {"rip": _RIP}

    def registers(_args: Mapping[str, object]) -> ToolResponse:
        return ToolResponse.success("ses-1", "read", data=cast(Any, dict(landed)))

    def advance(args: Mapping[str, object]) -> ToolResponse:
        if args["mode"] == "out":
            return _stopped("function-finished")(args)
        if moves:
            landed["rip"] = _RETURN
        if steps:
            return _stopped("end-stepping-range")(args)
        return _refused("single_step_unsupported", mode=args["mode"])

    return _stop_answers(**{"debug.read_registers": registers, "debug.advance": advance})


def test_advance_refusal_proves_each_single_step_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _Debugger(_refusing_advance())
    observed = _run_refusal("debug.advance", good, monkeypatch)
    assert observed == {
        "error_category": "not_implemented",
        "code": "single_step_unsupported",
        "modes": ["into", "over", "instruction"],
        "pc_unchanged": True,
        "out": "function-finished",
    }
    modes = [args["mode"] for tool, args in good.calls if tool == "debug.advance"]
    assert modes == ["into", "over", "instruction", "out"]
    with pytest.raises(AssertionError, match="moved the pc"):
        _run_refusal("debug.advance", _Debugger(_refusing_advance(moves=True)), monkeypatch)
    stepped = _Debugger(_refusing_advance(steps=True))
    with pytest.raises(AssertionError, match="single_step_unsupported refusal"):
        _run_refusal("debug.advance", stepped, monkeypatch)
    assert ("debug.end_session", {"session_id": "ses-1"}) in stepped.calls


def _refusing_watch(*, count: int = 0, arms: bool = False) -> dict[str, _Answer]:
    def watch(_args: Mapping[str, object]) -> ToolResponse:
        if arms:
            return ToolResponse.success("ses-1", "watching", data={"number": "2"})
        return _refused("watchpoint_unsupported")

    return {
        "debug.set_watchpoint": watch,
        "debug.list_watchpoints": _ok("listed", count=count, watchpoints=[]),
        "debug.read_memory": _ok("read", memory_hex=(10).to_bytes(8, "little").hex()),
    }


@pytest.mark.parametrize(
    "tool", ["debug.set_watchpoint", "debug.list_watchpoints", "debug.clear_watchpoint"]
)
def test_watchpoint_refusal_arms_nothing(tool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    good = _Debugger(_refusing_watch())
    assert _run_refusal(tool, good, monkeypatch) == {
        "error_category": "not_implemented",
        "code": "watchpoint_unsupported",
        "refused_call": "debug.set_watchpoint",
        "listed": 0,
        "memory_read": True,
    }
    called = [name for name, _ in good.calls]
    assert "debug.clear_watchpoint" not in called and "debug.read_memory" in called
    with pytest.raises(AssertionError, match="1 watchpoints are listed"):
        _run_refusal(tool, _Debugger(_refusing_watch(count=1)), monkeypatch)
    with pytest.raises(AssertionError, match="watchpoint_unsupported refusal"):
        _run_refusal(tool, _Debugger(_refusing_watch(arms=True)), monkeypatch)


def _refusing_modules(code: str) -> dict[str, _Answer]:
    return {
        "debug.list_modules": lambda _args: _refused(code),
        "debug.load_module_symbols": lambda _args: _refused(code),
        "debug.read_memory": _ok("read", memory_hex=(10).to_bytes(8, "little").hex()),
    }


@pytest.mark.parametrize("tool", ["debug.list_modules", "debug.load_module_symbols"])
def test_module_refusal_checks_the_code(tool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    good = _Debugger(_refusing_modules("module_memory_unsupported"))
    assert _run_refusal(tool, good, monkeypatch) == {
        "error_category": "not_implemented",
        "code": "module_memory_unsupported",
        "memory_read": True,
    }
    called = {name for name, _ in good.calls}
    assert "debug.read_memory" in called
    assert called & {"debug.list_modules", "debug.load_module_symbols"} == {tool}
    other = _Debugger(_refusing_modules("single_step_unsupported"))
    with pytest.raises(AssertionError, match="refused with code"):
        _run_refusal(tool, other, monkeypatch)


@pytest.mark.parametrize(("kind", "ran"), [("functional", "body"), ("unsupported", "refusal")])
def test_functional_routes_an_unsupported_cell_to_its_refusal(
    kind: str, ran: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    debugger = _Debugger({})
    lane = SimpleNamespace(provider="local-libvirt")
    session = _session("debug.set_watchpoint", debugger, lane=lane, kind=kind)

    async def body(_s: Session) -> dict[str, object]:
        return {"ran": "body"}

    async def refusal(_s: Session) -> dict[str, object]:
        return {"ran": "refusal"}

    async def boot(*_args: object) -> tuple[str, Endpoint]:
        return "run-1", Endpoint("127.0.0.1", 1)

    async def truth(*_args: object) -> Truth:
        return _truth()

    monkeypatch.setitem(BODIES, "debug.set_watchpoint", body)
    monkeypatch.setitem(REFUSALS, "debug.set_watchpoint", refusal)
    monkeypatch.setattr(debug_cells, "boot", boot)
    monkeypatch.setattr(debug_cells, "read_truth", truth)
    observed = asyncio.run(
        debug_cells.functional(
            session.run,
            cast(HttpCaller, debugger),
            Path("/fixture"),
            {"release": "6.18.54-kdive"},
            "postgresql://unused",
            session.guest,
        )
    )
    assert observed == {"tool": "debug.set_watchpoint", "ran": ran}


def _interrupted(halted_by: str, reason: str | None) -> _Answer:
    data: dict[str, object] = {"timed_out": False, "halted_by": halted_by}
    if reason is not None:
        data["reason"] = reason
    return lambda _args: ToolResponse.success("ses-1", "stopped", data=cast(Any, data))


def _background(reply_stops: bool = False) -> _Answer:
    """``debug.continue``: a non-waiting one runs, except that the breakpoint arm's (the second)
    carries the hit in its reply when ``reply_stops``; a waiting one reports the hit."""
    background: list[Mapping[str, object]] = []

    def answer(args: Mapping[str, object]) -> ToolResponse:
        if args.get("wait") is not False:
            return _stopped("breakpoint-hit")(args)
        background.append(args)
        if reply_stops and len(background) == 2:
            return _stopped("breakpoint-hit")(args)
        return ToolResponse.success("ses-1", "running")

    return answer


def _guest_answers(monkeypatch: pytest.MonkeyPatch, *states: bool) -> None:
    replies = iter(states)

    async def answers(_endpoint: Endpoint, timeout: float = 5.0) -> bool:
        return next(replies)

    async def answers_again(_endpoint: Endpoint) -> bool:
        return True

    monkeypatch.setattr(debug_cells, "answers", answers)
    monkeypatch.setattr(debug_cells, "answers_again", answers_again)


@pytest.mark.parametrize(
    ("reply_stops", "path"), [(False, "waiting_continue"), (True, "resume_reply")]
)
def test_interrupt_halts_a_guest_left_running(
    reply_stops: bool, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _guest_answers(monkeypatch, True, False, True)
    answers = _stop_answers(
        **{
            "debug.continue": _background(reply_stops),
            "debug.interrupt": _interrupted("interrupt", "signal-received"),
        }
    )
    debugger = _Debugger(answers)
    observed = _run("debug.interrupt", debugger, monkeypatch)
    assert observed == {
        "halted_by": "interrupt",
        "reason": "signal-received",
        "breakpoint_path": path,
        "ended_running": True,
    }
    continues = [args for tool, args in debugger.calls if tool == "debug.continue"]
    assert [c.get("wait") for c in continues][0] is False
    assert debugger.calls[-1][0] == "debug.end_session"


@pytest.mark.parametrize(
    ("halted_by", "reason"),
    [("already_halted", None), ("attach", None), ("stop_event", "breakpoint-hit")],
)
def test_interrupt_needs_its_own_halt(
    halted_by: str, reason: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _guest_answers(monkeypatch, True, False, True)
    answers = _stop_answers(
        **{"debug.continue": _background(), "debug.interrupt": _interrupted(halted_by, reason)}
    )
    with pytest.raises(AssertionError, match="the interrupt reported"):
        _run("debug.interrupt", _Debugger(answers), monkeypatch)


def test_interrupt_needs_the_guest_running_between_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _guest_answers(monkeypatch, False)
    answers = _stop_answers(
        **{
            "debug.continue": _background(),
            "debug.interrupt": _interrupted("interrupt", "signal-received"),
        }
    )
    with pytest.raises(AssertionError, match="does not run between calls"):
        _run("debug.interrupt", _Debugger(answers), monkeypatch)


def test_interrupt_needs_a_clean_running_end(monkeypatch: pytest.MonkeyPatch) -> None:
    _guest_answers(monkeypatch, True, False, True)

    class _Unknown(_Debugger):
        def answer(self, tool: str, args: Mapping[str, object]) -> ToolResponse:
            if tool == "debug.end_session":
                self.calls.append((tool, dict(args)))
                return ToolResponse.success(
                    str(args["session_id"]), "detached", data={"guest_execution": "unknown"}
                )
            return super().answer(tool, args)

    answers = _stop_answers(
        **{
            "debug.continue": _background(),
            "debug.interrupt": _interrupted("interrupt", "signal-received"),
        }
    )
    with pytest.raises(AssertionError, match="did not leave the guest running"):
        _run("debug.interrupt", _Unknown(answers), monkeypatch)


def test_continue_needs_a_breakpoint_hit_in_vfs_read(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run("debug.continue", _Debugger(_stop_answers()), monkeypatch)["rip_in"] == BREAK_AT
    elsewhere = _ok("read", rip="0xffffffff81200800")
    outside = _Debugger(_stop_answers(**{"debug.read_registers": elsewhere}))
    with pytest.raises(AssertionError, match="not in vfs_read"):
        _run("debug.continue", outside, monkeypatch)
    timed = _Debugger(_stop_answers(**{"debug.continue": _stopped(None, timed_out=True)}))
    with pytest.raises(AssertionError, match="timed out"):
        _run("debug.continue", timed, monkeypatch)


def test_clear_breakpoint_needs_the_workload_to_run_on(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = _stop_answers(
        **{
            "debug.list_breakpoints": _ok("listed", count=0),
            "debug.continue": _stopped("signal-received", timed_out=True),
        }
    )
    assert _run("debug.clear_breakpoint", _Debugger(answers), monkeypatch)["listed"] == 0
    answers["debug.continue"] = _stopped("breakpoint-hit")
    with pytest.raises(AssertionError, match="before its timeout"):
        _run("debug.clear_breakpoint", _Debugger(answers), monkeypatch)


def _listing(*rows: tuple[str, str, str]) -> ToolResponse:
    listed = [{"number": n, "type": "breakpoint", "func": f, "addr": a} for n, f, a in rows]
    return _ok("listed", count=len(listed), breakpoints=listed)({})


_VFS_WRITE = ("2", "vfs_write", "0xffffffff81200810")


def _list_breakpoints(*listings: ToolResponse) -> _Debugger:
    numbers = iter(("1", "2"))
    answers = iter(listings)
    return _Debugger(
        _stop_answers(
            **{
                "debug.set_breakpoint": lambda _a: _ok("set", number=next(numbers))(_a),
                "debug.list_breakpoints": lambda _a: next(answers),
            }
        )
    )


def test_list_breakpoints_matches_the_installed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    debugger = _list_breakpoints(_listing(("1", BREAK_AT, _RIP), _VFS_WRITE), _listing(_VFS_WRITE))
    observed = _run("debug.list_breakpoints", debugger, monkeypatch)
    assert observed == {"counts": [2, 1], "numbers_match": True, "addr_within_kallsyms": True}
    assert ("debug.clear_breakpoint", {"session_id": "ses-1", "number": "1"}) in debugger.calls


def _two_locations(second: tuple[str, str]) -> ToolResponse:
    listed = [(BREAK_AT, _RIP), second]
    first = {
        "number": "1",
        "type": "breakpoint",
        "addr": "<MULTIPLE>",
        "locations": [
            {"number": f"1.{i}", "func": f, "addr": a} for i, (f, a) in enumerate(listed, 1)
        ],
    }
    row = {"number": "2", "type": "breakpoint", "func": "vfs_write", "addr": _VFS_WRITE[2]}
    return _ok("listed", count=2, breakpoints=[first, row])({})


def test_list_breakpoints_accepts_every_location_inside_the_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    debugger = _list_breakpoints(_two_locations((BREAK_AT, _RIP)), _listing(_VFS_WRITE))
    observed = _run("debug.list_breakpoints", debugger, monkeypatch)
    assert observed == {"counts": [2, 1], "numbers_match": True, "addr_within_kallsyms": True}


@pytest.mark.parametrize(
    ("second", "message"),
    [
        ((BREAK_AT, "0xffffffff81200400"), "not in vfs_read"),
        (("ksys_read", _RIP), "breakpoint 1 is"),
    ],
    ids=["address", "function"],
)
def test_list_breakpoints_checks_every_location(
    second: tuple[str, str], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    debugger = _list_breakpoints(_two_locations(second), _listing(_VFS_WRITE))
    with pytest.raises(AssertionError, match=message):
        _run("debug.list_breakpoints", debugger, monkeypatch)


@pytest.mark.parametrize(
    "change",
    [
        {"func": BREAK_AT},
        {"addr": _RIP},
        {"locations": [{"number": "1.1", "func": BREAK_AT, "addr": _RIP}] * 2},
        {"locations": [{"number": "9.1", "func": BREAK_AT, "addr": _RIP}]},
    ],
    ids=["row-func", "row-addr", "repeated-location", "foreign-location"],
)
def test_list_breakpoints_needs_a_consistent_multiple_location_row(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = _two_locations((BREAK_AT, _RIP))
    rows = cast(list[dict[str, Any]], listed.data["breakpoints"])
    rows[0].update(change)
    debugger = _list_breakpoints(listed, _listing(_VFS_WRITE))
    with pytest.raises(AssertionError, match="breakpoint 1 is"):
        _run("debug.list_breakpoints", debugger, monkeypatch)


def test_list_breakpoints_needs_the_address_inside_the_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = ("1", BREAK_AT, "0xffffffff81200400")
    debugger = _list_breakpoints(_listing(outside, _VFS_WRITE), _listing(_VFS_WRITE))
    with pytest.raises(AssertionError, match="not in vfs_read"):
        _run("debug.list_breakpoints", debugger, monkeypatch)
    assert debugger.calls[-1][0] == "debug.end_session"


@pytest.mark.parametrize(
    "row",
    [
        {"number": "1", "type": "hw watchpoint", "func": BREAK_AT, "addr": _RIP},
        {"number": "1", "type": "breakpoint", "func": "ksys_read", "addr": _RIP},
    ],
    ids=["kind", "function"],
)
def test_list_breakpoints_needs_the_installed_kind_and_function(
    row: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    second = {"number": "2", "type": "breakpoint", "func": "vfs_write", "addr": _VFS_WRITE[2]}
    wrong = _ok("listed", count=2, breakpoints=[row, second])({})
    debugger = _list_breakpoints(wrong, _listing(_VFS_WRITE))
    with pytest.raises(AssertionError, match="breakpoint 1 is"):
        _run("debug.list_breakpoints", debugger, monkeypatch)


def test_list_breakpoints_needs_the_cleared_row_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    first = ("1", BREAK_AT, _RIP)
    debugger = _list_breakpoints(_listing(first, _VFS_WRITE), _listing(first))
    with pytest.raises(AssertionError, match="listed"):
        _run("debug.list_breakpoints", debugger, monkeypatch)


_ENTRY = "0xffffffff81200000"
_ARGS = {"file": "0xffff888004c1e300", "buf": '0x55d0c0de1000 "x"', "count": "16384", "pos": "0x0"}
_REGISTERS = {"rdi": "0xffff888004c1e300", "rsi": "0x55d0c0de1000", "rdx": "0x4000", "rcx": "0x0"}


def _read_frame(
    args: Mapping[str, str] = _ARGS,
    registers: Mapping[str, str] = _REGISTERS,
    local: str = "ret",
    rip: str = _ENTRY,
) -> _Debugger:
    rows = [{"name": n, "type": "t", "value": v} for n, v in args.items()]
    frame = {"func": BREAK_AT, "addr": rip, "args": rows, "locals": [{"name": local}]}
    return _Debugger(
        _stop_answers(
            **{
                "debug.read_registers": _ok("read", rip=rip, **registers),
                "debug.read_frame": _ok("read", level=0, frame=frame, truncated=False),
            }
        )
    )


def test_read_frame_compares_vfs_read_args(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = _run("debug.read_frame", _read_frame(), monkeypatch)
    assert observed == {
        "frame0": BREAK_AT,
        "args": ["file", "buf", "count", "pos"],
        "entry_values": 0,
        "registers_match": True,
    }


def _with_entry_values(args: Mapping[str, str]) -> dict[str, str]:
    """Each parameter followed by its gdb ``@entry`` row, as gdb 17 lists them at an entry stop."""
    return {key: value for n, v in args.items() for key, value in ((n, v), (f"{n}@entry", v))}


def test_read_frame_sets_entry_values_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = _run("debug.read_frame", _read_frame(args=_with_entry_values(_ARGS)), monkeypatch)
    assert observed["entry_values"] == 4
    assert observed["args"] == ["file", "buf", "count", "pos"]


def test_read_frame_needs_entry_values_at_the_registers(monkeypatch: pytest.MonkeyPatch) -> None:
    args = _with_entry_values(_ARGS) | {"count@entry": "16"}
    debugger = _read_frame(args=args)
    with pytest.raises(AssertionError, match="count@entry is not rdx"):
        _run("debug.read_frame", debugger, monkeypatch)
    assert debugger.calls[-1][0] == "debug.end_session"


@pytest.mark.parametrize(
    ("debugger", "message"),
    [
        (_read_frame(args=dict(reversed(_ARGS.items()))), "arguments are"),
        (_read_frame(args=_ARGS | {"buf": "<optimized out>"}), "buf reads"),
        (_read_frame(args=_ARGS | {"count": "16"}), "count is not rdx"),
        (
            _read_frame(
                args=_ARGS | {"buf": "0xffff888000001000"},
                registers=_REGISTERS | {"rsi": "0xffff888000001000"},
            ),
            "buf is not a user pointer",
        ),
        (_read_frame(local="tmp"), r"no \['ret'\] local: the locals are \['tmp'\]"),
        (_read_frame(rip=_RIP), "entry"),
    ],
    ids=["order", "optimized-out", "count", "kernel-buf", "no-ret", "past-entry"],
)
def test_read_frame_needs_the_entry_arguments(
    debugger: _Debugger, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AssertionError, match=message):
        _run("debug.read_frame", debugger, monkeypatch)
    assert debugger.calls[-1][0] == "debug.end_session"


# A ppc64le guest: kallsyms above the Book3S-64 kernel base, the stop past the ELFv2 entry.
_PPC_KALLSYMS = """\
c000000000010000 T _stext
c000000000600000 T vfs_read
c000000000600400 T vfs_write
c000000000700000 T ksys_read
c000000002000000 D linux_banner
"""
_PPC_PC = "0xc000000000600010"
_PPC_REGISTERS = {
    "r3": "0xc000000004c1e300",
    "r4": "0x7fffc0de1000",
    "r5": "0x4000",
    "r6": "0x0",
}


def _ppc_run(tool: str, debugger: _Debugger, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    core, module, text = parse_kallsyms(_PPC_KALLSYMS)
    truth = Truth(b"Linux version 6.18.54-kdive (b@h) #1\n", core, module, text, 0)
    return _run(tool, debugger, monkeypatch, _PPC64LE, truth)


def _ppc_stop(**extra: _Answer) -> _Debugger:
    frames = _frames(
        (BREAK_AT, _PPC_PC),
        ("ksys_read", "0xc000000000700020"),
        ("system_call_exception", "0xc000000000030000"),
    )
    registers = _ok("read", pc=_PPC_PC, r1="0xc000000012345e00", **_PPC_REGISTERS)
    answers = {"debug.backtrace": frames, "debug.read_registers": registers, **extra}
    return _Debugger(_stop_answers(**answers))


def test_read_registers_uses_the_ppc64le_row(monkeypatch: pytest.MonkeyPatch) -> None:
    debugger = _ppc_stop()
    observed = _ppc_run("debug.read_registers", debugger, monkeypatch)
    assert observed == {"pc_in": BREAK_AT, "r1_kernel": True}
    assert ("debug.read_registers", {"session_id": "ses-1", "registers": ["pc", "r1"]}) in (
        debugger.calls
    )
    user_stack = _ppc_stop(**{"debug.read_registers": _ok("read", pc=_PPC_PC, r1="0x7fffc0de1000")})
    with pytest.raises(AssertionError, match="r1 is not a kernel address"):
        _ppc_run("debug.read_registers", user_stack, monkeypatch)


def _ppc_read_frame(registers: Mapping[str, str] = _PPC_REGISTERS) -> _Debugger:
    """The frame of the native ppc64le run: the four arguments and no local."""
    args = dict(zip(("file", "buf", "count", "pos"), _PPC_REGISTERS.values(), strict=True))
    rows = [{"name": n, "type": "t", "value": v} for n, v in args.items()]
    frame = {"func": BREAK_AT, "addr": _PPC_PC, "args": rows, "locals": []}
    return _ppc_stop(
        **{
            "debug.read_registers": _ok("read", pc=_PPC_PC, **registers),
            "debug.read_frame": _ok("read", level=0, frame=frame, truncated=False),
        }
    )


def test_read_frame_uses_the_elfv2_registers(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stop is at vfs_read+0x10: gdb places the breakpoint past the ELFv2 entry.
    observed = _ppc_run("debug.read_frame", _ppc_read_frame(), monkeypatch)
    assert observed["registers_match"] is True
    changed = _ppc_read_frame(_PPC_REGISTERS | {"r4": "0x7fffc0de2000"})
    with pytest.raises(AssertionError, match="buf is not r4"):
        _ppc_run("debug.read_frame", changed, monkeypatch)


def test_backtrace_uses_the_ppc64le_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = _ppc_run("debug.backtrace", _ppc_stop(), monkeypatch)
    assert observed == {"frames": 3, "frame0": BREAK_AT, "caller": "ksys_read"}
    x86_walk = _frames(
        (BREAK_AT, _PPC_PC), ("ksys_read", "0xc000000000700020"), ("do_syscall_64", "0xc0")
    )
    with pytest.raises(AssertionError, match="syscall entry"):
        _ppc_run("debug.backtrace", _ppc_stop(**{"debug.backtrace": x86_walk}), monkeypatch)
    x86_caller = _frames(
        (BREAK_AT, _PPC_PC), ("__x64_sys_read", "0xc0"), ("system_call_exception", "0xc0")
    )
    with pytest.raises(AssertionError, match="caller is '__x64_sys_read'"):
        _ppc_run("debug.backtrace", _ppc_stop(**{"debug.backtrace": x86_caller}), monkeypatch)


def test_load_module_symbols_resolves_a_loop_function(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = {"done": False}

    def resolve(_args: Mapping[str, object]) -> ToolResponse:
        if not loaded["done"]:
            return ToolResponse.failure("ses-1", ErrorCategory.SYMBOL_NOT_FOUND, detail="x")
        return _ok("resolved", address="0xffffffffc0001200")(_args)

    def load(args: Mapping[str, object]) -> ToolResponse:
        loaded["done"] = True
        assert args["expected_base"] == 0xFFFFFFFFC0001000
        return _ok("loaded", base_address="0xffffffffc0001000", symbols_loaded=True)(args)

    answers: dict[str, _Answer] = {
        "debug.resolve_symbol": resolve,
        "debug.load_module_symbols": load,
    }
    observed = _run("debug.load_module_symbols", _Debugger(answers), monkeypatch)
    assert observed["resolves_to_kallsyms"] is True
    early = {**answers, "debug.resolve_symbol": _ok("resolved", address="0xffffffffc0001200")}
    with pytest.raises(AssertionError, match="before its module"):
        _run("debug.load_module_symbols", _Debugger(early), monkeypatch)


def test_read_memory_must_equal_the_guest_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    banner = _truth().version
    good = {"debug.read_memory": _ok("read", memory_hex=banner.hex())}
    assert _run("debug.read_memory", _Debugger(good), monkeypatch)["matches"] is True
    bad = {"debug.read_memory": _ok("read", memory_hex=(b"X" + banner[1:]).hex())}
    with pytest.raises(AssertionError, match="differs from /proc/version"):
        _run("debug.read_memory", _Debugger(bad), monkeypatch)


def test_an_admitted_second_attach_is_still_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    def session(_args: Mapping[str, object]) -> ToolResponse:
        data = {"transport": "gdbstub", "run_id": "run-1", "system_id": "sys-1"}
        return ToolResponse.success("ses-1", "live", data=cast(Any, data))

    debugger = _Debugger(_stop_answers(**{"debug.get_session": session}))
    with pytest.raises(AssertionError, match="second gdbstub attach"):
        _run("debug.start_session", debugger, monkeypatch)
    ended = {args["session_id"] for tool, args in debugger.calls if tool == "debug.end_session"}
    assert ended == {"ses-1", "ses-2"}


def test_set_watchpoint_must_watch_the_kallsyms_address(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter((10, 11))

    def memory(_args: Mapping[str, object]) -> ToolResponse:
        return _ok("read", memory_hex=next(ticks).to_bytes(8, "little").hex())(_args)

    def answers(expr: str) -> dict[str, _Answer]:
        return {
            "debug.read_memory": memory,
            "debug.set_watchpoint": _ok("watching", number="2", expr=expr),
            "debug.continue": _stopped("watchpoint-trigger"),
            "debug.clear_watchpoint": _ok("cleared"),
        }

    good = answers("*(char(*)[8])0xffffffff82100000")
    assert _run("debug.set_watchpoint", _Debugger(good), monkeypatch)["value_increased"] is True
    ticks = iter((10, 11))
    with pytest.raises(AssertionError, match="not on jiffies_64"):
        _run("debug.set_watchpoint", _Debugger(answers("*(char(*)[8])0x1000")), monkeypatch)


def _threads(count: int) -> ToolResponse:
    rows = [{"id": str(n), "details": f"CPU#{n - 1} [halted]"} for n in range(1, count + 1)]
    data = {"threads": rows, "thread_count": count, "current_thread_id": "1"}
    return ToolResponse.success("ses-1", "listed", data=cast(Any, data))


def _thread_answers(count: int) -> dict[str, _Answer]:
    """A scripted debugger whose gdbstub lists ``count`` vCPUs and honours a selection."""
    chosen: list[object] = [None]

    def select(args: Mapping[str, object]) -> ToolResponse:
        if isinstance(args["thread_id"], int) and args["thread_id"] > count:
            return ToolResponse.failure(
                "ses-1",
                ErrorCategory.DEBUG_ATTACH_FAILURE,
                detail="no such thread",
                data={"code": "unknown_thread"},
            )
        chosen[0] = args["thread_id"]
        status = "cleared" if chosen[0] is None else "selected"
        data = {"thread_id": None if chosen[0] is None else str(chosen[0])}
        return ToolResponse.success("ses-1", status, data=cast(Any, data))

    def listing(_args: Mapping[str, object]) -> ToolResponse:
        listed = _threads(count)
        if chosen[0] is not None:
            listed.data["selected_thread_id"] = str(chosen[0])
        return listed

    def registers(_args: Mapping[str, object]) -> ToolResponse:
        data = {"rip": _RIP, "rsp": "0xffffc90000a3fe00", "thread_id": str(chosen[0] or 1)}
        return ToolResponse.success("ses-1", "read", data=cast(Any, data))

    def walk(_args: Mapping[str, object]) -> ToolResponse:
        return ToolResponse.success("ses-1", "walked", data={"thread_id": "1"})

    return _stop_answers(
        **{
            "debug.backtrace": walk,
            "debug.list_threads": listing,
            "debug.select_thread": select,
            "debug.read_registers": registers,
        }
    )


def test_select_thread_blocks_on_a_one_vcpu_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ScenarioStop, match="needs two") as stop:
        _run("debug.select_thread", _Debugger(_thread_answers(1)), monkeypatch)
    assert stop.value.outcome is Outcome.BLOCKED


def test_select_thread_selects_the_other_vcpu(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run("debug.select_thread", _Debugger(_thread_answers(2)), monkeypatch)
    assert result["selected"] == "2" and result["threads"] == 2


# --- the remote lane (#3113) ----------------------------------------------------------------

_REMOTE_START = "tool/remote-libvirt/debug.start_session/drgn-live/functional"


def test_gdbstub_profile_leaves_a_remote_profile_alone() -> None:
    profile = {"arch": "x86_64", "provider": {REMOTE: {"base_image_volume": "v"}}}
    edited = gdbstub_profile(profile)
    assert edited == profile and edited is not profile
    assert edited["provider"] is not profile["provider"]


def test_variant_reads_local_and_remote_ids() -> None:
    starts = [
        c
        for c in build_contract().cells
        if c.operation == "debug.start_session" and c.guest_arch == "x86_64"
    ]
    assert {c.provider for c in starts} == {"local-libvirt", REMOTE}
    assert {variant_of(c) for c in starts} == {"gdbstub", "drgn-live"}
    session = _session(
        "debug.start_session", _Debugger({}), scenario_id=_REMOTE_START, provider=REMOTE
    )
    assert session.variant == "drgn-live"


def _drgn_session(debugger: _Debugger, provider: str) -> Session:
    scenario = _REMOTE_START if provider == REMOTE else None
    scenario = scenario or "tool/debug.start_session/drgn-live/functional"
    return _session("debug.start_session", debugger, scenario_id=scenario, provider=provider)


def _run_session(session: Session) -> dict[str, object]:
    async def body() -> dict[str, object]:
        try:
            return await BODIES["debug.start_session"](session)
        finally:
            await session.end_all()

    return asyncio.run(body())


_UNLOADABLE = {"missing_debuginfo": {"reason": "debuginfo_unloadable", "missing": ["vmlinux"]}}


def _drgn_record(_args: Mapping[str, object]) -> ToolResponse:
    data = {"transport": "drgn-live", "run_id": "run-1", "system_id": "sys-1"}
    return ToolResponse.success("ses-1", "live", data=cast(Any, data))


def test_remote_drgn_live_fails_when_uploaded_symbols_are_unloadable() -> None:
    debugger = _Debugger({"debug.get_session": _drgn_record}, start_data=dict(_UNLOADABLE))
    with pytest.raises(AssertionError, match="without debuginfo"):
        _run_session(_drgn_session(debugger, REMOTE))
    ended = [args["session_id"] for tool, args in debugger.calls if tool == "debug.end_session"]
    assert ended == ["ses-1"]


def test_remote_drgn_live_without_an_upload_still_fails() -> None:
    warning = {"reason": "missing_debuginfo", "missing": ["vmlinux"]}
    debugger = _Debugger(
        {"debug.get_session": _drgn_record}, start_data={"missing_debuginfo": warning}
    )
    with pytest.raises(AssertionError, match="without debuginfo"):
        _run_session(_drgn_session(debugger, REMOTE))


def test_local_drgn_live_warning_still_fails() -> None:
    debugger = _Debugger({"debug.get_session": _drgn_record}, start_data=dict(_UNLOADABLE))
    with pytest.raises(AssertionError, match="without debuginfo"):
        _run_session(_drgn_session(debugger, "local-libvirt"))


def test_remote_drgn_live_without_warning_runs_the_assertions() -> None:
    report = {"report": {"sysinfo": {"release": "6.18.54-kdive"}}}
    second = ToolResponse.failure("x", ErrorCategory.TRANSPORT_CONFLICT, detail="busy")
    debugger = _Debugger(
        {"debug.get_session": _drgn_record, "introspect.run": _ok("ran", **report)},
        second_start=second,
    )
    observed = _run_session(_drgn_session(debugger, REMOTE))
    assert observed["release_matches"] is True
    assert ("introspect.run", {"session_id": "ses-1", "helper": "sysinfo"}) in debugger.calls


_DOMAIN = (
    '<domain xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0"><qemu:commandline>'
    '<qemu:arg value="-S"/><qemu:arg value="-gdb"/><qemu:arg value="tcp:192.0.2.10:5901"/>'
    "</qemu:commandline></domain>"
)


def test_gdbstub_endpoint_reads_the_qemu_argument() -> None:
    assert gdbstub_endpoint(_DOMAIN) == ("192.0.2.10", 5901)
    for xml in (
        "<domain/>",
        _DOMAIN.replace("tcp:192.0.2.10:5901", "unix:/run/gdb.sock"),
        _DOMAIN.replace('value="-gdb"', 'value="-s"'),
    ):
        with pytest.raises(AssertionError, match="no -gdb tcp"):
            gdbstub_endpoint(xml)


_TRANSPORT = Transport("op@provider", "192.0.2.10", 5901)


def _scripted_sockets(
    monkeypatch: pytest.MonkeyPatch, *reads: dict[str, int]
) -> list[dict[str, int]]:
    """``sockets`` answering ``reads`` in order (the last one repeats); returns the reads seen."""
    seen: list[dict[str, int]] = []
    queue = list(reads)

    def sockets(t: Transport) -> dict[str, int]:
        assert t is _TRANSPORT
        read = queue.pop(0) if len(queue) > 1 else queue[0]
        seen.append(read)
        return read

    monkeypatch.setattr(debug_cells, "sockets", sockets)
    monkeypatch.setattr(debug_cells, "_SETTLE_DELAY_S", 0.0)
    return seen


def _scripted_rows(monkeypatch: pytest.MonkeyPatch, *rows: list[tuple[str, str]]) -> None:
    queue = list(rows)

    async def records(_db_url: str, run_id: str) -> list[tuple[str, str]]:
        assert run_id == "run-1"
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(debug_cells, "_records", records)


_NONE = {"provider": 0, "server": 0}
_ONE = {"provider": 1, "server": 1}
_DETACHED = [("ses-1", "detached")]


def _released(debugger: _Debugger) -> dict[str, object]:
    session = _session("debug.get_session", debugger, provider=REMOTE)
    return asyncio.run(released(session, _TRANSPORT))


def test_released_sees_the_calibration_attach_and_its_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _scripted_sockets(monkeypatch, _NONE, _ONE, _NONE)
    _scripted_rows(monkeypatch, _DETACHED)
    debugger = _Debugger({"debug.read_registers": _ok("read", rip=_RIP)})
    assert _released(debugger) == {"after": _NONE, "attached": _ONE, "sessions_open": 0}
    assert seen == [_NONE, _ONE, _NONE]
    assert [tool for tool, _ in debugger.calls if tool.endswith("_session")] == [
        "debug.start_session",
        "debug.end_session",
    ]


@pytest.mark.parametrize(
    ("reads", "rows", "message"),
    [
        ((_ONE,), [_DETACHED], "expected 0"),
        (({"provider": 0, "server": 1},), [_DETACHED], "expected 0"),
        ((_NONE, {"provider": 1, "server": 0}), [_DETACHED], "expected 1"),
        ((_NONE,), [[("ses-1", "live")]], "still open"),
        ((_NONE,), [[]], "still open"),
    ],
    ids=["leftover", "leftover-server", "server-elsewhere", "open-row", "no-rows"],
)
def test_released_fails_on_a_live_or_unseen_transport(
    reads: tuple[dict[str, int], ...],
    rows: list[list[tuple[str, str]]],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_sockets(monkeypatch, *reads)
    _scripted_rows(monkeypatch, *rows)
    debugger = _Debugger({"debug.read_registers": _ok("read", rip=_RIP)})
    with pytest.raises(AssertionError, match=message):
        _released(debugger)


def test_functional_ends_the_calibration_session_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_sockets(monkeypatch, _NONE, {"provider": 1, "server": 0})
    _scripted_rows(monkeypatch, _DETACHED)
    debugger = _Debugger({"debug.read_registers": _ok("read", rip=_RIP)})
    lane = SimpleNamespace(provider=REMOTE, xml=lambda _system: _DOMAIN)
    session = _session("debug.get_session", debugger, provider=REMOTE, lane=lane)

    async def body(s: Session) -> dict[str, object]:
        return {"body": True}

    async def boot(*_args: object) -> tuple[str, Endpoint]:
        return "run-1", Endpoint("127.0.0.1", 1)

    async def truth(*_args: object) -> Truth:
        return _truth()

    monkeypatch.setitem(BODIES, "debug.get_session", body)
    monkeypatch.setattr(debug_cells, "boot", boot)
    monkeypatch.setattr(debug_cells, "read_truth", truth)
    monkeypatch.setattr(debug_cells, "transport_of", lambda _guest: _TRANSPORT)
    with pytest.raises(AssertionError, match="expected 1"):
        asyncio.run(
            debug_cells.functional(
                session.run,
                cast(HttpCaller, debugger),
                Path("/fixture"),
                {"release": "6.18.54-kdive"},
                "postgresql://unused",
                session.guest,
            )
        )
    started = [tool for tool, _ in debugger.calls if tool == "debug.start_session"]
    ended = [args["session_id"] for tool, args in debugger.calls if tool == "debug.end_session"]
    assert started and ended == ["ses-1"]


def test_snapshot_reads_the_lane_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    def defined(system_id: str, connect: object) -> bool:
        seen.append((system_id, connect))
        return False

    async def project(_db_url: str, project: str) -> dict[str, list[object]]:
        return {"p": [project]}

    async def jobs(_db_url: str, *ids: str) -> list[object]:
        return list(ids)

    monkeypatch.setattr(debug_cells, "domain_defined", defined)
    monkeypatch.setattr(debug_cells, "project_state", project)
    monkeypatch.setattr(debug_cells, "named_jobs", jobs)
    connect = object()
    state = asyncio.run(snapshot_of("db", _TARGET, cast(Connect, connect))())
    expected = {
        "project": {"p": ["cov-t"]},
        "jobs": ["cov-t", "sys-1", "run-1"],
        "domain_defined": False,
    }
    assert state == expected
    assert seen == [("sys-1", connect)]


def test_debug_target_is_cached_per_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    prepared: list[str] = []

    async def prepare(run: CellRun, *_args: object) -> DebugTarget:
        prepared.append(run.cell.provider)
        return DebugTarget("cov-t", f"sys-{run.cell.provider}", "run-1", "ses-1", {}, ())

    monkeypatch.setattr(debug_cells, "_prepare_target", prepare)
    monkeypatch.setattr(debug_cells, "_TARGETS", {})

    def target(provider: str) -> DebugTarget:
        cell = SimpleNamespace(provider=provider)
        run = cast(CellRun, SimpleNamespace(cell=cell, writer=None, observed={}, artifacts=[]))
        issuer = cast(OidcIssuer, None)
        return asyncio.run(debug_target(run, "http://stack", issuer, "db", lambda: (Path(), {})))

    local, remote, again = target("local-libvirt"), target(REMOTE), target(REMOTE)
    assert (local.system_id, remote.system_id) == ("sys-local-libvirt", f"sys-{REMOTE}")
    assert again is remote and prepared == ["local-libvirt", REMOTE]


@dataclass
class _Writer:
    """An evidence writer that keeps each artifact payload in memory."""

    written: list[dict[str, object]] = field(default_factory=list)

    def artifact(self, payload: dict[str, object]) -> str:
        self.written.append(payload)
        return f"artifact-{len(self.written)}"


def test_remote_target_records_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    expected: list[int] = []

    async def settle(t: Transport, count: int) -> dict[str, int]:
        assert t is _TRANSPORT
        expected.append(count)
        return {"provider": count, "server": count}

    async def boot(*_args: object) -> tuple[str, Endpoint]:
        return "run-1", Endpoint("127.0.0.1", 1)

    debugger = _Debugger({"debug.read_registers": _ok("read", rip=_RIP)})
    lane = SimpleNamespace(provider=REMOTE, xml=lambda _system: _DOMAIN)
    guest = SimpleNamespace(op=debugger, project="p", system_id="sys-1", lane=lane)
    host = {"host_os": "rocky:10.2", "host_arch": "x86_64"}

    async def frame(scratch: CellRun, *_args: object, body: Any, **_kw: object) -> None:
        scratch.observed |= {**host, "guest_os": "fedora:43", "kernel_build_id": "k"}
        scratch.assertions["cleanup"] = "cleanup-artifact"
        await body(guest)

    async def settled(*_args: object) -> None:
        return None

    monkeypatch.setattr(debug_cells, "settle", settle)
    monkeypatch.setattr(debug_cells, "boot", boot)
    monkeypatch.setattr(debug_cells, "transport_of", lambda _guest: _TRANSPORT)
    monkeypatch.setattr(debug_cells, "on_lane_system", frame)
    monkeypatch.setattr(debug_cells, "settled", settled)
    writer = _Writer()
    cell = SimpleNamespace(provider=REMOTE, id="c", guest_arch="x86_64", accelerator="kvm")
    run = cast(CellRun, SimpleNamespace(cell=cell, writer=writer))
    scratch = CellRun(cast(Cell, cell), cast(Any, writer))
    issuer = cast(OidcIssuer, None)
    target = asyncio.run(
        debug_cells._prepare_target(
            run, "http://stack", issuer, "db", lambda: (Path(), {}), scratch
        )
    )
    assert expected == [1, 0]
    transport = cast(dict[str, Any], writer.written[-1]["debug_target"])["transport"]
    assert transport == {"attached": {"provider": 1, "server": 1}, "after": _NONE}
    assert target.observed == {"accelerator": "none", "guest_os": "fedora:43", **host}


def test_functional_keeps_the_body_record_beside_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_sockets(monkeypatch, _NONE, _ONE, _NONE)
    _scripted_rows(monkeypatch, _DETACHED)
    debugger = _Debugger({"debug.read_registers": _ok("read", rip=_RIP)})
    lane = SimpleNamespace(provider=REMOTE, xml=lambda _system: _DOMAIN)
    session = _session("debug.get_session", debugger, provider=REMOTE, lane=lane)

    async def body(s: Session) -> dict[str, object]:
        return {"transport": "gdbstub"}

    async def boot(*_args: object) -> tuple[str, Endpoint]:
        return "run-1", Endpoint("127.0.0.1", 1)

    async def truth(*_args: object) -> Truth:
        return _truth()

    monkeypatch.setitem(BODIES, "debug.get_session", body)
    monkeypatch.setattr(debug_cells, "boot", boot)
    monkeypatch.setattr(debug_cells, "read_truth", truth)
    monkeypatch.setattr(debug_cells, "transport_of", lambda _guest: _TRANSPORT)
    observed = asyncio.run(
        debug_cells.functional(
            session.run,
            cast(HttpCaller, debugger),
            Path("/fixture"),
            {"release": "6.18.54-kdive"},
            "postgresql://unused",
            session.guest,
        )
    )
    assert observed["transport"] == "gdbstub"
    assert observed["transport_release"] == {"after": _NONE, "attached": _ONE, "sessions_open": 0}
