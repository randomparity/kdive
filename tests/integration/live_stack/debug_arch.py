"""The architecture facts of the GDB debug tool cells (#3883).

One :class:`DebugArch` row for each ``(guest_arch, accelerator)`` pair the contract binds a
``debug.*`` cell to. The bodies in :mod:`tests.integration.live_stack.debug_cells` compare the
debugger's answers with these facts. Which cells need a capability their gdbstub lacks is the
contract's ``unsupported`` kind (ADR-0878), not a fact of this table.
"""

from __future__ import annotations

from dataclasses import dataclass

from scripts.coverage_campaign.contract import Cell
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.scenario import ScenarioStop


@dataclass(frozen=True)
class DebugArch:
    """What a guest architecture's debugger answers, under one accelerator.

    ``pc`` and ``sp`` are gdb's register names. ``arg_registers`` hold the first integer
    arguments at a function's entry. A kernel address is at or above ``kernel_base``.
    ``read_callers`` are the read(2)-family paths into ``vfs_read``, and ``syscall_frame`` is a
    substring of the syscall entry function's name. ``breaks_at_entry`` says whether gdb places
    ``break <function>`` at the function's ``/proc/kallsyms`` address. ``frame_locals`` are the
    locals gdb must list for ``vfs_read`` at that stop in the architecture's fixture.
    """

    pc: str
    sp: str
    arg_registers: tuple[str, ...]
    kernel_base: int
    read_callers: frozenset[str]
    syscall_frame: str
    breaks_at_entry: bool
    frame_locals: tuple[str, ...]


X86_64_KVM = DebugArch(
    pc="rip",
    sp="rsp",
    arg_registers=("rdi", "rsi", "rdx", "rcx"),  # SysV
    kernel_base=0xFFFF800000000000,  # the lowest kernel-half address
    read_callers=frozenset({"ksys_read", "__x64_sys_read", "ksys_pread64", "__x64_sys_pread64"}),
    syscall_frame="syscall",
    breaks_at_entry=True,
    frame_locals=("ret",),
)
PPC64LE_KVM_HV = DebugArch(
    pc="pc",  # POWER gdb has ``pc``, not ``nip`` (#2739)
    sp="r1",
    arg_registers=("r3", "r4", "r5", "r6"),  # ELFv2
    kernel_base=0xC000000000000000,  # Book3S-64 PAGE_OFFSET
    read_callers=frozenset({"ksys_read", "sys_read", "ksys_pread64", "sys_pread64"}),
    syscall_frame="system_call",
    # gdb places the breakpoint after the ELFv2 global entry and the prologue.
    breaks_at_entry=False,
    # The ppc64le build of the fixture gives ``ret`` no location, and gdb leaves an
    # optimized-out local out of its answer. A fixture from another compiler or kernel version
    # can differ: ``gdb -batch -ex "info scope vfs_read" vmlinux`` shows it.
    frame_locals=(),
)
_ROWS = {("x86_64", "kvm"): X86_64_KVM, ("ppc64le", "kvm-hv"): PPC64LE_KVM_HV}


def debug_arch(cell: Cell) -> DebugArch:
    """The row of ``cell``'s guest architecture and accelerator; ``blocked`` without one."""
    row = _ROWS.get((str(cell.guest_arch), str(cell.accelerator)))
    if row is None:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"{cell.id}: no debug facts for {cell.guest_arch} {cell.accelerator}",
        )
    return row
