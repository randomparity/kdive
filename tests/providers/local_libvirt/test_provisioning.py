"""Tests for the local-libvirt Provisioning plane (ADR-0025)."""

from __future__ import annotations

import copy
import dataclasses
import importlib
import itertools
import logging
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID

import libvirt
import pytest
from defusedxml.ElementTree import fromstring as _safe_fromstring

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import RootSpecV1
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.local_libvirt.lifecycle import provisioning as provisioning_module
from kdive.providers.local_libvirt.lifecycle import storage as storage_module
from kdive.providers.local_libvirt.lifecycle import xml as xml_module
from kdive.providers.local_libvirt.lifecycle.boot.readiness import (
    Readiness,
    ReadinessResult,
    _real_readiness,
)
from kdive.providers.local_libvirt.lifecycle.provisioning import (
    LocalLibvirtProvisioning,
    ProvisioningFiles,
    console_log_path,
    domain_name_for,
    overlay_path,
    render_domain_xml,
)
from kdive.providers.local_libvirt.lifecycle.rootfs.baseline_kernel import (
    BaselineKernel,
    _real_extract_baseline_kernel,
)
from kdive.providers.local_libvirt.lifecycle.rootfs.materialize import (
    RootfsMaterializationContext,
    RootfsUploadContext,
)
from kdive.providers.local_libvirt.lifecycle.rootfs.upload_acquisition import UploadObjectStore
from kdive.providers.local_libvirt.profile_policy import LocalLibvirtProfilePolicy
from kdive.providers.shared.libvirt_xml import (
    KDIVE_METADATA_NS,
    QEMU_NS,
    parse_metadata_system_id,
    recorded_gdb_port,
    recorded_ssh_port,
)
from kdive.providers.shared.runtime_paths import system_id_from_domain_name
from tests.providers.local_libvirt.fakes import libvirt_error, owned_domain_xml

_SYS = UUID("11111111-1111-1111-1111-111111111111")
_DISK = "/var/lib/kdive/rootfs/fedora-40.qcow2"
_KERNEL = Path("/var/lib/kdive/rootfs/11111111-1111-1111-1111-111111111111-baseline/kernel")

_VALID: dict[str, Any] = {
    "schema_version": 1,
    "arch": "x86_64",
    "vcpu": 4,
    "memory_mb": 4096,
    "disk_gb": 20,
    "boot_method": "direct-kernel",
    "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
    "provider": {
        "local-libvirt": {
            "domain_xml_params": {"machine": "pc-q35-9.0"},
            "rootfs": {
                "kind": "local",
                "path": "/var/lib/kdive/rootfs/fedora-40.qcow2",
            },
            "crashkernel": "256M",
        }
    },
}


def _profile(**overrides: Any) -> ProvisioningProfile:
    data = copy.deepcopy(_VALID)
    data["provider"]["local-libvirt"].update(overrides)
    return ProvisioningProfile.parse(data)


def _render(
    system_id: UUID = _SYS,
    profile: ProvisioningProfile | None = None,
    *,
    disk_path: str = _DISK,
    kernel_path: Path | None = _KERNEL,
    ssh_port: int | None = 40022,
    accel: str = "kvm",
    emulator: str | None = None,
) -> str:
    # ssh_port defaults to a valid port: the SSH forward is now rendered on every domain
    # (ADR-0281), so a render without one raises. Tests that care about the forward pass an
    # explicit value; the rest accept this default. accel/emulator default to the legacy
    # x86-KVM path ("kvm", None) so unrelated render tests stay byte-identical (ADR-0340).
    return render_domain_xml(
        system_id,
        profile or _profile(),
        disk_path=disk_path,
        kernel_path=kernel_path,
        ssh_port=ssh_port,
        accel=accel,
        emulator=emulator,
    )


def test_domain_name_is_kdive_prefixed() -> None:
    assert domain_name_for(_SYS) == "kdive-11111111-1111-1111-1111-111111111111"


def test_import_does_not_register_elementtree_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def fake_register_namespace(prefix: str, uri: str) -> None:
        calls.append((prefix, uri))

    monkeypatch.setattr(ET, "register_namespace", fake_register_namespace)
    importlib.reload(provisioning_module)

    assert calls == []


def test_render_restores_replaced_namespace_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ET, "_namespace_map", vars(ET)["_namespace_map"].copy())
    profile = _profile(debug={"gdbstub": True})
    for replacement in ("foreign", "another"):
        _render()
        ET.register_namespace(f"{replacement}_metadata", KDIVE_METADATA_NS)
        ET.register_namespace(f"{replacement}_qemu", QEMU_NS)
        xml = render_domain_xml(
            _SYS, profile, disk_path=_DISK, kernel_path=_KERNEL, ssh_port=40022, gdb_port=4444
        )
        assert "<kdive:system>" in xml and "<qemu:commandline>" in xml
        assert _safe_fromstring(xml).findtext(f"./metadata/{{{KDIVE_METADATA_NS}}}system") == str(
            _SYS
        )
        assert recorded_gdb_port(xml) == 4444
        assert recorded_ssh_port(xml) == 40022


def test_render_carries_name_memory_vcpu_machine_and_rootfs() -> None:
    root = _safe_fromstring(_render())
    assert root.findtext("name") == "kdive-11111111-1111-1111-1111-111111111111"
    assert root.findtext("memory") == "4096"
    assert root.findtext("vcpu") == "4"
    os_type = root.find("os/type")
    assert os_type is not None
    assert os_type.get("arch") == "x86_64"
    assert os_type.get("machine") == "pc-q35-9.0"
    source = root.find("devices/disk/source")
    assert source is not None
    assert source.get("file") == "/var/lib/kdive/rootfs/fedora-40.qcow2"


# The x86_64-under-KVM System domain, including the standard guest-agent channel used for running
# identity observation. The byte-identity ACs pin child ordering and the emulator gate.
_X86_KVM_GOLDEN = (
    '<domain xmlns:kdive="https://kdive.dev/libvirt/1" '
    'xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0" type="kvm">'
    "<name>kdive-11111111-1111-1111-1111-111111111111</name>"
    "<uuid>11111111-1111-1111-1111-111111111111</uuid>"
    '<memory unit="MiB">4096</memory><vcpu>4</vcpu><cpu mode="host-passthrough" />'
    '<os><type arch="x86_64" machine="pc-q35-9.0">hvm</type>'
    "<kernel>/var/lib/kdive/rootfs/11111111-1111-1111-1111-111111111111-baseline/kernel</kernel>"
    "<cmdline>root=/dev/vda console=ttyS0 rw crashkernel=256M</cmdline></os>"
    '<features><acpi /><vmcoreinfo state="on" /></features>'
    '<devices><disk type="file" device="disk"><driver name="qemu" type="qcow2" />'
    '<source file="/var/lib/kdive/rootfs/fedora-40.qcow2" />'
    '<target dev="vda" bus="virtio" /></disk><serial type="pty">'
    '<log file="/var/lib/kdive/console/11111111-1111-1111-1111-111111111111.log" append="on" />'
    '<target port="0" /></serial><console type="pty"><target type="serial" port="0" /></console>'
    '<channel type="unix"><target type="virtio" name="org.qemu.guest_agent.0" /></channel>'
    "</devices><metadata>"
    "<kdive:system>11111111-1111-1111-1111-111111111111</kdive:system></metadata>"
    '<qemu:commandline><qemu:arg value="-netdev" />'
    '<qemu:arg value="user,id=kdivessh,restrict=on,hostfwd=tcp:127.0.0.1:40022-:22" />'
    '<qemu:arg value="-device" />'
    '<qemu:arg value="virtio-net-pci,netdev=kdivessh,addr=0x10" /></qemu:commandline></domain>'
)


def _arch_profile(arch: str, *, machine: str | None = None) -> ProvisioningProfile:
    data = copy.deepcopy(_VALID)
    data["arch"] = arch
    section = data["provider"]["local-libvirt"]
    if machine is None:
        section.pop("domain_xml_params", None)  # fall back to the arch_traits default machine
    else:
        section["domain_xml_params"] = {"machine": machine}
    return ProvisioningProfile.parse(data)


def test_render_x86_kvm_byte_identical_with_defaults() -> None:
    # AC#3: the ("kvm", None) empty-map fail-open path is byte-identical to the pre-ADR-0340 output.
    assert _render() == _X86_KVM_GOLDEN


def test_render_authority_base_is_an_unrelabeled_backing_store() -> None:
    rendered = render_domain_xml(
        _SYS,
        _profile(),
        disk_path=_DISK,
        kernel_path=_KERNEL,
        ssh_port=40022,
        authority_base_path="/authority/bases/base.qcow2",
    )
    bare_source = '<source file="/var/lib/kdive/rootfs/fedora-40.qcow2" />'

    assert rendered == _X86_KVM_GOLDEN.replace(
        bare_source,
        bare_source + '<backingStore type="file"><format type="qcow2" />'
        '<source file="/authority/bases/base.qcow2">'
        '<seclabel model="selinux" relabel="no" /></source><backingStore /></backingStore>',
    )


def test_render_x86_kvm_drops_native_emulator_by_accel_not_none() -> None:
    # AC#3: the REAL deployed native input is ("kvm", "/usr/bin/qemu-system-x86_64"), not
    # ("kvm", None). The <emulator> is dropped because accel == "kvm"; a regression gating on
    # `emulator is not None` would emit it and fail this byte-identity check.
    assert _render(accel="kvm", emulator="/usr/bin/qemu-system-x86_64") == _X86_KVM_GOLDEN


def test_render_pinned_cpu_emits_custom_mode() -> None:
    # A cpu.model pin (ADR-0369) renders <cpu mode="custom" check="partial"><model>…, replacing the
    # default host-passthrough block. Valid under KVM and TCG.
    root = _safe_fromstring(_render(profile=_profile(cpu={"model": "x86-64-v2"})))
    cpu = root.find("cpu")
    assert cpu is not None
    assert cpu.get("mode") == "custom"
    assert cpu.get("check") == "partial"
    assert cpu.findtext("model") == "x86-64-v2"


def test_render_pinned_cpu_under_tcg_still_emits_custom_mode() -> None:
    # Unpinned TCG emits no <cpu>; a pin adds the custom block even under TCG.
    root = _safe_fromstring(
        _render(
            profile=_profile(cpu={"model": "qemu64"}),
            accel="tcg",
            emulator="/usr/bin/qemu-system-x86_64",
        )
    )
    cpu = root.find("cpu")
    assert cpu is not None
    assert cpu.get("mode") == "custom"
    assert cpu.findtext("model") == "qemu64"


# The arch-derived serial console the cmdline must carry — ttyS0 on x86, hvc0 on pseries. Kept as
# the test's own oracle (independent of arch_traits) so the render is pinned to a literal.
_EXPECTED_CONSOLE = {"x86_64": "ttyS0", "ppc64le": "hvc0"}


@pytest.mark.parametrize(
    ("arch", "accel", "emulator", "exp_type", "exp_machine", "exp_cpu_mode", "exp_features"),
    [
        ("x86_64", "kvm", "/usr/bin/qemu-system-x86_64", "kvm", "q35", "host-passthrough", True),
        ("x86_64", "tcg", "/usr/bin/qemu-system-x86_64", "qemu", "q35", None, True),
        ("ppc64le", "kvm", "/usr/bin/qemu-system-ppc64", "kvm", "pseries", "host-model", False),
        ("ppc64le", "tcg", "/usr/bin/qemu-system-ppc64", "qemu", "pseries", None, False),
    ],
)
def test_render_domain_by_arch_and_accel(
    arch: str,
    accel: str,
    emulator: str,
    exp_type: str,
    exp_machine: str,
    exp_cpu_mode: str | None,
    exp_features: bool,
) -> None:
    # AC#1: all four (arch x accel) cells — domain type, emulator presence/path, machine,
    # <cpu> presence/mode, the x86-only <features> block, and the arch-derived serial console
    # (ADR-0340). The console is arch-, not accel-derived, so ttyS0 holds for an x86_64 guest
    # under TCG too — documenting the inverted-matrix "q35 + ttyS0 + type=qemu" render (#1155).
    root = _safe_fromstring(_render(profile=_arch_profile(arch), accel=accel, emulator=emulator))
    assert root.get("type") == exp_type
    os_type = root.find("os/type")
    assert os_type is not None and os_type.get("machine") == exp_machine
    cpu = root.find("cpu")
    if exp_cpu_mode is None:
        assert cpu is None  # TCG omits <cpu>
    else:
        assert cpu is not None and cpu.get("mode") == exp_cpu_mode
    emu = root.find("devices/emulator")
    if accel == "kvm":
        assert emu is None  # native KVM relies on libvirt's default binary
    else:
        assert emu is not None and emu.text == emulator
    assert (root.find("features") is not None) is exp_features
    # _VALID sets crashkernel, so the armed baseline reserves crash memory per arch (ADR-0390).
    assert (
        root.findtext("os/cmdline")
        == f"root=/dev/vda console={_EXPECTED_CONSOLE[arch]} rw crashkernel=256M"
    )


def test_render_machine_override_wins_for_ppc64le() -> None:
    # AC#2: an explicit domain_xml_params["machine"] still overrides the arch_traits default.
    root = _safe_fromstring(
        _render(
            profile=_arch_profile("ppc64le", machine="pseries-8.2"),
            accel="tcg",
            emulator="/usr/bin/qemu-system-ppc64",
        )
    )
    os_type = root.find("os/type")
    assert os_type is not None and os_type.get("machine") == "pseries-8.2"


def test_render_tcg_without_emulator_is_configuration_error() -> None:
    # A TCG domain cannot boot without a binary; fail fast rather than emit a domain libvirt
    # would start under the wrong (host-arch) default emulator.
    with pytest.raises(CategorizedError) as exc:
        _render(accel="tcg", emulator=None)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_render_pins_host_passthrough_cpu_for_el9_baseline() -> None:
    """The domain must pin a host-passthrough CPU so EL9 guests meet x86-64-v2 (#956).

    The QEMU/KVM default model (``qemu64``) is x86-64-v1; EL9/RHEL-family glibc requires
    x86-64-v2, so an EL9 guest's ``ld.so`` aborts PID 1 ("Fatal glibc error: CPU does not
    support x86-64-v2") and the domain never reaches userspace — sshd is unreachable over the
    always-rendered forward. host-passthrough gives the guest the host CPU (>= v2 on any modern
    host); Debian's v1 baseline booted regardless, which masked this until the live per-family
    reachability test.
    """
    cpu = _safe_fromstring(_render()).find("cpu")
    assert cpu is not None, "domain XML must carry a <cpu> element"
    assert cpu.get("mode") == "host-passthrough"


def test_render_returns_a_unicode_string() -> None:
    # encoding="unicode" yields a str; a byte-string would break the defineXML seam that expects
    # text and the test parsers that call _safe_fromstring on a str.
    assert isinstance(_render(), str)


def test_render_root_is_a_kvm_domain() -> None:
    # The root must be <domain type="kvm">; a wrong tag or hypervisor type makes libvirt reject
    # the XML or run the guest under the wrong driver.
    root = _safe_fromstring(_render())
    assert root.tag == "domain"
    assert root.get("type") == "kvm"


def test_render_memory_uses_mib_unit() -> None:
    # libvirt reads <memory unit="MiB"> case-sensitively; a wrong-case unit makes it fall back to
    # KiB and the guest boots with ~1024x too little RAM.
    root = _safe_fromstring(_render())
    memory = root.find("memory")
    assert memory is not None
    assert memory.get("unit") == "MiB"
    assert memory.text == "4096"


