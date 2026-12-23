"""Providers registered with the work-status contract suite (#3987).

A provider joins by adding a ``WorkBinding`` to ``BINDINGS``; the suite's assertions stay the same.
"""

from __future__ import annotations

import multiprocessing as mp
import signal
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol, cast
from uuid import uuid4

from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.ports.work_status import ChangeTarget, RecordedChange, WorkFound

_SPAWN = mp.get_context("spawn")


class WorkCase(Protocol):
    """One change that replaces a System's guest, and control over how the provider runs it."""

    runtime: ProviderRuntime
    change: RecordedChange
    target: ChangeTarget

    def accept_then_kill_worker(self) -> None:
        """Have a worker make the call; return once it is accepted and the worker is dead."""
        ...

    def finish(self, found: WorkFound) -> None:
        """Let the accepted work end, leaving ``found`` on the target."""
        ...

    def give_name_to_another_system(self) -> None: ...

    def guests(self) -> object:
        """Return the provider's guests, read without using the port."""
        ...


@dataclass(frozen=True, slots=True)
class WorkBinding:
    name: str
    open: Callable[[], AbstractContextManager[WorkCase]]


def _fake_runtime(
    domains: Any, accepted: Any, invocation: ProviderInvocation
) -> tuple[ProviderRuntime, FaultInjectInventory, FaultInjectWork]:
    inventory = FaultInjectInventory()
    inventory._domains = domains
    work = FaultInjectWork(inventory, accepted=accepted, delayed=True)
    return build_runtime(inventory=inventory, work=work, invocation=invocation), inventory, work


def _fake_worker(domains: Any, accepted: Any, case: tuple[RecordedChange, ChangeTarget]) -> None:
    change, target = case
    template, _, _ = _fake_runtime(domains, accepted, ProviderInvocation.synchronous())
    runtime = template.for_resource("fake", invocation=change.invocation)
    runtime.provisioner.reprovision(target.system_id, cast(ProvisioningProfile, object()))


class _FakeCase:
    """Shared state lives in a manager process, so it outlasts the worker."""

    def __init__(self, domains: Any, accepted: Any) -> None:
        system = uuid4()
        self.target = ChangeTarget(system, domain_name(system))
        self.change = RecordedChange(ProviderInvocation(uuid4(), 1, "queued"), "reprovision")
        self._shared = (domains, accepted)
        self.runtime, self._inventory, self._work = _fake_runtime(
            domains, accepted, ProviderInvocation.synchronous()
        )
        self._inventory.record(system, self.target.domain_name)

    def accept_then_kill_worker(self) -> None:
        accepted = self._shared[1]
        worker = _SPAWN.Process(
            target=_fake_worker, args=(*self._shared, (self.change, self.target))
        )
        worker.start()
        try:
            while not accepted:
                assert worker.is_alive(), "the worker ended before its call was accepted"
                worker.join(0.01)
        finally:
            worker.kill()
            worker.join()
        assert worker.exitcode == -signal.SIGKILL, "the worker returned instead of being killed"

    def finish(self, found: WorkFound) -> None:
        steps = {WorkFound.NOTHING: 0, WorkFound.PARTIAL: 1, WorkFound.COMPLETED: 2}
        self._work.finish(self.change, steps=steps[found])

    def give_name_to_another_system(self) -> None:
        self._inventory.record(uuid4(), self.target.domain_name)

    def guests(self) -> object:
        return self._inventory.owned_domains()


@contextmanager
def _open_fake() -> Generator[WorkCase]:
    with _SPAWN.Manager() as manager:
        yield _FakeCase(manager.dict(), manager.dict())


def other_target(target: ChangeTarget) -> ChangeTarget:
    return replace(target, system_id=uuid4())


BINDINGS = (WorkBinding("fault-inject", _open_fake),)
