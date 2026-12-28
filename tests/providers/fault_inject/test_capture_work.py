"""The fake records a capture as work, and each core belongs to one guest and one crash (#3943)."""

from __future__ import annotations

from collections.abc import MutableMapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    ConditionalArtifactWriteRequest,
    ConditionalCreateConflict,
    ConditionalCreateResult,
    StoredArtifact,
)
from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject import work as work_module
from kdive.providers.fault_inject._common import TENANT, fake_core
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import AcceptedWork, FaultInjectWork
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

_SYSTEM, _RUN = uuid4(), uuid4()
_NAME = domain_name(_SYSTEM)
_TARGET = ChangeTarget(_SYSTEM, _NAME)
_KDUMP, _HOST_DUMP = CaptureMethod.KDUMP, CaptureMethod.HOST_DUMP


@dataclass
class _Store:
    """A store whose keys can be written once; ``fail_after`` loses the reply of a later write."""

    objects: dict[str, bytes] = field(default_factory=dict)
    fail_after: int | None = None

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        raise AssertionError(f"unconditional write of {request.key()}")

    def create_if_absent(self, request: ConditionalArtifactWriteRequest) -> ConditionalCreateResult:
        if request.key in self.objects:
            return ConditionalCreateConflict(request.key)
        assert isinstance(request.data, bytes)
        self.objects[request.key] = request.data
        if self.fail_after is not None and len(self.objects) > self.fail_after:
            raise CategorizedError("reply lost", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
        return StoredArtifact(
            request.key, "etag", request.sensitivity, request.retention_class, "v1"
        )


class _Lab:
    """One guest, and a runtime whose calls block until the test ends them if ``delayed``."""

    def __init__(self, *, delayed: bool = False) -> None:
        self.store: Any = _Store()
        self.inventory = FaultInjectInventory()
        self.inventory.record(_SYSTEM, _NAME)
        self.accepted: MutableMapping[UUID, AcceptedWork] = {}
        self.work = FaultInjectWork(
            self.inventory, accepted=self.accepted, delayed=delayed, store=self.store
        )
        claim = ProviderInvocation(uuid4(), attempt=1, claim_number=2, origin="queued")
        self.change = RecordedChange(claim.identity, claim.claim_number, "capture")
        self.runtime: ProviderRuntime = build_runtime(
            inventory=self.inventory, work=self.work, store=self.store, invocation=claim
        )

    def capture(self, method: CaptureMethod = _KDUMP, execution: UUID | None = None) -> bytes:
        """Capture and return the bytes of the raw core."""
        output = self.call(method, execution)
        assert self.store.objects[output.redacted.key] == self.store.objects[output.raw.key]
        assert output.raw_size_bytes == len(self.store.objects[output.raw.key])
        return self.store.objects[output.raw.key]

    def call(self, method: CaptureMethod = _KDUMP, execution: UUID | None = None) -> CaptureOutput:
        return self.runtime.retriever.capture(
            _SYSTEM, _RUN, method, execution_id=execution or uuid4()
        )

    def crash(self) -> int:
        self.runtime.controller.force_crash(_NAME)
        return self.inventory.guest(_NAME).crashes

    def answer(self) -> WorkAnswer:
        return self.runtime.check_work(self.change, _TARGET)


def test_a_capture_is_reported_as_finished_work() -> None:
    lab = _Lab()
    lab.capture()
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, WorkFound.COMPLETED)


def test_kdump_leaves_the_core_of_the_crash_and_host_dump_reads_the_guest_as_it_is() -> None:
    lab = _Lab()
    crashed = lab.crash()
    assert lab.capture(_HOST_DUMP) == fake_core(_SYSTEM, crashed)
    lab.inventory.restart(_NAME)

    assert lab.capture(_KDUMP) == fake_core(_SYSTEM, crashed)
    assert lab.capture(_HOST_DUMP) == fake_core(_SYSTEM, None)


