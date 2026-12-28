"""A case-owned executor applies staged effects independently of submitting workers."""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from queue import Empty
from typing import Any
from uuid import UUID

from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.artifacts.vmcore_retention import capture_metadata, require_capture_write, vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject._common import fake_core
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from tests.integration.ownership.evidence import require_object
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.workers import SPAWN, Actor


@dataclass(frozen=True)
class Target:
    system: UUID
    generation: UUID


@dataclass(frozen=True, kw_only=True)
class Operation:
    identity: UUID
    kind: str
    actor: Actor
    invocation: ProviderInvocation
    target: Target
    name: str
    run: UUID
    execution: UUID


@dataclass(frozen=True)
class Observation:
    sequence: int
    operation: Operation
    phase: str
    stored: tuple[StoredArtifact, ...] = ()
    detail: str = ""


@dataclass
class Channel:
    commands: Any
    events: Any
    journal: Any
    inventory: Any
    _domains: Any = field(init=False, repr=False)
    _effects: Any = field(init=False, repr=False)

    def submit(self, operation: Operation, reply: Any) -> None:
        self.commands.put(("submit", operation, reply))

    def receive(self, operation: Operation, reply: Any) -> tuple[StoredArtifact, ...]:
        """Observe receipt separately from a completed effect or an enqueued reply."""
        try:
            result = reply.get(timeout=90)
        except Empty:
            raise AssertionError(
                f"executor reply missing for {operation.identity}; inspect history"
            ) from None
        self.commands.put(("received", operation, None))
        return result


def _require_inventory(channel: Channel) -> None:
    expected = {name: target.system for name, target in channel.inventory.items()}
    assert dict(channel._domains) == expected, (
        "executor physical inventory disagrees with generation evidence"
    )
    effects = [
        (event.operation.kind, event.operation.target.system, event.operation.name)
        for event in channel.journal
        if event.phase == "applied"
    ]
    assert list(channel._effects) == effects, "executor physical inventory history mismatch"


class _Inventory(FaultInjectInventory):
    def __init__(self, channel: Channel) -> None:
        super().__init__()
        self._domains = channel._domains
        self._effects = channel._effects

    def record(self, system_id: UUID, domain_name: str) -> None:
        super().record(system_id, domain_name)
        self._effects.append(("create", system_id, domain_name))

    def forget(self, domain_name: str) -> None:
        system_id = self.system_id_of(domain_name)
        super().forget(domain_name)
        self._effects.append(("destroy", system_id, domain_name))


@dataclass
class Pending:
    operation: Operation
    reply: Any
    stages: list[str] = field(default_factory=list)
    stored: tuple[StoredArtifact, ...] = ()