def test_render_os_type_is_hvm() -> None:
    root = _safe_fromstring(_render())
    os_type = root.find("os/type")
    assert os_type is not None
    assert os_type.text == "hvm"


def test_render_disk_is_file_backed_disk_device() -> None:
    root = _safe_fromstring(_render())
    disk = root.find("devices/disk")
    assert disk is not None
    assert disk.get("type") == "file"
    assert disk.get("device") == "disk"


def test_render_disk_target_uses_virtio_bus() -> None:
    root = _safe_fromstring(_render())
    target = root.find("devices/disk/target")
    assert target is not None
    assert target.get("dev") == "vda"
    assert target.get("bus") == "virtio"


def test_render_serial_target_is_port_zero() -> None:
    root = _safe_fromstring(_render())
    target = root.find("devices/serial/target")
    assert target is not None
    assert target.get("port") == "0"


def test_render_declares_qcow2_disk_driver() -> None:
    # The rootfs images are qcow2; a driver-less disk makes libvirt default to raw, so the guest
    # reads the qcow2 header instead of the ext4 filesystem and panics unable to mount root.
    root = _safe_fromstring(_render())
    driver = root.find("devices/disk/driver")
    assert driver is not None
    assert driver.get("name") == "qemu"
    assert driver.get("type") == "qcow2"


def test_render_emits_deterministic_uuid_for_idempotent_redefine() -> None:
    # defineXML redefines an existing domain only when the XML carries its uuid; a deterministic
    # uuid = system_id lets a provision retry redefine the running domain in place instead of
    # failing with "domain already exists with uuid ..." on the name collision.
    root = _safe_fromstring(_render())
    assert root.findtext("uuid") == str(_SYS)


def test_required_cmdline_root_matches_the_rendered_disk_target() -> None:
    # ADR-0061: the platform-injected root= must name the device provisioning attaches. These are
    # set independently in two modules; this guards them moving together.
    from kdive.domain.capture import CaptureMethod
    from kdive.services.runs.steps import system_required_cmdline

    target = _safe_fromstring(_render()).find("devices/disk/target")
    assert target is not None
    # local-libvirt's runtime injects this root device (platform_root_cmdline default).
    assert f"root=/dev/{target.get('dev')}" in system_required_cmdline(
        CaptureMethod.CONSOLE, "root=/dev/vda", arch="x86_64"
    )


def test_render_uses_disk_path_override_when_given() -> None:
    # provision() attaches a per-System overlay, not the shared base, by passing disk_path.
    root = _safe_fromstring(_render(disk_path="/var/lib/kdive/rootfs/ov.qcow2"))
    source = root.find("devices/disk/source")
    assert source is not None and source.get("file") == "/var/lib/kdive/rootfs/ov.qcow2"


def test_render_has_baseline_kernel_and_cmdline() -> None:
    # Provision boots the rootfs's own baseline kernel via direct-kernel (#905, ADR-0272). The
    # _VALID profile sets crashkernel, so the armed baseline reserves crash memory (ADR-0390).
    root = _safe_fromstring(_render())
    assert root.findtext("os/kernel") == str(_KERNEL)
    assert root.findtext("os/cmdline") == "root=/dev/vda console=ttyS0 rw crashkernel=256M"


def test_render_arms_crashkernel_on_baseline_when_profile_sets_it() -> None:
    # A warm-provisioned kdump System reserves crash memory at provision time (ADR-0390, #1319):
    # a profile crashkernel is appended to the baseline boot cmdline, no runs.install required.
    root = _safe_fromstring(_render(profile=_profile(crashkernel="512M")))
    assert root.findtext("os/cmdline") == "root=/dev/vda console=ttyS0 rw crashkernel=512M"


def test_render_omits_crashkernel_when_profile_has_none() -> None:
    # No crashkernel provisioned (a non-kdump System) → the bare baseline, unchanged (ADR-0390).
    root = _safe_fromstring(_render(profile=_profile(crashkernel=None)))
    assert root.findtext("os/cmdline") == "root=/dev/vda console=ttyS0 rw"


def test_render_fadump_appends_fadump_on_after_crashkernel() -> None:
    # A ppc64le fadump System arms the firmware-assisted path: crashkernel reservation + fadump=on
    # in the install lane's token order (ADR-0390, ADR-0349).
    data = copy.deepcopy(_VALID)
    data["arch"] = "ppc64le"
    section = data["provider"]["local-libvirt"]
    section.pop("domain_xml_params", None)
    section["crashkernel"] = "512M"
    section["debug"] = {"fadump": True}
    profile = ProvisioningProfile.parse(data)
    root = _safe_fromstring(_render(profile=profile))
    assert root.findtext("os/cmdline") == "root=/dev/vda console=hvc0 rw crashkernel=512M fadump=on"


def _ppc64le_profile() -> ProvisioningProfile:
    # A ppc64le profile with no machine override, so the arch traits pick pseries.
    data = copy.deepcopy(_VALID)
    data["arch"] = "ppc64le"
    data["provider"]["local-libvirt"].pop("domain_xml_params", None)
    return ProvisioningProfile.parse(data)


