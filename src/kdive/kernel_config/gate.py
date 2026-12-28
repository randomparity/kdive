"""Config checks over a Run's uploaded kernel config (ADR-0318, ADR-0322, ADR-0330, ADR-0544).

Three consumers share :func:`load_effective_config` here:

- the crash-capture arming seams (install crashkernel reservation, kdump vmcore fetch) **refuse**
  when the config provably lacks the crash-capture symbols;
- the drgn-live debug seams (``debug.start_session``, live ``introspect.*``) **warn** — never
  refuse — when no host ``vmlinux`` was uploaded for a Run with an uploaded config (#3121); and
- ``runs.complete_build`` **warns** — never refuses — when the config provably lacks the
  boot-required ``rootfs_mount`` symbols the guest needs to mount its root filesystem, and when it
  lacks the ``crash_capture_rhel_guest`` symbols and the target image is, or may be, RHEL-family
  (ADR-0678).

All fail open (an absent/unreadable/degenerate config yields ``None``: arm/attach/complete as
today). If the config version recorded with the build is gone from the store, the seams that refuse
raise and the seams that warn omit their warning (ADR-0902). Each seam formats its own envelope from
the returned payload.
"""

from __future__ import annotations

import logging
from uuid import UUID

from psycopg import AsyncConnection

from kdive.artifacts.catalog.read_model import effective_config_ref
from kdive.domain.errors import CategorizedError
from kdive.kernel_config.fetch import load_effective_config
from kdive.kernel_config.parse import KernelConfig
from kdive.kernel_config.requirements import (
    CRASH_CAPTURE,
    CRASH_CAPTURE_RHEL_GUEST,
    ROOTFS_MOUNT,
    Clause,
    feature_requirement,
)
from kdive.kernel_config.support import (
    built_in_required_symbols,
    missing_symbols,
    unmet_advertised_clauses,
    unmet_clauses,
)
from kdive.serialization import JsonValue

_log = logging.getLogger(__name__)

_EXTERNAL_BUILD_CONTRACT_URI = "resource://kdive/contracts/external-build"

CRASH_CONFIG_REASON = "kernel_missing_crash_config"
_REMEDIATION = (
    "rebuild the kernel with the missing CONFIG_*; on a RHEL-family guest also build in the "
    "advisory crash_capture_rhel_guest set (XFS root, dracut squash/erofs initramfs, "
    "kexec_file_load) or the capture kernel loads and writes nothing "
    f"(see {_EXTERNAL_BUILD_CONTRACT_URI})"
)

MISSING_BOOT_CONFIG_REASON = "kernel_missing_boot_config"
# The prose half has to name =y, not just the symbols (#1860): a symbol listed under
# built_in_required is one the agent can already see in its own .config, so "rebuild with the
# missing CONFIG_*" alone reads as a kdive bug and is followed by re-adding a line that is
# already there. It also names the alternative, because uploading an initrd is the other way out.
_ROOTFS_REMEDIATION = (
    "rebuild the kernel with the missing CONFIG_* so the guest can mount its root filesystem and "
    "boot - EXT4_FS, XFS_FS or BTRFS_FS, whichever your rootfs uses. Build them in (=y): any "
    "symbol listed under built_in_required is set to =m in your config, and the direct-kernel "
    "boot mounts root before a module can load. Uploading an initrd artifact with the build is the "
    "alternative "
    f"(see {_EXTERNAL_BUILD_CONTRACT_URI})"
)

