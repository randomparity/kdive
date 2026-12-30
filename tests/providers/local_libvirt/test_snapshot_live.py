"""Live proof of ``LocalLibvirtSnapshotter`` against a real KVM domain (#1254, ADR-0378).

``live_vm``-gated (throwaway family, #1290): the operator points ``KDIVE_LIVE_VM_ROOTFS`` at a
bootable qcow2 (any kdive-ready rootfs works — the guest OS need not finish booting, only the QEMU
process must be running for a memory snapshot). The shared ``boot_throwaway_domain`` harness
(``kdive.testing.live_vm``) owns the overlay creation, the libvirt connect, and the
guaranteed destroy/undefine teardown (with the snapshot-metadata flag, so leftover snapshots do not
block undefine). Skips cleanly without the env or libvirt. Exercises the real ``virDomainSnapshot*``
path the worker handlers drive: memory create → running revert → paused revert (lands
``VIR_DOMAIN_PAUSED``, the ``systems.restore(start_paused=True)`` state) → delete → delete_all. The
MCP admission and ledger transitions are unit-tested separately; this proves the provider mechanics
against a real hypervisor.

The domain is shaped as a System's, because ``delete_all`` refuses any other (#3947). It runs on the
user's own session daemon, not on ``KDIVE_LIBVIRT_URI``: a reconciler that lists that daemon would
record the domain as leaked and close its host until an operator inspects it.

A daemon that this test starts inherits its environment, so ``XDG_CONFIG_HOME`` must be the user's
own: the test unsets the pytest temporary directory that ``tests/conftest.py`` puts there, under
which libvirt's socket paths are too long, and the ``qemu+unix`` spelling keeps the harness from
redirecting it again.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from kdive.providers.shared.libvirt_xml import KDIVE_METADATA_NS
from kdive.providers.shared.runtime_paths import domain_name_for, overlay_name
from kdive.testing.live_vm import boot_throwaway_domain
from tests.live_vm import require_live_vm_throwaway, require_native_guest_arch

_URI = "qemu+unix:///session"


@pytest.mark.live_vm
@pytest.mark.live_vm_throwaway
def test_live_vm_snapshotter_create_revert_resume_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # pragma: no cover - live_vm
    contract = require_live_vm_throwaway(_URI)
    arch = require_native_guest_arch()
    try:
        import libvirt  # noqa: PLC0415  # operator-provided
    except ImportError:
        pytest.skip("libvirt-python unavailable")

    from kdive.providers.local_libvirt.lifecycle.snapshot import (  # noqa: PLC0415
        LocalLibvirtSnapshotter,
    )

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)  # see the module docstring
    system_id = uuid.uuid4()
    name = domain_name_for(system_id)
    # The ownership check reads the System's overlay under the rootfs root.
    monkeypatch.setenv("KDIVE_LIBVIRT_ROOTFS_ROOT", str(contract.rootfs.parent))
    # The live proof boots the throwaway domain itself, so the ADR-0576 per-start truncate
    # is exercised by boot_throwaway_domain's own lifecycle, not by revert; wire a no-op.
    snapshotter = LocalLibvirtSnapshotter(
        connect=lambda: libvirt.open(_URI),
        prepare_console=lambda _name: None,
    )
    try:
        with boot_throwaway_domain(
            contract.rootfs,
            arch=arch,
            name=name,
            disk_name=overlay_name(system_id),
            mode=_URI,
            settle_s=2.0,
        ) as live:
            dom: Any = live.domain  # the live libvirt virDomain (C-extension, no stubs)
            dom.setMetadata(
                libvirt.VIR_DOMAIN_METADATA_ELEMENT,
                f"<system>{system_id}</system>",
                "kdive",
                KDIVE_METADATA_NS,
                libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG,
            )

            snapshotter.create(name, "cp1", include_memory=True)
            assert "cp1" in {snap.getName() for snap in dom.listAllSnapshots(0)}

            snapshotter.revert(name, "cp1", start_paused=False)
            assert dom.isActive()

            # start_paused lands the domain in VIR_DOMAIN_PAUSED — the systems.restore(start_paused)
            # state a gdbstub debug.start_session attaches to before control.power(resume).
            snapshotter.revert(name, "cp1", start_paused=True)
            assert dom.state()[0] == libvirt.VIR_DOMAIN_PAUSED

            snapshotter.delete(name, "cp1")
            assert "cp1" not in {snap.getName() for snap in dom.listAllSnapshots(0)}

            snapshotter.create(name, "disk-a", include_memory=False)
            snapshotter.create(name, "disk-b", include_memory=False)
            snapshotter.delete_all(name)
            assert dom.listAllSnapshots(0) == []
    finally:
        # A failed run leaves the snapshots' overlays; the harness removes only its own disk.
        for left in contract.rootfs.parent.glob(f"{system_id}-overlay.*"):
            left.unlink()
