"""Resource domain vocabulary."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import Field

from kdive.domain._records import DomainModel
from kdive.domain.capacity.state import ResourceStatus
from kdive.domain.catalog.ownership import ManagedBy
from kdive.domain.catalog.resource_capabilities import ResourceCapabilities


class ResourceKind(StrEnum):
    """The provider resource kinds."""

    LOCAL_LIBVIRT = "local-libvirt"
    FAULT_INJECT = "fault-inject"
    REMOTE_LIBVIRT = "remote-libvirt"
    BYO_HOST = "byo-host"


class LeakedDomain(StrEnum):
    """What KDIVE knows about a leaked domain; only an inspected one lets its host take new work."""

    REMOVING = "removing"
    UNINSPECTED = "uninspected"
    INSPECTED = "inspected"


class HostBlock(StrEnum):
    """Why a host takes no new work because of its KDIVE host ID (ADR-0903)."""

    NOT_READ = "not_read"
    MISSING = "missing"
    CHANGED = "changed"
    DUPLICATE = "duplicate"


class Resource(DomainModel):
    """A registered provider resource host."""

    kind: ResourceKind
    capabilities: dict[str, Any] = Field(default_factory=dict)
    pool: str
    cost_class: str
    status: ResourceStatus
    host_uri: str
    cordoned: bool = False
    managed_by: ManagedBy = ManagedBy.RUNTIME
    name: str | None = None
    owner_project: str | None = None
    affinity_allowlist: list[str] = Field(default_factory=list)
    lease_expires_at: datetime | None = None
    leaked_domains: dict[str, LeakedDomain] = Field(default_factory=dict)
    host_id: UUID | None = None
    accepted_host_id: UUID | None = None
    host_block: HostBlock | None = HostBlock.NOT_READ

    @property
    def capability_view(self) -> ResourceCapabilities:
        return ResourceCapabilities.from_mapping(self.capabilities)

    @property
    def closed_by(self) -> HostBlock | None:
        """Why the host is closed; ``None`` if it is open.

        KDIVE cannot ask a ``byo-host`` for an ID, so that kind is the only one that is never
        closed (ADR-0903).
        """
        return None if self.kind is ResourceKind.BYO_HOST else self.host_block

    @property
    def lost_its_machine(self) -> bool:
        """Whether the address may no longer lead to the machine that the row was accepted with."""
        closed = self.closed_by in (HostBlock.MISSING, HostBlock.CHANGED)
        return closed and self.accepted_host_id is not None

    @property
    def machine(self) -> UUID:
        """What stands for the physical host: the accepted ID, or the row itself without one."""
        return self.accepted_host_id or self.id

    @property
    def blocking_domains(self) -> dict[str, LeakedDomain]:
        """The leaked domains that keep new work off this host (#3941)."""
        return {
            name: state
            for name, state in self.leaked_domains.items()
            if state is not LeakedDomain.INSPECTED
        }


__all__ = ["HostBlock", "LeakedDomain", "ManagedBy", "Resource", "ResourceKind"]