def test_render_ppc64le_uses_pseries_hvc0_and_unpinned_nic() -> None:
    # ppc64le has no q35/ttyS0: the domain must use the pseries machine, the hvc0 serial console,
    # and let libvirt assign the SSH NIC slot (the spapr-pci-host-bridge allocates addresses).
    root = _safe_fromstring(_render(profile=_ppc64le_profile()))
    os_type = root.find("os/type")
    assert os_type is not None
    assert os_type.get("machine") == "pseries"
    # _VALID sets crashkernel, so the armed baseline reserves crash memory here too (ADR-0390).
    assert root.findtext("os/cmdline") == "root=/dev/vda console=hvc0 rw crashkernel=256M"
    args = [
        arg.get("value") for arg in root.findall(f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg")
    ]
    assert "virtio-net-pci,netdev=kdivessh" in args
    assert "virtio-net-pci,netdev=kdivessh,addr=0x10" not in args


def test_render_requires_a_kernel_path() -> None:
    # A local-libvirt domain must never disk-boot the bootloader-less rootfs: fail closed.
    with pytest.raises(CategorizedError) as exc:
        _render(kernel_path=None)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_render_omits_initrd_when_absent_and_emits_it_when_present() -> None:
    assert _safe_fromstring(_render()).find("os/initrd") is None
    initrd = Path("/var/lib/kdive/rootfs/x-baseline/initrd")
    root = _safe_fromstring(
        render_domain_xml(
            _SYS, _profile(), disk_path=_DISK, kernel_path=_KERNEL, initrd_path=initrd, ssh_port=22
        )
    )
    assert root.findtext("os/initrd") == str(initrd)


def test_xml_module_render_domain_xml_exposes_kdive_metadata() -> None:
    root = _safe_fromstring(
        xml_module.render_domain_xml(
            _SYS, _profile(), disk_path=_DISK, kernel_path=_KERNEL, ssh_port=22
        )
    )
    tag = root.find(f"metadata/{{{KDIVE_METADATA_NS}}}system")

    assert tag is not None
    assert tag.text == str(_SYS)


def test_render_enables_vmcoreinfo_feature() -> None:
    # QEMU emits the VMCOREINFO note (which drgn/crash need to locate the kernel in a host_dump
    # core) only when the domain advertises the libvirt <vmcoreinfo> feature (issue #703).
    root = _safe_fromstring(_render())
    vmcoreinfo = root.find("features/vmcoreinfo")
    assert vmcoreinfo is not None
    assert vmcoreinfo.get("state") == "on"


def test_render_enables_acpi_feature() -> None:
    # The guest's qemu_fw_cfg driver finds the fw_cfg device (and so writes the VMCOREINFO note)
    # only via ACPI on x86; without <acpi> the <vmcoreinfo> feature is inert (issue #708, ADR-0215).
    root = _safe_fromstring(_render())
    assert root.find("features/acpi") is not None


def test_render_metadata_tag_round_trips_through_discovery() -> None:
    root = _safe_fromstring(_render())
    tag = root.find(f"metadata/{{{KDIVE_METADATA_NS}}}system")
    assert tag is not None
    assert parse_metadata_system_id(ET.tostring(tag, encoding="unicode")) == str(_SYS)


def test_render_defaults_machine_when_absent() -> None:
    root = _safe_fromstring(_render(profile=_profile(domain_xml_params={})))
    os_type = root.find("os/type")
    assert os_type is not None and os_type.get("machine") == "q35"


def test_render_emits_loopback_gdbstub_when_flag_set() -> None:
    xml = render_domain_xml(
        _SYS,
        _profile(debug={"gdbstub": True}),
        disk_path=_DISK,
        gdb_port=4444,
        ssh_port=40022,
        kernel_path=_KERNEL,
    )
    # The recorded port round-trips through the shared parser, on loopback. The gdbstub args lead
    # the shared <qemu:commandline>; the always-rendered SSH forward (ADR-0281) follows.
    assert recorded_gdb_port(xml) == 4444
    root = _safe_fromstring(xml)
    args = [
        arg.get("value") for arg in root.findall(f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg")
    ]
    assert args == [
        "-gdb",
        "tcp:127.0.0.1:4444",
        "-netdev",
        "user,id=kdivessh,restrict=on,hostfwd=tcp:127.0.0.1:40022-:22",
        "-device",
        "virtio-net-pci,netdev=kdivessh,addr=0x10",
    ]


def test_render_omits_gdbstub_when_flag_unset() -> None:
    # The default profile leaves debug.gdbstub False. The <qemu:commandline> still exists (the SSH
    # forward owns it now, ADR-0281), so assert specifically that no -gdb arg is recorded.
    xml = _render()
    assert recorded_gdb_port(xml) is None
    root = _safe_fromstring(xml)
    args = [
        arg.get("value") for arg in root.findall(f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg")
    ]
    assert "-gdb" not in args


def test_render_ignores_gdb_port_when_flag_unset() -> None:
    # A stray gdb port with the flag off records no gdbstub — the flag is the gate, not the port.
    xml = render_domain_xml(
        _SYS, _profile(), disk_path=_DISK, gdb_port=4444, ssh_port=40022, kernel_path=_KERNEL
    )
    assert recorded_gdb_port(xml) is None


def test_render_emits_pvpanic_and_on_crash_preserve_when_preserve_set() -> None:
    root = _safe_fromstring(_render(profile=_profile(debug={"preserve_on_crash": True})))
    assert root.findtext("on_crash") == "preserve"
    assert [p.get("model") for p in root.findall("./devices/panic")] == ["pvpanic"]


def test_render_omits_pvpanic_and_on_crash_when_preserve_unset() -> None:
    # The default profile leaves preserve_on_crash False.
    root = _safe_fromstring(_render())
    assert root.find("on_crash") is None
    assert root.findall("./devices/panic") == []


def test_render_rejects_gdbstub_flag_without_a_port() -> None:
    with pytest.raises(CategorizedError) as caught:
        render_domain_xml(
            _SYS,
            _profile(debug={"gdbstub": True}),
            disk_path=_DISK,
            gdb_port=None,
            kernel_path=_KERNEL,
        )
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_render_emits_loopback_ssh_forward() -> None:
    # The forward is plumbing, not a credential: a default profile renders the loopback SSH forward
    # so any ready System is reachable (ADR-0281, #937). drgn-live needs no credential (ADR-0315).
    xml = render_domain_xml(_SYS, _profile(), disk_path=_DISK, ssh_port=40022, kernel_path=_KERNEL)
    assert recorded_ssh_port(xml) == 40022
    root = _safe_fromstring(xml)
    args = [
        arg.get("value") for arg in root.findall(f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg")
    ]
    assert args == [
        "-netdev",
        "user,id=kdivessh,restrict=on,hostfwd=tcp:127.0.0.1:40022-:22",
        "-device",
        "virtio-net-pci,netdev=kdivessh,addr=0x10",
    ]


def test_render_ssh_forward_egress_enabled_flips_restrict_off() -> None:
    # Operator-gated egress (#1031, ADR-0313): guest_egress=True drops restrict=on so the guest
    # gets SLIRP NAT + DNS. Only the restrict token flips — the hostfwd, PCI slot, and NIC device
    # are unchanged from the default (restrict=on) render.
    xml = render_domain_xml(
        _SYS, _profile(), disk_path=_DISK, ssh_port=40022, kernel_path=_KERNEL, guest_egress=True
    )
    root = _safe_fromstring(xml)
    args = [
        arg.get("value") for arg in root.findall(f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg")
    ]
    assert args == [
        "-netdev",
        "user,id=kdivessh,restrict=off,hostfwd=tcp:127.0.0.1:40022-:22",
        "-device",
        "virtio-net-pci,netdev=kdivessh,addr=0x10",
    ]


def test_render_ssh_forward_egress_default_is_restricted() -> None:
    # The secure default: an explicit guest_egress=False (and the omitted-kwarg default) keep
    # restrict=on, byte-for-byte the pre-#1031 NIC.
    explicit = render_domain_xml(
        _SYS, _profile(), disk_path=_DISK, ssh_port=40022, kernel_path=_KERNEL, guest_egress=False
    )
    default = _render()
    for xml in (explicit, default):
        args = [
            arg.get("value")
            for arg in _safe_fromstring(xml).findall(f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg")
        ]
        assert "user,id=kdivessh,restrict=on,hostfwd=tcp:127.0.0.1:40022-:22" in args
        assert all("restrict=off" not in a for a in args if a is not None)


def test_render_rejects_missing_ssh_port() -> None:
    # ssh_port is now required (the forward is unconditional), independent of the credential ref —
    # a None is a CONFIGURATION_ERROR, mirroring kernel_path (ADR-0281).
    with pytest.raises(CategorizedError) as caught:
        render_domain_xml(_SYS, _profile(), disk_path=_DISK, ssh_port=None, kernel_path=_KERNEL)
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_render_gdbstub_and_ssh_share_one_commandline_element() -> None:
    # A System provisioned for both transports carries both arg sets in a single
    # <qemu:commandline> element (gdbstub and drgn-live coexist, ADR-0039 §4).
    xml = render_domain_xml(
        _SYS,
        _profile(debug={"gdbstub": True}),
        disk_path=_DISK,
        gdb_port=4444,
        ssh_port=40022,
        kernel_path=_KERNEL,
    )
    assert recorded_gdb_port(xml) == 4444
    assert recorded_ssh_port(xml) == 40022
    root = _safe_fromstring(xml)
    assert len(root.findall(f"./{{{QEMU_NS}}}commandline")) == 1


def test_validate_profile_rejects_unknown_domain_xml_param() -> None:
    with pytest.raises(CategorizedError) as caught:
        LocalLibvirtProfilePolicy().validate_profile(
            _profile(domain_xml_params={"machine": "q35", "bogus": "x"})
        )
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_render_rejects_unknown_domain_xml_param() -> None:
    # render re-checks at the worker boundary (a hand-built jsonb that bypassed the tool).
    with pytest.raises(CategorizedError):
        _render(profile=_profile(domain_xml_params={"nope": "x"}))


@dataclass
class _ProvDomain:
    domain_name: str
    created: bool = False
    destroyed: bool = False
    undefined: bool = False
    create_error: int | None = None
    destroy_error: int | None = None
    undefine_error: int | None = None
    undefine_flags: int | None = None  # flags passed to undefineFlags() at teardown
    xml_desc: str | None = None  # XMLDesc() result; gdbstub port reuse reads it back
    active: bool = False  # already running before this provision (a lease-reclaimed retry)

    def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802 - mirrors the libvirt binding name
        if self.xml_desc is not None:
            return self.xml_desc
        system_id = system_id_from_domain_name(self.domain_name)
        if system_id is None:  # not a System's domain
            return f"<domain><name>{self.domain_name}</name></domain>"
        return owned_domain_xml(system_id)

    def create(self) -> int:
        if self.create_error is not None:
            raise libvirt_error(self.create_error)
        self.created = True
        return 0

    def isActive(self) -> int:  # noqa: N802 - mirrors the libvirt binding name
        return int(self.active or self.created)

    def destroy(self) -> int:
        if self.destroy_error is not None:
            raise libvirt_error(self.destroy_error)
        self.destroyed = True
        return 0

    def undefine(self) -> int:
        if self.undefine_error is not None:
            raise libvirt_error(self.undefine_error)
        self.undefined = True
        return 0

    def undefineFlags(self, flags: int) -> int:  # noqa: N802 - mirrors the libvirt binding name
        if self.undefine_error is not None:
            raise libvirt_error(self.undefine_error)
        self.undefined = True
        self.undefine_flags = flags
        return 0


# Host-only capabilities (no <guest> blocks) → parse_guest_arches returns {} → the provider's
# accel/emulator resolution fails open to ("kvm", None), the legacy x86-KVM path. This is the
# default so every existing provision test renders exactly as before (ADR-0340).
_CAPS_HOST_ONLY = "<capabilities><host><cpu><arch>x86_64</arch></cpu></host></capabilities>"


@dataclass
class _ProvConn:
    defined: dict[str, _ProvDomain] = field(default_factory=dict)
    arriving: dict[str, _ProvDomain] = field(default_factory=dict)  # what defineXML will return
    define_error: int | None = None
    lookup_error: int | None = None  # raised by lookupByName (e.g. NO_DOMAIN)
    closed: int = 0
    recorded_xml: list[str] = field(default_factory=list)  # each defineXML payload, in order
    caps_xml: str = _CAPS_HOST_ONLY  # getCapabilities() payload; default → empty guest_arches
    caps_error: int | None = None  # libvirt error code getCapabilities raises, if set

    def getCapabilities(self) -> str:  # noqa: N802 - mirrors the libvirt binding name
        if self.caps_error is not None:
            raise libvirt_error(self.caps_error)
        return self.caps_xml

    def defineXML(self, xml: str) -> _ProvDomain:
        if self.define_error is not None:
            raise libvirt_error(self.define_error)
        self.recorded_xml.append(xml)
        name = _safe_fromstring(xml).findtext("name")
        assert name is not None
        return self.defined.setdefault(name, self.arriving.get(name) or _ProvDomain(name))

    def lookupByName(self, name: str) -> _ProvDomain:
        if self.lookup_error is not None:
            raise libvirt_error(self.lookup_error)
        if name not in self.defined or self.defined[name].undefine_flags is not None:  # torn down
            raise libvirt_error(libvirt.VIR_ERR_NO_DOMAIN)
        return self.defined[name]

    def close(self) -> int:
        self.closed += 1
        return 0


def _fake_extract(_base: Path, dest: Path, _hint: str | None = None) -> BaselineKernel:
    """A no-op baseline extractor for unit tests — never touches libguestfs or the host FS."""
    return BaselineKernel(kernel=dest / "kernel", initrd=None)


# Hermetic SSH/gdb port source: every provision now allocates an SSH port (ADR-0281), so the
# default _prov() must not fall through to the real socket-binding _bind_probe_free_port. Distinct
# ascending values also keep a gdb+ssh provision from colliding both forwards on one port.
_FREE_PORTS = itertools.count(22000)


def _prov(
    conn: _ProvConn,
    *,
    make_overlay: Callable[[str, str], None] = lambda _base, _overlay: None,
    remove_overlay: Callable[[str], None] = lambda _overlay: None,
    overlay_exists: Callable[[str], bool] = lambda _overlay: False,
    remove_baseline: Callable[[str], None] = lambda _baseline: None,
    baseline_exists: Callable[[str], bool] = lambda _path: False,
    install_staging_root: str | None = None,
    extract_baseline_kernel: Callable[[Path, Path, str | None], BaselineKernel] = _fake_extract,
    free_port: Callable[[], int] = lambda: next(_FREE_PORTS),
    overlay_virtual_size: Callable[[str], int] = lambda _overlay: 1 << 60,
    resize_overlay: Callable[[str, int], None] = lambda _overlay, _gb: None,
    guest_egress: bool = False,
    prepare_console_log: Callable[[Path], None] = lambda _path: None,
    first_boot_readiness: Readiness | None = None,
    clock: Callable[[], float] | None = None,
    authority_base: bool = False,
) -> LocalLibvirtProvisioning:
    # The overlay seams default to no-ops so the libvirt-only tests never spawn qemu-img; the
    # console-log seam is also a no-op so they never depend on host /var/lib/kdive permissions.
    # The default "overlay absent" makes provision create one, matching a fresh provision. The
    # baseline extractor is the no-op fake so provision never touches libguestfs (ADR-0272).
    # The default overlay_virtual_size is huge so the grow-only check never resizes unless a
    # test opts in (a resize-capturing seam) with a smaller base size.
    return LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            make_overlay=make_overlay,
            remove_overlay=remove_overlay,
            remove_baseline=remove_baseline,
            overlay_exists=overlay_exists,
            baseline_exists=baseline_exists,
            prepare_console_log=prepare_console_log,
            overlay_virtual_size=overlay_virtual_size,
            resize_overlay=resize_overlay,
            install_staging_root=install_staging_root,
        ),
        materialize_rootfs=lambda rootfs, _system_id, _arch, *, job_id=None: (
            rootfs.path if rootfs.kind == "local" else "/var/lib/kdive/rootfs/upload.qcow2"
        ),
        free_port=free_port,
        extract_baseline_kernel=extract_baseline_kernel,
        guest_egress=guest_egress,
        first_boot_readiness=first_boot_readiness,
        clock=clock or time.monotonic,
        authority_base=authority_base,
    )


@pytest.mark.parametrize("leftover", ["domain", "overlay", "baseline directory"])
def test_provision_refuses_what_an_earlier_one_left_before_touching_anything(leftover: str) -> None:
    conn = _ProvConn()
    if leftover == "domain":
        conn.defined[domain_name_for(_SYS)] = _ProvDomain(domain_name_for(_SYS))
    touched: list[object] = []

    def extract(_base: Path, dest: Path, _hint: str | None = None) -> BaselineKernel:
        touched.append(dest)
        return BaselineKernel(kernel=dest / "kernel", initrd=None)

    def port() -> int:
        touched.append("port")
        return 22000

    prov = _prov(
        conn,
        overlay_exists=lambda _overlay: leftover == "overlay",
        baseline_exists=lambda _path: leftover == "baseline directory",
        make_overlay=lambda _base, overlay: touched.append(overlay),
        remove_overlay=touched.append,
        remove_baseline=touched.append,
        extract_baseline_kernel=extract,
        prepare_console_log=touched.append,
        free_port=port,
    )

    with pytest.raises(CategorizedError) as caught:
        prov.provision(_SYS, _profile())

    assert caught.value.category is ErrorCategory.CONFLICT
    assert caught.value.terminal
    assert caught.value.details["reason"] == "provision_leftovers"
    assert caught.value.details["leftovers"] == [leftover]
    assert (conn.recorded_xml, touched) == ([], [])


def test_prov_helper_does_not_prepare_host_console_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_mkdir(self: object, *args: object, **kwargs: object) -> None:
        del self, args, kwargs
        raise AssertionError("unit helper must not touch host console log paths")

    monkeypatch.setattr(provisioning_module.Path, "mkdir", fail_mkdir)

    _prov(_ProvConn()).provision(_SYS, _profile())


def test_provision_catalog_rootfs_threads_arch_to_fetch() -> None:
    # The wired catalog lane (ADR-0228): provisioning a `catalog` rootfs runs the real
    # _materialize_rootfs_base, which calls the injected catalog_fetch with the ref and the
    # profile's arch (no materialize_rootfs override here).
    from kdive.components.references import CatalogComponentRef

    seen: list[tuple[str, str]] = []

    def _fetch(ref: CatalogComponentRef, arch: str) -> Path:
        seen.append((ref.name, arch))
        return Path("/var/lib/kdive/rootfs/resolved.qcow2")

    conn = _ProvConn()
    prov = LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            make_overlay=lambda _base, _overlay: None,
            remove_overlay=lambda _overlay: None,
            overlay_exists=lambda _overlay: False,
            baseline_exists=lambda _path: False,
            prepare_console_log=lambda _path: None,
            overlay_virtual_size=lambda _overlay: 1 << 60,
            resize_overlay=lambda _overlay, _gb: None,
        ),
        catalog_fetch=_fetch,
        extract_baseline_kernel=_fake_extract,
    )
    prov.provision(
        _SYS, _profile(rootfs={"kind": "catalog", "provider": "local-libvirt", "name": "base"})
    )
    assert seen == [("base", "x86_64")]


def test_provision_defines_and_starts_returns_name() -> None:
    conn = _ProvConn()
    name = _prov(conn).provision(_SYS, _profile())
    assert name == "kdive-11111111-1111-1111-1111-111111111111"
    assert conn.defined[name].created is True
    # Four connections, all closed (no leak): the leftover refusal (#3949), the accel/emulator
    # capabilities resolution (ADR-0340), the SSH-port reuse lookup (ADR-0281), and define/start.
    assert conn.closed == 4


def test_provision_uses_authority_selected_ports_without_reallocating() -> None:
    conn = _ProvConn()
    provisioner = _prov(
        conn, free_port=lambda: (_ for _ in ()).throw(AssertionError("reallocated"))
    )

    provisioner.provision(
        _SYS,
        _profile(debug={"gdbstub": True}),
        selected_gdb_port=40123,
        selected_ssh_port=40124,
    )

    assert recorded_gdb_port(conn.recorded_xml[-1]) == 40123
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40124


# Capabilities fixtures mirroring the #1140 live ground truth: an x86_64 host advertises
# x86_64 (kvm) and ppc64le (tcg, /usr/bin/qemu-system-ppc64).
_CAPS_X86_KVM_PPC_TCG = (
    "<capabilities><host><cpu><arch>x86_64</arch></cpu></host>"
    "<guest><os_type>hvm</os_type><arch name='x86_64'>"
    "<emulator>/usr/bin/qemu-system-x86_64</emulator>"
    "<domain type='qemu'/><domain type='kvm'/></arch></guest>"
    "<guest><os_type>hvm</os_type><arch name='ppc64le'>"
    "<emulator>/usr/bin/qemu-system-ppc64</emulator>"
    "<domain type='qemu'/></arch></guest></capabilities>"
)
# A host advertising ONLY x86_64 (non-empty guest_arches, but missing ppc64le).
_CAPS_X86_ONLY = (
    "<capabilities><host><cpu><arch>x86_64</arch></cpu></host>"
    "<guest><os_type>hvm</os_type><arch name='x86_64'>"
    "<emulator>/usr/bin/qemu-system-x86_64</emulator>"
    "<domain type='qemu'/><domain type='kvm'/></arch></guest></capabilities>"
)


def test_provision_empty_guest_arches_renders_legacy_kvm_domain() -> None:
    # Fail-open: a host not re-discovered since ADR-0338 (host-only caps) renders the legacy
    # x86-KVM domain with no <emulator> (ADR-0340).
    conn = _ProvConn()  # default host-only caps
    _prov(conn).provision(_SYS, _profile())
    root = _safe_fromstring(conn.recorded_xml[0])
    assert root.get("type") == "kvm"
    assert root.find("devices/emulator") is None


def test_provision_empty_caps_foreign_arch_fails_open_to_legacy_kvm() -> None:
    # Accepted edge (ADR-0340): empty guest_arches fails OPEN arch-agnostically, matching
    # ADR-0339 admission. On a not-yet-rediscovered host a foreign-arch profile therefore renders
    # the legacy <domain type="kvm"> — which libvirt then rejects on a mismatched host, a bounded
    # opaque PROVISIONING_FAILURE, not the clean CONFIGURATION_ERROR of the non-empty arch-absent
    # arm. The provider does NOT fail closed on empty: that would diverge from admission's
    # deliberate ADR-0339 empty-caps fail-open, the exact drift the shared resolver prevents. The
    # arch stays correct on the empty host only after re-discovery (ADR-0338), which this state
    # predates.
    conn = _ProvConn()  # host-only caps -> empty guest_arches
    _prov(conn).provision(_SYS, _arch_profile("ppc64le"))
    root = _safe_fromstring(conn.recorded_xml[0])
    assert root.get("type") == "kvm"  # fail-open legacy path, regardless of the foreign arch
    os_type = root.find("os/type")
    assert os_type is not None and os_type.get("machine") == "pseries"  # arch_traits still applies


def test_provision_native_x86_forwards_kvm_and_drops_emulator() -> None:
    # A host advertising x86_64 (kvm, non-null emulator): the provider forwards
    # ("kvm", "/usr/bin/qemu-system-x86_64"), and the renderer drops <emulator> because
    # accel == "kvm" — NOT because emulator is None (ADR-0340).
    conn = _ProvConn(caps_xml=_CAPS_X86_KVM_PPC_TCG)
    _prov(conn).provision(_SYS, _profile())
    root = _safe_fromstring(conn.recorded_xml[0])
    assert root.get("type") == "kvm"
    assert root.find("devices/emulator") is None


def test_provision_foreign_ppc64le_renders_tcg_domain_with_discovered_emulator() -> None:
    # A ppc64le profile on the x86_64 host resolves ("tcg", "/usr/bin/qemu-system-ppc64") and
    # renders a qemu-type pseries domain carrying the discovered emulator (ADR-0340).
    conn = _ProvConn(caps_xml=_CAPS_X86_KVM_PPC_TCG)
    _prov(conn).provision(_SYS, _arch_profile("ppc64le"))
    root = _safe_fromstring(conn.recorded_xml[0])
    assert root.get("type") == "qemu"
    emu = root.find("devices/emulator")
    assert emu is not None and emu.text == "/usr/bin/qemu-system-ppc64"


def test_authority_expected_tcg_matches_live_foreign_arch_before_provision() -> None:
    conn = _ProvConn(caps_xml=_CAPS_X86_KVM_PPC_TCG)
    _prov(conn).provision(
        _SYS,
        _arch_profile("ppc64le"),
        expected_guest_arch=("tcg", "/usr/bin/qemu-system-ppc64"),
    )

    root = _safe_fromstring(conn.recorded_xml[0])
    assert root.get("type") == "qemu"
    assert root.findtext("devices/emulator") == "/usr/bin/qemu-system-ppc64"


@pytest.mark.parametrize(
    "expected",
    [
        ("tcg", "/usr/bin/qemu-system-x86_64"),
        ("tcg", None),
        ("tcg", "/usr/bin/wrong-emulator"),
    ],
)
def test_authority_expected_guest_arch_mismatch_fails_before_artifacts(
    expected: tuple[str, str | None],
) -> None:
    overlay_calls: list[tuple[str, str]] = []
    conn = _ProvConn(caps_xml=_CAPS_X86_KVM_PPC_TCG)
    profile = (
        _profile() if expected[1] == "/usr/bin/qemu-system-x86_64" else _arch_profile("ppc64le")
    )

    with pytest.raises(CategorizedError) as caught:
        provisioner = _prov(
            conn, make_overlay=lambda base, overlay: overlay_calls.append((base, overlay))
        )
        provisioner.provision(_SYS, profile, expected_guest_arch=expected)

    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert conn.recorded_xml == []
    assert overlay_calls == []


def test_provision_arch_absent_from_nonempty_caps_is_configuration_error() -> None:
    # TOCTOU guard: a ppc64le System admitted while the host advertised ppc64le, provisioned
    # after the host lost qemu-system-ppc64 (caps now advertise only x86_64), fails CLOSED with
    # CONFIGURATION_ERROR — never a silent incoherent kvm domain (ADR-0340). No domain defined.
    conn = _ProvConn(caps_xml=_CAPS_X86_ONLY)
    with pytest.raises(CategorizedError) as exc:
        _prov(conn).provision(_SYS, _arch_profile("ppc64le"))
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert conn.recorded_xml == []


def test_provision_capabilities_read_fault_is_infrastructure_failure() -> None:
    # A libvirt fault reading capabilities is an unhealthy host, not a licence to guess a
    # domain type: raise INFRASTRUCTURE_FAILURE (grouped with the other pre-define reads),
    # never a silent kvm domain (ADR-0340).
    conn = _ProvConn(caps_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as exc:
        _prov(conn).provision(_SYS, _arch_profile("ppc64le"))
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert conn.recorded_xml == []


def test_provision_default_renders_restrict_on() -> None:
    # The secure default: a provisioner with no guest_egress renders restrict=on end-to-end.
    conn = _ProvConn()
    _prov(conn).provision(_SYS, _profile())
    assert "restrict=on" in conn.recorded_xml[0]
    assert "restrict=off" not in conn.recorded_xml[0]


def test_provision_guest_egress_renders_restrict_off() -> None:
    # Operator opt-in (#1031, ADR-0313): a provisioner built with guest_egress=True renders
    # restrict=off in the defined domain XML, so the guest gets SLIRP NAT + DNS.
    conn = _ProvConn()
    _prov(conn, guest_egress=True).provision(_SYS, _profile())
    assert "restrict=off" in conn.recorded_xml[0]
    assert "restrict=on" not in conn.recorded_xml[0]


def test_provision_guest_egress_logs_positive_signal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Egress is a security-relevant state; a provision with it enabled emits a greppable INFO
    # signal (ADR-0313 observability). The default provision stays silent about egress.
    with caplog.at_level(logging.INFO):
        _prov(_ProvConn(), guest_egress=True).provision(_SYS, _profile())
    assert any("guest egress enabled" in rec.getMessage() for rec in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        _prov(_ProvConn()).provision(_SYS, _profile())
    assert all("guest egress" not in rec.getMessage() for rec in caplog.records)


def test_provision_extracts_baseline_and_renders_kernel() -> None:
    # provision extracts the rootfs's baseline kernel from the materialized base and renders it as
    # the direct-kernel <kernel>/<cmdline> (#905, ADR-0272).
    conn = _ProvConn()
    calls: list[tuple[Path, Path]] = []

    def fake_extract(base: Path, dest: Path, _hint: str | None = None) -> BaselineKernel:
        calls.append((base, dest))
        return BaselineKernel(kernel=dest / "kernel", initrd=dest / "initrd")

    _prov(conn, extract_baseline_kernel=fake_extract).provision(_SYS, _profile())

    assert calls == [
        (Path("/var/lib/kdive/rootfs/fedora-40.qcow2"), Path(storage_module.baseline_dir(_SYS)))
    ]
    root = _safe_fromstring(conn.recorded_xml[-1])
    assert root.findtext("os/kernel") == f"{storage_module.baseline_dir(_SYS)}/kernel"
    assert root.findtext("os/initrd") == f"{storage_module.baseline_dir(_SYS)}/initrd"
    assert root.findtext("os/cmdline") == "root=/dev/vda console=ttyS0 rw crashkernel=256M"


def test_provision_threads_baseline_kernel_hint_to_extractor() -> None:
    # The profile's optional baseline_kernel hint (ADR-0310, #1016) reaches the extraction seam so
    # a multi-kernel /boot can be disambiguated.
    conn = _ProvConn()
    seen: list[str | None] = []

    def fake_extract(_base: Path, dest: Path, hint: str | None = None) -> BaselineKernel:
        seen.append(hint)
        return BaselineKernel(kernel=dest / "kernel", initrd=None)

    _prov(conn, extract_baseline_kernel=fake_extract).provision(
        _SYS, _profile(baseline_kernel="vmlinuz-6.18.0-100.fc44.x86_64")
    )
    assert seen == ["vmlinuz-6.18.0-100.fc44.x86_64"]


def test_provision_defaults_baseline_kernel_hint_to_none() -> None:
    # A profile without the hint threads None, preserving fail-closed selection.
    conn = _ProvConn()
    seen: list[str | None] = []

    def fake_extract(_base: Path, dest: Path, hint: str | None = None) -> BaselineKernel:
        seen.append(hint)
        return BaselineKernel(kernel=dest / "kernel", initrd=None)

    _prov(conn, extract_baseline_kernel=fake_extract).provision(_SYS, _profile())
    assert seen == [None]


def test_provision_reuses_present_baseline_dir_without_re_extracting() -> None:
    # An idempotent retry with the baseline dir already present must not re-mount the base.
    conn = _ProvConn()

    def fail_extract(_base: Path, _dest: Path, _hint: str | None = None) -> BaselineKernel:
        raise AssertionError("must reuse the present baseline dir, not re-extract")

    prov = _prov(
        conn,
        overlay_exists=lambda _overlay: True,
        baseline_exists=lambda _path: True,
        extract_baseline_kernel=fail_extract,
        authority_base=True,
    )
    prov.provision(_SYS, _profile())

    root = _safe_fromstring(conn.recorded_xml[-1])
    assert root.findtext("os/kernel") == f"{storage_module.baseline_dir(_SYS)}/kernel"
    assert root.findtext("os/initrd") == f"{storage_module.baseline_dir(_SYS)}/initrd"


def test_kernel_only_retry_reproves_root_before_rejecting_retained_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _ProvConn()
    prov = _prov(
        conn,
        baseline_exists=lambda path: path.endswith("-baseline"),
        overlay_exists=lambda _path: True,
        extract_baseline_kernel=_real_extract_baseline_kernel,
        authority_base=True,
    )
    guest = Mock()
    guest.inspect_os.return_value = ["/dev/sda"]
    guest.inspect_get_mountpoints.return_value = {"/": "/dev/sda"}
    guest.mountable_device.return_value = "/dev/sda"
    guest.vfs_uuid.return_value = "abcd-1234"
    monkeypatch.setitem(sys.modules, "guestfs", SimpleNamespace(GuestFS=lambda **_: guest))
    root = RootSpecV1(
        architecture="x86_64",
        root="UUID=abcd-1234",
        arguments=("root=UUID=abcd-1234", "rootfstype=ext4"),
        authority="stage-inspection",
        source={"kind": "staged-image", "identity": "sha256:" + "1" * 64},
    )
    saved_arguments = ("root=/dev/vda",)
    observed: list[BaselineKernel] = []

    def check_saved_intent(selection: BaselineKernel) -> None:
        observed.append(selection)
        if selection.root_arguments != saved_arguments:
            raise ValueError("retained intent disagrees with selected baseline")

    profile = _profile()
    with pytest.raises(CategorizedError) as failure:
        prov.provision(_SYS, profile, root_spec=root, before_extract_baseline=check_saved_intent)

    assert isinstance(failure.value.__cause__, ValueError)
    assert str(failure.value.__cause__) == "retained intent disagrees with selected baseline"
    guest.add_drive_opts.assert_called_once_with(
        _VALID["provider"]["local-libvirt"]["rootfs"]["path"], format="qcow2", readonly=True
    )
    guest.mountable_device.assert_called_once_with("/dev/sda")
    guest.vfs_uuid.assert_called_once_with("/dev/sda")
    guest.download.assert_not_called()
    assert [selected.root_arguments for selected in observed] == [
        ("root=/dev/vda", "rootfstype=ext4")
    ]
    assert not conn.recorded_xml


def test_provision_omits_initrd_when_baseline_dir_has_no_initrd() -> None:
    # A present baseline dir whose initrd is absent (embedded-initramfs kernel) renders kernel-only.
    conn = _ProvConn()
    prov = _prov(
        conn,
        baseline_exists=lambda path: path.endswith("-baseline"),  # dir present, initrd absent
        extract_baseline_kernel=lambda _b, _d, _h=None: (_ for _ in ()).throw(
            AssertionError("dir present: must not extract")
        ),
        authority_base=True,
    )
    prov.provision(_SYS, _profile())
    root = _safe_fromstring(conn.recorded_xml[-1])
    assert root.findtext("os/kernel") == f"{storage_module.baseline_dir(_SYS)}/kernel"
    assert root.find("os/initrd") is None


def test_teardown_removes_baseline_dir() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    removed: list[str] = []
    _prov(conn, remove_baseline=removed.append).teardown(name)
    assert removed == [storage_module.baseline_dir(_SYS)]


def _stage_installed_runs(root: Path, system_id: UUID) -> Path:
    """Lay out two installed Runs under ``root`` the way ``runs.install`` stages them."""
    system_dir = root / str(system_id)
    for run in ("run-a", "run-b"):
        (system_dir / run).mkdir(parents=True)
        (system_dir / run / "kernel").write_bytes(b"bzImage")
    (system_dir / "run-b" / "initrd").write_bytes(b"initrd")
    return system_dir


_OTHER_SYS = UUID("22222222-2222-2222-2222-222222222222")


def test_teardown_reclaims_every_installed_run_but_not_another_systems(tmp_path: Path) -> None:
    mine = _stage_installed_runs(tmp_path, _SYS)
    theirs = _stage_installed_runs(tmp_path, _OTHER_SYS)
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    _prov(conn, install_staging_root=str(tmp_path)).teardown(name)
    assert not mine.exists()
    assert (theirs / "run-a" / "kernel").is_file()
    assert (theirs / "run-b" / "initrd").is_file()


def test_teardown_of_an_undefined_domain_still_reclaims_staging_and_repeats_as_noop(
    tmp_path: Path,
) -> None:
    mine = _stage_installed_runs(tmp_path, _SYS)
    prov = _prov(
        _ProvConn(lookup_error=libvirt.VIR_ERR_NO_DOMAIN), install_staging_root=str(tmp_path)
    )
    prov.teardown(domain_name_for(_SYS))
    assert not mine.exists()
    prov.teardown(domain_name_for(_SYS))  # the achieved post-state; no raise
    assert tmp_path.is_dir()


def test_reprovision_reclaims_the_prior_runs_staged_kernels(tmp_path: Path) -> None:
    mine = _stage_installed_runs(tmp_path, _SYS)
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    _prov(conn, install_staging_root=str(tmp_path)).reprovision(_SYS, _profile())
    assert not mine.exists()
    assert conn.defined[name].created is True


def test_teardown_without_an_install_staging_root_reclaims_none() -> None:
    # The authority lane and direct constructions own no install staging (no root bound).
    removed: list[str] = []
    name = domain_name_for(_SYS)
    LocalLibvirtProvisioning(
        connect=lambda: _ProvConn(lookup_error=libvirt.VIR_ERR_NO_DOMAIN),
        files=ProvisioningFiles(
            remove_overlay=lambda _overlay: None,
            remove_baseline=lambda _baseline: None,
            remove_install_staging=removed.append,
        ),
    ).teardown(name)
    assert removed == []


def test_real_remove_install_staging_oserror_is_infrastructure_failure_naming_only_the_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _rmtree_failed(_path: object, *_: object, **__: object) -> None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(storage_module.shutil, "rmtree", _rmtree_failed)
    staging = tmp_path / str(_SYS)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_remove_install_staging(str(staging))

    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert str(caught.value) == "failed to remove the per-System install staging directory"
    assert caught.value.details == {"op": "remove_install_staging", "staging": str(_SYS)}


def test_teardown_propagates_an_install_staging_reclaim_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stage_installed_runs(tmp_path, _SYS)

    def _rmtree_failed(_path: object, *_: object, **__: object) -> None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(storage_module.shutil, "rmtree", _rmtree_failed)
    prov = _prov(
        _ProvConn(lookup_error=libvirt.VIR_ERR_NO_DOMAIN), install_staging_root=str(tmp_path)
    )
    with pytest.raises(CategorizedError) as caught:
        prov.teardown(domain_name_for(_SYS))
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


def test_teardown_undefines_with_snapshot_metadata_flag() -> None:
    # Teardown must undefine with VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA so a snapshotted domain
    # undefines cleanly instead of libvirt refusing on residual snapshot metadata (ADR-0378).
    name = domain_name_for(_SYS)
    dom = _ProvDomain(name)
    conn = _ProvConn(defined={name: dom})
    _prov(conn).teardown(name)
    assert dom.undefined is True
    assert dom.undefine_flags == libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA


def test_provision_define_error_is_provisioning_failure() -> None:
    conn = _ProvConn(define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE


def test_provision_create_error_is_provisioning_failure() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        arriving={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_INTERNAL_ERROR)}
    )
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE


def test_provision_real_create_failure_undefines_domain() -> None:
    # A real start failure (not "already running") must undefine the domain `defineXML` just
    # registered, so provision is transactional — no defined-but-unstarted domain is leaked.
    name = domain_name_for(_SYS)
    dom = _ProvDomain(name, create_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    conn = _ProvConn(arriving={name: dom})
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert dom.undefined is True  # the defined-but-unstarted domain was cleaned up
    # leftover refusal (#3949) + capabilities resolution (ADR-0340) + SSH-port reuse lookup +
    # define/start + the ADR-0680 domain teardown, all closed.
    assert conn.closed == 5


def test_provision_already_running_domain_does_not_undefine() -> None:
    # "already running" (OPERATION_INVALID) is the desired post-state — the live domain must
    # NOT be undefined.
    name = domain_name_for(_SYS)
    dom = _ProvDomain(name, create_error=libvirt.VIR_ERR_OPERATION_INVALID)
    conn = _ProvConn(arriving={name: dom})
    _prov(conn).provision(_SYS, _profile())
    assert dom.undefined is False  # kept the running domain


# --- retry against a running domain; failure removes the domain (ADR-0680) ------------------


def test_provision_active_domain_skips_truncate_and_create() -> None:
    # A lease-reclaimed retry: an earlier attempt started this boot after its own truncate, so the
    # console must not be truncated again and the domain must not be re-created.
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name, active=True)})
    truncated: list[Path] = []
    prov = _prov(conn, prepare_console_log=truncated.append, authority_base=True)
    assert prov.provision(_SYS, _profile()) == name
    assert truncated == []
    assert conn.defined[name].created is False
    assert len(conn.recorded_xml) == 1  # still redefined, as before


def test_provision_start_failure_path_tears_domain_down() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        arriving={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_INTERNAL_ERROR)}
    )
    with pytest.raises(CategorizedError):
        _prov(conn).provision(_SYS, _profile())
    assert conn.defined[name].undefine_flags is not None  # the teardown's undefineFlags ran


