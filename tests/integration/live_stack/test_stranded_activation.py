"""The stranded-activation arm (#3846, ADR-0816) with its lane, database and HTTP faked."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.serialization import JsonValue
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import stranded_activation
from tests.integration.live_stack.authority_lane import AuthorityInventory, AuthoritySystem
from tests.integration.live_stack.scenario import ScenarioStop
from tests.integration.live_stack.tool_cells import tool_cells
from tests.live_vm.installed_local_authority_support import ActivationJob, ResourceLedger

_SYSTEM = "11111111-2222-4333-8444-555555555555"
_ACTIVATION = "99999999-2222-4333-8444-555555555555"
_OTHER = "aaaaaaaa-2222-4333-8444-555555555555"
_DOMAIN = "kdive-" + _SYSTEM
_DISK = "/worker/overlay.qcow2"
_PREFIX = "kdive-2151-aaaaaaaaaaaa-0123abcd"


def _env(status: str, **data: JsonValue) -> ToolResponse:
    if status == "error":
        return ToolResponse.failure("x", ErrorCategory.CONFIGURATION_ERROR, data=dict(data))
    return ToolResponse(object_id="x", status=status, data=dict(data))


@dataclass
class _Lab:
    """One stranded System: what each fake read answers, and every call made."""

    calls: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=lambda: ["preparing", "abandoned"])
    exhausted: list[bool] = field(default_factory=lambda: [False, True])
    settles: list[ToolResponse] = field(
        default_factory=lambda: [_env("error", reason="observation_pending"), _env("settled")]
    )
    observe: ToolResponse = field(default_factory=lambda: _env("observation_requested"))
    release: ToolResponse = field(
        default_factory=lambda: _env("error", reason="external_boot_restricted")
    )
    worker: dict[bool, list[str]] = field(default_factory=lambda: {False: [_DOMAIN], True: []})
    authority: dict[bool, bool] = field(default_factory=lambda: {False: False, True: False})
    disk_left: bool = False
    torn_down: bool = False
    settled_system: str = _SYSTEM

    async def call(self, tool: str, args: dict[str, object]) -> ToolResponse:
        self.calls.append(f"{tool}:{args.get('step', '')}")
        if tool == "ops.force_teardown":
            self.torn_down = True
            return ToolResponse(object_id="job", status="queued")
        if args["step"] == "observe":
            return self.observe
        settled = self.settles.pop(0)
        if settled.status == "settled":
            settled.data["system_id"] = self.settled_system
        return settled


def _system() -> AuthoritySystem:
    config: Any = type("Config", (), {"ownership_prefix": _PREFIX})()
    return AuthoritySystem(
        cast(Any, object()), "cov-t", "alloc", _SYSTEM, config, ResourceLedger(_PREFIX)
    )


def _queue(values: list[Any]) -> Iterator[Any]:
    yield from values
    while True:
        yield values[-1]


def _install(monkeypatch: pytest.MonkeyPatch, lab: _Lab) -> None:
    states, exhausted = _queue(lab.states), _queue(lab.exhausted)

    async def one(_db: str, sql: str, _value: str) -> object:
        lab.calls.append("db")
        return next(exhausted) if "lease_expires_at" in sql else next(states)

    async def start(*_args: object, **kwargs: object) -> ActivationJob:
        lab.calls.append(f"start:{kwargs['guest_arch']}:{kwargs['require_kdump']}")
        return ActivationJob(investigation_id="inv", run_id="run", activate_job_id="boot")

    async def activation_of(_db: str, run_id: str) -> str:
        assert run_id == "run"
        return _ACTIVATION

    async def scalar(_op: object, tool: str, **_args: object) -> ToolResponse:
        lab.calls.append(tool)
        return lab.release

    def recorder(name: str) -> Callable[..., Any]:
        async def record(*_args: object, **_kwargs: object) -> None:
            lab.calls.append(name)

        return record

    entry = type("Entry", (), {"arch": "ppc64le"})()
    patches: dict[str, Any] = {
        "_one": one,
        "start_external_boot_activation": start,
        "activation_of": activation_of,
        "scalar": scalar,
        "drain_job": recorder("drain_job"),
        "await_system_state": recorder("torn_down"),
        "lane_image": lambda: ("lane", entry),
        "domain_xml": lambda _id: "<domain/>",
        "domain_disks": lambda _xml: [_DISK],
        "disk_absent": lambda _path: not lab.disk_left,
        "worker_domains": lambda: lab.worker[lab.torn_down],
        "authority_inventory": lambda _id: AuthorityInventory(
            [], {}, cast(Any, object()) if lab.authority[lab.torn_down] else None
        ),
    }
    for name, value in patches.items():
        monkeypatch.setattr(stranded_activation, name, value)
    monkeypatch.setattr(stranded_activation, "POLL_S", 0.0)


def _recover(lab: _Lab) -> dict[str, object]:
    return asyncio.run(
        stranded_activation.recovered(_system(), "db", lab.call, kernel_tree=Path("/tree"))
    )


def test_a_real_strand_settles_and_the_worker_reclaims_the_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _Lab()
    _install(monkeypatch, lab)
    effect = _recover(lab)
    tools = [c for c in lab.calls if c != "db"]
    assert tools == [
        "start:ppc64le:True",
        "allocations.release",
        "ops.recover_stranded_activation:observe",
        "ops.recover_stranded_activation:settle",
        "ops.recover_stranded_activation:settle",
        "ops.force_teardown:",
        "drain_job",
        "torn_down",
    ]
    assert effect["strand"] == {
        "activation": "preparing",
        "release": "external_boot_restricted",
        "domain": "worker",
    }
    assert effect["settlement"] == {"status": "settled", "observe": 1, "settle": 2}
    assert (effect["activation"], effect["worker_domain"], effect["disks_absent"]) == (
        "abandoned",
        "absent",
        1,
    )


def test_job_live_observes_again(monkeypatch: pytest.MonkeyPatch) -> None:
    lab = _Lab(settles=[_env("error", reason="job_live"), _env("settled")])
    _install(monkeypatch, lab)
    assert _recover(lab)["settlement"] == {"status": "settled", "observe": 2, "settle": 2}


@pytest.mark.parametrize(
    ("lab", "message"),
    [
        (_Lab(states=["active"]), "did not strand"),
        (_Lab(authority={False: True, True: True}), "stranded domain held by"),
        (_Lab(worker={False: [], True: []}), "stranded domain held by"),
        (_Lab(release=_env("released")), "release of the stranded allocation"),
        (_Lab(observe=_env("error", reason="not_preparing")), "observe answered not_preparing"),
        (
            _Lab(settles=[_env("error", reason="worker_domain_absent")]),
            "refused the stranded activation: worker_domain_absent",
        ),
        (_Lab(settled_system=_OTHER), "settled another System"),
        (_Lab(states=["preparing", "preparing"]), "the settled activation is preparing"),
        (_Lab(worker={False: [_DOMAIN], True: [_DOMAIN]}), "domain left after teardown"),
        (_Lab(authority={False: False, True: True}), "domain left after teardown"),
        (_Lab(disk_left=True), "survived the worker teardown"),
    ],
    ids=[
        "never-preparing",
        "authority-holds-domain",
        "worker-lacks-domain",
        "release-not-fenced",
        "observe-refused",
        "settle-refused",
        "settled-another-system",
        "not-abandoned",
        "worker-domain-left",
        "authority-domain-left",
        "disk-left",
    ],
)
def test_each_wrong_answer_fails_the_cell(
    monkeypatch: pytest.MonkeyPatch, lab: _Lab, message: str
) -> None:
    _install(monkeypatch, lab)
    with pytest.raises(AssertionError, match=message):
        _recover(lab)


def test_settle_stops_at_its_deadline() -> None:
    ticks = iter([0.0, 1.0, 10.0])
    calls: list[str] = []

    async def call(_tool: str, args: dict[str, object]) -> ToolResponse:
        calls.append(str(args["step"]))
        if args["step"] == "observe":
            return _env("observation_requested")
        return _env("error", reason="observation_pending")

    async def nap() -> None:
        return None

    with pytest.raises(AssertionError, match="still answered observation_pending after 5"):
        asyncio.run(
            stranded_activation.settle(
                call, _ACTIVATION, deadline_s=5.0, clock=lambda: next(ticks), pause=nap
            )
        )
    assert calls == ["observe", "settle", "settle"]


def test_await_exhausted_stops_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 2.0, 9.0])
    sql: list[str] = []

    async def one(_db: str, query: str, value: str) -> object:
        sql.append(query)
        assert value == "boot"
        return False

    async def nap() -> None:
        return None

    monkeypatch.setattr(stranded_activation, "_one", one)
    with pytest.raises(AssertionError, match="still held attempts after 5"):
        asyncio.run(
            stranded_activation.await_exhausted(
                "db", "boot", deadline_s=5.0, clock=lambda: next(ticks), pause=nap
            )
        )
    assert len(sql) == 2
    assert "attempt >= max_attempts" in sql[0] and "clock_timestamp()" in sql[0]


def test_rejection_args_observe_the_named_activation() -> None:
    args = stranded_activation.rejection_args(_SYSTEM)
    assert args == {"activation_id": _SYSTEM, "step": "observe", "reason": "coverage #3846"}
    assert stranded_activation.ID_KEY in args


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_require_local_blocks_every_remote_functional_cell(arch: str) -> None:
    cells = [
        c
        for c in tool_cells((stranded_activation.TOOL,))
        if c.kind == "functional" and c.guest_arch == arch
    ]
    assert {c.provider for c in cells} == {"local-libvirt", "remote-libvirt"}
    for cell in cells:
        if cell.provider == "local-libvirt":
            assert stranded_activation.require_local(cell) is None
            continue
        with pytest.raises(ScenarioStop) as stop:
            stranded_activation.require_local(cell)
        assert stop.value.outcome is Outcome.BLOCKED
        assert "ADR-0816" in str(stop.value)
        assert "stranded_observation_unsupported" in str(stop.value)
