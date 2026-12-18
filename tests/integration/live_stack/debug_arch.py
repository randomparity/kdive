"""The architecture facts of the GDB debug tool cells, and their capability seam (#3883).

One :class:`DebugArch` row for each ``(guest_arch, accelerator)`` pair the contract binds a
``debug.*`` cell to. The bodies in :mod:`tests.integration.live_stack.debug_cells` compare the
debugger's answers with these facts. :func:`runnable` is the one place that knows which
functional cells need a capability their gdbstub lacks (ADR-0712).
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
    single_step: bool
    hw_watchpoint: bool


X86_64_KVM = DebugArch(
    pc="rip",
    sp="rsp",
    arg_registers=("rdi", "rsi", "rdx", "rcx"),  # SysV
    kernel_base=0xFFFF800000000000,  # the lowest kernel-half address
    read_callers=frozenset({"ksys_read", "__x64_sys_read", "ksys_pread64", "__x64_sys_pread64"}),
    syscall_frame="syscall",
    breaks_at_entry=True,
    frame_locals=("ret",),
    single_step=True,
    hw_watchpoint=True,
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
    # The pseries gdbstub under KVM neither single-steps nor inserts a hardware watchpoint.
    single_step=False,
    hw_watchpoint=False,
)
_ROWS = {("x86_64", "kvm"): X86_64_KVM, ("ppc64le", "kvm-hv"): PPC64LE_KVM_HV}
# The capability each tool's functional cell needs from the gdbstub (ADR-0712).
_NEEDS = {
    "debug.advance": "single_step",
    "debug.clear_watchpoint": "hw_watchpoint",
    "debug.list_watchpoints": "hw_watchpoint",
    "debug.set_watchpoint": "hw_watchpoint",
}


def debug_arch(cell: Cell) -> DebugArch:
    """The row of ``cell``'s guest architecture and accelerator; ``blocked`` without one."""
    row = _ROWS.get((str(cell.guest_arch), str(cell.accelerator)))
    if row is None:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"{cell.id}: no debug facts for {cell.guest_arch} {cell.accelerator}",
        )
    return row


def capability_gap(tool: str, arch: DebugArch) -> str | None:
    """The capability ``tool``'s functional cell needs and ``arch`` lacks, if any."""
    needed = _NEEDS.get(tool)
    return needed if needed is not None and not getattr(arch, needed) else None


def runnable(cell: Cell) -> DebugArch:
    """``cell``'s row; ``blocked`` when its functional body needs a capability the row lacks.

    #3894 owns what such a cell records (an ``unsupported`` cell through a contract change);
    until then it stops here, before any stack mutation.
    """
    arch = debug_arch(cell)
    gap = capability_gap(cell.operation, arch) if cell.kind == "functional" else None
    if gap is not None:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"{cell.id}: the gdbstub on {cell.guest_arch} {cell.accelerator} has no {gap} "
            "(ADR-0712); #3894 owns the record of this cell",
        )
    return arch