# os-release ``ID`` values of the RHEL family: their kdump service builds a dracut squashfs/erofs
# initramfs and loads it with kexec_file_load, and they root on XFS (ADR-0478, ADR-0678).
RHEL_FAMILY_OS_IDS: frozenset[str] = frozenset({"fedora", "rhel", "centos", "rocky", "almalinux"})
RHEL_GUEST_CRASH_CONFIG_REASON = "kernel_missing_rhel_guest_crash_config"
_RHEL_GUEST_REMEDIATION = (
    "the target System boots a RHEL-family image: build the missing CONFIG_* in, or kdump's "
    "capture kernel cannot mount its dracut initramfs or the XFS root and writes no vmcore "
    f"(see {_EXTERNAL_BUILD_CONTRACT_URI})"
)
_UNKNOWN_GUEST_REMEDIATION = (
    "kdive could not tell which OS the target System boots (the Run is not bound to a System "
    "yet, or its rootfs is not a registered catalog image with a recorded os-release). If the "
    "guest is RHEL-family (Fedora, RHEL, Rocky, AlmaLinux, CentOS Stream), build the missing "
    "CONFIG_* in or kdump writes no vmcore; for any other guest ignore this "
    f"(see {_EXTERNAL_BUILD_CONTRACT_URI})"
)

NO_EFFECTIVE_CONFIG_REASON = "no_effective_config_uploaded"
_NO_EFFECTIVE_CONFIG_REMEDIATION = (
    "upload the built kernel's effective_config alongside the build (artifacts.create_run_upload) "
    "so runs.complete_build can check the boot-critical EXT4_FS/XFS_FS/BTRFS_FS and "
    "VIRTIO_BLK symbols the guest needs to mount its root filesystem "
    f"(see {_EXTERNAL_BUILD_CONTRACT_URI})"
)

MISSING_DEBUGINFO_REASON = "missing_debuginfo"
# No released drgn reads kernel BTF (#3121): in-guest drgn-live resolves symbols from the Run's
# uploaded DWARF vmlinux. Its guest path depends on the provider's install route.
_DEBUGINFO_STAGING = (
    "Local-libvirt (both installer and external-boot authority) and standard remote-libvirt "
    "stage it at /usr/lib/debug/lib/modules/<release>/vmlinux. The remote-libvirt external-boot "
    "authority stages it at /lib/modules/<release>/vmlinux."
)
_DEBUGINFO_REMEDIATION = (
    "upload the kernel's matching vmlinux (built with CONFIG_DEBUG_INFO_DWARF5, "
    "CONFIG_DEBUG_INFO_DWARF4 or CONFIG_DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT) with the build; "
    "drgn-live does not read kernel BTF. "
    f"{_DEBUGINFO_STAGING} See {_EXTERNAL_BUILD_CONTRACT_URI}"
)

# The static check above proves no vmlinux was uploaded, not that the guest could load the one that
# was: the runtime probe emits this distinct reason when guest drgn still resolves no symbol.
DEBUGINFO_UNLOADABLE_REASON = "debuginfo_unloadable"
_DEBUGINFO_UNLOADABLE_REMEDIATION = (
    "the in-guest drgn could not resolve kernel symbols. Upload the matching DWARF vmlinux "
    "and verify it is readable in the guest. "
    f"{_DEBUGINFO_STAGING} See {_EXTERNAL_BUILD_CONTRACT_URI}"
)


def _clause_payload(
    config: KernelConfig, unmet: tuple[Clause, ...], *, reason: str, remediation: str
) -> dict[str, JsonValue]:
    """The shared ``{reason, missing, remediation}`` payload, plus one optional key (#1860).

    ``missing`` stays the flat sorted union of every unmet clause's symbols — the ADR-0330 shape
    three seams and their clients share. ``built_in_required`` is the subset of it the config
    enables as ``=m``, and is **absent** when that subset is empty, so a client keying on the
    ADR-0330 shape is unaffected. Built here rather than at each seam so the key cannot appear on
    one payload and not the other.
    """
    payload: dict[str, JsonValue] = {
        "reason": reason,
        "missing": list(missing_symbols(unmet)),
        "remediation": remediation,
    }
    modular = built_in_required_symbols(config, unmet)
    if modular:
        payload["built_in_required"] = list(modular)
    return payload


