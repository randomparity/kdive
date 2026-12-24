"""Fault-inject Provisioning plane."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.ports.work_status import RecordedChange
from kdive.serialization import JsonValue


def domain_name(system_id: UUID) -> str:
    return f"fault-inject-{system_id}"


def fault_inject_system_handle(system_id: UUID, recorded_name: str | None) -> SystemHandle:
    return SystemHandle(recorded_name or domain_name(system_id))


class FaultInjectProvisioning:
    """Provisioner port: mint a synthetic domain and track it in the mock inventory."""

    def __init__(
        self,
        inventory: FaultInjectInventory,
        work: FaultInjectWork | None = None,
        *,
        invocation: ProviderInvocation | None = None,
    ) -> None:
        self._inventory = inventory
        self._work = work if work is not None else FaultInjectWork(inventory)
        self._invocation = invocation or ProviderInvocation.synchronous()

    def _change(self, operation: str) -> RecordedChange:
        return RecordedChange(self._invocation.identity, self._invocation.claim_number, operation)

    def provision(
        self,
        system_id: UUID,
        profile: ProvisioningProfile,
        *,
        overlay_customizers: tuple[Callable[[str], None], ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
    ) -> str:
        # No real overlay or guest exists for a synthetic domain (ADR-0289, #963; ADR-0291): the
        # customizers and bootstrap key accepted for Provisioner-call-site parity are never used,
        # and neither is the holding job (ADR-0522) — nothing here stages anything to fence.
        del profile, overlay_customizers, bootstrap_pubkey, job_id
        domain = domain_name(system_id)
        self._work.run(self._change("provision"), system_id, domain, ("create",))
        return domain

    def teardown(self, domain_name: str) -> None:
        system_id = self._inventory.system_id_of(domain_name)
        self._work.run(self._change("teardown"), system_id, domain_name, ("destroy",))

    def read_resolved_cpu(self, system_id: UUID) -> dict[str, JsonValue] | None:
        """A synthetic domain has no live CPU to read (ADR-0369)."""
        del system_id
        return None

    def reprovision(
        self,
        system_id: UUID,
        profile: ProvisioningProfile,
        *,
        overlay_customizers: tuple[Callable[[str], None], ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
    ) -> str:
        del profile, overlay_customizers, bootstrap_pubkey, job_id
        domain = domain_name(system_id)
        steps = ("destroy", "create")
        self._work.run(self._change("reprovision"), system_id, domain, steps)
        return domain
