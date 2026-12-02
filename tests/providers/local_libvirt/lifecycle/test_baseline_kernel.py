from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import RootSpecV1
from kdive.providers.local_libvirt.lifecycle.rootfs.baseline_kernel import (
    BaselineKernel,
    _real_extract_baseline_kernel,
    baseline_kernel_names,
    select_kernel_and_initrd,
)

_V = "6.19.10-300.fc44.x86_64"


class _Guest:
    def __init__(self, entries: list[str]) -> None:
        self.entries = entries
        self.downloads: list[tuple[str, str]] = []
        self.mountpoints = {"/": "/dev/sda1"}
        self.mounted: dict[str, str] = {}
        self.fail_mount: str | None = None
        self.closed = False

    def add_drive_opts(self, *_args: object, **_kwargs: object) -> None:
        pass

    def launch(self) -> None:
        pass

    def inspect_os(self) -> list[str]:
        return ["/dev/sda1"]

    def inspect_get_mountpoints(self, _root: str) -> dict[str, str]:
        return self.mountpoints

    def mountable_device(self, mountable: str) -> str:
        return {
            "btrfsvol:/dev/sda/root": "/dev/sda",
            "btrfsvol:/dev/sda1/root": "/dev/sda1",
        }.get(mountable, mountable)

    def vfs_uuid(self, device: str) -> str:
        assert device == "/dev/sda"
        return "abcd-1234"

    def mount_ro(self, device: str, mountpoint: str) -> None:
        if mountpoint == self.fail_mount:
            raise RuntimeError("required filesystem unavailable")
        self.mounted[mountpoint] = device

    def glob_expand(self, _pattern: str) -> list[str]:
        if self.mounted.get("/") != self.mountpoints.get("/", self.inspect_os()[0]):
            return []
        if "/boot" in self.mountpoints and self.mounted.get("/boot") != self.mountpoints["/boot"]:
            return []
        return self.entries

    def download(self, source: str, destination: str) -> None:
        self.downloads.append((source, destination))
        Path(destination).write_bytes(b"kernel")

    def shutdown(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def _inspected_root(root: str, *arguments: str) -> RootSpecV1:
    return RootSpecV1(
        architecture="ppc64le",
        root=root,
        arguments=arguments,
        authority="stage-inspection",
        source={"kind": "staged-image", "identity": "sha256:" + "1" * 64},
    )


def _install_guest(monkeypatch: pytest.MonkeyPatch, guest: _Guest) -> None:
    monkeypatch.setitem(sys.modules, "guestfs", SimpleNamespace(GuestFS=lambda **_kw: guest))


@pytest.mark.parametrize("boot_device", ["/dev/sda2", "btrfsvol:/dev/sda2/boot"])
def test_extraction_reads_kernel_from_inspected_boot_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, boot_device: str
) -> None:
    guest = _Guest([f"/boot/vmlinuz-{_V}", f"/boot/initramfs-{_V}.img"])
    guest.mountpoints["/boot"] = boot_device
    _install_guest(monkeypatch, guest)
    destination = tmp_path / "baseline"

    spec = _inspected_root(
        "UUID=abcd-1234", "root=UUID=abcd-1234", "rootfstype=btrfs", "rootflags=subvol=root"
    )
    result = _real_extract_baseline_kernel(tmp_path / "base.qcow2", destination, root_spec=spec)

    assert result == BaselineKernel(destination / "kernel", destination / "initrd", spec.arguments)
    assert guest.downloads == [
        (f"/boot/vmlinuz-{_V}", str(destination) + ".part/kernel"),
        (f"/boot/initramfs-{_V}.img", str(destination) + ".part/initrd"),
    ]
    assert result.kernel.read_bytes() == b"kernel"
    assert result.initrd is not None and result.initrd.read_bytes() == b"kernel"
    assert guest.closed


@pytest.mark.parametrize("mountpoints", [{}, {"/": "/dev/sda1"}, {"/": "btrfsvol:/dev/sda1/root"}])
def test_extraction_uses_inspected_root_without_separate_boot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mountpoints: dict[str, str]
) -> None:
    guest = _Guest([f"/boot/vmlinuz-{_V}"])
    guest.mountpoints = mountpoints
    _install_guest(monkeypatch, guest)

    result = _real_extract_baseline_kernel(tmp_path / "base.qcow2", tmp_path / "baseline")

    assert result.kernel.read_bytes() == b"kernel"
    assert result.initrd is None
    assert set(guest.mounted) == {"/"}