async def _config_for_warning(conn: AsyncConnection, run_id: UUID) -> KernelConfig | None:
    """Read the config for a seam that warns: a lost version costs the warning, not the action."""
    try:
        return await load_effective_config(conn, run_id)
    except CategorizedError as exc:
        _log.warning("no config warning for run %s: %s", run_id, exc)
        return None


async def crash_capture_refusal(
    conn: AsyncConnection, run_id: UUID, *, arch: str
) -> dict[str, JsonValue] | None:
    """Return shared refusal details when crash capture is unsupported.

    Missing or unreadable configs fail open. ``arch`` is the bound System's explicit
    provisioning-profile architecture, not the build document's optional architecture.

    Raises:
        CategorizedError: the config version recorded with the build is gone from the store.
    """
    config = await load_effective_config(conn, run_id)
    if config is None:
        return None
    unmet = unmet_clauses(config, feature_requirement(CRASH_CAPTURE), arch=arch)
    if not unmet:
        return None
    return _clause_payload(config, unmet, reason=CRASH_CONFIG_REASON, remediation=_REMEDIATION)


async def rootfs_mount_warning(
    conn: AsyncConnection,
    run_id: UUID,
    *,
    has_initrd: bool = False,
    guest_builds_initramfs: bool = False,
) -> dict[str, JsonValue] | None:
    """Non-fatal ``kernel_missing_boot_config`` warning for ``runs.complete_build``, or ``None``.

    Returns ``None`` (complete as today) when no ``effective_config`` was uploaded or it cannot be
    read/trusted (:func:`load_effective_config` fails open), and when the config satisfies every
    ``rootfs_mount`` boot clause. Otherwise returns ``{reason, missing, remediation}`` — the payload
    the complete_build handler spreads into its success ``data`` so a kernel that cannot mount its
    root filesystem is no longer silently completed. Keys on the ``rootfs_mount`` *advertised*
    clauses (the feature is never gated); warns, never refuses — the upload always succeeds.

    The root-filesystem clause is the OR-group ``{EXT4_FS, XFS_FS, BTRFS_FS}``: kdive has no
    guest-family axis, so it cannot tell whether the Run targets local-libvirt's ext4 qcow2 or a
    RHEL-family XFS rootfs. The warning therefore means "this kernel can mount *no* root
    filesystem kdive boots", not "this kernel does not match your guest" — a deliberately weak
    predicate that never fires on a kernel carrying any of the three filesystems.

    Both ``rootfs_mount`` clauses require ``=y`` unless something can load a module before root is
    mounted (#1860, #1881). Two facts answer that, and either alone relieves the clause (ADR-0545):
    ``has_initrd``, the build's own uploaded initrd artifact, and ``guest_builds_initramfs``, a
    target that boots through its own bootloader and runs dracut in-guest. Both are carried from
    the caller - the finalized ``BuildStepResult`` and the ``Run`` it already holds - rather than
    re-read here, and both default to the strict reading so a caller that forgets one over-warns.
    """
    config = await _config_for_warning(conn, run_id)
    if config is None:
        return None
    unmet = unmet_advertised_clauses(
        config,
        feature_requirement(ROOTFS_MOUNT),
        has_initrd=has_initrd,
        guest_builds_initramfs=guest_builds_initramfs,
    )
    if not unmet:
        return None
    return _clause_payload(
        config, unmet, reason=MISSING_BOOT_CONFIG_REASON, remediation=_ROOTFS_REMEDIATION
    )


