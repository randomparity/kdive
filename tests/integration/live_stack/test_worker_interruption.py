"""Unit checks of the worker-interruption scenario (#4077); no live stack required."""

from __future__ import annotations

import asyncio
import itertools
import subprocess
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import held_change
from tests.integration.live_stack import worker_interruption as wi
from tests.integration.live_stack.orchestration_faults import Body
from tests.integration.live_stack.scenario import Endpoint, ScenarioStop
from tests.live_vm.installed_local_authority_support import RunningJobClaim

_W1, _W2 = "worker-1", "worker-2"
_NOW = datetime(2026, 12, 29, tzinfo=UTC)
_LEASE = timedelta(minutes=5)
_UUID = "5d1c2f9a-8f0e-4f4e-9d3c-2b1a0e9f8c7d"
_ENDPOINT = Endpoint("127.0.0.1", 22)
_CLAIM = cast(RunningJobClaim, SimpleNamespace(worker_id=_W1))


class _Stack:
    """Two workers, one System and its jobs, as ADR 0902 decides."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.job: dict[str, Any] = {}
        self.record = "active"
        self.ended_at = _NOW
        self.keys = {"own": 1, "new": 0}
        self.state, self.domain, self.overlay = "ready", (True, _UUID), True
        self.lock_held = True
        self.on: dict[str, Callable[[], None]] = {}

    def event(self, name: str) -> None:
        self.calls.append(name)
        self.on.get(name, lambda: None)()

    def begin(self, operation: str) -> None:
        self.job = {
            "state": "running",
            "attempt": 1,
            "worker_id": _W1,
            "lease_expires_at": _NOW + _LEASE,
            "lease_left_s": 0.02,
            "open": True,
            "open_for_s": 0.1,
            "begun_at": _NOW,
            "closed_at": None,
            "changes": [operation],
        }

    def finish(self, operation: str) -> None:
        self.job |= {"state": "succeeded", "open": False, "lease_left_s": None}
        self.job["changes"] = [*self.job["changes"][:-1], f"{operation} completed worker"]

    async def rows(self, _db: str, query: str, _params: object) -> list[dict[str, Any]]:
        if query is wi.fleet.INCARNATION:
            return [{"state": self.record, "terminated_at": self.ended_at}]
        if self.job["lease_left_s"] is not None:
            self.job["lease_left_s"] -= 0.02
        return [dict(self.job)]

    def hold(self, _claim: RunningJobClaim, action: str) -> str:
        self.event(action)
        return "0" * 32

    async def authorize(self, *_a: object, **_k: object) -> ToolResponse:
        self.begin("authorize_ssh_key")
        return ToolResponse(object_id="job-2", status="queued")

    async def kill(self, _seams: object, unit: str) -> None:
        assert unit == "unit-1"
        self.event("kill")
        await asyncio.sleep(0)  # a cancellation arrives here, before a thread is used

    def lifecycle(self, operation: str) -> None:
        assert operation == "status"
        self.record = "terminated"
        changes = ["authorize_ssh_key partial recovery"]
        self.job |= {"open": False, "changes": changes, "closed_at": _NOW}
        self.event("witness")

    async def key_count(self, _endpoint: Endpoint, _key: Path, public: str) -> int:
        return self.keys[public]

    @asynccontextmanager
    async def lock(self, *_a: object) -> AsyncGenerator[Callable[[], Awaitable[bool]]]:
        async def release() -> bool:
            held, self.lock_held = self.lock_held, False
            return held

        try:
            yield release
        finally:
            await release()
            self.event("unlocked")

    async def wait_terminal(self, _op: object, job_id: str, *_a: object, **_k: object) -> None:
        if job_id == "job-1":
            self.finish("provision")
        else:
            assert not self.lock_held, "the guest lock still blocks the repeated change"
            self.keys["new"] += 1
            changes = [*self.job["changes"], "authorize_ssh_key"]
            self.job |= {"attempt": 2, "worker_id": _W2, "changes": changes}
            self.job["begun_at"] = _NOW + _LEASE
            self.finish("authorize_ssh_key")
        self.event(f"{job_id} ended")


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> _Stack:
    fake = _Stack()

    async def unit(*_a: object) -> str:
        return "unit-1"

    async def authorized(_op: object, _system: str, directory: Path, _name: str) -> object:
        (directory / "id_ed25519.pub").write_text("own\n", encoding="utf-8")
        return _ENDPOINT, directory / "id_ed25519"

    async def state(*_a: object) -> str:
        return fake.state

    async def overlay(_held: object) -> bool:
        return fake.overlay

    async def waited[T](_held: object, waiting: Awaitable[T]) -> T:
        return await waiting

    monkeypatch.setattr(held_change, "set_exact_worker_hold", fake.hold)
    for name, value in {
        "rows": fake.rows,
        "worker_unit": unit,
        "kill_worker": fake.kill,
        "restart_fleet": lambda _seams, slots: fake.event(f"restart {slots}"),
    }.items():
        monkeypatch.setattr(wi.fleet, name, value)
    for name, value in {
        "authorize_ssh": authorized,
        "generate_keypair": lambda: ("", "new"),
        "guest_lock": fake.lock,
        "scalar": fake.authorize,
        "wait_terminal": fake.wait_terminal,
        "sampled": waited,
        "system_state": state,
        "overlay_present": overlay,
        "_domain": lambda *_a: fake.domain,
        "_key_count": fake.key_count,
        "WATCH_S": 0.1,
        "OPEN_S": 0.1,
        "SCRIPT_S": 0.0,
        "_LOOK_EVERY_S": 0.001,
        "_POLL_S": 0.001,
    }.items():
        monkeypatch.setattr(wi, name, value)
    return fake


_HELD = cast(wi.Held, SimpleNamespace(op=None, system_id="s", sampler=object(), provider=None))


def _paused(stack: _Stack) -> dict[str, object]:
    stack.begin("provision")
    return asyncio.run(wi._paused_worker(_HELD, "db", "job-1", _CLAIM, 1.0))


def _ended(stack: _Stack, tmp: Path) -> dict[str, object]:
    seams = cast(wi.fleet.Seams, SimpleNamespace(lifecycle=stack.lifecycle))
    return asyncio.run(wi._ended_worker(_HELD, "db", tmp, seams, 2))


def _refused(call: Callable[[], object], reason: str) -> None:
    with pytest.raises(ScenarioStop, match=reason) as stop:
        call()
    assert stop.value.outcome is Outcome.FAILURE


# --- step 1 ------------------------------------------------------------------------------


def test_a_paused_worker_keeps_its_job_past_the_lease_and_finishes_it(stack: _Stack) -> None:
    proof = _paused(stack)
    assert (proof["worker"], proof["attempt"]) == (_W1, 1)
    assert cast(float, proof["lease_over_for_s"]) >= 0.1 and cast(int, proof["looks"]) > 1
    assert stack.calls == ["stop", "continue", "job-1 ended"]


@pytest.mark.parametrize(
    "change",
    [
        {"attempt": 2, "worker_id": _W2},
        {"worker_id": _W2},
        {"attempt": 2},
        {"open": False},
        {"state": "queued", "lease_left_s": None},
    ],
    ids=["reclaimed", "other-worker", "other-attempt", "closed", "requeued"],
)
def test_a_job_that_leaves_its_paused_worker_fails(
    stack: _Stack, change: dict[str, object]
) -> None:
    stack.on["stop"] = lambda: stack.job.update(change)
    _refused(lambda: _paused(stack), "lost its job or its change ended")
    assert stack.calls == ["stop", "continue"]


def test_a_lease_that_does_not_end_fails(stack: _Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = itertools.count(0, 20)
    monkeypatch.setattr(wi.time, "monotonic", lambda: float(next(clock)))
    stack.on["stop"] = lambda: stack.job.update(lease_left_s=1000.0)
    _refused(lambda: _paused(stack), "the lease of the paused worker did not end")
    assert stack.calls == ["stop", "continue"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"state": "failed"}, "did not finish the job"),
        ({"attempt": 2}, "did not finish the job"),
        ({"worker_id": _W2}, "did not finish the job"),
        ({"changes": ["provision partial recovery"]}, "not one completed change"),
        ({"changes": ["provision completed worker"] * 2}, "not one completed change"),
    ],
    ids=["failed", "second-attempt", "other-worker", "recovered", "twice"],
)
def test_the_continued_worker_must_finish_once(
    stack: _Stack, change: dict[str, object], reason: str
) -> None:
    stack.on["job-1 ended"] = lambda: stack.job.update(change)
    _refused(lambda: _paused(stack), reason)


# --- step 2 ------------------------------------------------------------------------------


def test_another_worker_repeats_the_change_of_an_ended_one(stack: _Stack, tmp_path: Path) -> None:
    proof = _ended(stack, tmp_path)
    assert (proof["killed"], proof["worker"], proof["attempt"]) == (_W1, _W2, 2)
    assert proof["changes"] == [
        "authorize_ssh_key partial recovery",
        "authorize_ssh_key completed worker",
    ]
    assert proof["key_count"] == [1, 1]
    assert stack.calls == ["kill", "witness", "job-2 ended", "restart 2", "unlocked"]


@pytest.mark.parametrize(
    ("event", "change", "reason"),
    [
        ("kill", {"open": False, "open_for_s": 5.2}, "missed: the change was open for 5.2 s"),
        ("kill", {"attempt": 2}, "fault point missed"),
        ("kill", {"state": "queued"}, "fault point missed"),
        ("kill", {"worker_id": _W2}, "fault point missed"),
        ("witness", {"open": True}, "the end of the change was not seen"),
        ("witness", {"changes": ["authorize_ssh_key unknown recovery"]}, "did not close"),
        ("witness", {"changes": ["authorize_ssh_key partial worker"]}, "did not close"),
        ("witness", {"attempt": 2, "worker_id": _W2}, "taken before the lease"),
        ("job-2 ended", {"state": "failed"}, "no other worker finished"),
        ("job-2 ended", {"attempt": 3}, "no other worker finished"),
        ("job-2 ended", {"worker_id": _W1}, "no other worker finished"),
        ("job-2 ended", {"changes": ["authorize_ssh_key partial recovery"]}, "not one completed"),
        ("job-2 ended", {"begun_at": _NOW}, "before the lease ended"),
    ],
)
def test_a_wrong_recovery_fails_and_the_fleet_starts_again(
    stack: _Stack, tmp_path: Path, event: str, change: dict[str, object], reason: str
) -> None:
    stack.on[event] = lambda: stack.job.update(change)
    _refused(lambda: _ended(stack, tmp_path), reason)
    assert stack.calls[-2:] == ["restart 2", "unlocked"]


@pytest.mark.parametrize(
    ("event", "attribute", "value", "reason"),
    [
        ("kill", "record", "terminated", "fault point missed"),
        ("witness", "record", "active", "without a proved end"),
        ("witness", "ended_at", _NOW + timedelta(seconds=1), "without a proved end"),
        ("witness", "keys", {"own": 1, "new": 1}, "did not keep the interrupted change"),
        ("witness", "lock_held", False, "did not keep the interrupted change"),
        ("job-2 ended", "keys", {"own": 1, "new": 2}, r"\[2, 1\] times"),
        ("job-2 ended", "keys", {"own": 1, "new": 0}, r"\[0, 1\] times"),
        ("job-2 ended", "keys", {"own": 0, "new": 1}, r"\[1, 0\] times"),
    ],
)
def test_a_wrong_key_file_or_record_fails(
    stack: _Stack, tmp_path: Path, event: str, attribute: str, value: object, reason: str
) -> None:
    stack.on[event] = lambda: setattr(stack, attribute, value)
    _refused(lambda: _ended(stack, tmp_path), reason)
    assert stack.calls[-2:] == ["restart 2", "unlocked"]


def test_no_open_change_kills_no_worker(
    stack: _Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def finished(*_a: object, **_k: object) -> ToolResponse:
        env = await stack.authorize()
        stack.finish("authorize_ssh_key")
        return env

    monkeypatch.setattr(wi, "scalar", finished)
    _refused(lambda: _ended(stack, tmp_path), "an open key change was not seen")
    assert stack.calls == ["unlocked"]


@pytest.mark.parametrize(
    ("change", "before"),
    [({"attempt": 2}, "fault point missed"), ({}, "None$")],
    ids=["second-failure", "only-failure"],
)
def test_a_failed_restart_does_not_hide_what_failed_before(
    stack: _Stack,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
    before: str,
) -> None:
    def refused(*_a: object) -> None:
        raise AssertionError("no recovery")

    stack.on["kill"] = lambda: stack.job.update(change)
    monkeypatch.setattr(wi.fleet, "restart_fleet", refused)
    reason = f"did not start again: no recovery; failed before that: {before}"
    _refused(lambda: _ended(stack, tmp_path), reason)


def test_a_cancellation_starts_the_fleet_again(stack: _Stack, tmp_path: Path) -> None:
    def cancel() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()

    stack.on["kill"] = cancel
    with pytest.raises(asyncio.CancelledError):
        _ended(stack, tmp_path)
    assert stack.calls == ["kill", "restart 2", "unlocked"]


@pytest.mark.parametrize(
    ("attribute", "value", "reason"),
    [
        ("state", "failed", "the System is failed"),
        ("domain", (False, _UUID), "active False"),
        ("domain", (True, "another"), "the domain is another"),
        ("domain", (False, None), "the domain is None"),
        ("overlay", False, "the overlay of the domain is gone"),
    ],
)
def test_the_guest_must_stay_the_same(
    stack: _Stack, attribute: str, value: object, reason: str
) -> None:
    asyncio.run(wi._require_same_guest(_HELD, _UUID, "paused"))
    setattr(stack, attribute, value)
    _refused(lambda: asyncio.run(wi._require_same_guest(_HELD, _UUID, "paused")), reason)


# --- the scenario ------------------------------------------------------------------------


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[object]:
    """The order of the scenario's steps, each replaced by a record of its call."""
    calls: list[object] = []

    def step(name: str, answer: object = None) -> Callable[..., Awaitable[object]]:
        async def record(*args: object, **_k: object) -> object:
            calls.append((name, args[-1]) if name == "same guest" else name)
            return answer

        return record

    async def frame(*_a: object, body: Body, **_k: object) -> None:
        await body(cast(wi.Held, SimpleNamespace(provision=step("provision", "job-1"))), {}, 60.0)

    for name, value in {
        "preconditions": lambda *_a, **_k: calls.append("preconditions"),
        "require_stoppable_workers": lambda: calls.append("no stopped worker"),
        "frame": frame,
        "require_direct": step("direct"),
        "in_flight": step("in flight", (_CLAIM, _UUID)),
        "_paused_worker": step("paused", {"attempt": 1}),
        "_ended_worker": step("ended", {"attempt": 2}),
        "_require_same_guest": step("same guest"),
        "_finish": step("finish"),
    }.items():
        monkeypatch.setattr(wi, name, value)
    monkeypatch.setattr(wi.fleet, "replaceable_slots", lambda _seams: calls.append("slots") or 2)
    return calls


