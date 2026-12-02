"""Baseline-kernel extraction from a local-libvirt rootfs base (ADR-0272).

A `direct-kernel` provision boots the rootfs's own kernel: the bootloader-less whole-disk ext4
rootfs (ADR-0030/0052) has a kernel under `/boot` but no in-image bootloader, so the kernel must be
extracted host-side and rendered as a libvirt `<kernel>`. :func:`select_kernel_and_initrd` is the
pure, fail-closed selection; :func:`_real_extract_baseline_kernel` is the `live_vm` libguestfs read.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import RootSpecV1, direct_root_arguments
from kdive.images.rootfs.baseline import VMLINUZ_PREFIX as _VMLINUZ_PREFIX
from kdive.images.rootfs.baseline import baseline_kernel_names
from kdive.providers.local_libvirt.lifecycle.storage import ensure_shared_artifact_directory

__all__ = ["baseline_kernel_names"]


@dataclass(frozen=True, slots=True)
class BaselineKernel:
    """The staged boot files and the storage arguments used by the domain and its intent."""

    kernel: Path
    initrd: Path | None
    root_arguments: tuple[str, ...] = ("root=/dev/vda",)

    def with_inspected_root(
        self, spec: RootSpecV1, *, whole_disk_uuid: str | None = None
    ) -> BaselineKernel:
        """Bind the inspected storage arguments to the kernel selected for this boot."""
        arguments = spec.arguments
        keys = [arg.partition("=")[0] for arg in arguments]
        if (
            arguments.count(f"root={spec.root}") != 1
            or len(set(keys)) != len(keys)
            or ("rootflags" in keys and "rootfstype=btrfs" not in arguments)
            or not all(_valid_storage_argument(arg) for arg in arguments)
        ):
            raise CategorizedError(
                "invalid inspected root arguments for the local virtio disk; restage the image",
                category=ErrorCategory.CONFIGURATION_ERROR,
            )
        if self.initrd is None and spec.root.startswith("UUID="):
            if whole_disk_uuid != spec.root.removeprefix("UUID="):
                raise CategorizedError(
                    "kernel-only baseline requires a matching whole-disk filesystem UUID; "
                    "stage a matching initramfs or use a whole-disk image",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                )
            arguments = direct_root_arguments(spec, "/dev/vda")
        return replace(self, root_arguments=arguments)


_ROOT_ARGUMENT = re.compile(
    r"root=(?:UUID=[A-Za-z0-9-]+|/dev/vda(?:[1-9][0-9]*)?)"
    r"|rootfstype=[A-Za-z0-9_+-]+|rootflags=subvol=[A-Za-z0-9._@+/-]+"
)


def _valid_storage_argument(argument: str) -> bool:
    if not _ROOT_ARGUMENT.fullmatch(argument):
        return False
    if argument.startswith("rootflags=subvol="):
        subvolume = argument.removeprefix("rootflags=subvol=")
        return len(subvolume) <= 128 and not {"", ".", ".."}.intersection(subvolume.split("/"))
    return True


type ExtractBaselineKernel = Callable[[Path, Path, str | None], BaselineKernel]
"""Seam: extract the baseline kernel+initramfs from ``base`` into ``dest_dir`` (atomic).

