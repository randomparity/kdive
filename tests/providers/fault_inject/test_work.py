"""How the fake records its accepted work (#3987)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import cast
from uuid import uuid4

import pytest

from kdive.domain.errors import CategorizedError
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

_SYSTEM = uuid4()
_TARGET = ChangeTarget(_SYSTEM, domain_name(_SYSTEM))
_PROFILE = cast(ProvisioningProfile, object())
_COMPLETED = WorkAnswer(WorkState.FINISHED, WorkFound.COMPLETED)


def _claim() -> ProviderInvocation:
    return ProviderInvocation(uuid4(), attempt=1, claim_number=2, origin="queued")


def _change(claim: ProviderInvocation, operation: str) -> RecordedChange:
    return RecordedChange(claim.identity, claim.claim_number, operation)


def _call(runtime: ProviderRuntime, operation: str) -> None:
    if operation == "teardown":
        runtime.provisioner.teardown(_TARGET.domain_name)
    else:
        getattr(runtime.provisioner, operation)(_SYSTEM, _PROFILE)


@pytest.mark.parametrize("operation", ["provision", "reprovision", "teardown"])
def test_an_ordinary_call_has_finished_when_it_returns(operation: str) -> None:
    template = build_runtime(invocation=ProviderInvocation.synchronous())
    claim = _claim()

    _call(template.for_resource("fake", invocation=claim), operation)

    assert template.check_work(_change(claim, operation), _TARGET) == _COMPLETED


def test_a_fault_drawn_before_the_call_leaves_no_record() -> None:
    template = build_runtime(invocation=ProviderInvocation.synchronous())
    claim = _claim()
    runtime = template.for_resource("fake", {"fault_rate": {"provision": 1.0}}, invocation=claim)

    with pytest.raises(CategorizedError):
        _call(runtime, "provision")

    answer = template.check_work(_change(claim, "provision"), _TARGET)
    assert answer == WorkAnswer(WorkState.UNKNOWN)


def test_a_waiting_caller_learns_that_its_work_ended_early() -> None:
    inventory = FaultInjectInventory()
    accepted = {}
    work = FaultInjectWork(inventory, accepted=accepted, delayed=True)
    claim = _claim()
    runtime = build_runtime(inventory=inventory, work=work, invocation=claim)
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(_call, runtime, "provision")
        while not accepted:
            assert not call.done()
        work.finish(_change(claim, "provision"), steps=0)
        with pytest.raises(CategorizedError, match="ended early"):
            call.result(timeout=10)


def test_calls_sharing_one_identity_are_not_reported_finished_too_soon() -> None:
    inventory = FaultInjectInventory()
    accepted = {}
    late = FaultInjectWork(inventory, accepted=accepted, delayed=True)
    prompt = FaultInjectWork(inventory, accepted=accepted)
    change = _change(_claim(), "provision")
    args = (change, _SYSTEM, _TARGET.domain_name, ("create",))
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(late.run, *args)
        while not accepted:
            assert not call.done()
        prompt.run(*args)
        assert prompt.check_work(change, _TARGET) == WorkAnswer(WorkState.RUNNING)
        late.finish(change, steps=0)
        assert call.exception(timeout=10) is not None
    assert prompt.check_work(change, _TARGET) == WorkAnswer(WorkState.UNKNOWN)


def test_a_call_accepted_while_the_fake_is_answering_does_not_break_the_answer() -> None:
    accepted = {}
    work = FaultInjectWork(FaultInjectInventory(), accepted=accepted)

    class AcceptsMeanwhile(str):
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            accepted[uuid4()] = first
            return str.__eq__(self, other)

    claim = _claim()
    work.run(
        _change(claim, AcceptsMeanwhile("provision")),
        _SYSTEM,
        _TARGET.domain_name,
        ("create",),
    )
    first = next(iter(accepted.values()))

    assert work.check_work(_change(claim, "provision"), _TARGET) == _COMPLETED
    assert len(accepted) > 1