@pytest.mark.parametrize("mountpoint", ["/", "/boot"])
def test_required_mount_failure_preserves_staging_and_skips_callback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mountpoint: str
) -> None:
    guest = _Guest([f"/boot/vmlinuz-{_V}"])
    guest.mountpoints["/boot"] = "btrfsvol:/dev/sda2/boot"
    guest.fail_mount = mountpoint
    _install_guest(monkeypatch, guest)
    destination = tmp_path / "baseline"
    staging = tmp_path / "baseline.part"
    staging.mkdir()
    sentinel = staging / "sentinel"
    sentinel.write_text("retained", encoding="utf-8")
    observed: list[BaselineKernel] = []

    with pytest.raises(CategorizedError) as exc:
        _real_extract_baseline_kernel(
            tmp_path / "base.qcow2", destination, before_extract=observed.append
        )

    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert observed == [] and guest.downloads == []
    assert sentinel.read_text(encoding="utf-8") == "retained"
    assert not destination.exists()
    assert guest.closed


@pytest.mark.parametrize("with_initrd", [False, True])
def test_extraction_callback_sees_selected_target_before_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, with_initrd: bool
) -> None:
    entries = [f"/boot/vmlinuz-{_V}"]
    if with_initrd:
        entries.append(f"/boot/initramfs-{_V}.img")
    guest = _Guest(entries)
    _install_guest(monkeypatch, guest)
    destination = tmp_path / "baseline"
    observed: list[BaselineKernel] = []

    result = _real_extract_baseline_kernel(
        tmp_path / "base.qcow2", destination, before_extract=observed.append
    )

    assert observed == [result]
    assert result.kernel == destination / "kernel"
    assert result.initrd == (destination / "initrd" if with_initrd else None)
    assert guest.downloads


def test_extraction_callback_failure_precedes_all_staging_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    guest = _Guest([f"/boot/vmlinuz-{_V}"])
    _install_guest(monkeypatch, guest)
    destination = tmp_path / "baseline"
    staging = tmp_path / "baseline.part"
    staging.mkdir()
    sentinel = staging / "sentinel"
    sentinel.write_text("retained", encoding="utf-8")

    def refuse(_selection: BaselineKernel) -> None:
        raise RuntimeError("intent persistence failed")

    with pytest.raises(CategorizedError) as exc:
        _real_extract_baseline_kernel(tmp_path / "base.qcow2", destination, before_extract=refuse)

    assert isinstance(exc.value.__cause__, RuntimeError)
    assert sentinel.read_text(encoding="utf-8") == "retained"
    assert guest.downloads == []
    assert not destination.exists()


def test_fedora_kernel_pairs_with_initramfs() -> None:
    entries = [f"/boot/vmlinuz-{_V}", f"/boot/initramfs-{_V}.img", "/boot/config-x", "/boot/grub2"]
    assert select_kernel_and_initrd(entries) == (f"vmlinuz-{_V}", f"initramfs-{_V}.img")


def test_debian_kernel_pairs_with_initrd_img() -> None:
    v = "6.1.0-13-amd64"
    entries = [f"/boot/vmlinuz-{v}", f"/boot/initrd.img-{v}"]
    assert select_kernel_and_initrd(entries) == (f"vmlinuz-{v}", f"initrd.img-{v}")


def test_suse_kernel_pairs_with_initrd() -> None:
    v = "7.2.6-1-default"
    entries = [f"/boot/vmlinuz-{v}", f"/boot/initrd-{v}"]
    assert select_kernel_and_initrd(entries) == (f"vmlinuz-{v}", f"initrd-{v}")


def test_kernel_without_initramfs_returns_none() -> None:
    assert select_kernel_and_initrd([f"/boot/vmlinuz-{_V}"]) == (f"vmlinuz-{_V}", None)


def test_rescue_pair_is_excluded_when_a_real_kernel_exists() -> None:
    entries = [
        "/boot/vmlinuz-0-rescue-abc",
        "/boot/initramfs-0-rescue-abc.img",
        f"/boot/vmlinuz-{_V}",
        f"/boot/initramfs-{_V}.img",
    ]
    assert select_kernel_and_initrd(entries) == (f"vmlinuz-{_V}", f"initramfs-{_V}.img")


def test_only_rescue_kernel_raises() -> None:
    with pytest.raises(CategorizedError) as exc:
        select_kernel_and_initrd(["/boot/vmlinuz-0-rescue-abc", "/boot/initramfs-0-rescue-abc.img"])
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_empty_boot_raises() -> None:
    with pytest.raises(CategorizedError) as exc:
        select_kernel_and_initrd([])
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_multiple_kernels_fails_closed_and_names_candidates() -> None:
    a, b = "vmlinuz-6.19.10-300.fc44.x86_64", "vmlinuz-6.18.0-100.fc44.x86_64"
    with pytest.raises(CategorizedError) as exc:
        select_kernel_and_initrd([f"/boot/{a}", f"/boot/{b}"])
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    candidates = exc.value.details["candidates"]
    assert isinstance(candidates, list)
    assert set(candidates) == {a, b}


