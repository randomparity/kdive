"""Fault-inject Connect plane."""

from __future__ import annotations

import hashlib
from typing import cast

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.ports._common import config_error
from kdive.providers.ports.handles import (
    SystemHandle,
    TransportHandle,
)
from kdive.providers.ports.lifecycle import (
    DEBUG_TRANSPORT_KINDS,
    DebugTransportKind,
    TransportHandleData,
    TransportHandleKind,
)

_LOOPBACK_HOST = "127.0.0.1"


def synthetic_port(handle: str) -> int:
    """Derive a stable loopback port in 1024..65535 from a domain handle."""
    digest = hashlib.blake2b(handle.encode(), digest_size=2).digest()
    return 1024 + int.from_bytes(digest, "big") % (65535 - 1024 + 1)


class FaultInjectConnect:
    """Connector port: open and close a loopback debug transport.

    With an inventory, a guest that is off or whose current boot has no debugger refuses
    ``gdbstub``.
    """

    def __init__(self, inventory: FaultInjectInventory | None = None) -> None:
        self._inventory = inventory

    def open_transport(
        self,
        system: SystemHandle,
        kind: DebugTransportKind,
        *,
        ssh_forward_port: int | None = None,
    ) -> TransportHandle:
        if kind not in DEBUG_TRANSPORT_KINDS:
            raise config_error(f"unknown transport kind {kind!r}")
        self._require_owned(system)
        if kind == "gdbstub" and self._inventory is not None:
            guest = self._inventory.guest(str(system))
            if guest.power is None or not guest.booted.debugger:
                raise CategorizedError(
                    f"the gdbstub of {str(system)!r} does not answer",
                    category=ErrorCategory.DEBUG_ATTACH_FAILURE,
                )
        handle_kind = cast(TransportHandleKind, kind)
        endpoint = TransportHandleData(handle_kind, _LOOPBACK_HOST, synthetic_port(str(system)))
        return TransportHandle(endpoint.encode())

    def close_transport(self, handle: TransportHandle) -> None:
        TransportHandleData.decode(handle)

    def recorded_ssh_endpoint(
        self, system: SystemHandle, *, ssh_forward_port: int | None = None
    ) -> tuple[str, int] | None:
        """Fault-inject discloses no SSH endpoint (ADR-0271)."""
        self._require_owned(system)
        return None

    def _require_owned(self, system: SystemHandle) -> None:
        if self._inventory is not None:
            self._inventory.require_owned(str(system))