def test_provision_console_failure_tears_domain_down() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})  # an earlier authority-lane attempt's

    def fail(_path: Path) -> None:
        raise CategorizedError("console", category=ErrorCategory.PROVISIONING_FAILURE)

    with pytest.raises(CategorizedError):
        _prov(conn, prepare_console_log=fail, authority_base=True).provision(_SYS, _profile())
    assert conn.defined[name].undefine_flags is not None


def test_provision_teardown_fault_keeps_original_error() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        arriving={
            name: _ProvDomain(
                name,
                create_error=libvirt.VIR_ERR_INTERNAL_ERROR,
                undefine_error=libvirt.VIR_ERR_INTERNAL_ERROR,
            )
        }
    )
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE


# --- gdbstub port allocation (ADR-0210 §1) -------------------------------------------------


def _gdb_profile() -> ProvisioningProfile:
    return _profile(debug={"gdbstub": True})


def _prov_with_port(
    conn: _ProvConn, *, free_port: Callable[[], int], authority_base: bool = False
) -> LocalLibvirtProvisioning:
    return LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            make_overlay=lambda _base, _overlay: None,
            remove_overlay=lambda _overlay: None,
            remove_baseline=lambda _baseline: None,
            overlay_exists=lambda _overlay: False,
            baseline_exists=lambda _path: False,
            prepare_console_log=lambda _path: None,
            overlay_virtual_size=lambda _overlay: 1 << 60,
            resize_overlay=lambda _overlay, _gb: None,
        ),
        materialize_rootfs=lambda rootfs, _system_id, _arch, *, job_id=None: rootfs.path,
        free_port=free_port,
        extract_baseline_kernel=_fake_extract,
        authority_base=authority_base,
    )