async def rhel_guest_crash_warning(
    conn: AsyncConnection, run_id: UUID, *, os_id: str | None
) -> dict[str, JsonValue] | None:
    """Non-fatal ``crash_capture_rhel_guest`` advisory for ``runs.complete_build`` (ADR-0678).

    ``os_id`` is the target image's recorded os-release ``ID``, or ``None`` when kdive could not
    resolve one. A known non-RHEL id returns ``None`` without reading the config. Otherwise the
    config is read (failing open to ``None`` like every seam here) against the entry's advertised
    clauses, and an unmet set returns the shared ``{reason, missing, remediation}`` payload plus
    ``guest_family``: ``"rhel"`` for a known RHEL-family id, ``"unknown"`` when the id is ``None``
    - in which case the remediation says the warning only applies to a RHEL-family guest.
    """
    if os_id is not None and os_id not in RHEL_FAMILY_OS_IDS:
        return None
    config = await _config_for_warning(conn, run_id)
    if config is None:
        return None
    unmet = unmet_advertised_clauses(config, feature_requirement(CRASH_CAPTURE_RHEL_GUEST))
    if not unmet:
        return None
    known = os_id is not None
    payload = _clause_payload(
        config,
        unmet,
        reason=RHEL_GUEST_CRASH_CONFIG_REASON,
        remediation=_RHEL_GUEST_REMEDIATION if known else _UNKNOWN_GUEST_REMEDIATION,
    )
    payload["guest_family"] = "rhel" if known else "unknown"
    return payload


async def missing_effective_config_nudge(
    conn: AsyncConnection, run_id: UUID
) -> dict[str, JsonValue] | None:
    """Non-blocking ``no_effective_config_uploaded`` nudge for ``runs.complete_build`` (ADR-0398).

    Returns ``{reason, remediation}`` when the Run has no ``effective_config`` artifact at all —
    the case :func:`rootfs_mount_warning` fails open on, so the EXT4_FS/VIRTIO_BLK boot-config
    advisory could never fire and the agent gets no signal it skipped the check. Returns ``None``
    once a config is present (uploaded), whether or not it is readable or complete: the warning
    path (present but missing symbols) and a plain success (present and complete) already cover
    those. Keys on artifact *presence* — a present-but-unreadable config is treated as provided,
    not absent. If presence cannot be established, returns ``None`` rather than claiming absence.
    Task cancellation still propagates. Advisory only: the completion always succeeds.
    """
    try:
        ref = await effective_config_ref(conn, run_id)
    except Exception:  # noqa: BLE001 - this advisory must fail open for ordinary lookup faults
        _log.warning(
            "effective_config presence lookup failed for run %s; omitting nudge",
            run_id,
            exc_info=True,
        )
        return None
    if ref is not None:
        return None
    return {
        "reason": NO_EFFECTIVE_CONFIG_REASON,
        "remediation": _NO_EFFECTIVE_CONFIG_REMEDIATION,
    }


async def debuginfo_warning(
    conn: AsyncConnection, run_id: UUID, *, has_uploaded_vmlinux: bool
) -> dict[str, JsonValue] | None:
    """Non-fatal ``missing_debuginfo`` warning for a drgn-live seam, or ``None`` (#3121).

    Returns ``None`` when a host ``vmlinux``/``debuginfo_ref`` was uploaded (the guest stages it for
    drgn) and when no ``effective_config`` was uploaded or it cannot be read/trusted
    (:func:`load_effective_config` fails open). Otherwise returns ``{reason, missing, remediation}``
    naming ``vmlinux``; the config's DWARF/BTF symbols are not consulted. Warns, never refuses.
    """
    if has_uploaded_vmlinux:
        return None
    if await _config_for_warning(conn, run_id) is None:
        return None
    return {
        "reason": MISSING_DEBUGINFO_REASON,
        "missing": ["vmlinux"],
        "remediation": _DEBUGINFO_REMEDIATION,
    }


def debuginfo_unloadable_warning() -> dict[str, JsonValue]:
    """The runtime-probe ``debuginfo_unloadable`` warning payload (#3121).

    Emitted by the drgn-live introspect seams when a runtime symbol probe proves the in-guest drgn
    cannot resolve a stable kernel symbol, whether or not a ``vmlinux`` was uploaded (it may not
    have been staged in the guest). Same ``{reason, missing, remediation}`` shape as the static one.
    """
    return {
        "reason": DEBUGINFO_UNLOADABLE_REASON,
        "missing": ["vmlinux"],
        "remediation": _DEBUGINFO_UNLOADABLE_REMEDIATION,
    }
