"""Tests for the per-architecture VM-provisioning traits table."""

from __future__ import annotations

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.platform.arch_traits import (
    _TRAITS,
    SUPPORTED_ARCHES,
    arch_traits,
    default_crashkernel_summary,
    rendered_machine_alias,
)


def test_x86_64_traits_are_q35_ttys0_pinned() -> None:
    traits = arch_traits("x86_64")
    assert traits.machine == "q35"
    assert traits.console_device == "ttyS0"
    assert traits.pin_nic_slot is True


def test_ppc64le_traits_are_pseries_hvc0_unpinned() -> None:
    # pseries has no ttyS0 (serial console is hvc0) and its spapr-pci-host-bridge assigns PCI
    # addresses, so the SSH NIC must not pin a slot.
    traits = arch_traits("ppc64le")
    assert traits.machine == "pseries"
    assert traits.console_device == "hvc0"
    assert traits.pin_nic_slot is False


def test_sysrq_injection_path_by_architecture() -> None:
    # x86 has an implicit PS/2 keyboard for the Alt+SysRq chord (ADR-0285); pseries has no
    # keyboard, so the SysRq goes to the hvc kernel console as ^O + trigger (ADR-0876, #3881).
    assert arch_traits("x86_64").sysrq_injection == "keyboard"
    assert arch_traits("ppc64le").sysrq_injection == "hvc-console"


def test_x86_64_kvm_cpu_mode_and_acpi_features() -> None:
    # x86 KVM keeps host-passthrough (ADR-0294: qemu64 is x86-64-v1 and EL9 needs v2) and the
    # ACPI/VMCOREINFO features are an x86 firmware assumption (ADR-0340).
    traits = arch_traits("x86_64")
    assert traits.kvm_cpu_mode == "host-passthrough"
    assert traits.emit_acpi_features is True


def test_ppc64le_kvm_cpu_mode_and_no_acpi_features() -> None:
    # pseries KVM uses host-model, and the x86 ACPI/VMCOREINFO block is not rendered — pseries
    # crash-capture is proven in the kdump sub-issue (#1149), not guessed here (ADR-0340).
    traits = arch_traits("ppc64le")
    assert traits.kvm_cpu_mode == "host-model"
    assert traits.emit_acpi_features is False


def test_per_arch_crashkernel_defaults() -> None:
    # ppc64le distros reserve more than x86 for kdump (RHEL's kdump-utils floor is 384M for a
    # 2-4 GB guest, 512M for 4-16 GB — roughly double x86); a ppc64le guest that boots with the
    # x86 256M risks a kdump kernel that OOMs before makedumpfile runs (#1148, ADR-0346).
    assert arch_traits("x86_64").default_crashkernel == "256M"
    assert arch_traits("ppc64le").default_crashkernel == "512M"


def test_only_pseries_needs_the_rtas_hotplug_daemon() -> None:
    # pseries delivers PCI hot-plug as an RTAS event that a guest daemon must handle (#3888);
    # x86_64 hot-plug is handled in the kernel.
    assert arch_traits("ppc64le").rtas_hotplug is True
    assert arch_traits("x86_64").rtas_hotplug is False


def test_default_crashkernel_summary_names_every_arch_default() -> None:
    # The agent-facing runs.install Field text is rendered from this single source, so it cannot
    # drift from the trait table (#1148). Adding an arch updates the agent text automatically.
    summary = default_crashkernel_summary()
    assert "256M on x86_64" in summary
    assert "512M on ppc64le" in summary


def test_supported_arches_is_the_traits_keys() -> None:
    # Discovery filters advertised guest arches to this set; it must stay in lockstep with the
    # provisioning table so adding an arch is one _TRAITS row, and it is exactly the two arches
    # kdive provisions today (a drift guard for a future addition).
    assert frozenset(_TRAITS) == SUPPORTED_ARCHES
    assert {"x86_64", "ppc64le"} == SUPPORTED_ARCHES


def test_unknown_arch_is_a_configuration_error_not_a_silent_x86_default() -> None:
    # A silent x86 fallback would render a q35/ttyS0 domain that never boots on the real platform;
    # fail fast instead, and name the arch and the supported set.
    with pytest.raises(CategorizedError) as exc:
        arch_traits("s390x")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert "s390x" in str(exc.value)


@pytest.mark.parametrize(
    ("arch", "machine", "expected"),
    [
        ("x86_64", "q35", "q35"),
        ("x86_64", "pc-q35-10.2", "q35"),
        ("x86_64", "pc-q35-rhel9.4.0", "q35"),
        ("ppc64le", "pseries", "pseries"),
        ("ppc64le", "pseries-9.0", "pseries"),
        ("x86_64", "pc-i440fx-10.2", "pc-i440fx-10.2"),
        ("ppc64le", "pc-q35-10.2", "pc-q35-10.2"),
        ("x86_64", "pseries-9.0", "pseries-9.0"),
        ("riscv64", "pc-q35-10.2", "pc-q35-10.2"),
        (None, "pc-q35-10.2", "pc-q35-10.2"),
    ],
)
def test_rendered_machine_alias_collapses_only_the_arch_family(
    arch: str | None, machine: str, expected: str
) -> None:
    assert rendered_machine_alias(arch, machine) == expected