def test_accepts_bare_basenames_too() -> None:
    assert select_kernel_and_initrd([f"vmlinuz-{_V}", f"initramfs-{_V}.img"]) == (
        f"vmlinuz-{_V}",
        f"initramfs-{_V}.img",
    )


def test_hint_selects_named_kernel_from_multiple_by_filename() -> None:
    a, b = "vmlinuz-6.19.10-300.fc44.x86_64", "vmlinuz-6.18.0-100.fc44.x86_64"
    entries = [f"/boot/{a}", f"/boot/{b}", "/boot/initramfs-6.18.0-100.fc44.x86_64.img"]
    assert select_kernel_and_initrd(entries, hint=b) == (b, "initramfs-6.18.0-100.fc44.x86_64.img")


def test_hint_selects_named_kernel_from_multiple_by_bare_version() -> None:
    a, b = "vmlinuz-6.19.10-300.fc44.x86_64", "vmlinuz-6.18.0-100.fc44.x86_64"
    entries = [f"/boot/{a}", f"/boot/{b}"]
    assert select_kernel_and_initrd(entries, hint="6.18.0-100.fc44.x86_64") == (b, None)


def test_hint_naming_no_kernel_raises_and_lists_candidates() -> None:
    a, b = "vmlinuz-6.19.10-300.fc44.x86_64", "vmlinuz-6.18.0-100.fc44.x86_64"
    with pytest.raises(CategorizedError) as exc:
        select_kernel_and_initrd([f"/boot/{a}", f"/boot/{b}"], hint="vmlinuz-9.9.9")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["hint"] == "vmlinuz-9.9.9"
    candidates = exc.value.details["candidates"]
    assert isinstance(candidates, list)
    assert set(candidates) == {a, b}


def test_hint_on_empty_boot_still_raises_no_bootable() -> None:
    # A hint cannot resurrect an image with no non-rescue kernel to name.
    with pytest.raises(CategorizedError) as exc:
        select_kernel_and_initrd(["/boot/vmlinuz-0-rescue-abc"], hint="vmlinuz-0-rescue-abc")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert "no bootable kernel" in str(exc.value)


def test_hint_validated_against_single_kernel() -> None:
    # A stale hint against a single-kernel image fails loudly rather than being ignored.
    with pytest.raises(CategorizedError) as exc:
        select_kernel_and_initrd([f"/boot/vmlinuz-{_V}"], hint="vmlinuz-9.9.9")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    candidates = exc.value.details["candidates"]
    assert isinstance(candidates, list)
    assert candidates == [f"vmlinuz-{_V}"]


def test_hint_matching_single_kernel_selects_it() -> None:
    assert select_kernel_and_initrd([f"/boot/vmlinuz-{_V}"], hint=f"vmlinuz-{_V}") == (
        f"vmlinuz-{_V}",
        None,
    )


def test_baseline_kernel_names_filters_rescue_and_non_kernels() -> None:
    entries = [
        f"/boot/vmlinuz-{_V}",
        "/boot/vmlinuz-0-rescue-abc",
        f"/boot/initramfs-{_V}.img",
        "/boot/config-x",
    ]
    assert baseline_kernel_names(entries) == [f"vmlinuz-{_V}"]


def test_baseline_kernel_names_accepts_paths_or_basenames() -> None:
    assert baseline_kernel_names([f"/boot/vmlinuz-{_V}"]) == baseline_kernel_names(
        [f"vmlinuz-{_V}"]
    )


@pytest.mark.parametrize(
    "entries",
    [
        [f"/boot/vmlinuz-{_V}", f"/boot/initramfs-{_V}.img"],
        [f"vmlinuz-{_V}"],
    ],
)
def test_baseline_kernel_names_count_one_iff_selection_succeeds(entries: list[str]) -> None:
    # The recorded count predicts the provision-time selection: exactly one baseline candidate is
    # the only provisionable case.
    assert len(baseline_kernel_names(entries)) == 1
    assert select_kernel_and_initrd(entries)[0].startswith("vmlinuz-")


@pytest.mark.parametrize(
    "entries",
    [
        [],
        ["/boot/vmlinuz-0-rescue-abc"],
        ["/boot/vmlinuz-6.19.10-300.fc44.x86_64", "/boot/vmlinuz-6.18.0-100.fc44.x86_64"],
    ],
)
def test_baseline_kernel_names_count_not_one_iff_selection_fails(entries: list[str]) -> None:
    assert len(baseline_kernel_names(entries)) != 1
    with pytest.raises(CategorizedError):
        select_kernel_and_initrd(entries)