class Machine:
    def __init__(self, channel: Channel, bucket: Bucket) -> None:
        self.channel = channel
        self.inventory = _Inventory(channel)
        self.pending: dict[UUID, Pending] = {}
        self.open_store = bucket.open

    def observe(self, pending: Pending, phase: str, detail: str = "") -> None:
        event = Observation(
            len(self.channel.journal) + 1, pending.operation, phase, pending.stored, detail
        )
        self.channel.journal.append(event)
        self.channel.events.put(event)

    def accept(self, operation: Operation, reply: Any) -> None:
        assert operation.identity not in self.pending, "executor duplicate operation identity"
        invocation = operation.invocation
        assert (invocation.identity, invocation.attempt, invocation.origin) == (
            operation.actor.job,
            operation.actor.attempt,
            "queued",
        ), "executor stale invocation identity"
        assert operation.kind in ("create", "destroy", "capture"), "executor unknown operation"
        pending = Pending(operation, reply)
        self.pending[operation.identity] = pending
        self.observe(pending, "accepted")

    def advance(self, pending: Pending, stage: str) -> None:
        op = pending.operation
        expected = ["raw", "redacted"] if op.kind == "capture" else ["apply"]
        expected += ["complete", "reply", "received"]
        assert pending.stages == expected[: len(pending.stages)], "executor invalid stage history"
        assert len(pending.stages) < len(expected) and stage == expected[len(pending.stages)], (
            f"executor invalid {stage} stage for {op.identity}; inspect history"
        )
        if stage == "apply":
            self.apply(op)
        elif stage in ("raw", "redacted"):
            _require_inventory(self.channel)
            assert self.channel.inventory.get(op.name) == op.target, (
                "executor stale target generation"
            )
            keys = vmcore_keys("fault-inject", op.run, CaptureMethod.KDUMP, op.execution)
            index = 0 if stage == "raw" else 1
            sensitivity = Sensitivity.SENSITIVE if index == 0 else Sensitivity.REDACTED
            request = ConditionalArtifactWriteRequest(
                key=keys[index],
                data=fake_core(op.target.system, None),
                metadata=capture_metadata(op.execution),
                sensitivity=sensitivity,
                retention_class="vmcore",
            )
            pending.stored += (require_capture_write(self.open_store().create_if_absent(request)),)
        elif stage == "reply":
            pending.reply.put(pending.stored)
        phase = {"apply": "applied", "complete": "completed", "received": "delivered"}.get(
            stage, stage
        )
        pending.stages.append(stage)
        self.observe(pending, phase)

    def apply(self, op: Operation) -> None:
        _require_inventory(self.channel)
        if op.kind == "create":
            assert op.name not in self.channel.inventory, "executor duplicate create effect"
            self.inventory.record(op.target.system, op.name)
            self.channel.inventory[op.name] = op.target
        else:
            assert self.channel.inventory.get(op.name) == op.target, (
                "executor stale target generation"
            )
            self.inventory.forget(op.name)
            del self.channel.inventory[op.name]
        expected = {name: target.system for name, target in self.channel.inventory.items()}
        assert {
            domain.name: domain.system_id for domain in self.inventory.owned_domains()
        } == expected


def execute(channel: Channel, bucket: Bucket) -> None:
    machine = Machine(channel, bucket)
    while True:
        command, value, argument = channel.commands.get()
        if command == "stop":
            return
        pending = None
        try:
            if command == "submit":
                machine.accept(value, argument)
            else:
                pending = machine.pending[value.identity]
                assert pending.operation == value, "executor stale command identity"
                machine.advance(pending, "received" if command == "received" else argument)
        except Exception as error:
            # Store diagnostics can contain credentials; only fixture assertions carry text.
            if pending is None:
                pending = Pending(value, None)
            detail = type(error).__name__
            if isinstance(error, AssertionError) and str(error).startswith("executor "):
                detail = str(error)
            machine.observe(pending, "error", detail)
            raise AssertionError(
                f"executor {value.identity} failed: {type(error).__name__}"
            ) from None


@dataclass
class Executor:
    channel: Channel
    manager: Any
    process: Any
    closed: bool = False
    exitcode: int | None = None

    @classmethod
    @contextmanager
    def open(
        cls, bucket: Bucket, *, targets: dict[str, Target] | None = None
    ) -> Generator[Executor]:
        """Own one staged executor and reap it before shutting down its IPC manager."""
        with SPAWN.Manager() as manager:
            channel = Channel(
                manager.Queue(), manager.Queue(), manager.list(), manager.dict(targets or {})
            )
            channel._domains = manager.dict(
                {name: target.system for name, target in (targets or {}).items()}
            )
            channel._effects = manager.list()
            process = SPAWN.Process(target=execute, args=(channel, bucket))
            executor = cls(channel, manager, process)
            process.start()
            try:
                yield executor
            finally:
                stop_sent = False
                try:
                    channel.commands.put(("stop", None, None))
                    stop_sent = True
                finally:
                    process.join(10)
                    if process.is_alive():
                        process.kill()
                        process.join(10)
                    alive = process.is_alive()
                    executor.exitcode = process.exitcode
                    if not alive:
                        process.close()
                        executor.closed = True
                    assert not alive, "executor process could not be reaped"
                    if stop_sent:
                        assert executor.exitcode == 0, (
                            "executor process failed or required forced cleanup"
                        )

    @property
    def inventory(self) -> Any:
        _require_inventory(self.channel)
        return self.channel.inventory

    def submit(self, operation: Operation) -> None:
        self.channel.submit(operation, self.manager.Queue())

    def history(self) -> tuple[Observation, ...]:
        return tuple(self.channel.journal)

    def observations(self, operation: Operation, phase: str) -> tuple[Observation, ...]:
        return tuple(
            event
            for event in self.history()
            if event.operation.identity == operation.identity and event.phase == phase
        )

    def wait(
        self, operation: Operation, phase: str, *, timeout: float = 35, after: int = 0
    ) -> Observation:
        """Require one exact observation within a per-call monotonic deadline in seconds."""
        deadline = time.monotonic() + timeout
        while True:
            history = self.history()
            errors = [event for event in history if event.phase == "error"]
            assert not errors, (
                f"executor {errors[-1].operation.identity}: {errors[-1].detail}; inspect history"
            )
            matches = tuple(
                event for event in self.observations(operation, phase) if event.sequence > after
            )
            if matches:
                assert len(matches) == 1 and matches[0].operation == operation, (
                    "executor wrong observation identity"
                )
                return matches[0]
            remaining = deadline - time.monotonic()
            assert remaining > 0, (
                f"executor missed {phase} barrier for {operation.identity}; inspect history"
            )
            try:
                self.channel.events.get(timeout=remaining)
            except Empty:
                raise AssertionError(
                    f"executor missed {phase} barrier for {operation.identity}; inspect history"
                ) from None

    def advance(self, operation: Operation, stage: str) -> Observation:
        cursor = len(self.history())
        self.channel.commands.put(("advance", operation, stage))
        phase = {"apply": "applied", "complete": "completed"}.get(stage, stage)
        return self.wait(operation, phase, after=cursor)


