"""Local-libvirt live-domain host-dump capture (ADR-0211)."""

from __future__ import annotations

import grp
import os
import re
import stat
from pathlib import Path
from uuid import UUID

import libvirt

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.change_recovery import reply_lost
from kdive.providers.local_libvirt.lifecycle.boot.owned_domain import require_owned_domain
from kdive.providers.local_libvirt.lifecycle.storage import overlay_path
from kdive.providers.local_libvirt.retrieve.guestfs import _remove_spool, _retrieve_domain
from kdive.providers.shared.debug_common.core_file import MAX_CORE_BYTES
from kdive.providers.shared.directory_listing import list_directory_descriptor
from kdive.providers.shared.runtime_paths import domain_name_for

_HOST_DUMP_ROOT = Path("/var/lib/kdive/host-dump")
_HOST_DUMP_GROUP = "kdive-live-libvirt"
_CAPTURE_NAME = re.compile(r"capture-([0-9a-f]{32})")


def _open_host_dump_root(group_id: int) -> int:
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("filesystem root must be root-owned without group/world write")
        for part in _HOST_DUMP_ROOT.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            info = os.fstat(descriptor)
            if info.st_uid != 0:
                raise ValueError("host-dump path must be root-owned")
            if part == _HOST_DUMP_ROOT.name:
                if info.st_gid != group_id or stat.S_IMODE(info.st_mode) != 0o3770:
                    raise ValueError("host-dump root requires shared group and mode 3770")
                if {"system.posix_acl_access", "system.posix_acl_default"} & set(
                    os.listxattr(descriptor)
                ):
                    raise ValueError("host-dump root must not have access or default ACLs")
            elif info.st_mode & 0o022:
                raise ValueError("host-dump ancestor must not be group/world writable")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _capture_name(execution_id: UUID) -> str:
    return f"capture-{execution_id.hex}"


def _prepare_host_dump(execution_id: UUID) -> Path:
    root_fd = directory_fd = -1
    dest: Path | None = None
    try:
        group_id = grp.getgrnam(_HOST_DUMP_GROUP).gr_gid
        root_fd = _open_host_dump_root(group_id)
        name = _capture_name(execution_id)
        os.mkdir(name, mode=0o700, dir_fd=root_fd)
        dest = _HOST_DUMP_ROOT / name / "vmcore"
        directory_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        os.fchmod(directory_fd, 0o2710)
        info = os.fstat(directory_fd)
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
            os.geteuid(),
            group_id,
            0o2710,
        ):
            raise ValueError("host-dump capture directory has unexpected ownership or mode")
        core_fd = os.open(
            "vmcore",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o660,
            dir_fd=directory_fd,
        )
        try:
            os.fchmod(core_fd, 0o660)
            info = os.fstat(core_fd)
            if not stat.S_ISREG(info.st_mode) or (
                info.st_uid,
                info.st_gid,
                stat.S_IMODE(info.st_mode),
            ) != (os.geteuid(), group_id, 0o660):
                raise ValueError("host-dump destination has unexpected ownership or mode")
        finally:
            os.close(core_fd)
        return dest
    except (KeyError, OSError, ValueError) as exc:
        if dest is not None:
            _remove_spool(dest)
        raise CategorizedError(
            "host_dump spool preparation failed; rerun local host preparation or "
            "deploy/systemd/install-live-worker-lifecycle.sh and verify host-dump permissions",
            category=ErrorCategory.CONFIGURATION_ERROR,
        ) from exc
    finally:
        if directory_fd >= 0:
            os.close(directory_fd)
        if root_fd >= 0:
            os.close(root_fd)


