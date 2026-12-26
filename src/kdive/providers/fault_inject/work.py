"""The fake's record of the work it accepted, separate from the worker that asked for it (#3987)."""

from __future__ import annotations

import time
from collections.abc import MutableMapping
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID, uuid4

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

type Step = Literal["create", "destroy"]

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
    found: WorkFound | None = None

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
    domains between processes, for example as ``multiprocessing`` manager dicts.
    """

    def __init__(
        self,
        inventory: FaultInjectInventory,
        *,
        accepted: MutableMapping[UUID, AcceptedWork] | None = None,
        delayed: bool = False,
    ) -> None:
        self._inventory = inventory
        # Never dropped: about 620 bytes a call, so 1,000 calls a day add under 1 MB.
        self._accepted = accepted if accepted is not None else {}
        self._delayed = delayed

    def run(
        self,
        change: RecordedChange,
        system_id: UUID | None,
        domain_name: str,
        steps: tuple[Step, ...],
        host: str | None = None,
    ) -> None:
        """Accept a call and return once it has finished; raise if it did not complete."""
        key = uuid4()
        self._accepted[key] = AcceptedWork(change, system_id, domain_name, steps, host)
        if not self._delayed:
            self._end(key, len(steps))
        deadline = time.monotonic() + _DELAY_LIMIT_S
        while (found := self._accepted[key].found) is None:
            if time.monotonic() > deadline:
                raise TimeoutError(f"nobody finished delayed fault-inject {change.operation}")
            time.sleep(_POLL_S)
        if found is not WorkFound.COMPLETED:
            raise CategorizedError(
                f"fault-inject {change.operation} ended early on {domain_name!r}: {found.value}",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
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
        for step in work.steps[:count]:
            if step == "destroy":
                self._inventory.forget(work.domain_name)
            elif work.system_id is not None:
                if work.host is not None:
                    self._inventory.place(work.domain_name, work.host)
                self._inventory.record(work.system_id, work.domain_name)
        if count == len(work.steps):
            found = WorkFound.COMPLETED
        else:
            found = WorkFound.PARTIAL if count else WorkFound.NOTHING
        self._accepted[key] = replace(work, found=found)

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
