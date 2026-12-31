"""The local provider changes only a domain that it can prove to be the System's (#3947)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from unittest import mock
from uuid import UUID

import libvirt
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.providers.local_libvirt.lifecycle import hotplug as hotplug_module
from kdive.providers.local_libvirt.lifecycle.boot.owned_domain import require_owned_domain
from kdive.providers.local_libvirt.lifecycle.connect import (
    LocalLibvirtConnect,
    _resolve_endpoint_via,
    _resolve_ssh_endpoint_via,
)
from kdive.providers.local_libvirt.lifecycle.control import LocalLibvirtControl
from kdive.providers.local_libvirt.lifecycle.guest_crash import LocalLibvirtGuestCrash
from kdive.providers.local_libvirt.lifecycle.hotplug import LocalDeviceVolumes, build_local_hotplug
from kdive.providers.local_libvirt.lifecycle.snapshot import LocalLibvirtSnapshotter
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.ports.lifecycle import (
    DebugTransportKind,
    DeviceHotplugger,
    DeviceSpec,
    HotplugDeviceKind,
)
from kdive.providers.shared.runtime_paths import (
    domain_name_for,
    overlay_name,
    overlay_path,
    read_boot_log,
)
from tests.providers.local_libvirt.fakes import libvirt_error, owned_domain_xml

_SYS = UUID("11111111-1111-1111-1111-111111111111")
_OTHER = UUID("22222222-2222-2222-2222-222222222222")
_NAME = domain_name_for(_SYS)
_STEM = overlay_path(_SYS).removesuffix(".qcow2")

_FOREIGN = {
    "no metadata": f"<domain><name>{_NAME}</name></domain>",
    "another System": owned_domain_xml(_SYS, owner=_OTHER),
    "another disk": owned_domain_xml(_SYS, disk="/srv/theirs.qcow2"),
    "another System's snapshot": owned_domain_xml(_SYS, disk=overlay_path(_OTHER) + ".s1"),
    "a file below a snapshot name": owned_domain_xml(_SYS, disk=f"{_STEM}.s1/theirs.qcow2"),
    "unreadable": "<domain",
}


@dataclass
class _Snapshot:
    deleted: bool = False

    def delete(self, flags: int) -> int:
        self.deleted = True
        return 0


@dataclass
class _Domain:
    xml: str
    snapshot: _Snapshot = field(default_factory=_Snapshot)

    def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802
        return self.xml

    def listAllSnapshots(self, flags: int) -> list[_Snapshot]:  # noqa: N802
        return [self.snapshot]


@dataclass
class _Conn:
    domain: _Domain | None

    def lookupByName(self, name: str) -> _Domain:  # noqa: N802
        if self.domain is None:
            raise libvirt_error(libvirt.VIR_ERR_NO_DOMAIN)
        return self.domain

    def close(self) -> int:
        return 0


def _delete_snapshots(domain: _Domain, root: Path) -> None:
    conn = cast(Any, _Conn(domain))
    LocalLibvirtSnapshotter(connect=lambda: conn, prepare_console=lambda _name: None).delete_all(
        _NAME
    )


def _release_disks(domain: _Domain, root: Path) -> None:
    LocalDeviceVolumes(str(root)).remove_all(_Conn(domain), _NAME)


def _disk(root: Path) -> Path:
    path = root / f"{_NAME}-dev-1.qcow2"
    path.write_bytes(b"data")
    return path


@pytest.mark.parametrize("release", [_delete_snapshots, _release_disks])
@pytest.mark.parametrize("xml", list(_FOREIGN.values()), ids=list(_FOREIGN))
def test_nothing_is_released_from_a_domain_that_is_not_the_systems(
    release: Callable[[_Domain, Path], None], xml: str, tmp_path: Path
) -> None:
    domain, disk = _Domain(xml), _disk(tmp_path)

    with pytest.raises(CategorizedError) as caught:
        release(domain, tmp_path)

    assert caught.value.category is ErrorCategory.CONFLICT
    assert caught.value.details["reason"] == "domain_ownership_unproved"
    assert (domain.snapshot.deleted, disk.exists()) == (False, True)


@pytest.mark.parametrize(
    "xml",
    [
        owned_domain_xml(_SYS),
        owned_domain_xml(_SYS, disk=f"{_STEM}.before-crash.1"),
        # A decomposed accent: NFC is not required of the kernel command line.
        owned_domain_xml(_SYS, os="<os><cmdline>a=e\u0301</cmdline></os>"),
    ],
    ids=["overlay", "disk-only snapshot", "command line outside NFC"],
)
def test_the_systems_own_domain_releases_its_snapshots(xml: str, tmp_path: Path) -> None:
    domain = _Domain(xml)

    _delete_snapshots(domain, tmp_path)

    assert domain.snapshot.deleted


def test_disks_are_released_from_the_systems_domain_and_after_it_is_gone(tmp_path: Path) -> None:
    owned = owned_domain_xml(_SYS, disk=str(tmp_path / overlay_name(_SYS)))
    for domain in (_Domain(owned), None):
        disk = _disk(tmp_path)

        LocalDeviceVolumes(str(tmp_path)).remove_all(_Conn(domain), _NAME)

        assert not disk.exists()


def test_disks_are_released_under_a_root_written_with_a_trailing_slash(tmp_path: Path) -> None:
    root = f"{tmp_path}/"
    # Provisioning joins the configured string as it is, so the definition keeps both slashes.
    owned = owned_domain_xml(_SYS, disk=f"{root}/{overlay_name(_SYS)}")
    disk = _disk(tmp_path)

    LocalDeviceVolumes(root).remove_all(_Conn(_Domain(owned)), _NAME)

    assert not disk.exists()


_ROOT = "/var/lib/kdive/rootfs"


def _require_owned(disk: str, root: str = _ROOT) -> None:
    require_owned_domain(
        owned_domain_xml(_SYS, disk=disk),
        _NAME,
        lambda system_id: f"{root}/{overlay_name(system_id)}",
    )


@pytest.mark.parametrize(
    "disk",
    [
        f"{_ROOT}/{_SYS}-overlay.before-crash",
        f"{_ROOT}//{_SYS}-overlay.qcow2",
    ],
    ids=["snapshot overlay", "doubled slash"],
)
def test_the_overlay_beside_the_rootfs_is_the_systems(disk: str) -> None:
    _require_owned(disk)


@pytest.mark.parametrize(
    "disk",
    [
        f"/var/lib/kdive/other/{_SYS}-overlay.before-crash",
        f"{_ROOT}/{_OTHER}-overlay.before-crash",
        f"{_ROOT}/{_SYS}-overlay-x.qcow2",
        f"{_ROOT}/{str(_SYS)[:-1]}-overlay.x",
        f"{_ROOT}/{_SYS}-overlay.d/x",
        f"{_ROOT}/x/../{_SYS}-overlay.qcow2",
    ],
    ids=["other directory", "other System", "look-alike", "shorter ID", "below", "dot-dot"],
)
def test_another_file_is_not_the_systems_overlay(disk: str) -> None:
    with pytest.raises(CategorizedError):
        _require_owned(disk)


@pytest.mark.parametrize("name", [f"{_SYS}-overlay.qcow2", f"{_SYS}-overlay.before-crash"])
def test_a_symlink_is_not_the_systems_overlay(name: str, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").write_bytes(b"qcow2")
    (tmp_path / name).symlink_to(tmp_path / "elsewhere")

    with pytest.raises(CategorizedError):
        _require_owned(str(tmp_path / name), str(tmp_path))


class _Untouchable:
    """A domain that may only be read: any other call on it is a failure."""

    def __init__(self, xml: str) -> None:
        self.xml = xml
        self.calls: list[str] = []

    def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802
        return self.xml

    def __getattr__(self, name: str) -> Callable[..., Any]:
        self.calls.append(name)
        return lambda *_args, **_kwargs: pytest.fail(f"{name} was called")


def _control(conn: Any, prepared: list[str]) -> LocalLibvirtControl:
    return LocalLibvirtControl(
        connect=lambda: conn, prepare_console=prepared.append, ensure_event_loop=lambda: None
    )


def _power(action: PowerAction) -> Callable[[Any, list[str], Path], object]:
    return lambda conn, prepared, _root: _control(conn, prepared).power(_NAME, action)


def _crash_port(conn: Any, root: Path) -> LocalLibvirtGuestCrash:
    log = root / "console.log"
    log.write_bytes(b"[    1.000000] Kernel panic - not syncing: NMI\n")
    return LocalLibvirtGuestCrash(
        connect=lambda: conn, console_log=lambda _system: log, sleep=lambda _s: None
    )


def _crashed_since(conn: Any, prepared: list[str], root: Path) -> object:
    port = _crash_port(conn, root)
    boot, _text = read_boot_log(root / "console.log")
    return port.crashed_since(_NAME, json.dumps({"boot": boot, "size": 0, "ssh": False}))


def _transport(kind: DebugTransportKind) -> Callable[[Any, list[str], Path], object]:
    def open_(conn: Any, _prepared: list[str], _root: Path) -> object:
        connector = LocalLibvirtConnect(
            resolve_endpoint=_resolve_endpoint_via(lambda: conn),
            resolve_ssh_endpoint=_resolve_ssh_endpoint_via(lambda: conn),
        )
        return connector.open_transport(SystemHandle(_NAME), kind)

    return open_


def _snapshot(
    change: Callable[[LocalLibvirtSnapshotter], object],
) -> Callable[[Any, list[str], Path], object]:
    return lambda conn, prepared, _root: change(
        LocalLibvirtSnapshotter(connect=lambda: conn, prepare_console=prepared.append)
    )


_DEVICE = "33333333-3333-3333-3333-333333333333"
_DISK_KIND = HotplugDeviceKind.DISK


def _device(
    change: Callable[[DeviceHotplugger], object],
) -> Callable[[Any, list[str], Path], object]:
    def apply(conn: Any, _prepared: list[str], root: Path) -> object:
        port = build_local_hotplug(host_uri="test:///", volumes=LocalDeviceVolumes(str(root)))
        with mock.patch.object(hotplug_module.libvirt, "open", return_value=conn):
            return change(port)

    return apply


_OPERATIONS: dict[str, Callable[[Any, list[str], Path], object]] = {
    **{f"power {action.value}": _power(action) for action in PowerAction},
    "forced crash": lambda conn, prepared, _root: _control(conn, prepared).force_crash(_NAME),
    "SysRq": lambda conn, prepared, _root: _control(conn, prepared).diagnostic_sysrq(_NAME, "m"),
    "crash mark": lambda conn, _prepared, root: _crash_port(conn, root).mark(_NAME),
    "crash read": _crashed_since,
    "gdb port": _transport("gdbstub"),
    "SSH port": _transport("drgn-live"),
    "snapshot create": _snapshot(lambda port: port.create(_NAME, "cp", include_memory=True)),
    "snapshot revert": _snapshot(lambda port: port.revert(_NAME, "cp", start_paused=False)),
    "snapshot delete": _snapshot(lambda port: port.delete(_NAME, "cp")),
    "plug": _device(
        lambda port: port.plug(_NAME, DeviceSpec(_DISK_KIND, _DEVICE, network=None, size_gb=1))
    ),
    "unplug": _device(lambda port: port.unplug(_NAME, _DEVICE, None, kind=_DISK_KIND)),
    "attachment read": _device(
        lambda port: port.is_attached(_NAME, _DEVICE, None, kind=_DISK_KIND)
    ),
}


@pytest.mark.parametrize("operation", _OPERATIONS.values(), ids=_OPERATIONS)
@pytest.mark.parametrize("xml", list(_FOREIGN.values()), ids=list(_FOREIGN))
def test_a_domain_that_is_not_the_systems_is_only_read(
    xml: str, operation: Callable[[Any, list[str], Path], object], tmp_path: Path
) -> None:
    domain = _Untouchable(xml)
    prepared: list[str] = []

    with pytest.raises(CategorizedError) as caught:
        operation(_Conn(cast(Any, domain)), prepared, tmp_path)

    assert caught.value.category is ErrorCategory.CONFLICT
    assert caught.value.details["reason"] == "domain_ownership_unproved"
    assert (domain.calls, prepared) == ([], [])
