"""Provider-runtime naming and host artifact path helpers."""

from __future__ import annotations

import contextlib
import logging
import os
import pwd
import re
import stat
from pathlib import Path
from uuid import UUID

import kdive.config as config
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.settings import LIBVIRT_CONSOLE_ROOT, LIBVIRT_ROOTFS_ROOT
from kdive.providers.ports.handles import SystemHandle

_log = logging.getLogger(__name__)


_PCAP_DIR = "/var/lib/kdive/pcap"

#: The host directory an investigation-scoped uploaded rootfs base is staged under, OUTSIDE the
#: provider ``allowed_roots`` (ADR-0434 §3 / ADR-0441 §5 no-escape). A staged SENSITIVE image is
#: never reachable as another System's ``local`` staged-path candidate.
UPLOADS_DIR = "/var/lib/kdive/rootfs-uploads"

# The qemu:///system hypervisor runtime user (in preference order). QEMU's filter-dump writes the
# pcap as this unprivileged, SELinux-confined user, so the root worker owns the capture directory
# to it before attaching the filter.
_QEMU_RUNTIME_USERS = ("qemu", "libvirt-qemu")
# libvirt's dynamic-ownership label for a QEMU-writable image; the confined ``svirt_t`` domain
# (with any MCS categories) can create files under an ``svirt_image_t:s0`` directory.
_SVIRT_IMAGE_CONTEXT = "system_u:object_r:svirt_image_t:s0"

# Operator guidance when the hypervisor could not create the capture pcap (ADR-0385, ADR-0640).
# It names both daemons' write paths and stays printable ASCII within 512 characters, so the
# capture child forwards it into the job record whole (#3269).
PCAP_HYPERVISOR_WRITE_REMEDIATION = (
    f"the hypervisor could not create the capture pcap under {_PCAP_DIR}/; on an "
    "SELinux-enforcing host that tree must be labeled svirt_image_t (run just "
    "prepare-local-libvirt-host, ADR-0640), and the hypervisor account must be able to write "
    "the per-System directory: through the kdive-live-libvirt group on the session stack, or as "
    "the QEMU user under qemu:///system"
)

# Shared operator guidance for the non-root-worker-under-qemu:///system readability wall
# (ADR-0223): virtlogd writes the console log and QEMU writes the host-dump core as root, so a
# non-root worker cannot read them back. The three fixes are all operator/deployment choices.
WORKER_READABILITY_REMEDIATION = (
    "the worker cannot read this root-owned file under qemu:///system; run the worker as root, "
    "set KDIVE_LIBVIRT_URI=qemu:///session (worker-owned QEMU), or grant the worker group read "
    "access to the libvirt/virtlogd output"
)

