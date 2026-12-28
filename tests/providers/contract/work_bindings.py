"""Providers registered with the work-status contract suite (#3987).

A provider joins by adding a ``WorkBinding`` to ``BINDINGS``; the suite's assertions stay the same.
"""

from __future__ import annotations

import multiprocessing as mp
import signal
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol
from uuid import UUID, uuid4

from kdive.domain.operations.jobs import PowerAction
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.infra.reaping import OwnedDomain
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.ports.work_status import ChangeTarget, RecordedChange, WorkFound

_SPAWN = mp.get_context("spawn")


class WorkCase(Protocol):
    """One change to a System's guest, and control over how the provider runs it."""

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

    def left(self, found: WorkFound) -> object:
        """Return what ``guests`` must be once the work has ended with ``found``."""
        ...


@dataclass(frozen=True, slots=True)
class WorkBinding:
    name: str
    open: Callable[[], AbstractContextManager[WorkCase]]


@dataclass(frozen=True, slots=True)
class _Shared:
    """State in a manager process, so that it outlasts the worker."""

    domains: Any
    guests: Any
    accepted: Any


def _fake_runtime(
    shared: _Shared, invocation: ProviderInvocation
) -> tuple[ProviderRuntime, FaultInjectInventory, FaultInjectWork]:
    inventory = FaultInjectInventory()
    inventory._domains, inventory._guests = shared.domains, shared.guests
    work = FaultInjectWork(inventory, accepted=shared.accepted, delayed=True)
    return build_runtime(inventory=inventory, work=work, invocation=invocation), inventory, work


def _kernel(target: ChangeTarget) -> InstallRequest:
    return InstallRequest(target.system_id, UUID(int=1), "kernel", "quiet")


def _fake_worker(shared: _Shared, change: RecordedChange, target: ChangeTarget) -> None:
    claim = ProviderInvocation(change.call_id, 1, change.claim_number, "queued")
    runtime, _, work = _fake_runtime(shared, claim)
    match change.operation:
        case "install":
            runtime.installer.install(_kernel(target))
        case "boot":
            runtime.booter.boot(target.system_id)
        case "power_cycle":
            runtime.controller.power(target.domain_name, PowerAction.CYCLE)
        case _:
            # Two steps, because the fake's own provision has one and cannot end part way.
            work.run(change, target.system_id, target.domain_name, ("destroy", "create"))


class _FakeCase:
    def __init__(self, shared: _Shared, operation: str) -> None:
        system = uuid4()
        self.target = ChangeTarget(system, domain_name(system))
        self.change = RecordedChange(uuid4(), 2, operation)
        self._shared = shared
        self.runtime, self._inventory, self._work = _fake_runtime(
            shared, ProviderInvocation.synchronous()
        )
        self._inventory.record(system, self.target.domain_name)
        if operation == "boot":
            self._inventory.change_guest(
                self.target.domain_name, lambda new: replace(new, installed=_kernel(self.target))
            )
        self._before = self._inventory.guest(self.target.domain_name)

    def accept_then_kill_worker(self) -> None:
        worker = _SPAWN.Process(target=_fake_worker, args=(self._shared, self.change, self.target))
        worker.start()
        try:
            while not self._shared.accepted:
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
        return self._inventory.owned_domains(), self._inventory.guest(self.target.domain_name)

    def left(self, found: WorkFound) -> object:
        owned, guest = [OwnedDomain(self.target.domain_name, self.target.system_id)], self._before
        kernel, new = _kernel(self.target), guest.generation + 1
        match self.change.operation, found:
            case _, WorkFound.NOTHING:
                pass
            case "install", WorkFound.PARTIAL:
                guest = replace(guest, staged=kernel)
            case "install", _:
                guest = replace(guest, staged=kernel, installed=kernel)
            case "power_cycle", WorkFound.PARTIAL:
                guest = replace(guest, power=None)
            case ("boot" | "power_cycle") as operation, _:
                guest = replace(
                    guest,
                    running=kernel if operation == "boot" else None,
                    generation=new,
                    power=new,
                    logs=((new, guest.script.console),),
                )
            case _, WorkFound.PARTIAL:
                owned, guest = [], replace(guest, power=None, gone=True)
            case _:
                guest = replace(guest, generation=new, power=new)
        return owned, guest


def _fake(operation: str) -> WorkBinding:
    @contextmanager
    def opened() -> Generator[WorkCase]:
        with _SPAWN.Manager() as manager:
            yield _FakeCase(_Shared(manager.dict(), manager.dict(), manager.dict()), operation)

    return WorkBinding(f"fault-inject-{operation}", opened)


BINDINGS = tuple(_fake(operation) for operation in ("provision", "install", "boot", "power_cycle"))
