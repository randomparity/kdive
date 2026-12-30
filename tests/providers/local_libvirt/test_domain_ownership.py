"""The local provider changes only a domain that it can prove to be the System's (#3947)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import libvirt
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.lifecycle.hotplug import LocalDeviceVolumes
from kdive.providers.local_libvirt.lifecycle.snapshot import LocalLibvirtSnapshotter
from kdive.providers.shared.runtime_paths import domain_name_for, overlay_name, overlay_path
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