def test_a_second_crash_and_another_guest_have_other_cores() -> None:
    lab = _Lab()
    first = lab.crash()
    cores = [lab.capture()]
    lab.runtime.controller.power(_NAME, PowerAction.RESET)
    second = lab.crash()
    cores.append(lab.capture())
    # A new guest of the same System starts without the crash of the old one.
    lab.inventory.forget(_NAME)
    lab.inventory.record(_SYSTEM, _NAME)
    cores.append(lab.capture())
    third = lab.crash()
    cores.append(lab.capture())

    assert first < second < third
    assert cores == [fake_core(_SYSTEM, crash) for crash in (first, second, None, third)]
    assert len({*cores, fake_core(uuid4(), first)}) == 5


def test_a_guest_that_is_gone_leaves_no_core() -> None:
    lab = _Lab()
    lab.inventory.forget(_NAME)

    with pytest.raises(CategorizedError) as refused:
        lab.call()

    assert refused.value.category is ErrorCategory.READINESS_FAILURE
    assert lab.store.objects == {}
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, WorkFound.NOTHING)


@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("steps", [0, 1, 2])
def test_an_upload_goes_on_after_its_guest_is_gone(steps: int, replaced: bool) -> None:
    """The core was read when the call began; what lands later is still that core."""
    lab = _Lab(delayed=True)
    lab.inventory.change_guest(_NAME, FakeGuest.crashed)
    execution = uuid4()
    keys = vmcore_keys(TENANT, _RUN, _KDUMP, execution)
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(lab.call, _KDUMP, execution)
        while not lab.accepted:
            assert not call.done()
        assert lab.answer() == WorkAnswer(WorkState.RUNNING)
        assert lab.store.objects == {}
        lab.inventory.forget(_NAME)
        if replaced:
            lab.inventory.record(_SYSTEM, _NAME)

        lab.work.finish(lab.change, steps=steps)

        assert (call.exception(timeout=10) is None) is (steps == 2)
    assert lab.store.objects == dict.fromkeys(keys[:steps], fake_core(_SYSTEM, 1))
    found = (WorkFound.NOTHING, WorkFound.PARTIAL, WorkFound.COMPLETED)[steps]
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, found)


def test_a_caller_that_lost_the_reply_leaves_the_upload_running() -> None:
    lab = _Lab(delayed=True)

    with patch.object(work_module, "_DELAY_LIMIT_S", 0.05), pytest.raises(TimeoutError):
        lab.call()

    assert lab.answer() == WorkAnswer(WorkState.RUNNING)
    lab.work.finish(lab.change)
    assert len(lab.store.objects) == 2
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, WorkFound.COMPLETED)


def test_a_waiting_caller_learns_of_a_store_failure() -> None:
    lab = _Lab(delayed=True)
    lab.store.fail_after = 0
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(lab.call)
        while not lab.accepted:
            assert not call.done()
        with pytest.raises(CategorizedError, match="reply lost"):
            lab.work.finish(lab.change)
        failure = call.exception(timeout=10)
    assert isinstance(failure, CategorizedError)
    assert failure.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert lab.answer() == WorkAnswer(WorkState.UNKNOWN)
    with pytest.raises(LookupError):
        lab.work.finish(lab.change)


@pytest.mark.parametrize("occupied", [0, 1])
def test_a_late_upload_cannot_pass_a_tombstone(occupied: int) -> None:
    lab = _Lab()
    execution = uuid4()
    keys = vmcore_keys(TENANT, _RUN, _KDUMP, execution)
    lab.store.objects[keys[occupied]] = b""

    with pytest.raises(CategorizedError) as refused:
        lab.call(_KDUMP, execution)

    assert refused.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert refused.value.details["reason"] == "vmcore_destination_conflict"
    assert lab.store.objects[keys[occupied]] == b""
    found = WorkFound.PARTIAL if occupied else WorkFound.NOTHING
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, found)


@pytest.mark.parametrize("written", [1, 2])
def test_a_lost_reply_of_the_store_is_not_reported_as_an_end(written: int) -> None:
    """The object is there, but the caller of the store was told that the write failed."""
    lab = _Lab()
    lab.store.fail_after = written - 1

    with pytest.raises(CategorizedError, match="reply lost"):
        lab.call()

    assert len(lab.store.objects) == written
    assert lab.answer() == WorkAnswer(WorkState.UNKNOWN)
