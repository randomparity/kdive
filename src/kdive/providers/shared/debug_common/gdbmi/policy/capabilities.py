"""Debug capabilities a gdbstub target lacks, per architecture and accelerator (ADR-0712)."""

from __future__ import annotations

from enum import StrEnum


class DebugCapability(StrEnum):
    SINGLE_STEP = "single_step"
    HW_WATCHPOINT = "hw_watchpoint"
    # A gdbstub read of kernel memory outside the linear map (ADR-0878, #4062).
    NONLINEAR_MEMORY = "nonlinear_memory"


# Native POWER9 proof: the pseries gdbstub under KVM neither stops after a single-step nor
# inserts a hardware watchpoint (#2739), and translates every address as if guest translation
# were off (#4062). A new row needs the same kind of native evidence.
_UNSUPPORTED: dict[tuple[str, str], frozenset[DebugCapability]] = {
    ("ppc64le", "kvm"): frozenset(
        {
            DebugCapability.SINGLE_STEP,
            DebugCapability.HW_WATCHPOINT,
            DebugCapability.NONLINEAR_MEMORY,
        }
    ),
}

# The Book3S-64 linear map window. It ends where vmalloc starts on a hash-MMU kernel with 4K
# pages, the lowest of the layouts; radix and 64K hash kernels start it at 0xc008000000000000.
PPC64_LINEAR_MAP = range(0xC000_0000_0000_0000, 0xC000_3D00_0000_0000)


def in_ppc64_linear_map(address: int, byte_count: int) -> bool:
    """Return whether ``byte_count`` bytes from ``address`` all lie in the linear map window."""
    return PPC64_LINEAR_MAP.start <= address and address + byte_count <= PPC64_LINEAR_MAP.stop


def supports(arch: str | None, accel: str | None, capability: DebugCapability) -> bool:
    """Return whether a target can do ``capability``; an unknown arch can do everything.

    A NULL accelerator counts as KVM: remote-libvirt records none and renders only KVM domains.
    """
    if arch is None:
        return True
    return capability not in _UNSUPPORTED.get((arch, accel or "kvm"), frozenset())
