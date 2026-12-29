"""Unit checks of the held-change release (#4080); no live stack required."""

from __future__ import annotations

import asyncio
import signal
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

import pytest

from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import held_change
from tests.integration.live_stack.scenario import ScenarioStop
from tests.integration.live_stack.tool_cells import Guest
from tests.live_vm.installed_local_authority_support import RunningJobClaim

_NOW = datetime(2026, 12, 29, tzinfo=UTC)
_SYSTEM = "11111111-1111-1111-1111-111111111111"
_CLAIM = RunningJobClaim("worker-1", 1, _NOW + timedelta(minutes=5), _NOW)
_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP)


def _change(operation: str, begun: int, closed: int | None) -> dict[str, Any]:
    return {
        "operation": operation,
        "result": None if closed is None else "completed",
        "begun_at": _NOW + timedelta(seconds=begun),
        "closed_at": None if closed is None else _NOW + timedelta(seconds=closed),
    }


class _Stack:
    """A System whose provision ends only while its worker runs, as ADR 0902 decides."""

    def __init__(self) -> None:
        self.signals: list[str] = []
        self.changes = [_change("provision", 0, 1)]
        self.lease: dict[str, Any] = {
            "id": "lease-1",
            "state": "active",
            "active_ended_at": None,
            "system": "ready",
            "teardowns": 0,
        }
        self.in_use, self.active = 3, True
        self.reads = 0  # since the worker runs again
        self.on_release: Callable[[], None] = lambda: None
        self.on_provision_end: Callable[[], None] = lambda: None
        self.on_teardown_end: Callable[[], None] = lambda: None
        self.release_status = "released"

    async def rows(self, _db: str, query: str, _system: str) -> list[dict[str, Any]]:
        if query is held_change._LEASE:
            return [dict(self.lease)]
        if self.signals == ["stop", "continue"]:
            self.advance()
        return [dict(change) for change in self.changes]

    async def reprovision(self, *_a: object, **_k: object) -> ToolResponse:
        self.changes += [_change("teardown", 2, 3), _change("provision", 4, None)]
        self.lease["system"] = "reprovisioning"
        return ToolResponse(object_id="job-1", status="queued")

    async def release(self, _tool: str, args: object) -> ToolResponse:
        assert self.signals == ["stop"], "the worker is not stopped during the release"
        assert cast(dict[str, object], args)["allocation_id"] == "lease-1"
        self.lease |= {"state": "released", "active_ended_at": _NOW}
        self.on_release()
        return ToolResponse(object_id="lease-1", status=self.release_status)

    def hold(self, claim: RunningJobClaim, action: str) -> str:
        assert claim == _CLAIM
        ignored = {number for number in _SIGNALS if signal.getsignal(number) is signal.SIG_IGN}
        expected = set(_SIGNALS) if action == "continue" else set()
        assert ignored == expected, f"ignored during {action}: {ignored}"
        self.signals.append(action)
        return "0" * 32

    def advance(self) -> None:
        """End the provision at the first read, and the teardown at the third."""
        self.reads += 1
        if self.reads == 1:
            self.changes[2] |= {"result": "completed", "closed_at": _NOW + timedelta(seconds=5)}
            self.on_provision_end()
        elif self.reads == 3:
            self.changes.append(_change("teardown", 6, 7))
            self.in_use, self.active = self.in_use - 1, False
            self.on_teardown_end()

    async def capacity(self, _op: object) -> int:
        return self.in_use


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> _Stack:
    fake = _Stack()

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    async def claim(*_a: object) -> RunningJobClaim:
        return _CLAIM

    for name, value in {
        "_rows": fake.rows,
        "scalar": fake.reprovision,
        "set_exact_worker_hold": fake.hold,
        "capacity_in_use": fake.capacity,
        "await_system_state": nothing,
        "domain_active": lambda _guest: fake.active,
        "domain_disks": lambda _xml: ["/disk"],
        "require_direct": nothing,
        "drain_job": nothing,
        "running_job_claim": claim,
        "WATCH_S": 0.3,
        "OPEN_S": 0.5,
        "_SAMPLE_S": 0.01,
        "_POLL_S": 0.01,
    }.items():
        monkeypatch.setattr(held_change, name, value)
    return fake


def _run(stack: _Stack) -> tuple[dict[str, object], Guest]:
    lane = SimpleNamespace(profile=lambda _name: {}, xml=lambda _system: "")
    guest = cast(
        Guest,
        SimpleNamespace(op=None, project="p", system_id=_SYSTEM, lane=lane, owned=["/disk"]),
    )
    return (
        asyncio.run(held_change.held_provision_release(guest, "db", stack.release, reason="r")),
        guest,
    )


