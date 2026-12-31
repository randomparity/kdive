"""The fake's record of the work it accepted, separate from the worker that asked for it (#3987)."""

from __future__ import annotations

import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID, uuid4

from kdive.artifacts.storage import (
    ConditionalArtifactWriteRequest,
    ConditionalCreateConflict,
    StoredArtifact,
)
from kdive.artifacts.vmcore_retention import capture_metadata, require_capture_write
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.fault_inject._common import StorePort
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.ports.debug import DebuggerStalled
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE

# "start" reboots into the installed kernel, and "ready" waits until the guest is ready. "debug"
# is a debugger call, which changes nothing here, because the fake's debugger has no state.
# "shut_down" is "power_off" for a guest that must be on. "write" adds to the console log, which is
# all that a SysRq does here. What a "crash" does depends on the script of the boot. "write_raw" and
# "write_redacted" store a core that was read when the call began, so they go on after the guest is
# gone, as an upload does.
# A cycle has two steps, because a real guest can shut down and not come back. The power-off and the
# power-on of a boot are one step, "start": a boot that is cut off between them is not modelled.
type Step = Literal[
    "create",
    "destroy",
    "stage",
    "install",
    "start",
    "ready",
    "debug",
    "power_on",
    "power_off",
    "shut_down",
    "reset",
    "write",
    "crash",
    "write_raw",
    "write_redacted",
]

_NEEDS_POWER: frozenset[Step] = frozenset({"shut_down", "reset", "write", "crash"})

_POLL_S = 0.01
_DELAY_LIMIT_S = 60.0


