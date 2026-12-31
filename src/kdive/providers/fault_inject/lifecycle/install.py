"""Fault-inject Install and Boot planes."""

from __future__ import annotations

from uuid import UUID

from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork, Step
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.ports.work_status import RecordedChange


class FaultInjectInstall:
    def __init__(self, work: FaultInjectWork, *, invocation: ProviderInvocation) -> None:
        self._work = work
        self._invocation = invocation

    def install(self, request: InstallRequest) -> None:
        self._work.inventory.require_installable(domain_name(request.system_id))
        self._run("install", request.system_id, ("stage", "install"), request)

    def boot(self, system_id: UUID, *, accel: str | None = None) -> None:
        del accel
        self._work.inventory.require_owned(domain_name(system_id))
        self._run("boot", system_id, ("start", "ready"))

    def _run(
        self,
        operation: str,
        system_id: UUID,
        steps: tuple[Step, ...],
        kernel: InstallRequest | None = None,
    ) -> None:
        change = RecordedChange(self._invocation.identity, self._invocation.claim_number, operation)
        self._work.run(change, system_id, domain_name(system_id), steps, kernel=kernel)
