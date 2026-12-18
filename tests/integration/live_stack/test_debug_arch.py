"""Unit tests of the debug cell architecture table and its capability seam (no stack needed)."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from typing import cast

import pytest

from scripts.coverage_campaign.contract import Cell, build_contract
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.debug_arch import (
    PPC64LE_KVM_HV,
    X86_64_KVM,
    DebugArch,
    capability_gap,
    debug_arch,
    runnable,
)
from tests.integration.live_stack.debug_cells import TOOLS
from tests.integration.live_stack.scenario import ScenarioStop

_GAP_TOOLS = {
    "debug.advance": "single_step",
    "debug.clear_watchpoint": "hw_watchpoint",
    "debug.list_watchpoints": "hw_watchpoint",
    "debug.set_watchpoint": "hw_watchpoint",
}


def _debug_cells() -> list[Cell]:
    return [c for c in build_contract().cells if c.operation in TOOLS]


def _cell(guest_arch: str, accelerator: str) -> Cell:
    cell = SimpleNamespace(id="c", guest_arch=guest_arch, accelerator=accelerator)
    return cast(Cell, cell)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (
            X86_64_KVM,
            DebugArch(
                pc="rip",
                sp="rsp",
                arg_registers=("rdi", "rsi", "rdx", "rcx"),
                kernel_base=0xFFFF800000000000,
                read_callers=frozenset(
                    {"ksys_read", "__x64_sys_read", "ksys_pread64", "__x64_sys_pread64"}
                ),
                syscall_frame="syscall",
                breaks_at_entry=True,
                frame_locals=("ret",),
                single_step=True,
                hw_watchpoint=True,
            ),
        ),
        (
            PPC64LE_KVM_HV,
            DebugArch(
                pc="pc",
                sp="r1",
                arg_registers=("r3", "r4", "r5", "r6"),
                kernel_base=0xC000000000000000,
                read_callers=frozenset({"ksys_read", "sys_read", "ksys_pread64", "sys_pread64"}),
                syscall_frame="system_call",
                breaks_at_entry=False,
                frame_locals=(),
                single_step=False,
                hw_watchpoint=False,
            ),
        ),
    ],
    ids=["x86_64", "ppc64le"],
)
def test_rows_hold_the_architecture_facts(row: DebugArch, expected: DebugArch) -> None:
    assert row == expected


def test_a_bound_cell_has_a_row() -> None:
    cells = _debug_cells()
    rows = {(c.guest_arch, c.accelerator): debug_arch(c) for c in cells}
    assert rows == {("x86_64", "kvm"): X86_64_KVM, ("ppc64le", "kvm-hv"): PPC64LE_KVM_HV}


@pytest.mark.parametrize(("guest_arch", "accelerator"), [("ppc64le", "tcg"), ("aarch64", "kvm")])
def test_an_unbound_pair_blocks(guest_arch: str, accelerator: str) -> None:
    with pytest.raises(ScenarioStop, match=f"{guest_arch} {accelerator}") as stop:
        debug_arch(_cell(guest_arch, accelerator))
    assert stop.value.outcome is Outcome.BLOCKED


def test_capability_gap_names_the_four_tools() -> None:
    assert {tool: capability_gap(tool, X86_64_KVM) for tool in TOOLS} == dict.fromkeys(TOOLS)
    gaps = {tool: capability_gap(tool, PPC64LE_KVM_HV) for tool in TOOLS}
    assert {tool: gap for tool, gap in gaps.items() if gap} == _GAP_TOOLS


def test_runnable_holds_only_the_gap_cells() -> None:
    held: list[Cell] = []
    for cell in _debug_cells():
        try:
            assert runnable(cell) is debug_arch(cell)
        except ScenarioStop as stop:
            assert stop.outcome is Outcome.BLOCKED
            assert "ADR-0712" in str(stop) and "#3894" in str(stop)
            held.append(cell)
    assert {(c.guest_arch, c.kind) for c in held} == {("ppc64le", "functional")}
    assert Counter(c.operation for c in held) == dict.fromkeys(_GAP_TOOLS, 8)
