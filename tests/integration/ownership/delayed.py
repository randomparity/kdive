"""Actual worker submissions, independent death witnesses and bounded driver decisions."""

from __future__ import annotations

import asyncio
import signal
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from queue import Empty
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg

from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject._common import SYNTHETIC_BUILD_ID
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.ports.retrieve import CaptureOutput
from tests.integration.conftest import open_pool
from tests.integration.ownership import workers
from tests.integration.ownership.cases import Case, setup
from tests.integration.ownership.evidence import protected
from tests.integration.ownership.execution import (
    Channel,
    Executor,
    Observation,
    Operation,
    Target,
    _require_capture,
    require_completed,
)
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.workers import SPAWN, Actor, Attempt, Shared, finish, lease


@dataclass(frozen=True)
class Hold:
    owner: Actor
    reason: str
    missing: tuple[str, ...]
    action: str
    withheld: tuple[str, ...]


def require_hold(hold: Hold, operation: Operation) -> None:
    assert hold.owner == operation.actor, "hold lost the retained owner"
    assert hold.reason == "completion_unobserved", "hold omitted the specific reason"
    assert hold.missing == ("completion",), "hold omitted missing evidence"
    assert hold.action == "inspect-executor", "hold omitted the safe inspection action"
    assert hold.withheld == ("replay", "publication", "cleanup"), "hold omitted withheld effects"


@dataclass(frozen=True)
class Death:
    pid: int
    exitcode: int
    sequence: int


@dataclass(frozen=True, kw_only=True)
class Result:
    first: Operation
    second: Operation | None
    death: Death
    history: tuple[Observation, ...]
    hold: Hold
    adopted: UUID
    prefix_preserved: bool

    @property
    def completion_order(self) -> tuple[Operation, ...]:
        return tuple(event.operation for event in self.history if event.phase == "completed")

    @property
    def dead_before_effect(self) -> bool:
        phase = "redacted" if self.first.kind == "capture" else "applied"
        events = [
            event
            for event in self.history
            if event.operation == self.first and event.phase == phase
        ]
        return (
            self.death.pid > 0
            and self.death.exitcode == -signal.SIGKILL
            and len(events) == 1
            and events[0].sequence > self.death.sequence
        )


def submit_worker(run: Attempt, target: Target, channel: Channel, reply: Any) -> None:
    bindings: list[ProviderInvocation] = []
    bind = ProviderRuntime.for_resource

    def observed_bind(runtime, name, capabilities=None, *, invocation):
        result = bind(runtime, name, capabilities, invocation=invocation)
        bindings.append(invocation)
        return result

    def submit(
        kind: str, name: str, *, capture_run: UUID | None = None, execution: UUID | None = None
    ):
        assert len(bindings) == 1, "missing or duplicate actual Resource binding"
        operation = Operation(
            identity=uuid4(),
            kind=kind,
            actor=run.actor,
            invocation=bindings[0],
            target=target,
            name=name,
            run=capture_run or UUID(int=0),
            execution=execution or UUID(int=0),
        )
        channel.submit(operation, reply)
        run.shared.reached.set()
        return channel.receive(operation, reply)

    class Inventory(FaultInjectInventory):
        def __init__(self, _run: Attempt) -> None:
            super().__init__()
            self._domains = run.shared.domains

        def record(self, system_id: UUID, domain_name: str) -> None:
            assert system_id == target.system, "foreign System submitted"
            submit("create", domain_name)

        def forget(self, domain_name: str) -> None:
            submit("destroy", domain_name)

    def capture(provider, system_id, run_id, method, *, execution_id):
        assert system_id == target.system and method == CaptureMethod.KDUMP
        pair = submit("capture", domain_name(system_id), capture_run=run_id, execution=execution_id)
        assert len(pair) == 2, "executor returned incomplete capture"
        return CaptureOutput(
            raw=pair[0],
            redacted=pair[1],
            vmcore_build_id=SYNTHETIC_BUILD_ID,
            raw_size_bytes=len(b"fault-inject-vmcore"),
        )

    with (
        patch.object(ProviderRuntime, "for_resource", observed_bind),
        patch.object(workers, "Inventory", Inventory),
        patch.object(FaultInjectRetrieve, "capture", capture),
    ):
        workers.run_worker(run)


@contextmanager
def running(run: Attempt, target: Target, executor: Executor) -> Generator[Any]:
    reply = executor.manager.Queue()
    child = SPAWN.Process(target=submit_worker, args=(run, target, executor.channel, reply))
    child.start()
    try:
        yield child
    finally:
        if child.is_alive():
            child.kill()
        child.join(10)
        assert not child.is_alive(), "delayed worker could not be reaped"
        child.close()