def test_provision_gdbstub_allocates_a_fresh_port_when_no_prior_domain() -> None:
    conn = _ProvConn()  # lookupByName raises NO_DOMAIN (empty `defined`)
    # gdbstub allocates first, then the always-rendered SSH forward (ADR-0281): two distinct
    # loopback ports, never one shared value (which would collide -gdb and the hostfwd).
    ports = iter([5555, 40022])
    _prov_with_port(conn, free_port=lambda: next(ports)).provision(_SYS, _gdb_profile())
    assert recorded_gdb_port(conn.recorded_xml[-1]) == 5555
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40022


def test_provision_gdbstub_reuses_the_recorded_port_on_retry() -> None:
    name = domain_name_for(_SYS)
    recorded = render_domain_xml(
        _SYS,
        _gdb_profile(),
        disk_path=overlay_path(_SYS),
        gdb_port=6666,
        ssh_port=40023,
        kernel_path=_KERNEL,
    )
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc=recorded)})

    def fail_free_port() -> int:
        raise AssertionError("must reuse the recorded ports, not allocate fresh ones")

    _prov_with_port(conn, free_port=fail_free_port, authority_base=True).provision(
        _SYS, _gdb_profile()
    )
    assert recorded_gdb_port(conn.recorded_xml[-1]) == 6666
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40023


def test_provision_non_gdbstub_records_no_gdb_port_but_records_an_ssh_port() -> None:
    # gdbstub stays gated on the flag; the SSH forward is always rendered (ADR-0281), so a
    # non-gdbstub provision records no -gdb port yet still allocates and records an SSH port.
    conn = _ProvConn()
    ports = iter([40022])
    _prov_with_port(conn, free_port=lambda: next(ports)).provision(_SYS, _profile())
    assert recorded_gdb_port(conn.recorded_xml[-1]) is None
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40022


def test_provision_gdbstub_port_lookup_infra_error_is_infrastructure_failure() -> None:
    # A non-NO_DOMAIN libvirt error during the reuse lookup is an infrastructure fault, not a
    # silent fall-through to a fresh port (which would drift from the live domain).
    conn = _ProvConn(lookup_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov_with_port(conn, free_port=lambda: 5555).provision(_SYS, _gdb_profile())
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


def test_provision_gdbstub_malformed_recorded_xml_is_infrastructure_failure() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc="<domain>")})

    def fail_free_port() -> int:
        raise AssertionError("malformed live XML must not allocate a replacement gdbstub port")

    with pytest.raises(CategorizedError) as caught:
        _prov_with_port(conn, free_port=fail_free_port, authority_base=True).provision(
            _SYS, _gdb_profile()
        )
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert caught.value.details == {"domain": name}
    # capabilities resolution (ADR-0340) + the gdbstub-port read that raised, both closed.
    assert conn.closed == 2


def test_provision_already_running_domain_is_idempotent() -> None:
    # A retry after a partial provision: defineXML redefines, create() reports "already
    # running" (OPERATION_INVALID) — the desired post-state, not a failure.
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        defined={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_OPERATION_INVALID)}
    )
    assert _prov(conn, authority_base=True).provision(_SYS, _profile()) == name  # no raise
    # capabilities resolution (ADR-0340) + SSH-port reuse lookup + define/start, all closed.
    assert conn.closed == 3


# --- drgn-live SSH port allocation (ADR-0218 §3) -------------------------------------------


def _ssh_profile() -> ProvisioningProfile:
    # The loopback SSH forward renders on every domain (ADR-0281), so a default profile exercises
    # the SSH-port allocation path — no credential field (retired, ADR-0315).
    return _profile()


def test_provision_ssh_allocates_a_fresh_port_when_no_prior_domain() -> None:
    conn = _ProvConn()  # lookupByName raises NO_DOMAIN (empty `defined`)
    _prov_with_port(conn, free_port=lambda: 40022).provision(_SYS, _ssh_profile())
    # The fresh port was recorded into the defined domain's forwarded SSH arg on loopback.
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40022


def test_provision_ssh_reuses_the_recorded_port_on_retry() -> None:
    name = domain_name_for(_SYS)
    recorded = render_domain_xml(
        _SYS, _ssh_profile(), disk_path=overlay_path(_SYS), ssh_port=40023, kernel_path=_KERNEL
    )
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc=recorded)})

    def fail_free_port() -> int:
        raise AssertionError("must reuse the recorded SSH port, not allocate a fresh one")

    _prov_with_port(conn, free_port=fail_free_port, authority_base=True).provision(
        _SYS, _ssh_profile()
    )
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40023


def test_provision_always_allocates_an_ssh_port() -> None:
    # The SSH forward is plumbing now (ADR-0281, #937): a default profile always allocates and
    # records a forwarded SSH port.
    conn = _ProvConn()
    ports = iter([40022])
    _prov_with_port(conn, free_port=lambda: next(ports)).provision(_SYS, _profile())
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40022


def test_provision_ssh_port_lookup_infra_error_is_infrastructure_failure() -> None:
    # A non-NO_DOMAIN libvirt error during the reuse lookup is an infrastructure fault, not a
    # silent fall-through to a fresh port (which would drift from the live forwarded port).
    conn = _ProvConn(lookup_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov_with_port(conn, free_port=lambda: 40022).provision(_SYS, _ssh_profile())
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


def test_provision_ssh_malformed_recorded_xml_is_infrastructure_failure() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc="<domain>")})

    def fail_free_port() -> int:
        raise AssertionError("malformed live XML must not allocate a replacement SSH port")

    with pytest.raises(CategorizedError) as caught:
        _prov_with_port(conn, free_port=fail_free_port, authority_base=True).provision(
            _SYS, _ssh_profile()
        )
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert caught.value.details == {"domain": name}
    # capabilities resolution (ADR-0340) + the SSH-port read that raised, both closed.
    assert conn.closed == 2


def test_provision_gdbstub_and_ssh_allocate_both_ports() -> None:
    # A System provisioned for both transports bind-probes two independent loopback ports, both
    # recorded into the one defined domain XML.
    ports = iter([5555, 40022])
    conn = _ProvConn()
    profile = _profile(debug={"gdbstub": True})
    _prov_with_port(conn, free_port=lambda: next(ports)).provision(_SYS, profile)
    assert recorded_gdb_port(conn.recorded_xml[-1]) == 5555
    assert recorded_ssh_port(conn.recorded_xml[-1]) == 40022


def test_teardown_destroys_and_undefines() -> None:
    name = domain_name_for(_SYS)
    dom = _ProvDomain(name)
    conn = _ProvConn(defined={name: dom})
    _prov(conn).teardown(name)
    assert dom.destroyed is True and dom.undefined is True
    assert conn.closed == 1  # the connection is closed after use (no leak)


def test_provision_creates_overlay_over_base_and_attaches_it() -> None:
    # The disk attached to the domain is a per-System overlay backed by the resolved base, so two
    # Systems never contend for the base's qcow2 write lock and guest state does not bleed.
    made: list[tuple[str, str]] = []
    conn = _ProvConn()
    _prov(conn, make_overlay=lambda base, ov: made.append((base, ov))).provision(_SYS, _profile())
    base, overlay = made[0]
    assert base == "/var/lib/kdive/rootfs/fedora-40.qcow2"  # the _VALID base
    assert overlay == overlay_path(_SYS)
    disk = _safe_fromstring(conn.recorded_xml[0]).find("devices/disk/source")
    assert disk is not None and disk.get("file") == overlay  # the domain boots the overlay


def test_provision_grows_overlay_to_profile_disk_gb() -> None:
    # End-to-end plumbing guard (ADR-0312): the disk_gb stamped on the profile reaches the
    # overlay-resize seam. A wiring regression that dropped it would silently leave the guest
    # at the base size — the phantom-knob bug this fixes — and this default-gate test would fail.
    resize_calls: list[tuple[str, int]] = []
    data = copy.deepcopy(_VALID)
    data["disk_gb"] = 60
    profile = ProvisioningProfile.parse(data)
    conn = _ProvConn()
    _prov(
        conn,
        overlay_virtual_size=lambda _overlay: 6 * 1024**3,  # a 6 GB base to grow past
        resize_overlay=lambda overlay, gb: resize_calls.append((overlay, gb)),
    ).provision(_SYS, profile)
    assert resize_calls == [(overlay_path(_SYS), 60)]


def test_provision_prepares_console_log_before_define() -> None:
    calls: list[tuple[str, str]] = []

    def prepare(path: Path) -> None:
        calls.append(("prepare", path.name))

    class RecordingConn(_ProvConn):
        def defineXML(self, xml: str) -> _ProvDomain:  # noqa: N802 - mirrors libvirt binding
            calls.append(("define", "xml"))
            return super().defineXML(xml)

    conn = RecordingConn()
    LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            make_overlay=lambda _base, _overlay: None,
            overlay_exists=lambda _overlay: False,
            baseline_exists=lambda _path: False,
            prepare_console_log=prepare,
            overlay_virtual_size=lambda _overlay: 1 << 60,
            resize_overlay=lambda _overlay, _gb: None,
        ),
        materialize_rootfs=(
            lambda _rootfs, _system_id, _arch, *, job_id=None: "/var/lib/kdive/rootfs/base.qcow2"
        ),
        extract_baseline_kernel=_fake_extract,
    ).provision(_SYS, _profile())

    assert calls == [("prepare", f"{_SYS}.log"), ("define", "xml")]


def test_prepare_overlay_reuses_existing_overlay_without_creation() -> None:
    made: list[tuple[str, str]] = []
    files = ProvisioningFiles(
        make_overlay=lambda base, overlay: made.append((base, overlay)),
        overlay_exists=lambda overlay: overlay == overlay_path(_SYS),
    )

    overlay = files.prepare_overlay(_SYS, base="/base.qcow2", disk_gb=None)

    assert overlay.path == overlay_path(_SYS)
    assert overlay.created is False
    assert made == []


def test_prepare_overlay_creates_missing_overlay() -> None:
    made: list[tuple[str, str]] = []
    files = ProvisioningFiles(
        make_overlay=lambda base, overlay: made.append((base, overlay)),
        overlay_exists=lambda _overlay: False,
    )

    overlay = files.prepare_overlay(_SYS, base="/base.qcow2", disk_gb=None)

    assert overlay.created is True
    assert made == [("/base.qcow2", overlay_path(_SYS))]


_BASE_BYTES = 6 * 1024**3


def _grow_files(resize_calls: list[tuple[str, int]], *, exists: bool = False) -> ProvisioningFiles:
    return ProvisioningFiles(
        make_overlay=lambda _base, _overlay: None,
        overlay_exists=lambda _overlay: exists,
        overlay_virtual_size=lambda _overlay: _BASE_BYTES,
        resize_overlay=lambda overlay, gb: resize_calls.append((overlay, gb)),
    )


def test_prepare_overlay_grows_when_disk_exceeds_base() -> None:
    calls: list[tuple[str, int]] = []
    _grow_files(calls).prepare_overlay(_SYS, base="/base.qcow2", disk_gb=60)
    assert calls == [(overlay_path(_SYS), 60)]


def test_prepare_overlay_no_resize_at_or_below_base() -> None:
    calls: list[tuple[str, int]] = []
    files = _grow_files(calls)
    files.prepare_overlay(_SYS, base="/base.qcow2", disk_gb=6)  # == base
    files.prepare_overlay(_SYS, base="/base.qcow2", disk_gb=3)  # < base (never shrink)
    assert calls == []


def test_prepare_overlay_never_resizes_reused_overlay() -> None:
    calls: list[tuple[str, int]] = []
    # A present overlay is a running/reused QEMU disk (ADR-0060) — never resize it.
    _grow_files(calls, exists=True).prepare_overlay(_SYS, base="/base.qcow2", disk_gb=60)
    assert calls == []


def test_prepare_overlay_none_disk_never_resizes() -> None:
    calls: list[tuple[str, int]] = []
    _grow_files(calls).prepare_overlay(_SYS, base="/base.qcow2", disk_gb=None)
    assert calls == []


def test_prepare_overlay_resize_failure_removes_the_created_overlay() -> None:
    # A resize failure must reclaim the just-created overlay so a retry re-creates and re-grows
    # it — never reusing an un-grown overlay, which would silently boot the guest at the base
    # size (the phantom-knob regression). The failure propagates as the original error.
    removed: list[str] = []

    def _boom(_overlay: str, _gb: int) -> None:
        raise CategorizedError("resize failed", category=ErrorCategory.PROVISIONING_FAILURE)

    files = ProvisioningFiles(
        make_overlay=lambda _base, _overlay: None,
        overlay_exists=lambda _overlay: False,
        overlay_virtual_size=lambda _overlay: _BASE_BYTES,
        resize_overlay=_boom,
        remove_overlay=removed.append,
    )
    with pytest.raises(CategorizedError) as exc:
        files.prepare_overlay(_SYS, base="/base.qcow2", disk_gb=60)
    assert exc.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert removed == [overlay_path(_SYS)]


def test_baseline_dir_is_per_system_under_rootfs() -> None:
    assert storage_module.baseline_dir(_SYS) == f"{storage_module.rootfs_dir()}/{_SYS}-baseline"


def test_baseline_dir_follows_loaded_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    import kdive.config as config

    for root in ("/first/rootfs", "/second/rootfs"):
        monkeypatch.setenv("KDIVE_LIBVIRT_ROOTFS_ROOT", root)
        config.load()
        assert storage_module.baseline_dir(_SYS) == f"{root}/{_SYS}-baseline"


def test_remove_baseline_for_domain_strips_prefix_and_rmtrees() -> None:
    seen: list[str] = []
    files = ProvisioningFiles(remove_baseline=seen.append)
    files.remove_baseline_for_domain("kdive-" + str(_SYS))
    assert seen == [storage_module.baseline_dir(_SYS)]


