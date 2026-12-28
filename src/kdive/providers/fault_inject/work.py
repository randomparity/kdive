"""The fake's record of the work it accepted, separate from the worker that asked for it (#3987)."""

from __future__ import annotations

import time
from collections.abc import MutableMapping
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID, uuid4

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

# "start" reboots into the installed kernel, and "ready" waits until the guest is ready. "detach"
# changes nothing here yet, because the fake's debugger has no state. "shut_down" is "power_off"
# for a guest that must be on. "write" adds to the console log, which is all that a SysRq
# does here. What a "crash" does depends on the script of the boot.
# A cycle has two steps, because a real guest can shut down and not come back. The power-off and the
# power-on of a boot are one step, "start": a boot that is cut off between them is not modelled.
type Step = Literal[
    "create",
    "destroy",
    "stage",
    "install",
    "start",
    "ready",
    "detach",
    "power_on",
    "power_off",
    "shut_down",
    "reset",
    "write",
    "crash",
]

_NEEDS_POWER: frozenset[Step] = frozenset({"shut_down", "reset", "write", "crash"})

_POLL_S = 0.01
_DELAY_LIMIT_S = 60.0


@dataclass(frozen=True, slots=True)
class AcceptedWork:
    """One accepted call; ``found`` stays ``None`` while it can still change the target."""

    change: RecordedChange
    system_id: UUID | None
    domain_name: str
    steps: tuple[Step, ...]
    host: str | None = None
    kernel: InstallRequest | None = None  # what "stage" stages
    text: bytes = b""  # what "write" writes
    found: WorkFound | None = None
    # What the caller gets when the work did not complete.
    failure: ErrorCategory = ErrorCategory.INFRASTRUCTURE_FAILURE

    def targets(self, target: ChangeTarget) -> bool:
        # Teardown is called by name, so when the domain is already gone only the name can be
        # checked, not the System.
        return self.domain_name == target.domain_name and self.system_id in (
            None,
            target.system_id,
        )


class FaultInjectWork:
    """Apply accepted work to the inventory and answer ``WorkStatusPort`` about it.

    Work normally finishes inside the call. With ``delayed``, the call blocks for up to a minute
    until someone else calls :meth:`finish`, as libvirt runs a request whether or not its sender is
    alive. To finish work after its worker process has died, share ``accepted`` and the inventory's
    domains and guests between processes, for example as ``multiprocessing`` manager dicts.
    """

    def __init__(
        self,
        inventory: FaultInjectInventory,
        *,
        accepted: MutableMapping[UUID, AcceptedWork] | None = None,
        delayed: bool = False,
    ) -> None:
        self._inventory = inventory
        # Never dropped: up to about 850 bytes a call, so 1,000 calls a day add under 1 MB.
        self._accepted = accepted if accepted is not None else {}
        self._delayed = delayed

    def run(
        self,
        change: RecordedChange,
        system_id: UUID | None,
        domain_name: str,
        steps: tuple[Step, ...],
        host: str | None = None,
        kernel: InstallRequest | None = None,
        *,
        text: bytes = b"",
        failure: ErrorCategory = ErrorCategory.INFRASTRUCTURE_FAILURE,
    ) -> None:
        """Accept a call and return once it has finished; raise if it did not complete."""
        key = uuid4()
        self._accepted[key] = AcceptedWork(
            change, system_id, domain_name, steps, host, kernel, text, failure=failure
        )
        if not self._delayed:
            self._end(key, len(steps))
        deadline = time.monotonic() + _DELAY_LIMIT_S
        while (work := self._accepted[key]).found is None:
            if time.monotonic() > deadline:
                raise TimeoutError(f"nobody finished delayed fault-inject {change.operation}")
            time.sleep(_POLL_S)
        if work.found is not WorkFound.COMPLETED:
            raise CategorizedError(
                f"fault-inject {change.operation} ended early on {domain_name!r}: "
                f"{work.found.value}",
                category=work.failure,
            )

    def finish(self, change: RecordedChange, *, steps: int | None = None) -> None:
        """End running work after its first ``steps`` steps, or after all of them."""
        running = [
            (key, work)
            for key, work in list(self._accepted.items())
            if work.change == change and work.found is None
        ]
        if not running:
            raise LookupError(f"no running fault-inject work for {change}")
        for key, work in running:
            self._end(key, len(work.steps) if steps is None else steps)

    def _end(self, key: UUID, count: int) -> None:
        work = self._accepted[key]
        if not 0 <= count <= len(work.steps):
            raise ValueError(f"{work.change.operation} has {len(work.steps)} steps, not {count}")
        done, failure = 0, work.failure
        for step in work.steps[:count]:
            guest = self._inventory.guest(work.domain_name)
            if guest.gone and step not in ("create", "destroy"):
                break
            if step == "ready" and not guest.booted.ready:
                failure = ErrorCategory.READINESS_FAILURE
                break
            if step in _NEEDS_POWER and guest.power is None:
                break
            self._apply(work, step)
            done += 1
        if done == len(work.steps):
            found = WorkFound.COMPLETED
        else:
            found = WorkFound.PARTIAL if done else WorkFound.NOTHING
        self._accepted[key] = replace(work, found=found, failure=failure)

    def _apply(self, work: AcceptedWork, step: Step) -> None:
        name = work.domain_name
        match step:
            case "destroy":
                self._inventory.forget(name)
            case "create" if work.system_id is not None:
                if work.host is not None:
                    self._inventory.place(name, work.host)
                self._inventory.record(work.system_id, name)
            case "stage":
                self._inventory.change_guest(name, lambda guest: replace(guest, staged=work.kernel))
            case "install":
                self._inventory.change_guest(
                    name, lambda guest: replace(guest, installed=guest.staged)
                )
            case "start":  # as the local provider does it: power off, then on
                self._inventory.change_guest(
                    name, lambda guest: replace(guest, power=None).started()
                )
            case "reset":
                self._inventory.restart(name)
            case "power_on":
                self._inventory.change_guest(name, FakeGuest.powered_on)
            case "power_off" | "shut_down":
                self._inventory.change_guest(name, lambda guest: replace(guest, power=None))
            case "write":
                self._inventory.change_guest(name, lambda guest: guest.wrote(work.text))
            case "crash":
                self._inventory.change_guest(name, FakeGuest.crashed)

    def check_work(self, change: RecordedChange, target: ChangeTarget) -> WorkAnswer:
        # Copy first: another thread may accept a call meanwhile.
        works = [work for work in list(self._accepted.values()) if work.change == change]
        owner = self._inventory.system_id_of(target.domain_name)
        if owner not in (None, target.system_id) or not all(w.targets(target) for w in works):
            return WorkAnswer(WorkState.WRONG_TARGET)
        results = {work.found for work in works}
        if None in results:
            return WorkAnswer(WorkState.RUNNING)
        # One claim may make the same call twice; differing results cannot be told apart.
        if len(results) != 1:
            return WorkAnswer(WorkState.UNKNOWN)
        return WorkAnswer(WorkState.FINISHED, results.pop())
