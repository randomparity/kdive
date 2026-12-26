"""A libvirt connection slice that answers a host-ID lookup (ADR-0903)."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

import libvirt

from tests.providers.remote_libvirt.conftest import libvirt_error


@dataclass
class FakePool:
    uuid: UUID

    def UUIDString(self) -> str:  # noqa: N802 - libvirt binding name
        return str(self.uuid)


@dataclass
class HostIdPools:
    """Answers with the pool of this ID, or raises this libvirt error code."""

    answer: UUID | int = libvirt.VIR_ERR_NO_STORAGE_POOL
    looked_up: list[str] = field(default_factory=list)

    def storagePoolLookupByName(self, name: str) -> FakePool:  # noqa: N802 - binding name
        self.looked_up.append(name)
        if isinstance(self.answer, UUID):
            return FakePool(self.answer)
        raise libvirt_error(self.answer)