@dataclass(frozen=True, slots=True)
class CoreUpload:
    """What a capture read from its guest, and where it goes."""

    execution_id: UUID
    raw_key: str
    redacted_key: str
    data: bytes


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
    core: CoreUpload | None = None  # what a capture stores; None if there is no core
    stored: tuple[StoredArtifact, ...] = ()
    dump: bool = False  # the capture's dump file is on the host
    conflict: bool = False  # another object was at the destination
    unclear: bool = False  # the store failed, and the object may be there or not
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
    alive. With ``stalls``, a debugger call is accepted and gdb then stops answering, so the call
    fails while its work still runs. To finish work after its worker process has died, share
    ``accepted`` and the inventory's domains and guests between processes, for example as
    ``multiprocessing`` manager dicts. Whoever finishes a capture writes its objects, so each
    instance that does so needs a ``store``.
    """

    def __init__(
        self,
        inventory: FaultInjectInventory,
        *,
        accepted: MutableMapping[UUID, AcceptedWork] | None = None,
        delayed: bool = False,
        stalls: bool = False,
        store: StorePort = UNCONFIGURED_OBJECT_STORE,
    ) -> None:
        self._inventory = inventory
        # Never dropped: up to about 1.5 KB a call, so 1,000 calls a day add under 2 MB.
        self._accepted = accepted if accepted is not None else {}
        self._delayed = delayed
        self._stalls = stalls
        self._store = store

    @property
    def inventory(self) -> FaultInjectInventory:
        return self._inventory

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
        core: CoreUpload | None = None,
        dump: bool = False,
        failure: ErrorCategory = ErrorCategory.INFRASTRUCTURE_FAILURE,
    ) -> AcceptedWork:
        """Accept a call and return once it has finished; raise if it did not complete."""
        key = uuid4()
        self._accepted[key] = AcceptedWork(
            change,
            system_id,
            domain_name,
            steps,
            host,
            kernel,
            text,
            core,
            dump=dump and core is not None,
            failure=failure,
        )
        if not self._delayed:
            self._end(key, len(steps))
        deadline = time.monotonic() + _DELAY_LIMIT_S
        while (work := self._accepted[key]).found is None and not work.unclear:
            if time.monotonic() > deadline:
                raise TimeoutError(f"nobody finished delayed fault-inject {change.operation}")
            time.sleep(_POLL_S)
        if work.conflict:
            require_capture_write(ConditionalCreateConflict(work.domain_name))
        if work.found is not WorkFound.COMPLETED:
            raise CategorizedError(
                f"fault-inject {change.operation} ended early on {domain_name!r}: "
                f"{work.found.value if work.found else 'unclear'}",
                category=work.failure,
            )
        return work

    def executions(self) -> list[UUID]:
        """Answer ``CaptureSpoolPort``: the captures whose dump file is still there."""
        works = list(self._accepted.values())
        return [work.core.execution_id for work in works if work.dump and work.core is not None]

    def remove(self, execution_id: UUID) -> None:
        for key, work in list(self._accepted.items()):
            if work.core is not None and work.core.execution_id == execution_id:
                self._accepted[key] = replace(work, dump=False)

    def make_recorded[T](
        self, change: RecordedChange, target: ChangeTarget, call: Callable[[], T]
    ) -> T:
        """Accept a debugger call, and make it once the work has finished."""
        if self._stalls:
            self._accepted[uuid4()] = AcceptedWork(
                change, target.system_id, target.domain_name, ("debug",)
            )
            raise DebuggerStalled(
                CategorizedError(
                    "gdb did not answer", category=ErrorCategory.INFRASTRUCTURE_FAILURE
                ),
                reached_guest=True,
                end_gdb=lambda: True,
            )
        self.run(change, target.system_id, target.domain_name, ("debug",))
        return call()

    def finish(
        self, change: RecordedChange, *, steps: int | None = None, lost: bool = False
    ) -> None:
        """End running work after its first ``steps`` steps, or after all; only one caller may.

        If the result is ``lost``, the provider knows only that the work has ended.
        """
        running = [
            (key, work)
            for key, work in list(self._accepted.items())
            if work.change == change and work.found is None and not work.unclear
        ]
        if not running:
            raise LookupError(f"no running fault-inject work for {change}")
        for key, work in running:
            self._end(key, len(work.steps) if steps is None else steps)
            if lost:
                self._accepted[key] = replace(self._accepted[key], found=WorkFound.UNKNOWN)

    def _end(self, key: UUID, count: int) -> None:
        work = self._accepted[key]
        if not 0 <= count <= len(work.steps):
            raise ValueError(f"{work.change.operation} has {len(work.steps)} steps, not {count}")
        done, failure = 0, work.failure
        for step in work.steps[:count]:
            if step in ("write_raw", "write_redacted"):
                work = self._store_core(key, work, step)
                if work.core is None or work.conflict:
                    break
                done += 1
                continue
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

    def _store_core(self, key: UUID, work: AcceptedWork, step: Step) -> AcceptedWork:
        if (core := work.core) is None:
            return work
        raw = step == "write_raw"
        request = ConditionalArtifactWriteRequest(
            key=core.raw_key if raw else core.redacted_key,
            data=core.data,
            metadata=capture_metadata(core.execution_id),
            sensitivity=Sensitivity.SENSITIVE if raw else Sensitivity.REDACTED,
            retention_class="vmcore",
        )
        try:
            result = self._store.create_if_absent(request)
        except Exception:
            # The object may have landed, so nobody may say what this work left.
            self._accepted[key] = replace(
                work, unclear=True, failure=ErrorCategory.INFRASTRUCTURE_FAILURE
            )
            raise
        if isinstance(result, ConditionalCreateConflict):
            return replace(work, conflict=True)
        return replace(work, stored=(*work.stored, result))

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
        if any(work.unclear for work in works):
            return WorkAnswer(WorkState.UNKNOWN)
        results = {work.found for work in works}
        if None in results:
            return WorkAnswer(WorkState.RUNNING)
        # One claim may make the same call twice; differing results cannot be told apart.
        if len(results) != 1:
            return WorkAnswer(WorkState.UNKNOWN)
        return WorkAnswer(WorkState.FINISHED, results.pop())
