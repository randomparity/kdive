"""The fake records a capture as work, and each core belongs to one guest and one crash (#3943)."""

from __future__ import annotations

from base64 import b64encode
from collections.abc import Callable, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from hashlib import sha256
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
from kdive.providers.fault_inject.guest import BootScript, FakeGuest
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
            request.key,
            "etag",
            request.sensitivity,
            request.retention_class,
            "v1",
            request.digest(),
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
        self.change = RecordedChange(claim.identity, claim.claim_number, "capture_vmcore")
        self.runtime: ProviderRuntime = build_runtime(
            inventory=self.inventory, work=self.work, store=self.store, invocation=claim
        )

    def capture(self, method: CaptureMethod = _KDUMP, execution: UUID | None = None) -> bytes:
        """Capture and return the bytes of the raw core."""
        output = self.call(method, execution)
        assert self.store.objects[output.redacted.key] == self.store.objects[output.raw.key]
        assert output.raw_size_bytes == len(self.store.objects[output.raw.key])
        for stored in (output.raw, output.redacted):
            digest = sha256(self.store.objects[stored.key]).digest()
            assert stored.sha256_b64 == b64encode(digest).decode()
        return self.store.objects[output.raw.key]

    def call(self, method: CaptureMethod = _KDUMP, execution: UUID | None = None) -> CaptureOutput:
        return self.runtime.retriever.capture(
            _SYSTEM, _RUN, method, execution_id=execution or uuid4()
        )

    def crash(self) -> bytes:
        """Crash the guest and return the core of that crash."""
        boot = self.inventory.guest(_NAME).generation
        self.runtime.controller.force_crash(_NAME)
        return fake_core(_SYSTEM, boot, self.inventory.guest(_NAME).crashes)

    def running(self) -> bytes:
        """Return the core of the guest as it runs now."""
        return fake_core(_SYSTEM, self.inventory.guest(_NAME).generation)

    def answer(self) -> WorkAnswer:
        return self.runtime.check_work(self.change, _TARGET)


def test_a_capture_is_reported_as_finished_work() -> None:
    lab = _Lab()
    lab.capture()
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, WorkFound.COMPLETED)


def test_kdump_leaves_the_core_of_the_crash_and_host_dump_reads_the_guest_as_it_is() -> None:
    lab = _Lab()
    crashed = lab.crash()
    assert lab.capture(_HOST_DUMP) == crashed
    lab.inventory.restart(_NAME)

    assert lab.capture(_KDUMP) == crashed
    assert lab.capture(_HOST_DUMP) == lab.running()


def test_a_guest_that_a_crash_turned_off_keeps_its_kdump_core() -> None:
    lab = _Lab()
    _crash_and_turn_off(lab)
    guest = lab.inventory.guest(_NAME)
    assert lab.capture(_KDUMP) == fake_core(_SYSTEM, guest.generation, 1)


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
    new = lab.running()
    cores.append(lab.capture())
    third = lab.crash()
    cores.append(lab.capture())

    assert cores == [first, second, new, third]
    assert len(set(cores)) == 4
    assert fake_core(_SYSTEM, 1, 1) != fake_core(uuid4(), 1, 1)
    # A provision of a live domain also makes a new guest, without a teardown first.
    lab.inventory.record(_SYSTEM, _NAME)
    assert lab.capture() == lab.running()


def _turn_off(lab: _Lab) -> None:
    lab.runtime.controller.power(_NAME, PowerAction.OFF)


def _crash_and_turn_off(lab: _Lab) -> None:
    lab.inventory.script_boot(_NAME, BootScript(crash="turns_off"))
    lab.inventory.restart(_NAME)
    lab.crash()


def _tear_down(lab: _Lab) -> None:
    lab.inventory.forget(_NAME)


@pytest.mark.parametrize(
    ("method", "before"),
    [
        (_KDUMP, _tear_down),
        (_HOST_DUMP, _tear_down),
        (_HOST_DUMP, _turn_off),
        (_HOST_DUMP, _crash_and_turn_off),
    ],
)
def test_a_guest_that_is_gone_or_off_leaves_no_core(
    method: CaptureMethod, before: Callable[[_Lab], None]
) -> None:
    lab = _Lab()
    before(lab)

    with pytest.raises(CategorizedError) as refused:
        lab.call(method)

    assert refused.value.category is ErrorCategory.READINESS_FAILURE
    assert lab.store.objects == {}
    assert lab.answer() == WorkAnswer(WorkState.FINISHED, WorkFound.NOTHING)


@pytest.mark.parametrize("crashed", [False, True])
@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("steps", [0, 1, 2])
def test_an_upload_goes_on_after_its_guest_is_gone(
    steps: int, replaced: bool, crashed: bool
) -> None:
    """The core was read when the call began; what lands later is still that core."""
    lab = _Lab(delayed=True)
    core = lab.running()
    if crashed:
        lab.inventory.change_guest(_NAME, FakeGuest.crashed)
        core = fake_core(_SYSTEM, lab.inventory.guest(_NAME).generation, 1)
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
            assert lab.running() != core

        lab.work.finish(lab.change, steps=steps)

        failure = call.exception(timeout=10)
    assert (failure is None) is (steps == 2)
    if failure is not None:
        assert isinstance(failure, CategorizedError)
        assert failure.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert lab.store.objects == dict.fromkeys(keys[:steps], core)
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