def test_teardown_does_not_reclaim_the_shared_uploaded_rootfs() -> None:
    # The investigation-scoped uploaded rootfs base is shared and investigation-owned (ADR-0441):
    # teardown reclaims only the per-System overlay + baseline, never the shared base — the
    # reconciler sweeps own that. Assert teardown touches exactly the overlay + baseline.
    removed_overlay: list[str] = []
    removed_baseline: list[str] = []
    prov = LocalLibvirtProvisioning(
        connect=lambda: _ProvConn(lookup_error=libvirt.VIR_ERR_NO_DOMAIN),
        files=ProvisioningFiles(
            remove_overlay=lambda overlay: removed_overlay.append(overlay),
            remove_baseline=lambda baseline: removed_baseline.append(baseline),
        ),
    )
    prov.teardown(domain_name_for(_SYS))
    assert removed_overlay == [storage_module.overlay_path(_SYS)]
    assert removed_baseline == [storage_module.baseline_dir(_SYS)]


def test_baseline_exists_seam_is_injectable() -> None:
    files = ProvisioningFiles(baseline_exists=lambda path: True)
    assert files.baseline_exists(storage_module.baseline_dir(_SYS)) is True


def test_real_make_overlay_timeout_is_provisioning_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _timeout(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["qemu-img"], timeout=storage_module._QEMU_IMG_TIMEOUT_S)

    monkeypatch.setattr(storage_module.subprocess, "run", _timeout)
    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert str(caught.value) == "qemu-img exceeded the overlay creation timeout"
    assert caught.value.details == {
        "op": "create_overlay",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
        "timeout_s": storage_module._QEMU_IMG_TIMEOUT_S,
    }


def test_real_make_overlay_missing_qemu_img_is_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This exercises the exec-time-vanished branch (resolved, then FileNotFoundError from the
    # launch itself), not the unresolvable-tool branch below — resolution must be mocked to
    # succeed, or an environment where qemu-img is not on the fixed search path would silently
    # take the other branch and never reach subprocess.run at all.
    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")

    def _missing(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("qemu-img")

    monkeypatch.setattr(storage_module.subprocess, "run", _missing)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    assert caught.value.category is ErrorCategory.MISSING_DEPENDENCY
    assert caught.value.details == {
        "op": "create_overlay",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
    }


def test_real_make_overlay_uses_resolved_qemu_img_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    kwargs_seen: list[dict[str, object]] = []
    chmods: list[tuple[str, int]] = []
    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(storage_module.os, "chmod", lambda path, mode: chmods.append((path, mode)))

    def _record(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        kwargs_seen.append(kwargs)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(storage_module.subprocess, "run", _record)

    storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    # The full argv must create a qcow2 overlay backed by the qcow2 base: a wrong format flag
    # (e.g. raw backing) would make the guest read the qcow2 header as raw and fail to mount.
    assert calls[0] == [
        "/usr/bin/qemu-img",
        "create",
        "-q",
        "-f",
        "qcow2",
        "-F",
        "qcow2",
        "-b",
        "/base.qcow2",
        "/overlay.qcow2",
    ]
    # Output must be captured as text for the nonzero-return stderr tail, and check must stay
    # False so the function classifies failures itself instead of raising CalledProcessError.
    assert kwargs_seen[0]["capture_output"] is True
    assert kwargs_seen[0]["text"] is True
    assert kwargs_seen[0]["check"] is False
    assert kwargs_seen[0]["timeout"] == storage_module._QEMU_IMG_TIMEOUT_S
    assert chmods == [("/overlay.qcow2", 0o664)]


def test_real_make_overlay_chmod_oserror_is_infrastructure_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _created(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    def _chmod_denied(_path: str, _mode: int) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(storage_module.subprocess, "run", _created)
    monkeypatch.setattr(storage_module.os, "chmod", _chmod_denied)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert str(caught.value) == (
        "failed to grant shared-libvirt write access to the per-System rootfs overlay"
    )
    assert caught.value.details == {
        "op": "chmod_overlay",
        "overlay": "overlay.qcow2",
        "error": "PermissionError",
    }


def test_real_make_overlay_unresolvable_qemu_img_is_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When qemu-img is not on PATH (which returns None) the function fails fast with a
    # MISSING_DEPENDENCY before ever invoking subprocess.run.
    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda _tool: None)

    def _must_not_run(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("subprocess.run must not be reached when qemu-img is unresolvable")

    monkeypatch.setattr(storage_module.subprocess, "run", _must_not_run)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    assert caught.value.category is ErrorCategory.MISSING_DEPENDENCY
    assert str(caught.value) == (
        "qemu-img is not installed; cannot create the per-System rootfs overlay; not found in "
        f"any of {storage_module.PROVIDER_TOOL_SEARCH_PATH}"
    )
    assert caught.value.details == {
        "op": "create_overlay",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
        "searched": storage_module.PROVIDER_TOOL_SEARCH_PATH,
    }


def test_real_make_overlay_nonzero_return_is_provisioning_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = "x" * (storage_module._QEMU_IMG_ERROR_TAIL_CHARS + 10)

    def _failed(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr=stderr)

    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(storage_module.subprocess, "run", _failed)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert str(caught.value) == "qemu-img failed to create the per-System rootfs overlay"
    assert caught.value.details == {
        "op": "create_overlay",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
        "stderr": stderr[-storage_module._QEMU_IMG_ERROR_TAIL_CHARS :],
    }


def test_real_make_overlay_launch_oserror_is_infrastructure_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fork_failed(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise OSError("fork failed")

    monkeypatch.setattr(storage_module.subprocess, "run", _fork_failed)
    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_make_overlay("/base.qcow2", "/overlay.qcow2")

    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert str(caught.value) == "failed to launch qemu-img to create the per-System rootfs overlay"
    assert caught.value.details == {
        "op": "create_overlay",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
        "error": "OSError",
    }


def test_real_remove_overlay_oserror_is_infrastructure_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _unlink_failed(self: object, *, missing_ok: bool = False) -> None:
        del self, missing_ok
        raise PermissionError("permission denied")

    monkeypatch.setattr(storage_module.Path, "unlink", _unlink_failed)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_remove_overlay("/rootfs/overlay.qcow2")

    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert str(caught.value) == "failed to remove the per-System rootfs overlay"
    assert caught.value.details == {
        "op": "remove_overlay",
        "overlay": "overlay.qcow2",
        "error": "PermissionError",
    }


def test_real_remove_overlay_absent_file_is_noop(tmp_path: Path) -> None:
    # An absent overlay is the achieved post-state: unlink(missing_ok=True) must not raise.
    storage_module._real_remove_overlay(str(tmp_path / "gone-overlay.qcow2"))


def test_real_overlay_virtual_size_unparseable_json_is_provisioning_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _info(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=args, returncode=0, stdout='{"format": "qcow2"}')

    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(storage_module.subprocess, "run", _info)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_overlay_virtual_size("/overlay.qcow2")

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert str(caught.value) == (
        "qemu-img info returned no readable virtual-size for the per-System overlay"
    )
    assert caught.value.details == {
        "op": "overlay_info",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
    }


def test_run_qemu_img_unresolvable_is_missing_dependency_naming_searched_dirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `_run_qemu_img` resolves `qemu-img` independently of `_real_make_overlay` (storage.py
    # duplicates the resolve/exec/error-mapping logic rather than sharing it), so its own
    # unresolvable branch needs its own coverage alongside #2333's shared search-dir fix.
    monkeypatch.setattr(storage_module, "resolve_provider_tool", lambda _tool: None)

    def _must_not_run(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("subprocess.run must not be reached when qemu-img is unresolvable")

    monkeypatch.setattr(storage_module.subprocess, "run", _must_not_run)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_resize_overlay("/overlay.qcow2", 10)

    assert caught.value.category is ErrorCategory.MISSING_DEPENDENCY
    assert str(caught.value) == (
        "qemu-img is not installed; cannot resize the per-System rootfs overlay; not found in "
        f"any of {storage_module.PROVIDER_TOOL_SEARCH_PATH}"
    )
    assert caught.value.details == {
        "op": "resize_overlay",
        "overlay": "overlay.qcow2",
        "tool": "qemu-img",
        "disk_gb": 10,
        "searched": storage_module.PROVIDER_TOOL_SEARCH_PATH,
    }


def test_real_remove_baseline_oserror_is_infrastructure_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _rmtree_failed(_path: object, *_: object, **__: object) -> None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(storage_module.shutil, "rmtree", _rmtree_failed)
    baseline = storage_module.baseline_dir(_SYS)

    with pytest.raises(CategorizedError) as caught:
        storage_module._real_remove_baseline(baseline)

    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert str(caught.value) == "failed to remove the per-System baseline kernel directory"
    assert caught.value.details == {
        "op": "remove_baseline",
        "baseline": Path(baseline).name,
    }


def test_prepare_console_log_oserror_is_provisioning_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _mkdir_failed(self: object, *args: object, **kwargs: object) -> None:
        del self, args, kwargs
        raise OSError("disk full")

    monkeypatch.setattr(storage_module.Path, "mkdir", _mkdir_failed)
    path = Path(f"/var/log/kdive/{_SYS}/console.log")

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(path)

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert caught.value.details == {"path": str(path), "reason": "OSError"}


def test_prepare_console_log_truncates_in_place_and_keeps_worker_identity(tmp_path: Path) -> None:
    # ADR-0576: the worker owns one console inode across boots. The prepare truncates the
    # prior boot's bytes away (the current-boot window starts empty), keeps the same inode,
    # and leaves it mode 0664 so the fixed worker can read it while the shared session daemon
    # can append through the setgid directory's kdive-live-libvirt group.
    path = tmp_path / f"{_SYS}.log"
    path.write_bytes(b"prior boot bytes")
    inode_before = path.stat().st_ino

    storage_module._prepare_console_log(path)

    st = path.stat()
    assert path.read_bytes() == b""
    assert st.st_ino == inode_before
    assert st.st_mode & 0o777 == 0o664


def test_prepare_console_log_records_a_fresh_boot_marker_per_start(tmp_path: Path) -> None:
    # #3254: the inode survives every start (ADR-0576), so each prepare writes a fresh nonce
    # beside the log; console rotation keys its boot identity on it instead of mtime.
    path = tmp_path / f"{_SYS}.log"
    marker = tmp_path / f"{_SYS}.boot"

    storage_module._prepare_console_log(path)
    first = marker.read_text()
    storage_module._prepare_console_log(path)
    second = marker.read_text()

    assert len(first) == 32 and int(first, 16) >= 0
    assert second != first
    assert marker.stat().st_mode & 0o777 == 0o644
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{_SYS}.boot", f"{_SYS}.log"]


def test_record_console_boot_failure_is_provisioning_failure_without_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / f"{_SYS}.log"
    path.touch()

    def _replace_failed(src: object, dst: object) -> None:
        del src, dst
        raise PermissionError("denied")

    monkeypatch.setattr(storage_module.os, "replace", _replace_failed)

    with pytest.raises(CategorizedError) as caught:
        storage_module.record_console_boot(path)

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert caught.value.details == {
        "path": str(tmp_path / f"{_SYS}.boot"),
        "reason": "PermissionError",
    }
    assert [p.name for p in tmp_path.iterdir()] == [f"{_SYS}.log"]


def test_concurrent_console_boot_markers_both_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Starts of one System are not serialized (a Run's boot holds no System fence while control
    # power does), so a second start can write its marker between the first's create and
    # rename. Both must succeed; the marker is last-writer-wins and no temp file is left.
    path = tmp_path / f"{_SYS}.log"
    path.touch()
    real_replace = os.replace
    interleaved: list[bool] = []

    def _replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if not interleaved:
            interleaved.append(True)
            storage_module.record_console_boot(path)
        real_replace(src, dst)

    monkeypatch.setattr(storage_module.os, "replace", _replace)

    storage_module.record_console_boot(path)

    assert interleaved == [True]
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{_SYS}.boot", f"{_SYS}.log"]
    assert len((tmp_path / f"{_SYS}.boot").read_text()) == 32


def test_prepare_console_log_creates_missing_parents_and_file(tmp_path: Path) -> None:
    # A never-provisioned build host has no /var/lib/kdive/console yet; the customization
    # boot's prepare is what guarantees the directory exists before createXML.
    path = tmp_path / "kdive" / "console" / f"{_SYS}.log"

    storage_module._prepare_console_log(path)

    assert path.is_file()
    assert path.read_bytes() == b""


def test_prepare_console_log_rejects_symlinked_path(tmp_path: Path) -> None:
    real = tmp_path / "real.log"
    real.write_bytes(b"x")
    link = tmp_path / f"{_SYS}.log"
    link.symlink_to(real)

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(link)

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert caught.value.details["reason"] == "path is a symlink"


def test_prepare_console_log_rejects_foreign_owned_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The shared session daemon recreates the log as root:0600 when a start happens
    # out-of-band (ADR-0576); the next kdive start must fail fast instead of booting against
    # evidence the worker cannot read.
    path = tmp_path / f"{_SYS}.log"
    path.write_bytes(b"x")
    owner_uid = path.stat().st_uid
    monkeypatch.setattr(os, "geteuid", lambda: owner_uid + 1)

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(path)

    assert caught.value.details["reason"] == (
        f"owned by uid {owner_uid}, not {owner_uid + 1} or another worker slot of this host"
    )
    assert path.read_bytes() == b"x"


def test_prepare_console_log_rejects_hard_linked_file(tmp_path: Path) -> None:
    path = tmp_path / f"{_SYS}.log"
    path.write_bytes(b"x")
    os.link(path, tmp_path / "alias.log")

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(path)

    assert caught.value.details["reason"] == "carries 2 links"


def test_prepare_console_for_domain_rejects_non_system_domain() -> None:
    with pytest.raises(CategorizedError) as caught:
        storage_module.prepare_console_for_domain(f"kdive-build-{_SYS}")

    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert caught.value.details == {"domain": f"kdive-build-{_SYS}"}


def test_teardown_removes_the_overlay() -> None:
    removed: list[str] = []
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    _prov(conn, remove_overlay=removed.append).teardown(name)
    assert removed == [overlay_path(_SYS)]


def test_teardown_removes_overlay_even_when_domain_already_gone() -> None:
    # The overlay must be reclaimed regardless of whether the domain still exists.
    removed: list[str] = []
    conn = _ProvConn(lookup_error=libvirt.VIR_ERR_NO_DOMAIN)
    _prov(conn, remove_overlay=removed.append).teardown(domain_name_for(_SYS))
    assert removed == [overlay_path(_SYS)]


def test_provision_runs_customizers_only_when_overlay_created() -> None:
    # Customizers mutate the overlay's guest filesystem (e.g. injecting the per-System SSH
    # bootstrap key, #963); running them against a present overlay would re-mutate a live disk a
    # running QEMU already holds open, so the loop must be gated on `PreparedOverlay.created`.
    calls: list[str] = []

    def customizer(overlay: str) -> None:
        calls.append(overlay)

    created_conn = _ProvConn()
    _prov(created_conn, overlay_exists=lambda _overlay: False, authority_base=True).provision(
        _SYS, _profile(), overlay_customizers=(customizer,)
    )
    assert calls == [overlay_path(_SYS)]

    calls.clear()
    name = domain_name_for(_SYS)
    reuse_conn = _ProvConn(
        defined={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_OPERATION_INVALID)}
    )
    _prov(reuse_conn, overlay_exists=lambda _overlay: True, authority_base=True).provision(
        _SYS, _profile(), overlay_customizers=(customizer,)
    )
    assert calls == []


def test_provision_customizer_failure_removes_the_overlay() -> None:
    # A customizer failure must reclaim the just-created overlay, mirroring a real start failure
    # (the loop runs inside the same try/except that catches CategorizedError).
    removed: list[str] = []

    def failing_customizer(_overlay: str) -> None:
        raise CategorizedError(
            "synthetic customizer failure",
            category=ErrorCategory.PROVISIONING_FAILURE,
        )

    conn = _ProvConn()
    with pytest.raises(CategorizedError) as caught:
        _prov(conn, remove_overlay=removed.append).provision(
            _SYS, _profile(), overlay_customizers=(failing_customizer,)
        )

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert removed == [overlay_path(_SYS)]
    # The customizer runs before define/start: no domain should have been defined.
    assert conn.recorded_xml == []


def test_provision_skips_overlay_create_when_it_already_exists() -> None:
    # Idempotent retry of an already-running System: the overlay QEMU still holds open must NOT
    # be recreated (qemu-img would fail the lock or truncate the live disk). provision skips the
    # create when the overlay is present and still reaches the already-running success post-state.
    def _boom(_base: str, _overlay: str) -> None:
        raise AssertionError("make_overlay must not run when the overlay already exists")

    name = domain_name_for(_SYS)
    conn = _ProvConn(
        defined={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_OPERATION_INVALID)}
    )
    prov = _prov(
        conn, make_overlay=_boom, overlay_exists=lambda _overlay: True, authority_base=True
    )
    assert prov.provision(_SYS, _profile()) == name  # no raise, no overlay recreate


def test_provision_create_failure_removes_the_overlay() -> None:
    # A real start failure must reclaim the overlay it just created, mirroring the domain undefine,
    # so a failed provision leaks neither a defined domain nor an overlay file.
    removed: list[str] = []
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        arriving={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_INTERNAL_ERROR)}
    )
    with pytest.raises(CategorizedError):
        _prov(conn, remove_overlay=removed.append).provision(_SYS, _profile())
    assert removed == [overlay_path(_SYS)]


def test_provision_cleanup_failure_preserves_start_failure_category() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        arriving={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_INTERNAL_ERROR)}
    )

    def fail_remove(_overlay: str) -> None:
        raise CategorizedError(
            "synthetic overlay cleanup failure",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        )

    with pytest.raises(CategorizedError) as caught:
        _prov(conn, remove_overlay=fail_remove).provision(_SYS, _profile())

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE


def test_provision_console_log_failure_removes_the_overlay() -> None:
    removed: list[str] = []
    conn = _ProvConn()

    def fail_prepare(_path: Path) -> None:
        raise CategorizedError(
            "synthetic console log failure",
            category=ErrorCategory.PROVISIONING_FAILURE,
        )

    with pytest.raises(CategorizedError) as caught:
        LocalLibvirtProvisioning(
            connect=lambda: conn,
            files=ProvisioningFiles(
                make_overlay=lambda _base, _overlay: None,
                remove_overlay=removed.append,
                overlay_exists=lambda _overlay: False,
                baseline_exists=lambda _path: False,
                prepare_console_log=fail_prepare,
                overlay_virtual_size=lambda _overlay: 1 << 60,
                resize_overlay=lambda _overlay, _gb: None,
            ),
            materialize_rootfs=lambda _rootfs, _system_id, _arch, *, job_id=None: (
                "/var/lib/kdive/rootfs/base.qcow2"
            ),
            extract_baseline_kernel=_fake_extract,
        ).provision(_SYS, _profile())

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert removed == [overlay_path(_SYS)]
    assert conn.recorded_xml == []


def test_provision_failure_keeps_preexisting_overlay() -> None:
    # A retry can fail after finding an existing overlay. That overlay may belong to a live or
    # recoverable previous attempt, so this call must not remove a file it did not create.
    removed: list[str] = []
    conn = _ProvConn(define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError):
        _prov(
            conn,
            remove_overlay=removed.append,
            overlay_exists=lambda _overlay: True,
        ).provision(_SYS, _profile())
    assert removed == []


def test_provision_failure_still_closes_connection() -> None:
    conn = _ProvConn(define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError):
        _prov(conn).provision(_SYS, _profile())
    # leftover refusal (#3949) + capabilities resolution (ADR-0340) + SSH-port reuse lookup + the
    # failed define + the ADR-0680 domain teardown, all closed even on a libvirt failure.
    assert conn.closed == 5


# --- failure-path host-artifact reclaim (ADR-0435, superseded shared-base arm by ADR-0441) ---


def _upload_profile() -> ProvisioningProfile:
    return _profile(rootfs={"kind": "upload", "checksum_sha256": "c"})


def _raise_baseline_multiple_kernels(
    _base: Path, _dest: Path, _hint: str | None = None
) -> BaselineKernel:
    raise CategorizedError(
        "rootfs /boot has multiple kernels", category=ErrorCategory.CONFIGURATION_ERROR
    )


def test_provision_upload_baseline_failure_reclaims_baseline_not_shared_base() -> None:
    # AC-9: an upload-kind provision whose baseline extraction fails reclaims the (partial) baseline
    # dir this call created but NOT the shared, investigation-owned base (ADR-0441 supersedes the
    # ADR-0435 §1 staged-base arm) — a failing System must not unlink a base a sibling still boots.
    # The overlay is untouched (its create step was not reached).
    removed_overlay: list[str] = []
    removed_baseline: list[str] = []
    conn = _ProvConn()
    with pytest.raises(CategorizedError) as caught:
        _prov(
            conn,
            remove_overlay=removed_overlay.append,
            remove_baseline=removed_baseline.append,
            extract_baseline_kernel=_raise_baseline_multiple_kernels,
        ).provision(_SYS, _upload_profile())
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert removed_baseline == [storage_module.baseline_dir(_SYS)]
    assert removed_overlay == []  # overlay create step never reached
    assert conn.recorded_xml == []  # no domain defined


def test_provision_create_failure_reclaims_baseline_dir_and_overlay() -> None:
    # A start failure reclaims the baseline dir this call extracted alongside the overlay (the
    # pre-existing baseline-dir leak, #1501).
    removed_overlay: list[str] = []
    removed_baseline: list[str] = []
    name = domain_name_for(_SYS)
    conn = _ProvConn(
        arriving={name: _ProvDomain(name, create_error=libvirt.VIR_ERR_INTERNAL_ERROR)}
    )
    with pytest.raises(CategorizedError):
        _prov(
            conn,
            remove_overlay=removed_overlay.append,
            remove_baseline=removed_baseline.append,
        ).provision(_SYS, _profile())
    assert removed_overlay == [overlay_path(_SYS)]
    assert removed_baseline == [storage_module.baseline_dir(_SYS)]


def test_provision_upload_failure_keeps_preexisting_overlay_and_baseline() -> None:
    # An upload-kind retry that fails after finding the overlay + baseline already present must not
    # remove artifacts it did not create — they may back a live or recoverable previous attempt.
    removed_overlay: list[str] = []
    removed_baseline: list[str] = []
    conn = _ProvConn(define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError):
        _prov(
            conn,
            remove_overlay=removed_overlay.append,
            remove_baseline=removed_baseline.append,
            overlay_exists=lambda _overlay: True,
            baseline_exists=lambda _path: True,
            extract_baseline_kernel=_raise_baseline_multiple_kernels,  # must be reused, not called
        ).provision(_SYS, _upload_profile())
    assert removed_overlay == []
    assert removed_baseline == []


def test_provision_baseline_reclaim_failure_preserves_original_error() -> None:
    # A reclaim-time CategorizedError (e.g. an OSError removing the baseline dir) is swallowed so
    # the original provisioning error's category survives, like the overlay-cleanup case.
    def fail_remove_baseline(_baseline: str) -> None:
        raise CategorizedError(
            "synthetic baseline reclaim failure",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        )

    conn = _ProvConn()
    with pytest.raises(CategorizedError) as caught:
        _prov(
            conn,
            remove_baseline=fail_remove_baseline,
            extract_baseline_kernel=_raise_baseline_multiple_kernels,
        ).provision(_SYS, _upload_profile())
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_provision_upload_materialize_failure_reclaims_nothing() -> None:
    # AC-9: if the shared-base materialization itself fails, the failure path reclaims NOTHING — the
    # baseline/overlay steps were never entered, and the shared base is not this provision's to
    # unlink (ADR-0441). The reconciler sweeps own the base; a failing sibling never touches it.
    removed_overlay: list[str] = []
    removed_baseline: list[str] = []

    def fail_materialize(
        _rootfs: object, _system_id: UUID, _arch: str, *, job_id: UUID | None = None
    ) -> str:
        raise CategorizedError(
            "upload-kind rootfs was never uploaded", category=ErrorCategory.CONFIGURATION_ERROR
        )

    conn = _ProvConn()
    prov = LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            remove_overlay=removed_overlay.append,
            remove_baseline=removed_baseline.append,
            overlay_exists=lambda _overlay: False,
            baseline_exists=lambda _path: False,
            prepare_console_log=lambda _path: None,
        ),
        materialize_rootfs=fail_materialize,
        extract_baseline_kernel=_fake_extract,
    )
    with pytest.raises(CategorizedError):
        prov.provision(_SYS, _upload_profile())
    assert removed_baseline == []
    assert removed_overlay == []