# The deterministic System domain name carries the owning System's UUID (ADR-0111). Anchored
# so the ephemeral build-VM form (kdive-build-<uuid>) cannot match: the "build-" infix is not
# hex, so it never satisfies the leading hex group. Hex is matched case-insensitively.
_SYSTEM_DOMAIN_RE = re.compile(
    r"^kdive-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)


def domain_name_for(system_id: UUID) -> str:
    return f"kdive-{system_id}"


def libvirt_system_handle(system_id: UUID, recorded_name: str | None) -> SystemHandle:
    return SystemHandle(recorded_name or domain_name_for(system_id))


def build_domain_name(build_id: UUID) -> str:
    """The transient customization-boot domain name for a build (ADR-0345).

    The ``kdive-build-`` infix keeps this ephemeral build VM out of the System name-fallback
    reaper: :func:`system_id_from_domain_name` returns ``None`` for this form (the ``build-``
    infix is not hex, so it never satisfies ``_SYSTEM_DOMAIN_RE``), so the reconciler never
    mistakes an in-flight build for a leaked System.
    """
    return f"kdive-build-{build_id}"


def system_id_from_domain_name(name: str) -> UUID | None:
    """The owning System UUID encoded in a ``kdive-<uuid>`` domain name, or ``None``.

    The inverse of :func:`domain_name_for`. Returns ``None`` for any name that is not a bare
    System domain — foreign names, the build-VM form ``kdive-build-<uuid>``, other prefixed
    forms, and anything not UUID-shaped — so a non-matching name is treated as unmanaged and
    never reaped by the reconciler's name-fallback path.
    """
    match = _SYSTEM_DOMAIN_RE.match(name)
    if match is None:
        return None
    try:
        return UUID(match.group(1))
    except ValueError:  # pragma: no cover - the regex already constrains the shape
        return None


def overlay_name(system_id: UUID | str) -> str:
    """The per-System qcow2 overlay filename (the base name of :func:`overlay_path`).

    Split out so the investigation-rootfs reclaim sweep (ADR-0441 §6) can derive the overlay path
    under an injected ``rootfs_dir`` without duplicating the ``<id>-overlay.qcow2`` format.
    """
    return f"{system_id}-overlay.qcow2"


def rootfs_dir() -> str:
    """The configured directory holding per-System overlays and extracted baselines."""
    return config.require(LIBVIRT_ROOTFS_ROOT)


def overlay_path(system_id: UUID | str) -> str:
    """The per-System qcow2 overlay path."""
    return f"{rootfs_dir()}/{overlay_name(system_id)}"


def staged_rootfs_path(investigation_id: UUID | str, token: str, *, upload_dir: Path) -> Path:
    """Return the investigation-scoped, content-addressed staging path (ADR-0441 §5).

    The base is staged at ``<upload_dir>/<investigation_id>/<token>.qcow2`` — per-investigation
    (isolation) and content-addressed by ``token`` (dedup across Systems sharing one checksum), so
    every System in the investigation resolves the same file and it is fetched at most once.
    """
    return upload_dir / str(investigation_id) / f"{token}.qcow2"


#: The suffix of the sidecar completion marker written beside a staged uploaded-rootfs base
#: (ADR-0451). Named here, beside :func:`staged_rootfs_path`, because four call sites derive from
#: it — the publish that writes it, the reuse gate that requires it, the per-row reclaim unlink, and
#: the drain-tail sweep's glob — and a duplicated derivation is how the ELF-magic guard of
#: #1383/ADR-0412 became a dead check.
STAGED_ROOTFS_MARKER_SUFFIX = ".ready"


def staged_rootfs_marker_path(base: Path) -> Path:
    """Return the marker whose existence signals that ``base`` is durable (ADR-0451)."""
    return base.with_suffix(STAGED_ROOTFS_MARKER_SUFFIX)


def console_log_path(system_id: UUID) -> Path:
    return Path(config.require(LIBVIRT_CONSOLE_ROOT)) / f"{system_id}.log"


def console_boot_marker_path(log_path: Path) -> Path:
    """The per-start boot marker beside a console log: ``<id>.log`` -> ``<id>.boot`` (#3254)."""
    return log_path.with_suffix(".boot")


# The fixed worker slots of a host, one account each (install-live-worker-lifecycle.sh).
WORKER_SLOT_ACCOUNTS = frozenset(f"kdive-worker-{slot}" for slot in range(1, 9))


def is_same_or_peer_worker(uid: int, other: int) -> bool:
    """Whether two UIDs are one user, or both are fixed worker slots of this host (#4056).

    The host's account database names the slots, never the file under inspection. A worker that
    is not a slot (the operator, or the only worker of a host) therefore has no peers. A UID that
    also belongs to another account, such as root or the operator, is no slot.
    """
    if uid == other:
        return True
    names: dict[int, set[str]] = {uid: set(), other: set()}
    for account in pwd.getpwall():
        if account.pw_uid in names:
            names[account.pw_uid].add(account.pw_name)
    return all(found and found <= WORKER_SLOT_ACCOUNTS for found in names.values())


# The worker's per-start nonce (storage.record_console_boot): 128 bits, lowercase hex.
_BOOT_NONCE = re.compile(r"[0-9a-f]{32}")
_BOOT_MARKER_READ_LIMIT = 64


def _read_boot_nonce(log_path: Path) -> str:
    """Read the nonce of the log's current boot, or ``""`` without a well-formed owned marker.

    Only a regular file holding exactly one nonce is trusted, and only if its owner is the log's
    owner or another worker slot: the slot that starts a System need not be the one that created
    its log (#4056).
    ``O_NONBLOCK`` keeps a planted FIFO from stalling the caller. A missing marker (a System
    started before #3254) yields a stable empty nonce, and so does a log that is not a regular file.
    """
    try:
        log = log_path.lstat()
        if not stat.S_ISREG(log.st_mode):
            return ""
        fd = os.open(
            console_boot_marker_path(log_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not is_same_or_peer_worker(st.st_uid, log.st_uid):
            return ""
        raw = os.read(fd, _BOOT_MARKER_READ_LIMIT)
    except OSError:
        return ""
    finally:
        os.close(fd)
    nonce = raw.decode("ascii", errors="replace")
    return nonce if _BOOT_NONCE.fullmatch(nonce) else ""


def pcap_dir(system_id: UUID) -> Path:
    """The per-System host directory QEMU writes traffic captures into (ADR-0385)."""
    return Path(_PCAP_DIR) / str(system_id)


def pcap_path(system_id: UUID, job_id: UUID) -> Path:
    """The host pcap path for one capture job (``<pcap_dir>/<job_id>.pcap``)."""
    return pcap_dir(system_id) / f"{job_id}.pcap"


def _qemu_runtime_owner() -> tuple[int, int] | None:
    """Resolve the qemu:///system runtime user's (uid, gid), or ``None`` if no such user exists."""
    for name in _QEMU_RUNTIME_USERS:
        try:
            record = pwd.getpwnam(name)
        except KeyError:
            continue
        return record.pw_uid, record.pw_gid
    return None


def _relabel_svirt_image(directory: Path) -> None:
    """Best-effort SELinux relabel so the confined hypervisor can create files in ``directory``."""
    try:
        import selinux  # noqa: PLC0415  # ty: ignore[import-not-found]  # operator-provided
    except ImportError:
        return
    try:
        if selinux.is_selinux_enabled():
            selinux.setfilecon(str(directory), _SVIRT_IMAGE_CONTEXT)
    except OSError as err:  # not root / policy denies the relabel — write-failure surfaces at read
        _log.debug("pcap dir SELinux relabel skipped for %s: %s", directory, err)


def prepare_pcap_dir(system_id: UUID) -> Path:
    """Create the per-System pcap dir and make it writable by the qemu:///system hypervisor.

    QEMU's ``filter-dump`` (added via raw QMP) writes the pcap as the SELinux-confined hypervisor
    account, and no libvirt daemon relabels this out-of-band file. Host preparation labels the
    pcap tree ``svirt_image_t`` (ADR-0640), so the directory inherits a label the confined domain
    can write. A root worker under ``qemu:///system`` also owns the directory to the QEMU runtime
    user and relabels it; both steps are best-effort and do nothing for a non-root worker, whose
    session-stack QEMU writes through the shared group. A refused write fails the attach loudly
    with :data:`PCAP_HYPERVISOR_WRITE_REMEDIATION` (ADR-0385 amendment).
    """
    directory = pcap_dir(system_id)
    directory.mkdir(parents=True, exist_ok=True)
    owner = _qemu_runtime_owner()
    if owner is not None:
        with contextlib.suppress(OSError):
            os.chown(directory, *owner)
    with contextlib.suppress(OSError):
        directory.chmod(0o0770)
    _relabel_svirt_image(directory)
    return directory


def read_pcap_bytes(path: Path) -> bytes:
    """Read a captured pcap whole; absent captures are empty.

    Like the console log, a pcap written by QEMU under ``qemu:///system`` is root-owned, so a
    non-root worker may hit the ADR-0223 readback wall — categorized with the operator remedy.
    """
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""
    except PermissionError as err:
        raise CategorizedError(
            "failed to read captured pcap",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "operation": "read_pcap",
                "path": str(path),
                "error": type(err).__name__,
                "remediation": WORKER_READABILITY_REMEDIATION,
            },
        ) from err
    except OSError as err:
        raise CategorizedError(
            "failed to read captured pcap",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"operation": "read_pcap", "path": str(path), "error": type(err).__name__},
        ) from err


def read_boot_log(path: Path) -> tuple[str, bytes]:
    """Read a console log and the nonce of the boot that wrote it (``""`` if it has none).

    A start empties the log, then changes the nonce, then runs the guest. So text read between two
    equal nonces is of that boot. If the guest was started in between, both are read again.
    """
    while True:
        boot = _read_boot_nonce(path)
        text = read_console_log(path)
        if _read_boot_nonce(path) == boot:
            return boot, text


def read_console_log(path: Path) -> bytes:
    """Read a System console log whole; absent logs are treated as empty.

    The local serial ``<log>`` is rendered ``append="on"`` and the worker truncates it through
    its identity-checked prepare before every domain start (ADR-0576): the file holds only the
    current boot, on a worker-owned inode the shared session daemon appends to instead of
    recreating. The whole file is therefore this Run's boot window, with no cross-boot slicing
    offset (ADR-0241's local byte offset was superseded — its stale prior-boot size dropped this
    boot's early-boot head off a truncated log, #836).
    """
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""
    except PermissionError as err:
        # A non-root worker under qemu:///system cannot read virtlogd's root:0600 console log
        # (ADR-0223). This never heals on retry — it is a host config problem, not transient
        # infrastructure — so categorize it as such and name the operator fix.
        raise CategorizedError(
            "failed to read console log",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "operation": "read_console_log",
                "path": str(path),
                "error": type(err).__name__,
                "remediation": WORKER_READABILITY_REMEDIATION,
            },
        ) from err
    except OSError as err:
        raise CategorizedError(
            "failed to read console log",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={
                "operation": "read_console_log",
                "path": str(path),
                "error": type(err).__name__,
            },
        ) from err
