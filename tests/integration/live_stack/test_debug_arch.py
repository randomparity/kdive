"""Unit tests of the debug cell architecture table and the refusal routing (no stack needed)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.contract import Cell, build_contract
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.debug_arch import (
    PPC64LE_KVM_HV,
    X86_64_KVM,
    DebugArch,
    debug_arch,
)
from tests.integration.live_stack.debug_cells import REFUSALS, TOOLS, require_refusal
from tests.integration.live_stack.scenario import ScenarioStop

_CODE = "watchpoint_unsupported"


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


def test_refusals_cover_the_unsupported_debug_cells() -> None:
    unsupported = [c for c in _debug_cells() if c.kind == "unsupported"]
    assert len(unsupported) == 32
    assert {c.operation for c in unsupported} == set(REFUSALS)


def test_require_refusal_accepts_the_capability_refusal() -> None:
    env = ToolResponse.failure("s", ErrorCategory.NOT_IMPLEMENTED, data={"code": _CODE})
    assert require_refusal(env, _CODE) == {"error_category": "not_implemented", "code": _CODE}


@pytest.mark.parametrize(
    "env",
    [
        ToolResponse.success("s", "watching", data={"number": "2"}),
        ToolResponse.failure("s", ErrorCategory.DEBUG_ATTACH_FAILURE, data={"code": _CODE}),
        ToolResponse.failure("s", ErrorCategory.NOT_IMPLEMENTED, data={"code": "other"}),
        ToolResponse.failure("s", ErrorCategory.NOT_IMPLEMENTED),
    ],
    ids=["success", "category", "code", "no-code"],
)
def test_require_refusal_rejects_any_other_answer(env: ToolResponse) -> None:
    with pytest.raises(AssertionError):
        require_refusal(env, _CODE)
