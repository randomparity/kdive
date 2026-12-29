"""Unit tests of the stranded build-use pin frame (#3111; no stack needed)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from kdive.processes.lifecycle.systemd.systemd_worker_contract import (
    LifecycleResponse,
    SlotPhase,
    SlotResult,
)
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import build_use_recovery as recovery
from tests.integration.live_stack.build_use_recovery import Seams, Stranded
from tests.integration.live_stack.scenario import ScenarioStop

_UNIT = "kdive-live-worker@2.service"
_HOLDER = "local:holder-2"
_PIN = {"use_id": "u1", "holder_worker_id": _HOLDER, "investigation_id": "i1"}


def _response(*phases: SlotPhase) -> LifecycleResponse:
    slots = tuple(
        SlotResult(slot=n, unit=f"kdive-live-worker@{n}.service", phase=phase)
        for n, phase in enumerate(phases, start=1)
    )
    return LifecycleResponse(ok=True, code="ok", message="", retry_action="none", slots=slots)


@dataclass
class _Host:
    """Fake host and database: ``pins`` is what each pin read returns, in order."""

    pins: list[list[dict[str, Any]]]
    incarnation_state: str = "active"
    unit_states: list[str] = field(default_factory=lambda: ["failed"])
    unit: str = _UNIT
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def sudo(self, *argv: str) -> None:
        self.calls.append(("sudo", *argv))

    def lifecycle(self, *argv: str) -> LifecycleResponse:
        self.calls.append(("lifecycle", *argv))
        if argv[0] == "status":
            self.incarnation_state = "terminated"
        return _response(SlotPhase.STARTED, SlotPhase.STARTED)

    def active_state(self, unit: str) -> str:
        return self.unit_states.pop(0) if len(self.unit_states) > 1 else self.unit_states[0]

    async def rows(self, _db: str, query: str, _params: Sequence[object]) -> list[dict[str, Any]]:
        if query == recovery.PINS:
            return self.pins.pop(0) if len(self.pins) > 1 else self.pins[0]
        assert query == recovery.INCARNATION
        outcome = "killed" if self.incarnation_state == "terminated" else None
        binding = {"unit": self.unit}
        return [{"state": self.incarnation_state, "outcome": outcome, "authority_binding": binding}]

    async def leave_pin(self, _db: str, job_id: str) -> None:
        self.calls.append(("leave-pin", job_id))

    async def sleep(self, _seconds: float) -> None:
        return None

    def seams(self) -> Seams:
        return Seams(
            self.sudo, self.lifecycle, self.active_state, self.rows, self.leave_pin, self.sleep
        )


def _strand(host: _Host) -> Stranded:
    return asyncio.run(recovery.strand("db", "p", "i1", "j1", host.seams()))


def test_a_pin_is_left_for_the_live_worker_of_the_install() -> None:
    host = _Host(pins=[[_PIN]])
    stranded = _strand(host)
    assert (stranded.pin, stranded.holder, stranded.unit) == (_PIN, _HOLDER, _UNIT)
    assert host.calls == [("leave-pin", "j1")], "leaving a pin must not touch the worker"


def test_a_holder_outside_the_worker_units_is_refused() -> None:
    with pytest.raises(AssertionError, match="has no worker unit"):
        _strand(_Host(pins=[[_PIN]], unit="sshd.service"))


def test_kill_waits_for_death_before_the_witness_publishes_termination() -> None:
    host = _Host(pins=[[_PIN]], unit_states=["active", "deactivating", "failed"])
    stranded = Stranded("db", "p", _PIN, _UNIT, host.seams())
    incarnation = asyncio.run(stranded.kill())
    assert incarnation["state"] == "terminated"
    assert host.calls == [
        ("sudo", "systemctl", "kill", "--signal=SIGKILL", _UNIT),
        ("lifecycle", "status"),
    ]
    assert host.unit_states == ["failed"]


_KILL = [("sudo", "systemctl", "kill", "--signal=SIGKILL", _UNIT), ("lifecycle", "status")]
# Only `recover` resets the killed unit's failed identity; `start` alone would refuse it.
_FLEET = [("lifecycle", "stop"), ("lifecycle", "recover"), ("lifecycle", "start", "2")]


def _restore(host: _Host, *, killed: bool, recovers: bool = True) -> None:
    async def recover(pinned: Stranded) -> None:
        host.calls.append(("recover-pin", pinned.holder))
        if recovers:
            host.pins = [[]]

    stranded = Stranded("db", "p", _PIN, _UNIT, host.seams(), killed=killed)
    asyncio.run(
        recovery.restore(host.seams(), stranded, recover=recover, investigation="i1", slots=2)
    )


@pytest.mark.parametrize(
    ("phases", "slots"),
    [
        ((SlotPhase.STARTED, SlotPhase.STARTED), 2),
        ((SlotPhase.STARTED, SlotPhase.TERMINATED), None),
        ((SlotPhase.TERMINATED,), None),
        ((), None),
    ],
)
def test_a_fleet_that_is_not_all_started_blocks_the_cell(
    monkeypatch: pytest.MonkeyPatch, phases: tuple[SlotPhase, ...], slots: int | None
) -> None:
    host = _Host(pins=[[]])
    monkeypatch.setattr(host, "lifecycle", lambda *_argv: _response(*phases))
    if slots is not None:
        assert recovery.replaceable_slots(host.seams()) == slots
        return
    with pytest.raises(ScenarioStop, match="worker slots are started") as stop:
        recovery.replaceable_slots(host.seams())
    assert stop.value.outcome is Outcome.BLOCKED


def test_restore_replaces_the_fleet_after_the_body_recovered_the_pin() -> None:
    host = _Host(pins=[[]])
    _restore(host, killed=True)
    assert host.calls == _FLEET


def test_restore_recovers_a_pin_the_body_left_after_the_kill() -> None:
    host = _Host(pins=[[_PIN]], incarnation_state="terminated")
    _restore(host, killed=True)
    assert host.calls == [("recover-pin", _HOLDER), *_FLEET]


def test_restore_kills_a_live_holder_to_recover_its_pin() -> None:
    host = _Host(pins=[[_PIN]])
    _restore(host, killed=False)
    assert host.calls == [*_KILL, ("recover-pin", _HOLDER), *_FLEET]


def test_restore_names_an_orphan_whose_holder_was_never_witnessed() -> None:
    host = _Host(pins=[[_PIN]])
    with pytest.raises(AssertionError, match="orphaned and its holder is active"):
        _restore(host, killed=True)
    assert host.calls == _FLEET, "the fleet must be restored although the pin is left"


def test_restore_fails_when_a_pin_is_left() -> None:
    with pytest.raises(AssertionError, match="1 pin"):
        _restore(_Host(pins=[[_PIN]], incarnation_state="terminated"), killed=True, recovers=False)