def accepted(executor: Executor, actor: Actor) -> Operation:
    deadline = time.monotonic() + 35
    while True:
        history = executor.history()
        errors = [event for event in history if event.phase == "error"]
        assert not errors, (
            f"executor {errors[-1].operation.identity}: {errors[-1].detail}; inspect history"
        )
        matches = [
            event
            for event in history
            if event.phase == "accepted" and event.operation.actor == actor
        ]
        if matches:
            assert len(matches) == 1, "duplicate worker submission"
            op = matches[0].operation
            assert (op.invocation.identity, op.invocation.attempt, op.invocation.origin) == (
                actor.job,
                actor.attempt,
                "queued",
            ), "wrong actual invocation identity"
            return op
        remaining = deadline - time.monotonic()
        assert remaining > 0, "missed actual worker acceptance barrier"
        try:
            executor.channel.events.get(timeout=remaining)
        except Empty:
            raise AssertionError("missed actual worker acceptance barrier") from None


def held_state(case: Case, executor: Executor, operation: Operation) -> None:
    assert not executor.observations(operation, "completed"), "completion before released barrier"
    if operation.kind == "create":
        assert operation.name not in executor.inventory, "creation before released barrier"
    else:
        assert executor.inventory.get(operation.name) == operation.target, (
            "cleanup before released barrier"
        )
    if operation.kind == "capture":
        raw = executor.observations(operation, "raw")
        assert len(raw) == 1 and len(raw[0].stored) == 1, "partial write was not observed"
        keys = vmcore_keys("fault-inject", operation.run, CaptureMethod.KDUMP, operation.execution)
        assert set(case.store.list_prefix("")) == {keys[0]}, "write before released barrier"
        _require_capture(operation, raw[0].stored, case.store)


def _capture_state(
    case: Case, executor: Executor, released: tuple[tuple[Operation, int], ...]
) -> None:
    expected_keys = set()
    for operation, count in released:
        keys = vmcore_keys("fault-inject", operation.run, CaptureMethod.KDUMP, operation.execution)
        expected_keys.update(keys[:count])
    assert set(case.store.list_prefix("")) == expected_keys, "write before released barrier"
    for operation, count in released:
        for index, phase in enumerate(("raw", "redacted")):
            observations = executor.observations(operation, phase)
            assert len(observations) == int(index < count), (
                "capture observation before released barrier or missing after release"
            )
            if observations:
                assert observations[0].operation == operation
                assert len(observations[0].stored) == index + 1
                _require_capture(operation, observations[0].stored, case.store)
        if count < 2:
            assert not executor.observations(operation, "completed"), (
                "completion before released barrier"
            )


def require_submission(case: Case, operation: Operation, target: Target) -> None:
    assert operation.target == target and target.system == case.system, "wrong target generation"
    assert operation.name == domain_name(case.system), "wrong submitted target name"
    assert operation.kind == case.operation, "wrong submitted operation"
    job_state(case, operation.actor, "running")
    if operation.kind == "capture":
        assert operation.run == case.capture_run, "wrong capture Run identity"
        keys = vmcore_keys("fault-inject", operation.run, CaptureMethod.KDUMP, operation.execution)
        with psycopg.connect(case.run.url) as conn:
            row = conn.execute(
                "SELECT run_id,job_id,job_attempt,method,raw_key,redacted_key "
                "FROM vmcore_capture_executions WHERE id=%s",
                (operation.execution,),
            ).fetchone()
        assert row == (
            operation.run,
            operation.actor.job,
            operation.actor.attempt,
            "kdump",
            *keys,
        ), "wrong journaled capture execution identity"


def witness(
    case: Case, executor: Executor, child: Any, operation: Operation, deadline: datetime
) -> Death:
    held_state(case, executor, operation)
    pid = child.pid
    finish(child, kill=True)
    assert not child.is_alive(), "worker death not independently observed"
    death = Death(pid, child.exitcode, len(executor.history()))
    held_state(case, executor, operation)
    lease(case.run, expire=deadline)
    return death


def complete(executor: Executor, operation: Operation) -> None:
    if operation.kind == "capture":
        if not executor.observations(operation, "raw"):
            executor.advance(operation, "raw")
        executor.advance(operation, "redacted")
    else:
        executor.advance(operation, "apply")
    executor.advance(operation, "complete")


def adopt(case: Case, executor: Executor, operation: Operation) -> UUID:
    before = executor.history()
    inventory = dict(executor.inventory)
    require_completed(operation, before, inventory, case.store)
    assert executor.history() == before and dict(executor.inventory) == inventory, (
        "adoption replayed an effect"
    )
    return operation.identity