def test_the_slot_returns_only_after_the_change_and_the_teardown(stack: _Stack) -> None:
    observed, guest = _run(stack)
    assert observed["in_use"] == [3, 2] and observed["allocation"] == "lease-1"
    assert cast(int, observed["samples_while_held"]) > 1
    assert observed["samples_until_teardown"] == 2
    assert guest.owned == ["/disk"]
    assert stack.signals == ["stop", "continue"]


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        (lambda s: setattr(s, "in_use", 2), "the slot returned before the change ended"),
        (lambda s: setattr(s, "active", False), "the guest went before the change ended"),
        (lambda s: s.lease.update(teardowns=1), "a teardown was queued before"),
        (lambda s: s.lease.update(system="torn_down"), "the System is torn_down"),
        (lambda s: s.lease.update(state="releasing"), "the allocation is releasing"),
        (lambda s: s.lease.update(active_ended_at=None), "the lease has no end"),
        (lambda s: s.changes[2].update(closed_at=_NOW), "the change is not open"),
        (lambda s: setattr(s, "release_status", "active"), "force_release answered active"),
    ],
)
def test_an_early_effect_fails_and_continues_the_worker(
    stack: _Stack, fault: Callable[[_Stack], None], message: str
) -> None:
    stack.on_release = lambda: fault(stack)
    with pytest.raises(AssertionError, match=message):
        _run(stack)
    assert stack.signals == ["stop", "continue"]


@pytest.mark.parametrize(
    ("last", "message"),
    [
        ({"begun_at": _NOW + timedelta(seconds=4)}, "the teardown did not wait"),
        ({"result": "partial"}, "partial"),
    ],
)
def test_the_teardown_must_follow_the_change(
    stack: _Stack, last: dict[str, object], message: str
) -> None:
    stack.on_teardown_end = lambda: stack.changes[3].update(last)
    with pytest.raises(AssertionError, match=message):
        _run(stack)


def test_the_change_must_complete(stack: _Stack) -> None:
    stack.on_provision_end = lambda: stack.changes[2].update(result="partial")
    with pytest.raises(AssertionError, match="'provision', 'result': 'partial'"):
        _run(stack)


def test_a_guest_that_still_runs_fails(stack: _Stack) -> None:
    stack.on_teardown_end = lambda: setattr(stack, "active", True)
    with pytest.raises(AssertionError, match="the guest is still running"):
        _run(stack)


def test_a_slot_that_never_returns_fails(stack: _Stack) -> None:
    stack.on_teardown_end = lambda: setattr(stack, "in_use", 3)
    with pytest.raises(AssertionError, match="3 slots in use after the teardown, not 2"):
        _run(stack)


def test_a_slot_that_returns_with_the_change_fails(stack: _Stack) -> None:
    stack.on_provision_end = lambda: setattr(stack, "in_use", 2)
    with pytest.raises(AssertionError, match="the slot returned before the teardown ended"):
        _run(stack)


def test_a_teardown_that_ended_unseen_fails(stack: _Stack) -> None:
    def all_at_once() -> None:
        stack.reads = 2
        stack.advance()

    stack.on_provision_end = all_at_once
    with pytest.raises(AssertionError, match="the teardown ended before the slot was read"):
        _run(stack)


def test_a_teardown_that_never_ends_fails(stack: _Stack) -> None:
    stack.on_provision_end = lambda: setattr(stack, "reads", 3)
    with pytest.raises(ScenarioStop, match="no finished teardown was seen"):
        _run(stack)


@pytest.mark.parametrize("closed", [True, False])
def test_no_unfinished_provision_stops_before_the_worker_is_touched(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, closed: bool
) -> None:
    async def reprovision(*_a: object, **_k: object) -> ToolResponse:
        env = await stack.reprovision()
        if closed:
            stack.changes[2]["closed_at"] = _NOW
        else:
            stack.active = False
        return env

    monkeypatch.setattr(held_change, "scalar", reprovision)
    with pytest.raises(ScenarioStop, match="no unfinished provision was seen"):
        _run(stack)
    assert stack.signals == []


