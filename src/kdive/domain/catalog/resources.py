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

    @property
    def capability_view(self) -> ResourceCapabilities:
        return ResourceCapabilities.from_mapping(self.capabilities)

    @property
    def blocking_domains(self) -> dict[str, LeakedDomain]:
        """The leaked domains that keep new work off this host (#3941)."""
        return {
            name: state
            for name, state in self.leaked_domains.items()
            if state is not LeakedDomain.INSPECTED
        }


__all__ = ["LeakedDomain", "ManagedBy", "Resource", "ResourceKind"]