def _scenario(steps: list[object], tmp: Path) -> None:
    run = cast(wi.CellRun, SimpleNamespace(prove=lambda name, value: steps.append((name, value))))
    issuer = cast(wi.OidcIssuer, None)
    asyncio.run(wi.worker_interruption(run, "url", issuer, "db", tmp=tmp, remote=False))


def test_the_scenario_proves_both_steps_on_one_guest(steps: list[object], tmp_path: Path) -> None:
    _scenario(steps, tmp_path)
    proof = {"paused": {"attempt": 1}, "ended": {"attempt": 2}, "domain_uuid": _UUID}
    assert steps == [
        "preconditions",
        "no stopped worker",
        "slots",
        "provision",
        "direct",
        "in flight",
        "paused",
        ("same guest", "paused"),
        "ended",
        ("same guest", "ended"),
        ("worker-interruption", proof),
        "finish",
    ]


@pytest.mark.parametrize("missing", ["require_stoppable_workers", "replaceable_slots"])
def test_a_missing_precondition_blocks_before_the_provision(
    steps: list[object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    def blocked(*_a: object) -> None:
        raise ScenarioStop(Outcome.BLOCKED, "not here")

    monkeypatch.setattr(wi.fleet if missing == "replaceable_slots" else wi, missing, blocked)
    with pytest.raises(ScenarioStop, match="not here"):
        _scenario(steps, tmp_path)
    assert "provision" not in steps


# --- the lock in the guest, run in a local shell -----------------------------------------


@pytest.fixture
def lock_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(wi, "_LOCK", str(tmp_path / "lock"))
    monkeypatch.setattr(wi, "ssh_argv", lambda _endpoint, _key, command: ["bash", "-c", command])
    return tmp_path / "lock"


def _free(lock_file: Path) -> bool:
    return subprocess.run(["flock", "-n", lock_file, "true"], check=False).returncode == 0


def test_the_guest_lock_is_held_until_it_is_released(lock_file: Path) -> None:
    async def body() -> None:
        async with wi.guest_lock(_ENDPOINT, Path("key")) as release:
            assert not _free(lock_file)
            assert await release()
            assert _free(lock_file)
            assert not await release()

    asyncio.run(body())


def test_a_failure_releases_the_guest_lock(lock_file: Path) -> None:
    async def body() -> None:
        async with wi.guest_lock(_ENDPOINT, Path("key")):
            raise RuntimeError("the body failed")

    with pytest.raises(RuntimeError, match="the body failed"):
        asyncio.run(body())
    assert _free(lock_file)


def test_the_guest_lock_ends_by_itself(lock_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        async with wi.guest_lock(_ENDPOINT, Path("key")) as release:
            await asyncio.sleep(2.0)
            assert _free(lock_file)
            assert not await release(), "an early end of the lock went unnoticed"

    monkeypatch.setattr(wi, "LOCK_S", 1)
    asyncio.run(body())


def test_a_lock_that_is_not_taken_fails(lock_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        async with wi.guest_lock(_ENDPOINT, Path("key")):
            raise AssertionError("the body must not run")

    monkeypatch.setattr(wi, "ssh_argv", lambda *_a: ["false"])
    _refused(lambda: asyncio.run(body()), "the lock in the guest was not taken: b''")
    monkeypatch.setattr(wi, "ssh_argv", lambda *_a: ["sleep", "0.5"])
    monkeypatch.setattr(wi, "_CONNECT_S", 0.05)
    _refused(lambda: asyncio.run(body()), "b'no answer'")
