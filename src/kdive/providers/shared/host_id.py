"""The KDIVE host ID: the UUID of a libvirt storage pool that only serves as a label (ADR-0903).

``scripts/operations/host-id.sh`` computes the ID and defines the pool. Only that script compares it
with the machine ID: this process may run in a container, whose machine ID is another one.
"""

from __future__ import annotations

import logging
from typing import Protocol
from uuid import UUID

import libvirt

from kdive.providers.infra.reaping import HostIdProblem

_log = logging.getLogger(__name__)

HOST_ID_POOL = "kdive-host-id"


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