@pytest.mark.parametrize("end", ["timeout", "cancel"])
def test_a_timeout_or_a_cancellation_continues_the_worker(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    async def hang(_tool: str, _args: object) -> ToolResponse:
        if end == "cancel":
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
        await asyncio.sleep(30)
        raise AssertionError("the wait had no limit")

    monkeypatch.setattr(stack, "release", hang)
    budget = 0.05 if end == "timeout" else 30.0
    monkeypatch.setattr(held_change, "watch_budget_s", lambda _claim: budget)
    with pytest.raises(TimeoutError if end == "timeout" else asyncio.CancelledError):
        _run(stack)
    assert stack.signals == ["stop", "continue"]


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("number", _SIGNALS)
def test_a_signal_continues_the_worker(
    stack: _Stack,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    number: signal.Signals,
    background: bool,
) -> None:
    # Known handlers, whatever an earlier test left behind.
    start: dict[signal.Signals, Any] = dict.fromkeys(_SIGNALS, signal.SIG_DFL)
    start[signal.SIGINT] = signal.SIG_IGN if background else signal.default_int_handler
    for guarded, handler in start.items():
        request.addfinalizer(partial(signal.signal, guarded, signal.signal(guarded, handler)))

    async def interrupted(_tool: str, _args: object) -> ToolResponse:
        assert signal.getsignal(number) is not signal.SIG_DFL, "the signal is not guarded"
        signal.raise_signal(number)
        await asyncio.sleep(30)
        raise AssertionError("the signal was ignored")

    monkeypatch.setattr(stack, "release", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _run(stack)
    assert stack.signals == ["stop", "continue"]
    assert {guarded: signal.getsignal(guarded) for guarded in start} == start


def test_a_stop_that_reports_a_failure_is_still_followed_by_a_continue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[str] = []

    def hold(_claim: RunningJobClaim, action: str) -> str:
        signals.append(action)
        if action == "stop":
            raise AssertionError("no answer")
        return ""

    monkeypatch.setattr(held_change, "set_exact_worker_hold", hold)
    with pytest.raises(AssertionError, match="no answer"), held_change.stopped_worker(_CLAIM):
        raise RuntimeError("the body must not run")
    assert signals == ["stop", "continue"]


def test_an_interrupt_before_the_undoing_does_not_skip_it(monkeypatch: pytest.MonkeyPatch) -> None:
    install, calls = signal.signal, list[str]()

    def interrupted(number: signal.Signals, handler: Any) -> Any:
        if handler is signal.SIG_IGN and not calls:
            calls.append("interrupted")
            raise KeyboardInterrupt
        return install(number, handler)

    monkeypatch.setattr(signal, "signal", interrupted)
    with pytest.raises(KeyboardInterrupt), held_change.undone(lambda: calls.append("undone")):
        pass
    assert calls == ["interrupted", "undone"]


def test_the_worker_is_continued_before_its_lease_ends() -> None:
    assert held_change.watch_budget_s(_CLAIM) == 300.0 - held_change.LEASE_MARGIN_S
    late = RunningJobClaim("worker-1", 1, _NOW + timedelta(seconds=160), _NOW)
    with pytest.raises(ScenarioStop, match="only 70 s of the lease") as stop:
        held_change.watch_budget_s(late)
    assert stop.value.outcome is Outcome.FAILURE


@pytest.mark.parametrize(
    ("units", "state", "sudo", "message"),
    [
        ({}, "S", 0, "no worker slot is running"),
        ({"w@1": ("i", "7")}, "T", 0, "w@1 is stopped"),
        ({"w@1": ("i", "7")}, "S", 1, "may not run"),
        ({"w@1": ("i", "7")}, "S", 0, None),
    ],
)
def test_the_run_is_refused_unless_every_worker_can_be_stopped(
    monkeypatch: pytest.MonkeyPatch,
    units: dict[str, tuple[str, str]],
    state: str,
    sudo: int,
    message: str | None,
) -> None:
    monkeypatch.setattr(held_change, "running_units", lambda: list(units))
    monkeypatch.setattr(held_change, "unit_identity", lambda: units)
    monkeypatch.setattr(held_change, "_process_state", lambda _pid: state)
    done = subprocess.CompletedProcess([], sudo)
    monkeypatch.setattr(held_change.subprocess, "run", lambda *_a, **_k: done)
    if message is None:
        held_change.require_stoppable_workers()
        return
    with pytest.raises(ScenarioStop, match=message) as stop:
        held_change.require_stoppable_workers()
    assert stop.value.outcome is Outcome.BLOCKED


def test_the_process_state_is_read_after_the_command_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(held_change.Path, "read_text", lambda *_a, **_k: "7 (a ) S x) T 1 7")
    assert held_change._process_state("7") == "T"
