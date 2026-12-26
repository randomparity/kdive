"""The KDIVE host ID: the UUID of a libvirt storage pool that only serves as a label (ADR-0903).

``scripts/operations/host-id.sh`` computes the same ID and defines the pool.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from pathlib import Path
from typing import Protocol
from uuid import UUID

import libvirt

from kdive.providers.infra.reaping import HostIdProblem

_log = logging.getLogger(__name__)

HOST_ID_POOL = "kdive-host-id"
_APPLICATION_ID = UUID("f1679517-a706-409d-8845-8e51405bad5a")


class HostIdPool(Protocol):
    def UUIDString(self) -> str: ...  # noqa: N802 - libvirt binding name


class HostIdConn(Protocol):
    def storagePoolLookupByName(self, name: str) -> HostIdPool: ...  # noqa: N802 - binding name


def read_host_id(conn: HostIdConn, host: str) -> UUID | HostIdProblem:
    """Read the ID that this connection's host carries; only a clear "no such pool" is missing.

    ``host`` names the host in the log.
    """
    try:
        return UUID(conn.storagePoolLookupByName(HOST_ID_POOL).UUIDString())
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_POOL:
            return HostIdProblem.MISSING
        _log.info("could not read the KDIVE host ID of %s", host, exc_info=True)
        return HostIdProblem.UNREADABLE


def host_id_of(machine_id: UUID) -> UUID:
    """Derive the ID as ``systemd-id128 machine-id --app-specific`` does.

    The machine ID is the key, so it cannot be computed back.
    """
    digest = hmac.digest(machine_id.bytes, _APPLICATION_ID.bytes, hashlib.sha256)
    return UUID(bytes=digest[:16], version=4)


def host_id_of_this_machine(path: Path = Path("/etc/machine-id")) -> UUID | None:
    """The ID that this machine should carry, or ``None`` if it has no usable machine ID."""
    try:
        return host_id_of(UUID(path.read_text(encoding="ascii").strip()))
    except OSError, ValueError:
        return None
