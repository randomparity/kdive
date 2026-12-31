"""Shared domain rendering for live debug tests."""

from __future__ import annotations

import copy
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.local_libvirt.lifecycle.xml import render_domain_xml
from kdive.providers.shared.runtime_paths import overlay_name
from tests.mcp.debug.session_support import PROFILE
from tests.support import loopback_ports

# The live debug domains are shaped as a System's, because the connector refuses any other (#3949).
# They stay on the plain user session: a reconciler that lists the daemon of ``KDIVE_LIBVIRT_URI``
# would record such a domain as leaked and close its host until an operator inspects it. The
# ``qemu+unix`` spelling keeps the live harness from redirecting ``XDG_CONFIG_HOME``.
LIVE_DEBUG_URI = "qemu+unix:///session"


def use_live_debug_daemon(monkeypatch: pytest.MonkeyPatch, rootfs_root: Path) -> None:
    """Point the provider at :data:`LIVE_DEBUG_URI`, with ``rootfs_root`` for the root disks.

    A daemon that the test starts inherits its environment, so the pytest temporary
    ``XDG_CONFIG_HOME`` is unset: libvirt's socket paths under it are too long.
    """
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("KDIVE_LIBVIRT_URI", LIVE_DEBUG_URI)
    monkeypatch.setenv("KDIVE_LIBVIRT_ROOTFS_ROOT", str(rootfs_root))


def system_disk(folder: Path, system_id: UUID) -> Path:
    """Where ``system_id``'s root disk has to be, with ``folder`` as the rootfs root."""
    return folder / overlay_name(system_id)


def render_panicking_domain(
    *,
    system_id: UUID,
    bzimage: str,
    disk: Path,
    console: Path,
    profile_data: dict[str, Any] | None = None,
) -> str:
    """Render the preserved gdbstub domain used by live early-panic tests.

    The rendered cmdline carries ``nokaslr`` so a symbol-addressed live debug command resolves
    against the running kernel's base rather than the vmlinux's link-time base (#711).

    Args:
        system_id: The System the domain is shaped as; names it and its metadata.
        bzimage: Kernel image path to boot directly.
        disk: Empty disk that causes the expected VFS panic, at :func:`system_disk`.
        console: Serial console log path observed by the live-test harness.
        profile_data: Provisioning profile dict to render from. Defaults to the fixed x86_64
            ``PROFILE``, which the non-live structural tests (XML shape only, no real host) use;
            the live gdbstub debug tests pass a host-resolved ``live_profile`` instead (#2695).

    Returns:
        The rendered libvirt domain XML.
    """
    data = copy.deepcopy(profile_data if profile_data is not None else PROFILE)
    section = data["provider"]["local-libvirt"]
    section["rootfs"] = {"kind": "local", "path": str(disk)}
    section["debug"] = {"gdbstub": True, "preserve_on_crash": True}
    section.pop("crashkernel", None)
    profile = ProvisioningProfile.parse(data)
    # ssh_port is required on every rendered domain (ADR-0281, #937) even though this panic-boot
    # never reaches sshd, but QEMU still binds it. Omitting it raised CONFIGURATION_ERROR before the
    # boot (the #1255 live-proof gap). A fixed port fails the boot when another socket holds it.
    gdb_port, ssh_port = loopback_ports.ephemeral_port_pair()
    base = render_domain_xml(
        system_id,
        profile,
        disk_path=str(disk),
        gdb_port=gdb_port,
        ssh_port=ssh_port,
        kernel_path=Path(bzimage),
    )
    root = ET.fromstring(base)  # noqa: S314 - kdive-rendered, trusted
    cmdline = root.find("./os/cmdline")
    assert cmdline is not None and cmdline.text is not None
    # ``render_domain_xml`` already emitted <kernel> (this same bzimage) and the arch-resolved
    # baseline <cmdline>, so extend that element rather than appending a second pair whose
    # precedence is libvirt's to decide. ``panic=0`` holds the panicked guest for the gdbstub
    # instead of rebooting away from it. ``nokaslr`` pins the running kernel base to the fetched
    # vmlinux's link-time symbol addresses (#711): the baseline cmdline carries no gdbstub tokens
    # because ``nokaslr`` comes from the runs lane's ``system_required_cmdline``, which a
    # test-rendered transient domain never goes through, and without it a symbol-addressed
    # ``debug.disassemble`` reads unmapped memory and gdb/MI returns no instructions. The stepping
    # domain in test_debug_gdbmi_live_smoke.py appends the same token for the same reason.
    cmdline.text = f"{cmdline.text} panic=0 nokaslr"
    serial_log = root.find("./devices/serial/log")
    assert serial_log is not None
    serial_log.set("file", str(console))
    return ET.tostring(root, encoding="unicode")
