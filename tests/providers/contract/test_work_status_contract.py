"""Provider-neutral work-status contract, run against every bound provider (#3987).

No assertion here names a provider; a provider joins through ``work_bindings.BINDINGS``.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import replace
from uuid import uuid4

import pytest

from kdive.providers.ports.work_status import RecordedChange, WorkAnswer, WorkFound, WorkState
from tests.providers.contract.work_bindings import BINDINGS, WorkBinding, WorkCase


@pytest.fixture(params=BINDINGS, ids=lambda binding: binding.name)
def case(request: pytest.FixtureRequest) -> Generator[WorkCase]:
    binding: WorkBinding = request.param
    with binding.open() as opened:
        yield opened


def _ask(case: WorkCase) -> WorkAnswer:
    """Ask twice, and require that asking changed neither the answer nor the guests."""
    before = case.guests()
    answer = case.runtime.check_work(case.change, case.target)
    assert case.runtime.check_work(case.change, case.target) == answer
    assert case.guests() == before
    return answer


def test_a_change_the_provider_never_received_is_unknown(case: WorkCase) -> None:
    assert _ask(case) == WorkAnswer(WorkState.UNKNOWN)


@pytest.mark.parametrize("found", [f for f in WorkFound if f is not WorkFound.UNKNOWN])
def test_work_that_outlives_its_worker_runs_until_it_finishes(
    case: WorkCase, found: WorkFound
) -> None:
    before = case.guests()
    case.accept_then_kill_worker()

    assert _ask(case) == WorkAnswer(WorkState.RUNNING)
    assert case.guests() == before

    case.finish(found)

    assert _ask(case) == WorkAnswer(WorkState.FINISHED, found)
    assert case.guests() == case.left(found)
    assert (case.guests() == before) is (found is WorkFound.NOTHING)


def test_another_change_by_the_same_job_is_unknown(case: WorkCase) -> None:
    case.accept_then_kill_worker()
    case.finish(WorkFound.COMPLETED)

    for change in (
        replace(case.change, claim_number=case.change.claim_number + 1),
        replace(case.change, operation="teardown"),
        # A change without a job that happens to have the ID of this job.
        RecordedChange.without_job(case.change.call_id, case.change.operation),
    ):
        assert case.runtime.check_work(change, case.target) == WorkAnswer(WorkState.UNKNOWN)


@pytest.mark.parametrize("finished", [False, True])
def test_a_change_recorded_for_another_target_is_refused(case: WorkCase, finished: bool) -> None:
    case.accept_then_kill_worker()
    if finished:
        case.finish(WorkFound.COMPLETED)

    for target in (
        replace(case.target, system_id=uuid4()),
        replace(case.target, domain_name=f"{case.target.domain_name}-other"),
    ):
        answer = case.runtime.check_work(case.change, target)
        assert answer == WorkAnswer(WorkState.WRONG_TARGET)


def test_a_name_taken_over_by_another_system_is_refused(case: WorkCase) -> None:
    case.accept_then_kill_worker()
    case.finish(WorkFound.COMPLETED)
    case.give_name_to_another_system()

    assert _ask(case) == WorkAnswer(WorkState.WRONG_TARGET)
