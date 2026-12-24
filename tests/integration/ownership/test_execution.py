"""Independent physical effects and observations, without replacement-worker assumptions."""

from contextlib import contextmanager
from dataclasses import replace
from queue import Empty
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import pytest

from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from tests.integration.ownership.execution import (
    Channel,
    Executor,
    Machine,
    Observation,
    Operation,
    Target,
    require_completed,
)
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.workers import SPAWN, Actor


def operation(kind: str = "create", *, target: Target | None = None) -> Operation:
    target = target or Target(uuid4(), uuid4())
    actor = Actor(uuid4(), "submitter", 1)
    return Operation(
        identity=uuid4(),
        kind=kind,
        actor=actor,
        invocation=ProviderInvocation(actor.job, actor.attempt, 1, "queued"),
        target=target,
        name=domain_name(target.system),
        run=uuid4(),
        execution=uuid4(),
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_independent_completion_order(bucket: Bucket, reverse: bool) -> None:
    first, second = operation(), operation()
    with Executor.open(bucket) as executor:
        for op in (first, second):
            executor.submit(op)
            executor.wait(op, "accepted")
        order = (second, first) if reverse else (first, second)
        for op in order:
            assert op.name not in executor.inventory
            executor.advance(op, "apply")
            executor.advance(op, "complete")
        history = executor.history()
        assert [event.operation for event in history if event.phase == "completed"] == list(order)
        assert set(executor.inventory) == {first.name, second.name}
        for op in order:
            require_completed(op, history, dict(executor.inventory), bucket.open())


def test_partial_capture_and_lost_reply(bucket: Bucket) -> None:
    op = operation("capture")
    with Executor.open(bucket, targets={op.name: op.target}) as executor:
        executor.submit(op)
        executor.wait(op, "accepted")
        assert not bucket.open().list_prefix("")
        raw = executor.advance(op, "raw")
        assert raw.stored and len(bucket.open().list_prefix("")) == 1
        assert not executor.observations(op, "completed")
        executor.advance(op, "redacted")
        executor.advance(op, "complete")
        result = require_completed(op, executor.history(), dict(executor.inventory), bucket.open())
        assert result is not None and len(result) == 2
        assert not executor.observations(op, "delivered")
        executor.advance(op, "reply")
        assert not executor.observations(op, "delivered"), "queued reply is not receipt"


@pytest.mark.parametrize("kind", ["create", "destroy"])
def test_physical_effect_barrier(bucket: Bucket, kind: str) -> None:
    op = operation(kind)
    initial = {op.name: op.target} if kind == "destroy" else {}
    with Executor.open(bucket, targets=initial) as executor:
        executor.submit(op)
        executor.wait(op, "accepted")
        assert dict(executor.inventory) == initial
        executor.advance(op, "apply")
        assert dict(executor.inventory) == ({op.name: op.target} if kind == "create" else {})
        executor.advance(op, "complete")
        require_completed(op, executor.history(), dict(executor.inventory), bucket.open())


@pytest.mark.parametrize("change", ["missing", "duplicate", "identity", "generation"])
def test_unreliable_completion_evidence_fails(bucket: Bucket, change: str) -> None:
    op = operation()
    with Executor.open(bucket) as executor:
        executor.submit(op)
        executor.wait(op, "accepted")
        executor.advance(op, "apply")
        executor.advance(op, "complete")
        history = executor.history()
        if change == "missing":
            history = tuple(event for event in history if event.phase != "completed")
        elif change == "duplicate":
            history += (next(event for event in history if event.phase == "applied"),)
            history = tuple(
                replace(event, sequence=index) for index, event in enumerate(history, 1)
            )
        elif change == "identity":
            op = replace(op, invocation=replace(op.invocation, identity=uuid4()))
        else:
            op = replace(op, target=replace(op.target, generation=uuid4()))
        with pytest.raises(AssertionError):
            require_completed(op, history, dict(executor.inventory), bucket.open())


@pytest.mark.parametrize("stage", ["complete", "redacted"])
def test_wrong_stage_is_an_executor_failure(bucket: Bucket, stage: str) -> None:
    errors = ()
    with pytest.raises(AssertionError, match="executor"), Executor.open(bucket) as executor:
        op = operation("capture")
        executor.submit(op)
        executor.wait(op, "accepted")
        try:
            executor.advance(op, stage)
        finally:
            errors = executor.observations(op, "error")
    assert executor.closed and executor.exitcode == 1, "executor cleanup did not finish normally"
    assert len(errors) == 1 and errors[0].operation == op
    assert errors[0].detail.startswith(f"executor invalid {stage} stage"), (
        "missed barrier is not a stage refusal"
    )


@pytest.mark.parametrize("closed, exitcode", [(False, None), (True, -9)])
def test_expected_error_cannot_hide_failed_cleanup(
    monkeypatch: pytest.MonkeyPatch, closed: bool, exitcode: int | None
) -> None:
    @contextmanager
    def failed_cleanup(cls, bucket):
        executor = Mock(spec=Executor)
        executor.closed = closed
        executor.exitcode = exitcode

        def submitted(op):
            executor.observations.return_value = (
                Observation(1, op, "error", detail="executor invalid complete stage"),
            )

        executor.submit.side_effect = submitted
        executor.advance.side_effect = AssertionError("executor invalid complete stage")
        try:
            yield executor
        finally:
            raise AssertionError("executor process could not be reaped or required forced cleanup")

    monkeypatch.setattr(Executor, "open", classmethod(failed_cleanup))
    with pytest.raises(AssertionError, match="cleanup did not finish"):
        test_wrong_stage_is_an_executor_failure(Mock(spec=Bucket), "complete")


def test_abandoned_acceptance_is_cleaned_up(bucket: Bucket) -> None:
    with Executor.open(bucket) as executor:
        op = operation()
        executor.submit(op)
        executor.wait(op, "accepted")
    assert executor.exitcode == 0 and executor.closed
    assert bucket.open().list_prefix("") == []


def test_missing_stage_barrier_fails(bucket: Bucket) -> None:
    with Executor.open(bucket) as executor:
        op = operation()
        executor.submit(op)
        executor.wait(op, "accepted")
        with pytest.raises(AssertionError, match="missed completed barrier"):
            executor.wait(op, "completed", timeout=0.02)


@pytest.mark.parametrize("kind", ["destroy", "capture"])
def test_foreign_generation_cannot_be_changed(bucket: Bucket, kind: str) -> None:
    op = operation(kind)
    other = replace(op.target, generation=uuid4())
    errors = ()
    inventory = {}
    keys = []
    with (
        pytest.raises(AssertionError, match="executor"),
        Executor.open(bucket, targets={op.name: other}) as executor,
    ):
        executor.submit(op)
        executor.wait(op, "accepted")
        try:
            executor.advance(op, "apply" if kind == "destroy" else "raw")
        finally:
            inventory = dict(executor.inventory)
            keys = bucket.open().list_prefix("")
            errors = executor.observations(op, "error")
    assert executor.closed and executor.exitcode == 1, "executor cleanup did not finish normally"
    assert inventory == {op.name: other} and keys == []
    assert len(errors) == 1 and errors[0].operation == op
    assert errors[0].detail == "executor stale target generation"


def test_duplicate_create_cannot_be_hidden_by_one_final_entry(bucket: Bucket) -> None:
    op = operation()
    errors = ()
    with pytest.raises(AssertionError, match="executor"), Executor.open(bucket) as executor:
        executor.submit(op)
        executor.wait(op, "accepted")
        executor.advance(op, "apply")
        duplicate = replace(op, identity=uuid4())
        executor.submit(duplicate)
        executor.wait(duplicate, "accepted")
        try:
            executor.advance(duplicate, "apply")
        finally:
            errors = executor.observations(duplicate, "error")
    assert executor.closed and executor.exitcode == 1, "executor cleanup did not finish normally"
    assert len(errors) == 1 and errors[0].operation == duplicate
    assert errors[0].detail == "executor duplicate create effect"


def test_missing_reply_cannot_record_delivery() -> None:
    commands = Mock()
    channel = Channel(commands, None, None, None)
    reply = Mock()
    reply.get.side_effect = Empty
    with pytest.raises(AssertionError, match="executor reply missing"):
        channel.receive(operation(), reply)
    commands.put.assert_not_called()


class UnavailableStore(Bucket):
    def open(self):
        raise RuntimeError("private store diagnostic sentinel")


def test_external_executor_error_has_no_private_diagnostic(bucket: Bucket) -> None:
    op = operation("capture")
    errors = ()
    with (
        pytest.raises(AssertionError, match="executor"),
        Executor.open(
            UnavailableStore(bucket.name, bucket.settings), targets={op.name: op.target}
        ) as executor,
    ):
        executor.submit(op)
        executor.wait(op, "accepted")
        try:
            executor.advance(op, "raw")
        finally:
            errors = executor.observations(op, "error")
    assert executor.closed and executor.exitcode == 1, "executor cleanup did not finish normally"
    assert len(errors) == 1 and errors[0].operation == op
    assert errors[0].detail == "RuntimeError"


@pytest.mark.parametrize("change", ["raw-repeat", "reversed", "foreign"])
def test_capture_adoption_rejects_wrong_destinations(bucket: Bucket, change: str) -> None:
    op = operation("capture")
    with Executor.open(bucket, targets={op.name: op.target}) as executor:
        executor.submit(op)
        executor.wait(op, "accepted")
        for stage in ("raw", "redacted", "complete"):
            executor.advance(op, stage)
        pair = executor.observations(op, "completed")[0].stored
        if change == "foreign":
            other = operation("capture", target=op.target)
            executor.submit(other)
            executor.wait(other, "accepted")
            for stage in ("raw", "redacted", "complete"):
                executor.advance(other, stage)
            pair = executor.observations(other, "completed")[0].stored
        else:
            pair = (pair[0], pair[0]) if change == "raw-repeat" else tuple(reversed(pair))
        history = tuple(
            replace(event, stored=pair[:1] if event.phase == "raw" else pair)
            if event.operation == op and event.phase in ("raw", "redacted", "completed")
            else event
            for event in executor.history()
        )
        with pytest.raises(AssertionError, match="capture"):
            require_completed(op, history, dict(executor.inventory), bucket.open())


@pytest.mark.parametrize("kind", ["create", "destroy"])
def test_early_actual_inventory_mutation_is_observed(bucket: Bucket, kind: str) -> None:
    op = operation(kind)
    targets = {op.name: op.target} if kind == "destroy" else {}
    channel = Channel(Mock(), Mock(), [], targets)
    channel._domains = {name: target.system for name, target in targets.items()}
    channel._effects = []
    machine = Machine(channel, bucket)
    machine.accept(op, Mock())
    if kind == "create":
        machine.inventory.record(op.target.system, op.name)
    else:
        machine.inventory.forget(op.name)
    view = Executor(channel, None, None)
    with pytest.raises(AssertionError, match="physical inventory"):
        dict(view.inventory)
    with pytest.raises(AssertionError, match="physical inventory"):
        machine.advance(machine.pending[op.identity], "apply")
    assert [event.phase for event in channel.journal] == ["accepted"]


def test_stop_send_failure_still_reaps_executor(bucket: Bucket) -> None:
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.Queue.return_value.put.side_effect = BrokenPipeError("fixture stop unavailable")
    process = Mock()
    process.is_alive.return_value = False
    process.exitcode = 0
    with (
        patch.object(SPAWN, "Manager", return_value=manager),
        patch.object(SPAWN, "Process", return_value=process),
        pytest.raises(BrokenPipeError, match="fixture stop unavailable"),
        Executor.open(bucket),
    ):
        pass
    process.join.assert_called_once_with(10)
    process.close.assert_called_once_with()


def test_duplicate_actual_inventory_call_is_observed(bucket: Bucket) -> None:
    op = operation()
    channel = Channel(Mock(), Mock(), [], {})
    channel._domains = {}
    channel._effects = []
    machine = Machine(channel, bucket)
    machine.accept(op, Mock())
    record = machine.inventory.record

    def duplicate(system, name):
        record(system, name)
        record(system, name)

    with patch.object(machine.inventory, "record", side_effect=duplicate):
        machine.advance(machine.pending[op.identity], "apply")
    with pytest.raises(AssertionError, match="physical inventory"):
        dict(Executor(channel, None, None).inventory)