The third argument is the optional ``baseline_kernel`` hint (ADR-0310) that disambiguates a
multi-kernel ``/boot``; ``None`` keeps fail-closed selection.
"""


def select_kernel_and_initrd(
    boot_entries: list[str], hint: str | None = None
) -> tuple[str, str | None]:
    """Pick the System's ``vmlinuz-<ver>`` and matching initramfs from a ``/boot`` listing.

    Fails closed (a silent wrong pick boots a dead guest that still reports ``ready``, #905):
    rescue images are excluded, and — with no ``hint`` — zero or more-than-one non-rescue kernel
    raises rather than guessing a version order. An optional ``hint`` (ADR-0310) disambiguates a
    multi-kernel ``/boot`` by naming the intended kernel, as either the full ``vmlinuz-<ver>``
    filename or the bare ``<ver>``; it is an explicit operator choice, never a guess, so it is
    validated whenever present (a stale hint fails loudly) and can never resurrect an image with no
    non-rescue kernel to name. Returns basenames; the initramfs is ``None`` for an
    embedded-initramfs kernel.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` when there is no non-rescue kernel; when there is
            more than one and no ``hint`` (the kdive-ready build emits exactly one); or when a
            ``hint`` names no non-rescue candidate.
    """
    names = [os.path.basename(entry) for entry in boot_entries]
    kernels = baseline_kernel_names(boot_entries)
    if not kernels:
        raise CategorizedError(
            "rootfs /boot has no bootable kernel; image cannot direct-kernel boot",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"boot_entries": sorted(names)},
        )
    if hint is not None:
        kernel = _resolve_hint(hint, kernels)
    elif len(kernels) > 1:
        raise CategorizedError(
            "rootfs /boot has multiple kernels; cannot select a baseline kernel unambiguously",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"candidates": sorted(kernels)},
        )
    else:
        kernel = kernels[0]
    version = kernel[len(_VMLINUZ_PREFIX) :]
    initrd = next(
        (
            n
            for n in (f"initramfs-{version}.img", f"initrd.img-{version}", f"initrd-{version}")
            if n in names
        ),
        None,
    )
    return kernel, initrd


def _resolve_hint(hint: str, kernels: list[str]) -> str:
    """Resolve an operator ``baseline_kernel`` hint to one of the non-rescue candidates (ADR-0310).

    A candidate matches the hint as either its full ``vmlinuz-<ver>`` filename or its bare
    ``<ver>``, so the operator may copy a ``candidates`` value from the fail-closed error verbatim
    or supply the version alone. A hint that matches no candidate is a stale/typo assertion and
    fails loudly.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` naming the sorted candidates when the hint
            matches none of them.
    """
    for kernel in kernels:
        if kernel in (hint, f"{_VMLINUZ_PREFIX}{hint}"):
            return kernel
    raise CategorizedError(
        "baseline_kernel hint names no kernel present in rootfs /boot",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"hint": hint, "candidates": sorted(kernels)},
    )


def _real_extract_baseline_kernel(  # pragma: no cover - live_vm (libguestfs)
    base: Path,
    dest_dir: Path,
    hint: str | None = None,
    *,
    before_extract: Callable[[BaselineKernel], None] | None = None,
    root_spec: RootSpecV1 | None = None,
    retained: BaselineKernel | None = None,
) -> BaselineKernel:
    """Mount ``base`` read-only via libguestfs and stage its baseline kernel+initramfs.

    ``hint`` is the optional ``baseline_kernel`` disambiguator (ADR-0310) forwarded to
    :func:`select_kernel_and_initrd`. A retained selection rechecks the inspected root without
    writing boot files. Fresh extraction downloads to a sibling ``.part`` directory and renames
    it onto ``dest_dir`` atomically (ADR-0272).

    Raises:
        CategorizedError: ``MISSING_DEPENDENCY`` if the guestfs binding is absent;
            ``INFRASTRUCTURE_FAILURE`` on a libguestfs fault; ``CONFIGURATION_ERROR`` from
            :func:`select_kernel_and_initrd`.
    """
    try:
        import guestfs  # noqa: PLC0415  # ty: ignore[import-not-found]  # operator-provided
    except ImportError as exc:
        raise CategorizedError(
            "libguestfs (the guestfs Python binding) is required to extract the baseline kernel",
            category=ErrorCategory.MISSING_DEPENDENCY,
        ) from exc
    guest = guestfs.GuestFS(python_return_dict=True)
    tmp = dest_dir.parent / (dest_dir.name + ".part")
    try:
        guest.add_drive_opts(str(base), format="qcow2", readonly=True)
        guest.launch()
        roots = guest.inspect_os()
        if not roots:
            raise CategorizedError(
                "could not inspect the rootfs base to extract the baseline kernel",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"base": str(base)},
            )
        # python_return_dict=True selects the dict arm of the binding's declared union.
        mountpoints = cast(dict[str, str], guest.inspect_get_mountpoints(roots[0]))
        root_device = mountpoints.get("/", roots[0])
        download_names = None
        if retained is None:
            guest.mount_ro(root_device, "/")
            if "/boot" in mountpoints:
                guest.mount_ro(mountpoints["/boot"], "/boot")
            download_names = select_kernel_and_initrd(guest.glob_expand("/boot/*"), hint)
            selected = BaselineKernel(
                kernel=dest_dir / "kernel",
                initrd=dest_dir / "initrd" if download_names[1] is not None else None,
            )
        else:
            selected = retained
        if root_spec is not None:
            whole_disk_uuid = None
            if (
                selected.initrd is None
                and root_spec.root.startswith("UUID=")
                and guest.mountable_device(root_device) == "/dev/sda"
            ):
                whole_disk_uuid = guest.vfs_uuid("/dev/sda")
            selected = selected.with_inspected_root(root_spec, whole_disk_uuid=whole_disk_uuid)
        if before_extract is not None:
            # The authority-owned provisioner uses this last read-only boundary to persist the
            # exact domain intent. Keep it before even resetting the staging directory.
            before_extract(selected)
        if download_names is None:
            return selected
        kernel_name, initrd_name = download_names
        _reset_dir(tmp)
        guest.download(f"/boot/{kernel_name}", str(tmp / "kernel"))
        if initrd_name is not None:
            guest.download(f"/boot/{initrd_name}", str(tmp / "initrd"))
    except CategorizedError:
        raise
    except Exception as exc:
        raise CategorizedError(
            "libguestfs failed extracting the baseline kernel from the rootfs base",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"base": str(base), "error": type(exc).__name__},
        ) from exc
    finally:
        _shutdown(guest)
    os.rename(tmp, dest_dir)
    return selected


def _reset_dir(path: Path) -> None:  # pragma: no cover - live_vm
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    ensure_shared_artifact_directory(path)


def _shutdown(guest: object) -> None:  # pragma: no cover - live_vm
    for method in ("shutdown", "close"):
        with contextlib.suppress(Exception):
            getattr(guest, method)()