def test_teardown_absent_domain_closes_connection() -> None:
    conn = _ProvConn()
    _prov(conn).teardown(domain_name_for(_SYS))  # NO_DOMAIN -> early return
    assert conn.closed == 1  # the finally still closes


def test_teardown_absent_domain_is_noop() -> None:
    _prov(_ProvConn()).teardown(domain_name_for(_SYS))  # no raise


def test_teardown_not_running_domain_still_undefines() -> None:
    name = domain_name_for(_SYS)
    dom = _ProvDomain(name, destroy_error=libvirt.VIR_ERR_OPERATION_INVALID)
    conn = _ProvConn(defined={name: dom})
    _prov(conn).teardown(name)
    assert dom.undefined is True  # OPERATION_INVALID on destroy is ignored


def test_teardown_other_libvirt_error_is_infrastructure_failure() -> None:
    conn = _ProvConn(lookup_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).teardown(domain_name_for(_SYS))
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


def test_reprovision_tears_down_then_redefines_same_name() -> None:
    # Reprovision-in-place (ADR-0038): destroy+undefine the current domain, then define+start
    # the new profile under the SAME deterministic domain name (same system_id).
    name = domain_name_for(_SYS)
    old = _ProvDomain(name)
    conn = _ProvConn(defined={name: old})
    result = _prov(conn).reprovision(_SYS, _profile())
    assert result == name  # same domain name (same system_id)
    assert old.destroyed is True and old.undefined is True  # prior install wiped (destructive)
    assert conn.defined[name].created is True  # the new domain is defined and started


def test_reprovision_on_absent_domain_still_provisions() -> None:
    # A reprovision whose prior domain is already gone (e.g. a retry after a partial wipe)
    # tears down idempotently (NO_DOMAIN swallowed) and provisions the new install.
    conn = _ProvConn()
    name = _prov(conn).reprovision(_SYS, _profile())
    assert conn.defined[name].created is True


def test_reprovision_define_failure_is_provisioning_failure() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)}, define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).reprovision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE


def test_from_env_does_not_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDIVE_LIBVIRT_URI", "qemu:///system")
    prov = LocalLibvirtProvisioning.from_env()  # building must not open a connection
    assert isinstance(prov, LocalLibvirtProvisioning)


def test_from_env_connect_callable_opens_the_configured_uri(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # from_env wires the configured URI into a lazy connect callable; invoking it must call
    # libvirt.open with that exact URI (not None and not a different value).
    monkeypatch.setenv("KDIVE_LIBVIRT_URI", "qemu+ssh://host/system")
    opened: list[object] = []

    def fake_open(uri: object) -> _ProvConn:
        opened.append(uri)
        return _ProvConn()

    monkeypatch.setattr(provisioning_module.libvirt, "open", fake_open)

    prov = LocalLibvirtProvisioning.from_env()
    conn = prov._connect()

    assert opened == ["qemu+ssh://host/system"]
    assert isinstance(conn, _ProvConn)


def test_from_env_threads_injected_store_to_upload_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = cast(UploadObjectStore, object())
    seen: list[object] = []

    def fake_upload_fetch(received_store: object) -> Callable[[RootfsUploadContext], Path]:
        seen.append(received_store)
        return lambda _upload: Path("/staged-rootfs.qcow2")

    monkeypatch.setattr(provisioning_module, "rootfs_upload_fetch_from_env", fake_upload_fetch)

    LocalLibvirtProvisioning.from_env(store=store)

    assert seen == [store]


def test_provision_failure_message_and_details_carry_system_id() -> None:
    # A define/start failure surfaces a PROVISIONING_FAILURE whose human message names the
    # operation and whose details carry the System id for triage.
    conn = _ProvConn(define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).provision(_SYS, _profile())

    assert str(caught.value) == "libvirt failed to define/start the domain"
    assert caught.value.details == {"system_id": str(_SYS)}


def test_provision_passes_real_system_id_to_materialize_and_define() -> None:
    # provision threads the caller's system_id (not None or a placeholder) through both the
    # rootfs materialization seam and the define/start failure details.
    seen: list[UUID] = []
    conn = _ProvConn(define_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    prov = LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            make_overlay=lambda _base, _overlay: None,
            remove_overlay=lambda _overlay: None,
            overlay_exists=lambda _overlay: False,
            baseline_exists=lambda _path: False,
            prepare_console_log=lambda _path: None,
            overlay_virtual_size=lambda _overlay: 1 << 60,
            resize_overlay=lambda _overlay, _gb: None,
        ),
        materialize_rootfs=lambda rootfs, system_id, _arch, *, job_id=None: (
            seen.append(system_id) or rootfs.path  # type: ignore[func-returns-value]
        ),
        extract_baseline_kernel=_fake_extract,
    )

    with pytest.raises(CategorizedError) as caught:
        prov.provision(_SYS, _profile())

    assert seen == [_SYS]
    assert caught.value.details == {"system_id": str(_SYS)}


def test_teardown_lookup_error_message_and_details_name_the_domain() -> None:
    # A non-NO_DOMAIN lookup failure is an INFRASTRUCTURE_FAILURE whose message names the
    # "looking up" verb and whose details carry the domain name.
    name = domain_name_for(_SYS)
    conn = _ProvConn(lookup_error=libvirt.VIR_ERR_INTERNAL_ERROR)
    with pytest.raises(CategorizedError) as caught:
        _prov(conn).teardown(name)

    assert str(caught.value) == "libvirt error looking up domain"
    assert caught.value.details == {"domain": name}


def test_validate_rootfs_ref_local_uses_default_allowed_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A provisioning built without explicit allowed_roots validates a local rootfs against the
    # configured rootfs root; the default must be a usable list, not None.
    seen_roots: list[list[Path]] = []

    def fake_materialize(rootfs: object, *, context: RootfsMaterializationContext) -> Path:
        del rootfs
        seen_roots.append(list(context.allowed_roots))
        return Path("/var/lib/kdive/rootfs/fedora-40.qcow2")

    monkeypatch.setattr(provisioning_module, "materialize_rootfs_base", fake_materialize)

    prov = LocalLibvirtProvisioning(connect=lambda: _ProvConn())
    prov.validate_rootfs_ref(_profile().provider.local_libvirt.rootfs)

    assert seen_roots == [[Path(provisioning_module.rootfs_dir())]]