def _real_host_dump_capture(
    system_id: UUID, execution_id: UUID
) -> Path | None:  # pragma: no cover - live_vm (libvirt)
    """Dump active domain memory to the prepared shared-group spool (ADR-0211, ADR-0774).

    Return a caller-owned core path for streaming and removal, or None for a missing/inactive
    domain. A domain that is not proved to be this System's is refused with CONFLICT (#3949).
    The root must be installed as root:kdive-live-libvirt 3770 through local host
    preparation. Worker-owned 2710 directories and precreated 0660 cores let the separate daemon
    write while preserving worker read/removal rights. The daemon/worker group is trusted with
    core contents; this is not tenant isolation. Missing or unsafe preparation and oversized cores
    raise CONFIGURATION_ERROR; native and metadata failures raise INFRASTRUCTURE_FAILURE (ADR-0859).
    Ordinary connection-close failures warn without replacing the result.

    If the reply to the dump call is lost, libvirt may still write the file, so it stays for
    HostDumpSpool to remove once the call is proved to have ended (ADR-0902).
    """
    dest: Path | None = None
    keep = False
    try:
        with _retrieve_domain(system_id, operation="host_dump_capture") as domain:
            if domain is None:
                return None
            require_owned_domain(domain.XMLDesc(0), domain_name_for(system_id), overlay_path)
            if not domain.isActive():
                return None
            dest = _prepare_host_dump(execution_id)
            try:
                domain.coreDumpWithFormat(
                    str(dest),
                    libvirt.VIR_DOMAIN_CORE_DUMP_FORMAT_RAW,
                    libvirt.VIR_DUMP_MEMORY_ONLY,
                )
            except libvirt.libvirtError as exc:
                keep = reply_lost(exc)
                raise CategorizedError(
                    "local host_dump core-dump failed",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    details={"system_id": str(system_id)},
                ) from exc
            try:
                size_bytes = dest.stat().st_size
            except OSError as exc:
                raise CategorizedError(
                    "local host_dump metadata read failed; verify host-dump storage and retry",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    details={"system_id": str(system_id), "operation": "stat_host_dump"},
                ) from exc
            if size_bytes > MAX_CORE_BYTES:
                raise CategorizedError(
                    "host_dump core exceeds the single-object ceiling",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    details={"size_bytes": size_bytes, "max_bytes": MAX_CORE_BYTES},
                )
        keep = True
        return dest
    finally:
        if dest is not None and not keep:
            _remove_spool(dest)


class HostDumpSpool:
    """Answer ``CaptureSpoolPort`` for the dumps that this worker's account created."""

    def executions(self) -> list[UUID]:
        try:
            root_fd = _open_host_dump_root(grp.getgrnam(_HOST_DUMP_GROUP).gr_gid)
        except FileNotFoundError, KeyError:  # this host is not prepared for host_dump
            return []
        try:
            names = map(_CAPTURE_NAME.fullmatch, list_directory_descriptor(root_fd))
            return [UUID(name[1]) for name in names if name and _is_own(name[0], root_fd)]
        finally:
            os.close(root_fd)

    def remove(self, execution_id: UUID) -> None:
        name = _capture_name(execution_id)
        root_fd = _open_host_dump_root(grp.getgrnam(_HOST_DUMP_GROUP).gr_gid)
        try:
            if not _is_own(name, root_fd):
                return
            directory_fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
            )
            try:
                entries = list_directory_descriptor(directory_fd)
                if any(not _is_core(entry, directory_fd) for entry in entries):
                    raise CategorizedError(
                        f"{name} in the host_dump directory holds something that no capture "
                        "created; inspect and remove it by hand",
                        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    )
                for entry in entries:
                    os.unlink(entry, dir_fd=directory_fd)
            finally:
                os.close(directory_fd)
            os.rmdir(name, dir_fd=root_fd)
        except FileNotFoundError:
            return  # someone else removed it meanwhile
        finally:
            os.close(root_fd)


def _is_own(name: str, root_fd: int) -> bool:
    """Return whether ``name`` is a directory of this account, and neither a link nor gone."""
    try:
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()


def _is_core(entry: str, directory_fd: int) -> bool:
    info = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
    return entry == "vmcore" and stat.S_ISREG(info.st_mode)