def _require_capture(operation: Operation, stored: tuple[StoredArtifact, ...], store: Any) -> None:
    keys = vmcore_keys("fault-inject", operation.run, CaptureMethod.KDUMP, operation.execution)
    sensitivities = (Sensitivity.SENSITIVE, Sensitivity.REDACTED)
    assert 1 <= len(stored) <= 2, "executor missing capture versions"
    for index, artifact in enumerate(stored):
        assert artifact.key == keys[index] and artifact.sensitivity == sensitivities[index], (
            "executor capture destination identity mismatch"
        )
        head = store.head(keys[index])
        assert head and head.metadata.get("vmcore-execution") == str(operation.execution), (
            "executor capture execution metadata mismatch"
        )
        assert head.metadata.get("vmcore-kind") == "capture", "executor capture kind mismatch"
        require_object(store, artifact, fake_core(operation.target.system, None))


def require_completed(
    operation: Operation,
    history: tuple[Observation, ...],
    inventory: dict[str, Target],
    store: Any,
) -> tuple[StoredArtifact, ...]:
    """Verify ordered completion against physical inventory and exact stored versions."""
    assert [event.sequence for event in history] == list(range(1, len(history) + 1)), (
        "executor unordered history"
    )
    events = [event for event in history if event.operation.identity == operation.identity]
    assert all(event.operation == operation for event in events), (
        "executor stale operation identity"
    )
    phases = [event.phase for event in events]
    required = (
        ["accepted", "raw", "redacted", "completed"]
        if operation.kind == "capture"
        else ["accepted", "applied", "completed"]
    )
    assert phases[: len(required)] == required, (
        "executor missing or duplicate effect/completion evidence"
    )
    assert phases[len(required) :] in ([], ["reply"], ["reply", "delivered"]), (
        "executor unexpected observations"
    )
    if operation.kind == "destroy":
        assert operation.name not in inventory, "executor destruction not observed"
    else:
        assert inventory.get(operation.name) == operation.target, (
            "executor stale inventory generation"
        )
    completed = events[len(required) - 1]
    if operation.kind == "capture":
        assert len(completed.stored) == 2, "executor missing capture versions"
        assert events[1].stored == completed.stored[:1] and events[2].stored == completed.stored
        _require_capture(operation, completed.stored, store)
        expected_keys = set()
        for event in history:
            if event.operation.kind == "capture" and event.phase in ("raw", "redacted"):
                keys = vmcore_keys(
                    "fault-inject",
                    event.operation.run,
                    CaptureMethod.KDUMP,
                    event.operation.execution,
                )
                expected_keys.add(keys[0 if event.phase == "raw" else 1])
        assert set(store.list_prefix("")) == expected_keys, "executor unexpected capture objects"
    return completed.stored