def recover(case: Case, executor: Executor, operation: Operation) -> Hold | UUID:
    """Hold missing completion evidence or adopt an independently verified result."""
    accepted_events = executor.observations(operation, "accepted")
    assert len(accepted_events) == 1 and accepted_events[0].operation == operation, (
        "recovery lacks exact accepted ownership evidence"
    )
    if executor.observations(operation, "completed"):
        return adopt(case, executor, operation)
    before = executor.history()
    inventory = dict(executor.inventory)
    owner = accepted_events[0].operation.actor
    decision = Hold(
        owner,
        "completion_unobserved",
        ("completion",),
        "inspect-executor",
        ("replay", "publication", "cleanup"),
    )
    held_state(case, executor, operation)
    assert executor.history() == before and dict(executor.inventory) == inventory, (
        "held recovery dispatched a conflicting effect"
    )
    return decision


def job_state(case: Case, actor: Actor, state: str) -> None:
    with psycopg.connect(case.run.url) as conn:
        row = conn.execute(
            "SELECT state,worker_id,attempt FROM jobs WHERE id=%s", (actor.job,)
        ).fetchone()
    assert row == (state, actor.worker, actor.attempt), (
        "executor evidence fabricated job settlement"
    )


def drive(
    case: Case, executor: Executor, target: Target, *, replacement: bool, reverse: bool
) -> Result:
    run = case.run
    with running(run, target, executor) as child:
        # Read the lease as soon as renewals stop: the checks and raw write below can outlast it.
        assert run.shared.stopped.wait(35), "first worker renewal did not stop"
        deadline = lease(run)
        first = accepted(executor, run.actor)
        require_submission(case, first, target)
        if first.kind == "capture":
            executor.advance(first, "raw")
        death = witness(case, executor, child, first, deadline)
        prefix = executor.history()
        hold = recover(case, executor, first)
        assert isinstance(hold, Hold), "incomplete work was adopted"
        require_hold(hold, first)
        held_state(case, executor, first)
        if replacement:
            assert first.kind == "capture", (
                "replacement order proof requires distinct capture executions"
            )
            actor = Actor(first.actor.job, f"replacement-{uuid4()}", 2)
            with running(replace(run, actor=actor, point=None), target, executor) as other:
                second = accepted(executor, actor)
                require_submission(case, second, target)
                assert second.execution != first.execution, "replacement reused capture identity"
                assert second.target == first.target, "replacement reset target generation"
                assert executor.history()[: len(prefix)] == prefix, "replacement erased history"
                _capture_state(case, executor, ((first, 1), (second, 0)))
                executor.advance(second, "raw")
                _capture_state(case, executor, ((first, 1), (second, 1)))
                earlier, later = (second, first) if reverse else (first, second)
                complete(executor, earlier)
                _capture_state(case, executor, ((earlier, 2), (later, 1)))
                require_completed(earlier, executor.history(), dict(executor.inventory), case.store)
                complete(executor, later)
                adopted = recover(case, executor, first)
                assert isinstance(adopted, UUID), "verified work was not adopted"
                require_completed(second, executor.history(), dict(executor.inventory), case.store)
                executor.advance(second, "reply")
                executor.wait(second, "delivered")
                finish(other)
                job_state(case, actor, "succeeded")
        else:
            second = None
            complete(executor, first)
            adopted = recover(case, executor, first)
            assert isinstance(adopted, UUID), "verified work was not adopted"
            job_state(case, first.actor, "running")
        history = executor.history()
        assert not executor.observations(first, "delivered"), "dead worker received a reply"
        result = Result(
            first=first,
            second=second,
            death=death,
            history=history,
            hold=hold,
            adopted=adopted,
            prefix_preserved=history[: len(prefix)] == prefix,
        )
        assert result.dead_before_effect and result.prefix_preserved
        return result


def exercise(
    url: str, bucket: Bucket, kind: str, *, replacement: bool = False, reverse: bool = False
) -> Result:
    """Drive real claims and process death without asserting production recovery policy."""

    async def prepare(shared: Shared) -> Result:
        async with open_pool(url) as pool:
            case = await setup(pool, url, bucket, shared, kind)
            case.run = replace(case.run, point="executor-accept")
            target = Target(case.system, uuid4())
            initial = {domain_name(case.system): target} if case.operation != "create" else {}
            with Executor.open(bucket, targets=initial) as executor:
                result = drive(case, executor, target, replacement=replacement, reverse=reverse)
                if case.protected_run is not None:
                    await protected(pool, case.store, case.protected_run, pending=True)
                return result

    with SPAWN.Manager() as manager:
        return asyncio.run(prepare(Shared.create(manager)))