@pytest.mark.parametrize("mask", [0o022, 0o077])
def test_extracted_baseline_retains_shared_cleanup_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mask: int
) -> None:
    _install_guest(monkeypatch, _Guest([f"/boot/vmlinuz-{_V}"]))
    destination = tmp_path / "baseline"
    previous = os.umask(mask)
    try:
        result = _real_extract_baseline_kernel(tmp_path / "base.qcow2", destination)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(destination.stat().st_mode) == (0o777 & ~mask) | 0o070
    assert result.kernel.read_bytes() == b"kernel"
    assert stat.S_IMODE(result.kernel.stat().st_mode) == 0o666 & ~mask
    assert not (tmp_path / "baseline.part").exists()


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize(
    ("device", "root", "valid"),
    [
        ("/dev/sda", "UUID=abcd-1234", True),
        ("/dev/sda", "UUID=dead-beef", False),
        ("/dev/sda1", "UUID=abcd-1234", False),
        ("btrfsvol:/dev/sda/root", "UUID=abcd-1234", True),
        ("btrfsvol:/dev/sda1/root", "UUID=abcd-1234", False),
    ],
)
def test_authority_kernel_only_baseline_proves_whole_disk_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    retained: bool,
    device: str,
    root: str,
    valid: bool,
) -> None:
    guest = _Guest([f"/boot/vmlinuz-{_V}"])
    guest.mountpoints["/"] = device
    _install_guest(monkeypatch, guest)
    dest = tmp_path / "baseline"
    existing = None
    if retained:
        dest.mkdir()
        (dest / "kernel").write_bytes(b"retained")
        existing = BaselineKernel(dest / "kernel", None)
    filesystem = ("rootfstype=ext4",)
    if device.startswith("btrfsvol:"):
        filesystem = ("rootfstype=btrfs", "rootflags=subvol=root")
    spec = _inspected_root(root, f"root={root}", *filesystem)
    observed: list[BaselineKernel] = []

    def select() -> BaselineKernel:
        return _real_extract_baseline_kernel(
            tmp_path / "base",
            dest,
            root_spec=spec,
            retained=existing,
            before_extract=observed.append,
        )

    if valid:
        selected = select()
        assert selected.root_arguments == ("root=/dev/vda", *filesystem)
        assert observed == [selected]
        assert bool(guest.downloads) == (not retained)
    else:
        with pytest.raises(CategorizedError, match="whole-disk") as error:
            select()
        assert error.value.category == ErrorCategory.CONFIGURATION_ERROR
        assert observed == [] and guest.downloads == []
    if retained:
        assert (dest / "kernel").read_bytes() == b"retained"


@pytest.mark.parametrize("root", ["/dev/vda", "/dev/vda12"])
def test_authority_direct_root_uses_attached_virtio_disk(root: str) -> None:
    spec = _inspected_root(root, f"root={root}")
    assert (
        BaselineKernel(Path("kernel"), None).with_inspected_root(spec).root_arguments
        == spec.arguments
    )


@pytest.mark.parametrize(
    ("root", "arguments"),
    [
        ("/dev/sda1", ("root=/dev/sda1",)),
        ("/dev/vda", ("root=/dev/vda", "root=/dev/vda1")),
        ("/dev/vda", ("root=/dev/vda", "rootfstype=")),
        ("/dev/vda", ("root=/dev/vda", "console=hvc0")),
        ("/dev/vda", ("root=/dev/vda", "rootflags=subvol=../root")),
    ],
)
def test_authority_rejects_invalid_storage_arguments(root: str, arguments: tuple[str, ...]) -> None:
    spec = _inspected_root(root, *arguments)
    with pytest.raises(CategorizedError, match="invalid inspected root") as error:
        BaselineKernel(Path("kernel"), Path("initrd")).with_inspected_root(spec)
    assert error.value.category == ErrorCategory.CONFIGURATION_ERROR


@pytest.mark.parametrize("fstype", [(), ("rootfstype=ext4",)])
def test_conflicting_subvolume_fails_before_persisting_intent_or_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fstype: tuple[str, ...]
) -> None:
    guest = _Guest([f"/boot/vmlinuz-{_V}", f"/boot/initramfs-{_V}.img"])
    _install_guest(monkeypatch, guest)
    spec = _inspected_root(
        "UUID=abcd-1234", "root=UUID=abcd-1234", *fstype, "rootflags=subvol=root"
    )
    observed: list[BaselineKernel] = []
    with pytest.raises(CategorizedError, match="invalid inspected root"):
        _real_extract_baseline_kernel(
            tmp_path / "base", tmp_path / "baseline", root_spec=spec, before_extract=observed.append
        )
    assert observed == [] and guest.downloads == []
    assert not (tmp_path / "baseline").exists()
