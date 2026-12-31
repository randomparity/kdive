"""Fault-inject Control plane."""

from __future__ import annotations

from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.domain.operations.sysrq import SYSRQ_HEADERS
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.work import FaultInjectWork, Step
from kdive.providers.ports.work_status import RecordedChange

# What the real providers raise when libvirt reports an error, also for a missing domain. The fake
# misses only a domain that was torn down in its own inventory.
_FAILURE = ErrorCategory.CONTROL_FAILURE

_POWER_STEPS: dict[PowerAction, tuple[Step, ...]] = {
    PowerAction.ON: ("power_on",),
    PowerAction.OFF: ("power_off",),
    PowerAction.CYCLE: ("shut_down", "power_on"),
    PowerAction.RESET: ("reset",),
}


class FaultInjectControl:
    """Record each call as work of its own operation: ``power_<action>`` or the method's name."""

    def __init__(
        self,
        inventory: FaultInjectInventory,
        work: FaultInjectWork,
        *,
        invocation: ProviderInvocation,
    ) -> None:
        self._inventory = inventory
        self._work = work
        self._invocation = invocation

    def power(self, domain_name: str, action: PowerAction) -> None:
        if action is PowerAction.RESUME:
            self._inventory.require_owned(domain_name)
            return  # a fake guest is never paused
        self._run(f"power_{action.value}", domain_name, _POWER_STEPS[action])

    def force_crash(self, domain_name: str) -> None:
        self._run("force_crash", domain_name, ("crash",))

    def diagnostic_sysrq(self, domain_name: str, trigger: str) -> None:
        text = b"sysrq: " + SYSRQ_HEADERS[trigger] + b"\n"
        self._run("diagnostic_sysrq", domain_name, ("write",), text)

    def _run(
        self, operation: str, domain_name: str, steps: tuple[Step, ...], text: bytes = b""
    ) -> None:
        self._inventory.require_owned(domain_name)
        change = RecordedChange(self._invocation.identity, self._invocation.claim_number, operation)
        system_id = self._inventory.system_id_of(domain_name)
        self._work.run(change, system_id, domain_name, steps, text=text, failure=_FAILURE)