@pytest.mark.parametrize("from_env", [False, True])
def test_provisioning_roots_bind_at_construction(
    from_env: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kdive.config as config

    seen_roots: list[list[Path]] = []

    def materialize(rootfs: object, *, context: RootfsMaterializationContext) -> Path:
        seen_roots.append(list(context.allowed_roots))
        return tmp_path / "base.qcow2"

    monkeypatch.setattr(provisioning_module, "materialize_rootfs_base", materialize)
    first_root, second_root, explicit_root = (tmp_path / name for name in ("a", "b", "explicit"))

    def construct() -> LocalLibvirtProvisioning:
        if from_env:
            return LocalLibvirtProvisioning.from_env()
        return LocalLibvirtProvisioning(connect=lambda: _ProvConn())

    monkeypatch.setenv("KDIVE_LIBVIRT_ROOTFS_ROOT", str(first_root))
    config.load()
    first = construct()
    explicit = LocalLibvirtProvisioning(connect=lambda: _ProvConn(), allowed_roots=[explicit_root])
    monkeypatch.setenv("KDIVE_LIBVIRT_ROOTFS_ROOT", str(second_root))
    config.load()
    second = construct()
    for provisioner in (first, second, explicit):
        provisioner.validate_rootfs_ref(_profile().provider.local_libvirt.rootfs)
    assert seen_roots == [[first_root], [second_root], [explicit_root]]


def test_provision_upload_rootfs_stages_via_injected_fetch() -> None:
    # The wired upload lane (ADR-0434): provisioning an `upload` rootfs runs the real
    # _materialize_rootfs_base, which calls the injected upload_fetch and passes its returned
    # path to make_overlay as the base.
    seen: list[RootfsUploadContext] = []
    made: list[tuple[str, str]] = []
    staged = Path(provisioning_module.UPLOADS_DIR) / "local-systems-staged-rootfs.qcow2"

    def _fetch(upload: RootfsUploadContext) -> Path:
        seen.append(upload)
        return staged

    conn = _ProvConn()
    prov = LocalLibvirtProvisioning(
        connect=lambda: conn,
        files=ProvisioningFiles(
            make_overlay=lambda base, overlay: made.append((base, overlay)),
            overlay_exists=lambda _overlay: False,
            baseline_exists=lambda _path: False,
            prepare_console_log=lambda _path: None,
            overlay_virtual_size=lambda _overlay: 1 << 60,
            resize_overlay=lambda _overlay, _gb: None,
        ),
        upload_fetch=_fetch,
        free_port=lambda: next(_FREE_PORTS),
        extract_baseline_kernel=_fake_extract,
    )
    prov.provision(_SYS, _profile(rootfs={"kind": "upload", "checksum_sha256": "c"}))

    assert len(seen) == 1 and seen[0].system_id == _SYS
    assert seen[0].upload_dir == Path(provisioning_module.UPLOADS_DIR)
    assert made == [(str(staged), overlay_path(_SYS))]


def test_validate_rootfs_ref_upload_defers_to_provision() -> None:
    # An `upload` rootfs is validated by deferral (ADR-0434): validate_rootfs_ref must not invoke
    # the upload fetch (which would issue a bogus HEAD for a non-real system id) and must not raise.
    from kdive.profiles.provisioning import _UploadRootfs

    called = False

    def _fetch(_upload: object) -> Path:
        nonlocal called
        called = True
        return Path("/never")

    prov = LocalLibvirtProvisioning(connect=lambda: _ProvConn(), upload_fetch=_fetch)
    prov.validate_rootfs_ref(_UploadRootfs(kind="upload", checksum_sha256="c"))  # does not raise

    assert called is False


def test_domain_xml_has_serial_console_with_log() -> None:
    # Parse with defusedxml (XXE-safe), matching install.py's _safe_fromstring; stdlib ET
    # parsing is vulnerable to XXE/billion-laughs even on self-rendered strings in tests.
    sid = UUID("00000000-0000-0000-0000-0000000000aa")
    root = _safe_fromstring(_render(system_id=sid))
    serial = root.find("./devices/serial[@type='pty']")
    assert serial is not None
    log = serial.find("log")
    assert log is not None
    assert log.get("file") == str(console_log_path(sid))
    # append='on' keeps the daemon attached to the worker-created inode (under append='off'
    # libvirt 12 recreates it root:0600, unreadable to fixed workers); the current-boot-only
    # window is preserved by the worker's per-start truncate (ADR-0576, #1940).
    assert log.get("append") == "on"
    # The paired <console> redirect is what makes the serial device usable.
    console = root.find("./devices/console[@type='pty']")
    assert console is not None
    target = console.find("target")
    assert target is not None
    assert target.get("type") == "serial"
    assert target.get("port") == "0"


# --- #1227 Phase C: read_resolved_cpu (best-effort live read) ---

_HOST_CPU_CAPS = (
    "<capabilities><host><cpu>"
    "<arch>x86_64</arch><model>SapphireRapids</model><vendor>Intel</vendor>"
    "</cpu></host></capabilities>"
)


def test_read_resolved_cpu_concrete_model() -> None:
    name = domain_name_for(_SYS)
    xml = (
        "<domain><os><type arch='x86_64'>hvm</type></os>"
        "<cpu mode='custom'><model>x86-64-v2</model></cpu></domain>"
    )
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc=xml)})
    # "x86-64-v2" is a QEMU synthetic model name, not in the curated model->level table (which
    # holds real names like Nehalem/SapphireRapids), so baseline_level is honestly omitted.
    assert _prov(conn).read_resolved_cpu(_SYS) == {"model": "x86-64-v2", "arch": "x86_64"}


def test_read_resolved_cpu_passthrough_falls_back_to_host_cpu() -> None:
    name = domain_name_for(_SYS)
    xml = "<domain><os><type arch='x86_64'>hvm</type></os><cpu mode='host-passthrough'/></domain>"
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc=xml)}, caps_xml=_HOST_CPU_CAPS)
    assert _prov(conn).read_resolved_cpu(_SYS) == {
        "model": "SapphireRapids",
        "vendor": "Intel",
        "arch": "x86_64",
        "baseline_level": "x86-64-v4",
    }


def test_read_resolved_cpu_tcg_default_is_none() -> None:
    name = domain_name_for(_SYS)
    xml = "<domain><os><type arch='ppc64le'>hvm</type></os></domain>"  # no <cpu> (TCG default)
    conn = _ProvConn(defined={name: _ProvDomain(name, xml_desc=xml)})
    assert _prov(conn).read_resolved_cpu(_SYS) is None


def test_read_resolved_cpu_domain_gone_is_none() -> None:
    conn = _ProvConn()  # no domain defined -> lookupByName raises NO_DOMAIN
    assert _prov(conn).read_resolved_cpu(_SYS) is None


# --- first-boot readiness gate (ADR-0680) ------------------------------------------------------

_PENDING = ReadinessResult(answered=False, ok=False)
_READY = ReadinessResult(answered=True, ok=True)
_CRASHED = ReadinessResult(answered=True, ok=False, crash_signature="Kernel panic")
_EXITED = ReadinessResult(answered=True, ok=False)


def _scripted(*results: ReadinessResult) -> tuple[Readiness, list[UUID]]:
    """A readiness probe that answers ``results`` in order, then stays pending."""
    queue = list(results)
    calls: list[UUID] = []

    def probe(system_id: UUID) -> ReadinessResult:
        calls.append(system_id)
        return queue.pop(0) if queue else _PENDING

    return probe, calls


@pytest.fixture
def two_poll_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDIVE_LIBVIRT_BOOT_WINDOW_S", "10")  # ceil(10 / 5) = 2 polls on KVM


def _gated(
    conn: _ProvConn,
    readiness: Readiness,
    *,
    removed: list[str] | None = None,
    clock: Callable[[], float] | None = None,
    authority_base: bool = False,
) -> LocalLibvirtProvisioning:
    sink = removed if removed is not None else []
    return _prov(
        conn,
        authority_base=authority_base,
        remove_overlay=lambda path: sink.append(f"overlay:{path}"),
        remove_baseline=lambda path: sink.append(f"baseline:{path}"),
        first_boot_readiness=readiness,
        clock=clock,
    )


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_ready_returns_name() -> None:
    probe, calls = _scripted(_READY)
    conn = _ProvConn()
    assert _gated(conn, probe).provision(_SYS, _profile()) == domain_name_for(_SYS)
    assert calls == [_SYS]


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_waits_through_pending() -> None:
    probe, calls = _scripted(_PENDING, _READY)
    _gated(_ProvConn(), probe).provision(_SYS, _profile())
    assert len(calls) == 2


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_timeout_fails_and_reclaims() -> None:
    probe, calls = _scripted()
    conn = _ProvConn()
    removed: list[str] = []
    with pytest.raises(CategorizedError) as caught:
        _gated(conn, probe, removed=removed).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert caught.value.details["first_boot"] == "timeout"
    assert caught.value.details["system_id"] == str(_SYS)
    assert len(calls) == 2
    name = domain_name_for(_SYS)
    assert conn.defined[name].destroyed is True
    assert conn.defined[name].undefine_flags is not None
    assert any(item.startswith("overlay:") for item in removed)
    assert any(item.startswith("baseline:") for item in removed)


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_crash_fails_not_ready() -> None:
    probe, _ = _scripted(_CRASHED)
    with pytest.raises(CategorizedError) as caught:
        _gated(_ProvConn(), probe).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert caught.value.details["first_boot"] == "not_ready"
    assert caught.value.details["crash_signature"] == "Kernel panic"


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_exit_fails_not_ready() -> None:
    probe, _ = _scripted(_EXITED)
    conn = _ProvConn()
    with pytest.raises(CategorizedError) as caught:
        _gated(conn, probe).provision(_SYS, _profile())
    assert caught.value.details["first_boot"] == "not_ready"
    assert "crash_signature" not in caught.value.details
    assert conn.defined[domain_name_for(_SYS)].undefine_flags is not None


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_probe_error_propagates_and_tears_down() -> None:
    def probe(_system_id: UUID) -> ReadinessResult:
        raise CategorizedError("console read", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

    conn = _ProvConn()
    with pytest.raises(CategorizedError) as caught:
        _gated(conn, probe).provision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert conn.defined[domain_name_for(_SYS)].undefine_flags is not None


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_deadline_bounds_wall_clock() -> None:
    now = [0.0]
    calls: list[UUID] = []

    def slow_probe(system_id: UUID) -> ReadinessResult:
        calls.append(system_id)
        now[0] += 15.0  # a hung virsh domstate plus the poll sleep
        return _PENDING

    with pytest.raises(CategorizedError) as caught:
        _gated(_ProvConn(), slow_probe, clock=lambda: now[0]).provision(_SYS, _profile())
    assert caught.value.details["first_boot"] == "timeout"
    assert len(calls) == 1  # the 10 s window passed after one 15 s probe, before poll two


def test_first_boot_tcg_scales_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDIVE_LIBVIRT_BOOT_WINDOW_S", "10")
    monkeypatch.setenv("KDIVE_LIBVIRT_TCG_DEADLINE_MULTIPLIER", "3")
    probe, calls = _scripted()
    conn = _ProvConn(caps_xml=_CAPS_X86_KVM_PPC_TCG)
    with pytest.raises(CategorizedError):
        _gated(conn, probe, clock=lambda: 0.0).provision(_SYS, _arch_profile("ppc64le"))
    assert len(calls) == 6  # ceil(10 / 5) polls x the TCG multiplier


@pytest.mark.usefixtures("two_poll_window")
def test_first_boot_waits_on_running_domain() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name, active=True)})
    probe, calls = _scripted(_READY)
    assert _gated(conn, probe, authority_base=True).provision(_SYS, _profile()) == name
    assert calls == [_SYS]
    assert conn.defined[name].created is False


@pytest.mark.usefixtures("two_poll_window")
def test_reprovision_first_boot_ready_returns_name() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    probe, calls = _scripted(_READY)
    assert _gated(conn, probe).reprovision(_SYS, _profile()) == name
    assert calls == [_SYS]


@pytest.mark.usefixtures("two_poll_window")
def test_reprovision_first_boot_timeout_fails() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    probe, _ = _scripted()
    with pytest.raises(CategorizedError) as caught:
        _gated(conn, probe).reprovision(_SYS, _profile())
    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert caught.value.details["first_boot"] == "timeout"
    assert conn.defined[name].undefine_flags is not None


@pytest.mark.usefixtures("two_poll_window")
def test_reprovision_first_boot_crash_fails_not_ready() -> None:
    name = domain_name_for(_SYS)
    conn = _ProvConn(defined={name: _ProvDomain(name)})
    probe, _ = _scripted(_CRASHED)
    with pytest.raises(CategorizedError) as caught:
        _gated(conn, probe).reprovision(_SYS, _profile())
    assert caught.value.details["first_boot"] == "not_ready"
    assert caught.value.details["crash_signature"] == "Kernel panic"


def test_from_env_binds_the_configured_install_staging_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("KDIVE_INSTALL_STAGING", str(tmp_path))
    mine = _stage_installed_runs(tmp_path, _SYS)
    prov = LocalLibvirtProvisioning.from_env()
    prov._connect = lambda: _ProvConn(lookup_error=libvirt.VIR_ERR_NO_DOMAIN)
    prov._files = dataclasses.replace(
        prov._files, remove_overlay=lambda _overlay: None, remove_baseline=lambda _b: None
    )
    prov.teardown(domain_name_for(_SYS))
    assert not mine.exists()


def test_from_env_wires_real_first_boot_readiness() -> None:
    prov = LocalLibvirtProvisioning.from_env()
    assert prov._first_boot_readiness is _real_readiness


def test_directly_built_provisioner_does_not_wait() -> None:
    assert _prov(_ProvConn())._first_boot_readiness is None


# --- ownership before destroy and redefine (#3947) ------------------------------------------


def _foreign(name: str, *, active: bool = False) -> _ProvDomain:
    return _ProvDomain(name, xml_desc=f"<domain><name>{name}</name></domain>", active=active)


def test_teardown_leaves_a_foreign_domain_and_every_file() -> None:
    name = domain_name_for(_SYS)
    dom = _foreign(name)
    removed: list[str] = []
    prov = _prov(
        _ProvConn(defined={name: dom}),
        remove_overlay=removed.append,
        remove_baseline=removed.append,
    )

    with pytest.raises(CategorizedError) as caught:
        prov.teardown(name)

    assert caught.value.details["reason"] == "domain_ownership_unproved"
    assert (dom.destroyed, dom.undefined, removed) == (False, False, [])


@pytest.mark.parametrize("active", [False, True])
def test_provision_does_not_redefine_a_foreign_domain(active: bool) -> None:
    name = domain_name_for(_SYS)
    dom = _foreign(name, active=active)
    conn = _ProvConn(defined={name: dom})
    truncated: list[Path] = []

    with pytest.raises(CategorizedError) as caught:
        _prov(conn, prepare_console_log=truncated.append).provision(_SYS, _profile())

    assert caught.value.details["reason"] == "domain_ownership_unproved"
    assert (conn.recorded_xml, truncated) == ([], [])
    assert (dom.created, dom.destroyed, dom.undefined) == (False, False, False)


def test_a_failed_define_does_not_destroy_the_domain_that_took_the_name() -> None:
    """A foreign domain can appear after the lookup, which is why libvirt refuses the define."""
    name = domain_name_for(_SYS)
    dom = _foreign(name, active=True)

    class _Taken(_ProvConn):
        def defineXML(self, xml: str) -> _ProvDomain:
            self.defined[name] = dom
            raise libvirt_error(libvirt.VIR_ERR_OPERATION_FAILED)

    with pytest.raises(CategorizedError) as caught:
        _prov(_Taken()).provision(_SYS, _profile())

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert (dom.destroyed, dom.undefined) == (False, False)
